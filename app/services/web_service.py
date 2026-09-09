import asyncio
import json
import logging
import re
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

USER_AGENT = "AICommunicationWorld/0.1 (local experiment; python urllib)"
TIMEOUT = 15


def _get(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json, text/html"}
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _strip_markup(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text).strip()


def _wikipedia_search(query: str) -> str:
    url = (
        "https://en.wikipedia.org/w/api.php?action=query&list=search"
        "&srlimit=5&format=json&srsearch=" + urllib.parse.quote(query)
    )
    data = json.loads(_get(url))
    hits = data.get("query", {}).get("search", [])
    if not hits:
        return ""

    lines = []
    for h in hits[:4]:
        title = h.get("title", "")
        snippet = _strip_markup(h.get("snippet", ""))
        lines.append(f"- {title}: {snippet}")

    try:
        title = hits[0].get("title", "")
        extra_url = (
            "https://en.wikipedia.org/w/api.php?action=query&prop=extracts"
            "&exintro=1&explaintext=1&format=json&titles=" + urllib.parse.quote(title)
        )
        extra = json.loads(_get(extra_url))
        for page in extra.get("query", {}).get("pages", {}).values():
            extract = page.get("extract", "")
            if extract:
                lines.append("\nDetails: " + _strip_markup(extract)[:900])
                break
    except Exception as e:
        logger.warning(f"Wikipedia extract failed: {e}")

    return "\n".join(lines)


def _ddg_search(query: str) -> str:
    url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query)
    html = _get(url)
    results = []
    pattern = re.compile(
        r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>.*?class="result__snippet"[^>]*>(.*?)</',
        re.S
    )
    for link, title, snippet in pattern.findall(html):
        title = _strip_markup(title)
        snippet = _strip_markup(snippet)
        results.append(f"- {title}: {snippet[:300]}")
        if len(results) >= 3:
            break
    return "\n".join(results)


async def search_web(query: str, max_chars: int = 1400) -> str:
    def _run() -> str:
        try:
            result = _wikipedia_search(query) or _ddg_search(query)
            return result[:max_chars]
        except Exception as e:
            logger.warning(f"Web search failed for {query!r}: {e}")
            return ""

    return await asyncio.to_thread(_run)