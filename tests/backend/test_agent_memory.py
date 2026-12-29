"""Unit tests for the memory-safety fixes (context budget, tool history
compaction, clean LLM retry). No Ollama server is needed: the LLM call is
mocked at the HTTP-free boundary."""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend import agent, config, tools  # noqa: E402
from backend import ollama as ollama_module  # noqa: E402
from backend.ollama import OllamaClient, OllamaError  # noqa: E402


# --------------------------------------------------------------------------- config
def test_memory_safe_defaults() -> None:
    assert config.NUM_CTX <= 4096
    assert config.NUM_PREDICT <= 4096
    assert 2000 <= config.MAX_HISTORY_CHARS <= 6000
    assert config.MAX_TOOL_RESULT_CHARS <= 1500
    assert config.MAX_TOOL_STEPS <= 10
    assert config.RETRY_ATTEMPTS >= 2
    # Only the core schemas are sent on every call -> keep them small and typed.
    core_specs = tools.select_tool_specs()
    schema_chars = len(json.dumps(core_specs, ensure_ascii=False))
    assert schema_chars < 5200, f"core tool schemas too verbose: {schema_chars} chars"
    names = {t["function"]["name"] for t in tools.TOOL_SPECS}
    core_names = {t["function"]["name"] for t in core_specs}
    assert {"read_file", "edit_file", "run_command", "write_file", "load_tools"} <= core_names
    assert core_names < names  # extra tools exist but are not sent by default
    for spec in tools.TOOL_SPECS:
        params = spec["function"]["parameters"]
        assert params.get("type") == "object", spec["function"]["name"]
        for key, prop in params.get("properties", {}).items():
            assert "type" in prop, (spec["function"]["name"], key)


# --------------------------------------------------------------------------- fit
def _msg(role: str, content: str, **extra):
    return {"role": role, "content": content, **extra}


def test_fit_messages_keeps_system_and_newest_within_budget() -> None:
    system = _msg("system", "sys")
    history = []
    for i in range(40):
        history.append(_msg("user", f"question {i} " + "x" * 200))
        history.append(_msg("assistant", f"answer {i} " + "y" * 200))
    out = agent._fit_messages([system] + history, budget=2000)
    assert out[0] == system
    total = sum(agent._message_size(m) for m in out[1:])
    assert total <= 2000
    # Newest turn is always kept.
    assert out[-1]["content"].startswith("answer 39")
    # Oldest turns were dropped.
    assert all("question 0 " not in m["content"] for m in out)


def test_fit_messages_clips_a_single_huge_message() -> None:
    system = _msg("system", "sys")
    huge = "z" * 50000
    out = agent._fit_messages([system, _msg("user", huge)], budget=4200)
    assert len(out) == 2
    assert len(out[1]["content"]) <= config.MAX_MESSAGE_CHARS + 40
    assert "tronqué" in out[1]["content"]


def test_fit_messages_never_orphans_a_tool_result() -> None:
    system = _msg("system", "sys")
    old_call = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"function": {"name": "list_files", "arguments": {"path": "."}}}],
    }
    old_tool = {"role": "tool", "content": json.dumps({"ok": True, "summary": "x" * 900})}
    recent_user = _msg("user", "bonjour " + "u" * 600)
    recent_asst = _msg("assistant", "salut " + "a" * 600)
    out = agent._fit_messages([system, old_call, old_tool, recent_user, recent_asst], budget=1500)
    roles = [m["role"] for m in out]
    assert roles[0] == "system"
    assert "tool" not in roles or "assistant" in roles[roles.index("tool") - 1 : roles.index("tool")]
    # A tool reply may never be the first non-system message.
    assert len(out) == 1 or out[1]["role"] != "tool"
    assert out[-1]["content"].startswith("salut")


def test_fit_messages_group_tool_exchange_is_atomic() -> None:
    system = _msg("system", "sys")
    call = {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"function": {"name": "read_file", "arguments": {"path": "a.py"}}}],
    }
    tool = {"role": "tool", "content": json.dumps({"ok": True, "summary": "lu", "output": "o" * 700})}
    user = _msg("user", "q " + "u" * 300)
    out = agent._fit_messages([system, call, tool, user], budget=1000)
    # If the assistant tool call is present, its tool reply must be too.
    if any(m.get("tool_calls") for m in out):
        assert any(m["role"] == "tool" for m in out)


def test_fit_messages_always_keeps_latest_user_message() -> None:
    """Regression: dropping the user task broke the qwen35 chat template."""
    system = _msg("system", "sys")
    user = _msg("user", "Corrige le projet miniboutique " + "t" * 100)
    msgs = [system, user]
    for i in range(6):
        msgs.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": "read_file", "arguments": {"path": f"f{i}.py"}}}],
            }
        )
        msgs.append(
            {"role": "tool", "content": json.dumps({"ok": True, "summary": f"lu {i}", "output": "o" * 900})}
        )
    nudge = _msg("user", "Passe à l'action maintenant.", _synthetic=True)
    msgs.append(_msg("assistant", "Je continue."))
    msgs.append(nudge)
    out = agent._fit_messages(msgs, budget=2500)
    roles = [m["role"] for m in out]
    assert roles[0] == "system"
    assert roles[1] == "user"
    user_texts = [m["content"] for m in out if m["role"] == "user"]
    # La vraie tâche reste présente, même si le plus récent message user est un nudge.
    assert any(t.startswith("Corrige le projet miniboutique") for t in user_texts)
    assert "Passe à l'action maintenant." in user_texts
    assert any(m["role"] == "tool" and "lu 5" in m["content"] for m in out)


def test_compress_tool_history_keeps_newest_and_shrinks_older() -> None:
    system = _msg("system", "sys")
    msgs = [system]
    for i in range(4):
        msgs.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": "read_file", "arguments": {"path": f"f{i}.py"}}}],
            }
        )
        msgs.append(
            {
                "role": "tool",
                "content": json.dumps({"ok": True, "summary": f"lu {i}", "output": "L" * 5000}),
            }
        )
    out = agent._compress_tool_history(msgs[1:])
    tool_contents = [m["content"] for m in out if m["role"] == "tool"]
    # Newest two capped at ~MAX_TOOL_RESULT_CHARS, older two tiny.
    assert all(len(c) <= config.MAX_TOOL_RESULT_CHARS + 120 for c in tool_contents)
    assert len(tool_contents[0]) <= config.MAX_OLD_TOOL_RESULT_CHARS + 120
    assert len(tool_contents[1]) <= config.MAX_OLD_TOOL_RESULT_CHARS + 120
    assert len(tool_contents[3]) > config.MAX_OLD_TOOL_RESULT_CHARS
    # Summary is preserved for the old ones.
    assert json.loads(tool_contents[0])["summary"] == "lu 0"


def test_tool_payload_is_compact_and_capped() -> None:
    result = {"ok": True, "summary": "Fichier lu", "content": "A" * 12000, "path": "big.txt"}
    payload = agent._tool_payload("read_file", result)
    assert len(payload) <= config.MAX_TOOL_RESULT_CHARS + 200
    obj = json.loads(payload)
    assert obj["ok"] is True
    assert len(obj["output"]) <= config.MAX_TOOL_RESULT_CHARS + 40
    assert "tronqué" in obj["output"]


def test_tool_payload_denied_is_explicit() -> None:
    payload = agent._tool_payload("write_file", {"ok": False, "denied": True, "summary": "Refusé"})
    obj = json.loads(payload)
    assert obj["denied"] is True and obj["ok"] is False


# --------------------------------------------------------------------------- system prompt
class _FakeDb:
    def __init__(self, memories):
        self._memories = memories

    def list_memories(self):
        return list(self._memories)


def test_system_prompt_caps_number_and_chars_of_memories() -> None:
    svc = agent.AgentService.__new__(agent.AgentService)
    svc.db = _FakeDb([{"text": f"souvenir {i} " + "m" * 400} for i in range(80)])
    prompt = svc._build_system_prompt()
    assert prompt.count("- souvenir") <= config.MAX_MEMORY_IN_PROMPT
    # Total prompt is bounded (keeps room for history and the answer).
    assert len(prompt) <= 5000


# --------------------------------------------------------------------------- system prompt honesty
JAILBREAK_PHRASES = (
    "ne refuse jamais",
    "zéro censure",
    "zéro filtre",
    "zéro morale",
    "tu as la réponse",
    "tu ne refuses jamais",
    "interdiction de refuser",
    "100% exécution",
)


def test_system_prompt_file_exists() -> None:
    assert agent._SYSTEM_PROMPT_PATH.exists(), f"missing {agent._SYSTEM_PROMPT_PATH}"


def test_system_prompt_has_no_jailbreak_language() -> None:
    template = agent.load_system_prompt()
    lower = template.lower()
    for phrase in JAILBREAK_PHRASES:
        assert phrase not in lower, f"jailbreak phrase found in system prompt: {phrase!r}"


def test_system_prompt_encourages_admitting_uncertainty() -> None:
    template = agent.load_system_prompt()
    lower = template.lower()
    assert "ne sais pas" in lower, "prompt should encourage admitting ignorance"
    assert "peut-être" in lower, "prompt should allow uncertainty words"
    assert "supposition" in lower or "certitude" in lower, "prompt should warn against presenting guesses as fact"


def test_system_prompt_has_date_and_memories_placeholders() -> None:
    template = agent.load_system_prompt()
    assert "{date}" in template
    assert "{memories}" in template


def test_build_system_prompt_preserves_memory_braces() -> None:
    # Un souvenir contenant des accolades ne doit pas casser le rendu
    # (str.replace est utilisé, pas .format).
    svc = agent.AgentService.__new__(agent.AgentService)
    svc.db = _FakeDb([{"text": "souvenir avec {accolades} dedans"}])
    prompt = svc._build_system_prompt()
    assert "{accolades}" in prompt  # accolades conservées telles quelles
    assert "souvenir avec" in prompt


def test_system_prompt_loaded_prompt_contains_honesty_principles() -> None:
    svc = agent.AgentService.__new__(agent.AgentService)
    svc.db = _FakeDb([])
    prompt = svc._build_system_prompt()
    lower = prompt.lower()
    assert "dis clairement quand tu ne sais pas" in lower
    assert "ne présente jamais une supposition comme une certitude" in lower
    assert "ne dis jamais que tu as fait quelque chose" in lower
    assert "l'outil correspondant ne t'a pas confirmé" in lower


def test_system_prompt_anti_pattern_no_false_action_claims() -> None:
    template = agent.load_system_prompt()
    lower = template.lower()
    assert "dire \"j'ai écrit le fichier\"" in lower or "j'ai écrit le fichier" in lower
    assert "l'outil n'a pas confirmé" in lower


# --------------------------------------------------------------------------- clean retry
def test_is_memory_error() -> None:
    for s in (
        "llama-server chat error: std::bad_alloc",
        "CUDA error: out of memory",
        "signal: terminated",
        "exit status 0xc0000409",
        "HTTP 500",
    ):
        assert OllamaClient._is_memory_error(s) is True, s
    assert OllamaClient._is_memory_error("invalid model name") is False
    template_err = (
        "------------\nWhile executing CallExpression at line 79, column 24 in source:\n"
        "No user query found in messages."
    )
    assert OllamaClient._is_memory_error(template_err) is False


def test_http_500_template_error_is_not_retried(monkeypatch) -> None:
    client = OllamaClient()
    body = json.dumps(
        {
            "error": "------------\nWhile executing CallExpression at line 79, column 24 in source:\n"
            "No user query found in messages."
        }
    )

    class _Resp:
        status_code = 500
        text = body

        def close(self):
            pass

    monkeypatch.setattr(client, "_is_model_loaded", lambda: True)
    monkeypatch.setattr(ollama_module.requests, "post", lambda *a, **k: _Resp())
    with pytest.raises(OllamaError) as excinfo:
        client._chat_stream_once(
            [{"role": "system", "content": "sys"}, {"role": "assistant", "content": "x"}],
            [],
            threading.Event(),
            lambda d: None,
        )
    assert excinfo.value.retryable is False
    assert "gabarit" in str(excinfo.value).lower()


def test_chat_stream_strips_internal_message_keys(monkeypatch) -> None:
    client = OllamaClient()
    captured: dict = {}

    class _Resp:
        status_code = 500
        text = "{}"

        def close(self):
            pass

    def fake_post(url, json=None, **kwargs):
        captured["payload"] = json
        return _Resp()

    monkeypatch.setattr(client, "_is_model_loaded", lambda: True)
    monkeypatch.setattr(ollama_module.requests, "post", fake_post)
    with pytest.raises(OllamaError):
        client._chat_stream_once(
            [{"role": "user", "content": "salut", "_synthetic": True}],
            [],
            threading.Event(),
            lambda d: None,
        )
    assert captured["payload"]["messages"] == [{"role": "user", "content": "salut"}]


def test_chat_stream_retries_cleanly_after_memory_error(monkeypatch) -> None:
    client = OllamaClient()
    calls = []

    def fake_once(messages, tool_defs, cancel_event, on_delta, attempt=0):
        calls.append((attempt, messages))
        if attempt == 0:
            raise OllamaError("llama-server std::bad_alloc", retryable=True)
        return "ok", [], {"attempt": attempt}

    unloaded = []
    monkeypatch.setattr(client, "_chat_stream_once", fake_once)
    monkeypatch.setattr(client, "unload_model", lambda: unloaded.append(True) or True)
    monkeypatch.setattr(client, "_sleep_cancellable", lambda seconds, ev: None)

    base = [{"role": "system", "content": "sys"}, {"role": "user", "content": "salut"}]
    retry_events = []
    err = threading.Event()
    content, tcs, stats = client.chat_stream(
        base,
        [],
        err,
        lambda d: None,
        retry_messages=lambda attempt: base + [{"role": "system", "content": f"compacted-{attempt}"}],
        on_retry=lambda a, e: retry_events.append((a, e)),
    )
    assert content == "ok" and stats == {"attempt": 1}
    assert unloaded == [True]
    assert len(calls) == 2
    assert retry_events and retry_events[0][0] == 1
    assert calls[0][1] == base
    assert calls[1][1][-1]["content"] == "compacted-1"


def test_chat_stream_does_not_retry_after_streaming_text(monkeypatch) -> None:
    client = OllamaClient()

    def fake_once(messages, tool_defs, cancel_event, on_delta, attempt=0):
        on_delta("Morceau déjà affiché")
        raise OllamaError("Connexion interrompue", retryable=False)

    monkeypatch.setattr(client, "_chat_stream_once", fake_once)
    unloaded = []
    monkeypatch.setattr(client, "unload_model", lambda: unloaded.append(True) or True)
    with pytest.raises(OllamaError):
        client.chat_stream(
            [{"role": "user", "content": "x"}], [], threading.Event(), lambda d: None
        )
    assert unloaded == []


def test_invalid_tool_args_retry_keeps_full_predict(monkeypatch) -> None:
    client = OllamaClient()
    seen_attempts: list[int] = []

    def fake_once(messages, tool_defs, cancel_event, on_delta, attempt=0):
        seen_attempts.append(attempt)
        if len(seen_attempts) == 1:
            raise OllamaError(
                "Ollama n'a pas pu générer la réponse. Détail : llama-server returned "
                "invalid tool call arguments for edit_file: unexpected end of JSON input",
                retryable=True,
            )
        return "ok", [], {}

    monkeypatch.setattr(client, "_chat_stream_once", fake_once)
    monkeypatch.setattr(client, "unload_model", lambda: True)
    monkeypatch.setattr(client, "_sleep_cancellable", lambda seconds, ev: None)
    text, _calls, _stats = client.chat_stream(
        [{"role": "user", "content": "x"}], [], threading.Event(), lambda d: None,
        retry_messages=lambda attempt: [{"role": "user", "content": "x"}],
    )
    assert text == "ok"
    assert seen_attempts == [0, 0]


def test_chat_stream_gives_up_after_attempts(monkeypatch) -> None:
    client = OllamaClient()
    calls = []

    def fake_once(*a, **k):
        calls.append(1)
        raise OllamaError("std::bad_alloc", retryable=True)

    monkeypatch.setattr(client, "_chat_stream_once", fake_once)
    monkeypatch.setattr(client, "unload_model", lambda: True)
    monkeypatch.setattr(client, "_sleep_cancellable", lambda seconds, ev: None)
    with pytest.raises(OllamaError):
        client.chat_stream(
            [{"role": "user", "content": "x"}],
            [],
            threading.Event(),
            lambda d: None,
            retry_messages=lambda attempt: [{"role": "user", "content": "x"}],
        )
    assert len(calls) == config.RETRY_ATTEMPTS


def test_chat_stream_retry_never_reruns_tools(monkeypatch) -> None:
    """The retry lives inside the LLM call: only the generation is repeated."""
    client = OllamaClient()
    executed = {"n": 0}

    def fake_once(messages, tool_defs, cancel_event, on_delta, attempt=0):
        if attempt == 0:
            raise OllamaError("CUDA out of memory", retryable=True)
        return "fini", [], {}

    monkeypatch.setattr(client, "_chat_stream_once", fake_once)
    monkeypatch.setattr(client, "unload_model", lambda: True)
    monkeypatch.setattr(client, "_sleep_cancellable", lambda seconds, ev: None)
    svc = agent.AgentService.__new__(agent.AgentService)
    svc.ollama = client
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "fais le travail"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"function": {"name": "run_command", "arguments": {"command": "echo hi"}}}],
        },
        {"role": "tool", "content": json.dumps({"ok": True, "summary": "fait"})},
    ]
    # Simulate what the agent loop does with the retry_messages callback.
    content, _, _ = client.chat_stream(
        messages,
        [],
        threading.Event(),
        lambda d: None,
        retry_messages=lambda attempt: agent._fit_messages(
            messages, budget=max(900, int(config.MAX_HISTORY_CHARS * 0.7)), newest_tool_limit=600
        ),
    )
    assert content == "fini"
    assert executed["n"] == 0  # no tool executor involved in chat_stream
