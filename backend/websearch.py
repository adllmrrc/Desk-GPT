"""Free web search (Bing HTML, DuckDuckGo fallback) and page reading. No API keys."""
from __future__ import annotations

import base64
import ipaddress
import re
import socket
import unicodedata
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import requests
from bs4 import BeautifulSoup

from . import security

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.7",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
MAX_PAGE_BYTES = 2_000_000
MAX_PAGE_CHARS = 12000


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _dedupe(results: list[dict[str, str]], limit: int) -> list[dict[str, str]]:
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for r in results:
        url = (r.get("url") or "").strip()
        title = _norm(r.get("title") or "")
        if not url.startswith(("http://", "https://")) or not title:
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append({"title": title[:220], "url": url, "snippet": _norm(r.get("snippet") or "")[:400]})
        if len(out) >= limit:
            break
    return out


_STOPWORDS = {
    "the", "and", "for", "with", "from", "how", "what", "who", "why", "where",
    "les", "des", "une", "aux", "est", "que", "qui", "quoi", "pour", "dans",
    "sur", "par", "avec", "sans", "comment", "pourquoi", "quel", "quelle",
}


def _fold(text: str) -> str:
    """Minuscules sans accents, pour comparer requête et résultats."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()


def _query_tokens(query: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]{3,}", _fold(query))
    return list(dict.fromkeys(t for t in tokens if t not in _STOPWORDS))


def _token_matches(token: str, haystack: str) -> bool:
    if token in haystack:
        return True
    # Pluriel simple : « actualites » doit trouver « actualite ».
    if token.endswith(("s", "x")) and len(token) > 4 and token[:-1] in haystack:
        return True
    return False


def _matched_tokens(result: dict[str, str], tokens: list[str]) -> list[str]:
    haystack = _fold(
        " ".join((result.get("title") or "", result.get("url") or "", result.get("snippet") or ""))
    )
    return [token for token in tokens if _token_matches(token, haystack)]


def _is_relevant(matched: list[str], total_tokens: int) -> bool:
    """Un résultat est gardé s'il partage un mot assez précis avec la requête :
    deux mots (ou plus), ou un seul mot d'au moins 6 lettres. Un mot commun
    isolé (« spam », « pour ») ne suffit pas."""
    if total_tokens <= 1:
        return bool(matched)
    if len(matched) >= 2:
        return True
    return len(matched) == 1 and len(matched[0]) >= 6


def _keep_relevant(results: list[dict[str, str]], query: str) -> list[dict[str, str]]:
    """Drop results that do not match the query. Les pages anti-bot des
    moteurs renvoient parfois des liens sans aucun rapport avec la requête.
    Les résultats les plus pertinents passent en premier."""
    tokens = _query_tokens(query)
    if not tokens:
        return results
    scored: list[tuple[int, int, int, dict[str, str]]] = []
    for index, result in enumerate(results):
        matched = _matched_tokens(result, tokens)
        if _is_relevant(matched, len(tokens)):
            scored.append((len(matched), sum(len(t) for t in matched), index, result))
    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return [item[3] for item in scored]


def _decode_bing_url(url: str) -> str:
    """Bing HTML results often wrap the target in bing.com/ck/a?...&u=a1<base64url>."""
    if "bing.com/ck/a" not in url:
        return url
    try:
        u = (parse_qs(urlparse(url).query).get("u") or [""])[0]
        if u.startswith("a1"):
            b = u[2:]
            padded = b + "=" * (-len(b) % 4)
            decoded = base64.urlsafe_b64decode(padded).decode("utf-8", errors="replace")
            if decoded.startswith(("http://", "https://")):
                return decoded
    except Exception:
        pass
    return url


def _search_bing_html(query: str, count: int) -> list[dict[str, str]]:
    resp = requests.get(
        "https://www.bing.com/search",
        params={"q": query, "count": max(count + 3, 8), "setlang": "fr", "cc": "FR"},
        headers=HEADERS,
        timeout=(6, 15),
    )
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    results: list[dict[str, str]] = []
    for item in soup.select("li.b_algo"):
        link = item.select_one("h2 a")
        if not link:
            continue
        snippet_el = item.select_one(".b_caption p, .b_lineclamp1, .b_lineclamp2, .b_lineclamp3, .b_lineclamp4, p")
        href = _decode_bing_url(link.get("href") or "")
        results.append(
            {
                "title": link.get_text(" ", strip=True),
                "url": href,
                "snippet": snippet_el.get_text(" ", strip=True) if snippet_el else "",
            }
        )
    return results


def _search_ddg_html(query: str, count: int) -> list[dict[str, str]]:
    resp = requests.post(
        "https://html.duckduckgo.com/html/",
        data={"q": query, "kl": "fr-fr"},
        headers=HEADERS,
        timeout=(6, 15),
    )
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    results: list[dict[str, str]] = []
    for item in soup.select(".result"):
        link = item.select_one(".result__a")
        if not link:
            continue
        href = link.get("href") or ""
        if href.startswith("//"):
            href = "https:" + href
        if "uddg=" in href:
            try:
                target = parse_qs(urlparse(href).query).get("uddg")
                if target:
                    href = unquote(target[0])
            except Exception:
                pass
        snippet_el = item.select_one(".result__snippet")
        results.append(
            {
                "title": link.get_text(" ", strip=True),
                "url": href,
                "snippet": snippet_el.get_text(" ", strip=True) if snippet_el else "",
            }
        )
    return results


def _search_bing_rss(query: str, count: int) -> list[dict[str, str]]:
    import xml.etree.ElementTree as ET

    resp = requests.get(
        "https://www.bing.com/search",
        params={"q": query, "format": "rss", "count": max(count + 2, 8), "setlang": "fr", "cc": "FR"},
        headers=HEADERS,
        timeout=(6, 15),
    )
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    results: list[dict[str, str]] = []
    for item in root.iter("item"):
        results.append(
            {
                "title": (item.findtext("title") or "").strip(),
                "url": (item.findtext("link") or "").strip(),
                "snippet": (item.findtext("description") or "").strip(),
            }
        )
    return results


def search_web(query: str, count: int = 5) -> list[dict[str, str]]:
    """Search the web without API keys. Raises ToolError with a clear message."""
    query = (query or "").strip()
    if not query:
        raise security.ToolError("La requête de recherche est vide.")
    count = max(1, min(int(count or 5), 8))
    errors: list[str] = []
    providers = [
        ("Bing", _search_bing_html),
        ("DuckDuckGo", _search_ddg_html),
        ("Bing RSS", _search_bing_rss),
    ]
    for label, func in providers:
        try:
            raw = func(query, count)
            results = _dedupe(_keep_relevant(raw, query), count)
            if results:
                return results
            if raw:
                errors.append(f"{label}: résultats non pertinents")
        except Exception as exc:
            errors.append(f"{label}: {type(exc).__name__}")
    detail = "; ".join(errors) if errors else "aucun résultat"
    raise security.ToolError(
        f"Recherche web indisponible pour le moment ({detail}). Vérifiez la connexion Internet ou reformulez la requête."
    )


def _check_public_url(url: str) -> None:
    try:
        parsed = urlparse(url)
    except Exception as exc:
        raise security.ToolError("Adresse web invalide.") from exc
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise security.ToolError("Seules les adresses http:// et https:// sont acceptées.")
    if parsed.username or parsed.password:
        raise security.ToolError("Les adresses avec identifiants intégrés sont refusées.")
    host = (parsed.hostname or "").strip().lower()
    if not host or host == "localhost" or host.endswith(".local"):
        raise security.ToolError("Les adresses locales ou privées sont refusées.")
    try:
        addrs = {ipaddress.ip_address(host)}
    except ValueError:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addrs = {ipaddress.ip_address(info[4][0]) for info in infos}
        except Exception:
            addrs = set()
    for ip in addrs:
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise security.ToolError("Les adresses réseau locales ou privées sont refusées.")


def fetch_page(url: str) -> dict[str, Any]:
    """Fetch a public web page and return clean text. Raises ToolError on failure."""
    url = (url or "").strip()
    _check_public_url(url)
    headers = dict(HEADERS)
    headers["Accept-Encoding"] = "identity"
    try:
        with requests.get(url, headers=headers, timeout=(6, 20), stream=True, allow_redirects=True) as resp:
            _check_public_url(resp.url)
            status = resp.status_code
            if status >= 400:
                raise security.ToolError(f"La page web a répondu avec le code HTTP {status}.")
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if not any(t in ctype for t in ("text/html", "text/plain", "application/xhtml", "application/json", "text/markdown")):
                raise security.ToolError(f"Type de contenu non lisible : {ctype or 'inconnu'}. Seuls le texte et le HTML sont acceptés.")
            buf = bytearray()
            for chunk in resp.iter_content(65536):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) > MAX_PAGE_BYTES:
                    break
            encoding = resp.encoding or resp.apparent_encoding or "utf-8"
            raw = bytes(buf[:MAX_PAGE_BYTES]).decode(encoding, errors="replace")
            final_url = resp.url
    except security.ToolError:
        raise
    except requests.exceptions.Timeout as exc:
        raise security.ToolError("La page web ne répond pas à temps (délai dépassé).") from exc
    except requests.exceptions.RequestException as exc:
        raise security.ToolError(f"Impossible de lire la page web : {type(exc).__name__}") from exc

    if "html" in ctype or raw.lstrip().lower().startswith(("<!doctype html", "<html")):
        soup = BeautifulSoup(raw, "html.parser")
        title = _norm(soup.title.get_text(" ", strip=True)) if soup.title else ""
        for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header", "aside", "form", "iframe", "template"]):
            tag.decompose()
        main = soup.find("main") or soup.find("article")
        node = main if main and len(main.get_text(" ", strip=True)) > 200 else soup.body or soup
        text = node.get_text("\n", strip=True)
    else:
        title = ""
        text = raw
    lines: list[str] = []
    for line in text.splitlines():
        line = _norm(line)
        if line:
            lines.append(line)
    cleaned = "\n".join(lines)
    truncated = False
    if len(cleaned) > MAX_PAGE_CHARS:
        cleaned = cleaned[:MAX_PAGE_CHARS]
        truncated = True
    if not title:
        title = urlparse(final_url).hostname or final_url
    return {
        "url": final_url,
        "title": title[:200],
        "text": cleaned,
        "truncated": truncated,
    }
