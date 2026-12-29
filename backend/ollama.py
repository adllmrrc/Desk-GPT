"""Minimal Ollama client for Desk GPT: localhost only, streaming chat with tools."""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

import requests

from . import config
from .security import CancelledRun, ToolError


class OllamaError(ToolError):
    """Error while talking to the local Ollama server."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = bool(retryable)


class OllamaClient:
    def __init__(self, base_url: str | None = None, model: str | None = None) -> None:
        self.base_url = (base_url or config.OLLAMA_URL).rstrip("/")
        self.model = model or config.MODEL
        self._responses: set[requests.Response] = set()
        self._lock = threading.Lock()
        self._health_cache: dict[str, Any] | None = None
        self._health_at: float = 0.0

    # ---------------------------------------------------------------- health
    def health(self) -> dict[str, Any]:
        now = time.monotonic()
        if self._health_cache is not None and now - self._health_at < 30.0:
            return dict(self._health_cache)
        result = self._fetch_health()
        self._health_cache = result
        self._health_at = now
        return dict(result)

    def _fetch_health(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "ok": False,
            "url": self.base_url,
            "model": self.model,
            "model_present": False,
            "version": "",
            "error": "",
        }
        try:
            ver = requests.get(f"{self.base_url}/api/version", timeout=1.5)
            if ver.ok:
                info["version"] = (ver.json() or {}).get("version", "")
            tags = requests.get(f"{self.base_url}/api/tags", timeout=1.5)
            tags.raise_for_status()
            models = (tags.json() or {}).get("models") or []
            names = [m.get("name", "") for m in models]
            info["model_present"] = self.model in names or self.model + ":latest" in names
            if not info["model_present"]:
                info["error"] = f"Le modèle {self.model} n'est pas installé dans Ollama."
            else:
                info["ok"] = True
        except requests.exceptions.RequestException:
            info["error"] = f"Ollama ne répond pas sur {self.base_url}. Démarrez Ollama puis réessayez."
        except Exception as exc:
            info["error"] = f"Erreur Ollama : {exc}"
        return info

    def _try_fallback_model(self) -> str | None:
        """Move 35: si le modèle configuré est indisponible, tente un autre modèle local."""
        try:
            tags = requests.get(f"{self.base_url}/api/tags", timeout=2.0)
            tags.raise_for_status()
            models = (tags.json() or {}).get("models") or []
            names = [m.get("name", "") for m in models]
            # Prefer a model that is not the current one.
            for name in names:
                if name and name != self.model and not name.startswith(self.model + ":"):
                    return name
            # Fallback: any model with :latest suffix matching current base.
            for name in names:
                if name and name.startswith(self.model.split(":")[0] + ":"):
                    return name
        except requests.exceptions.RequestException:
            pass
        return None

    # ---------------------------------------------------------------- cancel
    def close_active_responses(self) -> None:
        with self._lock:
            responses = list(self._responses)
        for resp in responses:
            try:
                resp.close()
            except Exception:
                pass

    # ---------------------------------------------------------------- memory relief
    def unload_model(self) -> bool:
        """Ask Ollama to stop the model runner now (frees VRAM, host commit,
        context checkpoints and prompt cache). The next request reloads it."""
        try:
            requests.post(
                f"{self.base_url}/api/generate",
                json={"model": self.model, "keep_alive": 0, "prompt": ""},
                timeout=(2, 20),
            )
        except requests.exceptions.RequestException:
            return False
        # Vérifier que le modèle est bien déchargé via /api/ps.
        try:
            resp = requests.get(f"{self.base_url}/api/ps", timeout=2.0)
            if resp.ok:
                models = (resp.json() or {}).get("models") or []
                names = [m.get("name", "") for m in models]
                if self.model in names or self.model + ":latest" in names:
                    return False  # encore chargé
        except requests.exceptions.RequestException:
            pass
        return True

    def _is_model_loaded(self) -> bool:
        """Indique si le modèle configuré est actuellement chargé en VRAM."""
        try:
            resp = requests.get(f"{self.base_url}/api/ps", timeout=2.0)
            if resp.ok:
                models = (resp.json() or {}).get("models") or []
                names = [m.get("name", "") for m in models]
                return self.model in names or self.model + ":latest" in names
        except requests.exceptions.RequestException:
            pass
        return False

    def unload_if_loaded(self) -> bool:
        """Décharge le modèle s'il est chargé, sans lever d'erreur si Ollama
        est indisponible. Retourne True si le modèle n'est pas chargé ou a été
        déchargé avec succès."""
        if not self._is_model_loaded():
            return True
        return self.unload_model()

    # ---------------------------------------------------------------- chat
    @staticmethod
    def _is_memory_error(message: str) -> bool:
        m = (message or "").lower()
        # Erreur de gabarit de chat (template) : ce n'est pas un manque de
        # mémoire, un retry ne sert à rien.
        if "while executing" in m or "no user query found" in m:
            return False
        return any(
            k in m
            for k in (
                "bad_alloc",
                "out of memory",
                "out-of-memory",
                "memory",
                "cuda",
                "mémoire insuffisante",
                "0xc0000409",
                "stack-based buffer",
                "terminated",
                "http 500",
                "status 500",
                "500 internal",
            )
        )

    def _sleep_cancellable(self, seconds: float, cancel_event: threading.Event) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if cancel_event.is_set():
                raise CancelledRun()
            time.sleep(0.1)

    def list_models(self) -> list[str]:
        """Liste les modèles installés dans Ollama."""
        try:
            resp = requests.get(f"{self.base_url}/api/tags", timeout=5)
            resp.raise_for_status()
            data = resp.json()
            return [str(m.get("name") or m.get("model") or "") for m in (data.get("models") or []) if m.get("name") or m.get("model")]
        except Exception:
            return []

    def prewarm(self) -> bool:
        """Préchauffe le modèle actif (chargement VRAM + prompt cache) sans générer de texte."""
        try:
            resp = requests.post(
                f"{self.base_url}/api/generate",
                json={"model": self.model, "prompt": "", "keep_alive": "15m", "stream": False},
                timeout=(3, 120),
            )
            return resp.status_code == 200
        except Exception:
            return False

    def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        cancel_event: threading.Event,
        on_delta: Callable[[str], None],
        retry_messages: Callable[[int], list[dict[str, Any]]] | None = None,
        on_retry: Callable[[int, str], None] | None = None,
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
        """Stream one assistant turn.

        On a host/server memory failure (llama-server std::bad_alloc, CUDA OOM,
        runner crash) the model is unloaded to release memory, then the SAME
        generation is retried with a more compacted prompt. This happens inside
        the LLM call: no tool is re-executed by a retry.
        """
        attempts = max(1, config.RETRY_ATTEMPTS)
        last_exc: OllamaError | None = None
        full_predict = False
        for attempt in range(attempts):
            if cancel_event.is_set():
                raise CancelledRun()
            call_messages = messages if attempt == 0 or retry_messages is None else retry_messages(attempt)
            try:
                # Un appel d'outil tronqué (JSON invalide) n'est pas un manque
                # de mémoire : réduire num_predict couperait encore plus tôt.
                pass_attempt = 0 if full_predict else attempt
                return self._chat_stream_once(
                    call_messages, tools, cancel_event, on_delta, attempt=pass_attempt
                )
            except OllamaError as exc:
                last_exc = exc
                if attempt >= attempts - 1 or not exc.retryable:
                    raise
                # Clean retry: free server memory before asking again.
                self.unload_model()
                if on_retry is not None:
                    try:
                        on_retry(attempt + 1, str(exc))
                    except Exception:
                        pass
                err_low = str(exc).lower()
                full_predict = "invalid tool call" in err_low or "unexpected end of json" in err_low
                self._sleep_cancellable(1.2 * (2 ** attempt), cancel_event)
        raise last_exc or OllamaError("Ollama n'a pas pu générer la réponse.")

    def _chat_stream_once(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        cancel_event: threading.Event,
        on_delta: Callable[[str], None],
        attempt: int = 0,
    ) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
        num_predict = config.NUM_PREDICT if attempt == 0 else max(256, config.NUM_PREDICT // 2)
        # Les clés internes ("_synthetic", …) ne partent jamais vers l'API.
        clean_messages = [
            {k: v for k, v in m.items() if not str(k).startswith("_")}
            for m in messages
        ]
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": clean_messages,
            "tools": tools,
            "stream": True,
            "think": False,
            "options": {
                "num_ctx": config.NUM_CTX,
                "num_predict": num_predict,
                "temperature": config.TEMPERATURE,
                "top_p": 0.85,
                "top_k": 20,
                "presence_penalty": config.PRESENCE_PENALTY,
            },
        }
        if cancel_event.is_set():
            raise CancelledRun()
        try:
            # Premier appel : le modèle peut mettre du temps à charger en VRAM
            # (cold start sur RTX 4060 8 Go avec un modèle 9B).
            connect_timeout = 1.0 if self._is_model_loaded() else 30.0
            resp = requests.post(
                f"{self.base_url}/api/chat",
                json=payload,
                headers={"Accept-Encoding": "identity"},
                stream=True,
                timeout=(connect_timeout, 300),
            )
        except requests.exceptions.ConnectionError as exc:
            raise OllamaError(
                f"Impossible de joindre Ollama sur {self.base_url}. "
                "Vérifiez qu'Ollama est démarré (ollama serve).",
                retryable=True,
            ) from exc
        except requests.exceptions.ReadTimeout as exc:
            raise OllamaError(
                "Ollama met trop de temps à répondre. Le modèle 9B peut être en train "
                "de se charger en VRAM (premier appel). Réessayez dans quelques instants.",
                retryable=True,
            ) from exc
        except requests.exceptions.RequestException as exc:
            raise OllamaError(f"Erreur de connexion à Ollama : {exc}", retryable=True) from exc
        with self._lock:
            self._responses.add(resp)
        content_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        stats: dict[str, Any] = {}
        try:
            if resp.status_code != 200:
                body = ""
                try:
                    body = resp.text[:1200]
                except Exception:
                    pass
                if resp.status_code >= 500:
                    detail = f" Détail : {body[:400]}" if body else ""
                    low_body = body.lower()
                    if "while executing" in low_body or "no user query found" in low_body:
                        raise OllamaError(
                            "Ollama n'a pas pu préparer la requête (erreur de gabarit du modèle)."
                            + detail,
                            retryable=False,
                        )
                    raise OllamaError(
                        "Ollama n'a pas pu générer la réponse (mémoire insuffisante ou erreur du moteur local)."
                        + detail,
                        retryable=True,
                    )
                raise OllamaError(f"Ollama a renvoyé le code HTTP {resp.status_code}. {body[:400]}".strip())
            for raw_line in resp.iter_lines(chunk_size=1, decode_unicode=False):
                if cancel_event.is_set():
                    raise CancelledRun()
                if not raw_line:
                    continue
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("error"):
                    err = str(obj["error"])
                    # Invalid tool call arguments (truncated JSON from the model)
                    # are handled at the tool-call level: the offending call is
                    # marked invalid_args and skipped during execution instead of
                    # crashing the whole generation.
                    if "invalid tool call arguments" in err.lower() or "unexpected end of json" in err.lower():
                        continue
                    # Only retry when nothing has been shown/decided yet.
                    can_retry = not content_parts and not tool_calls and self._is_memory_error(err)
                    raise OllamaError(f"Erreur du modèle : {err}", retryable=can_retry)
                msg = obj.get("message") or {}
                text = msg.get("content") or ""
                if text:
                    content_parts.append(text)
                    on_delta(text)
                for tc in msg.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    name = fn.get("name")
                    if not name:
                        continue
                    args = fn.get("arguments")
                    invalid_args = False
                    if isinstance(args, str):
                        try:
                            args = json.loads(args) if args.strip() else {}
                        except json.JSONDecodeError:
                            # Appel tronqué ou mal formé : tentative de réparation locale.
                            from .extras import repair_json

                            repaired = repair_json(args)
                            if isinstance(repaired, dict):
                                args = repaired
                                invalid_args = False
                            else:
                                args = {"_raw": args}
                                invalid_args = True
                    if not isinstance(args, dict):
                        args = {}
                        invalid_args = True
                    tool_calls.append(
                        {
                            "id": tc.get("id") or f"call_{len(tool_calls) + 1}",
                            "function": {"name": name, "arguments": args},
                            "invalid_args": invalid_args,
                        }
                    )
                if obj.get("done"):
                    # Durées en ns fournies par Ollama : mesurent le débit réel
                    # (tokens/s) et servent uniquement à l'affichage de l'interface.
                    stats = {
                        "done_reason": obj.get("done_reason"),
                        "prompt_eval_count": obj.get("prompt_eval_count"),
                        "eval_count": obj.get("eval_count"),
                        "total_duration_ms": round((obj.get("total_duration") or 0) / 1_000_000, 1),
                        "eval_duration_ms": round((obj.get("eval_duration") or 0) / 1_000_000, 1),
                        "prompt_eval_duration_ms": round((obj.get("prompt_eval_duration") or 0) / 1_000_000, 1),
                    }
                if cancel_event.is_set():
                    raise CancelledRun()
            return "".join(content_parts), tool_calls, stats
        except CancelledRun:
            raise
        except OllamaError:
            raise
        except requests.exceptions.RequestException as exc:
            if cancel_event.is_set():
                raise CancelledRun() from exc
            # A crash mid-stream is safe to retry only if no text was emitted yet.
            safe = not content_parts and not tool_calls
            raise OllamaError(f"Connexion à Ollama interrompue : {exc}", retryable=safe) from exc
        finally:
            with self._lock:
                self._responses.discard(resp)
            try:
                resp.close()
            except Exception:
                pass
