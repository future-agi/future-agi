"""Documentation lookup for a server that cannot reach the documentation service.

A self-hosted install has no such service. The public docs site publishes a list
of its pages (llms.txt), so the search runs here, over that list. A question
never leaves this server: the only requests are for the list itself and for a
page that is on it.
"""

import math
import os
import re
import threading
import time
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from functools import cached_property

import structlog
from bs4 import BeautifulSoup
from urllib3.exceptions import HTTPError

from ai_tools.base import ToolResult
from tfc.utils.ssrf_guard import safe_fetch

logger = structlog.get_logger(__name__)

DOCS_HOST = "docs.futureagi.com"
DOCS_BASE = f"https://{DOCS_HOST}"
INDEX_URL = f"{DOCS_BASE}/llms.txt"
# An install that must not call outside hosts sets this (Helm: global.airgap).
DISABLED_ENV = "FUTURE_AGI_PUBLIC_DOCS_DISABLED"

FETCH_TIMEOUT_SECONDS = 5
MAX_FETCH_BYTES = 4 * 1024 * 1024
INDEX_TTL_SECONDS = 6 * 60 * 60
# After a failed download the next questions do not wait for it again.
INDEX_RETRY_SECONDS = 5 * 60
MAX_RESULTS = 20
MAX_PAGE_CHARS = 40_000

_INDEX_LINE = re.compile(
    rf"^- \[(?P<title>.+?)\]\({re.escape(DOCS_BASE)}/(?P<path>[^)\s]*)\)"
    r"(?::\s*(?P<summary>.*))?$"
)
_WORD = re.compile(r"\w+")
_STOP_WORDS = frozenset(
    "a about an and any are as at be by can do does for from get have how i if in "
    "into is it its me my no not of on or our should so that the their them then "
    "there this to up use using want was we what when where which who why will "
    "with you your".split()
)
# Where a word is found says how much the page is about it.
_TITLE_WEIGHT, _PATH_WEIGHT, _SUMMARY_WEIGHT = 3.0, 2.0, 1.0
# The usual BM25 constants: how fast more of one word stops counting, and how
# much a long entry is held back.
_SATURATION, _LENGTH_SHARE = 1.2, 0.6


def _stem(word: str) -> str:
    """One form for "alert", "alerts" and "alerting"; not a real stemmer."""
    for ending in ("ing", "ed", "es", "s", "e"):
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            return word[: -len(ending)]
    return word


def _words(text: str) -> set[str]:
    return {_stem(w) for w in _WORD.findall(text.lower()) if w not in _STOP_WORDS}


@dataclass(frozen=True)
class DocsPage:
    title: str
    path: str
    summary: str

    @property
    def url(self) -> str:
        return f"{DOCS_BASE}/{self.path}"

    @cached_property
    def weights(self) -> dict[str, float]:
        """The weight of every word of this entry, added up over its parts."""
        weights: dict[str, float] = {}
        for text, weight in (
            (self.title, _TITLE_WEIGHT),
            (self.path.removeprefix("docs/"), _PATH_WEIGHT),
            (self.summary, _SUMMARY_WEIGHT),
        ):
            for word in _words(text):
                weights[word] = weights.get(word, 0) + weight
        return weights


class _PageIndex:
    """The list of pages, kept in this process. The last good copy is kept too."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pages: dict[str, DocsPage] = {}
        self._next_fetch = 0.0

    def pages(self) -> dict[str, DocsPage]:
        with self._lock:
            if time.monotonic() >= self._next_fetch:
                pages = _download_index()
                self._pages = pages or self._pages
                self._next_fetch = time.monotonic() + (
                    INDEX_TTL_SECONDS if pages else INDEX_RETRY_SECONDS
                )
            return self._pages


_index = _PageIndex()


def _fetch(url: str) -> str | None:
    """Read one address of the docs site, or return None."""
    try:
        response = safe_fetch(
            url,
            method="GET",
            timeout=FETCH_TIMEOUT_SECONDS,
            total_timeout=FETCH_TIMEOUT_SECONDS,
            max_bytes=MAX_FETCH_BYTES,
            allowed_hosts={DOCS_HOST},
            allowed_schemes={"https"},
        )
        response.raise_for_status()
    except (ValueError, OSError, HTTPError) as e:
        logger.warning("public_docs_unreachable", url=url, error=str(e))
        return None
    return str(response.content, "utf-8", errors="replace")


def _download_index() -> dict[str, DocsPage]:
    pages = {}
    for line in (_fetch(INDEX_URL) or "").splitlines():
        match = _INDEX_LINE.match(line.strip())
        if match:
            path = match["path"].strip("/")
            pages[path] = DocsPage(match["title"], path, match["summary"] or "")
    return pages


def _pages() -> dict[str, DocsPage]:
    """Every page by its path, or nothing when the list cannot be read."""
    if os.environ.get(DISABLED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}:
        return {}
    return _index.pages()


def _best_pages(query: str, pages: Collection[DocsPage], limit: int) -> list[DocsPage]:
    """BM25 over the entries of the list."""
    wanted = _words(query)
    found_in = Counter(word for page in pages for word in wanted & page.weights.keys())
    usual_length = sum(len(page.weights) for page in pages) / len(pages)

    def score(page: DocsPage) -> float:
        length = 1 - _LENGTH_SHARE + _LENGTH_SHARE * len(page.weights) / usual_length
        total = 0.0
        for word in wanted & page.weights.keys():
            # A word that many pages have says little about any of them.
            n = found_in[word]
            rarity = math.log(1 + (len(pages) - n + 0.5) / (n + 0.5))
            weight = page.weights[word]
            total += rarity * weight / (weight + _SATURATION * length)
        return total

    ranked = sorted(
        ((score(page), page) for page in pages if wanted & page.weights.keys()),
        key=lambda item: (-item[0], len(item[1].path), item[1].path),
    )
    return [page for _, page in ranked[:limit]]


def _unreachable() -> ToolResult:
    return ToolResult(
        content=(
            "This server has no access to the Future AGI documentation. Open "
            f"{DOCS_BASE} in a browser to read it."
        ),
        is_error=True,
        error_code="SERVICE_UNAVAILABLE",
    )


def find_public_pages(query: str, limit: int = 5) -> ToolResult:
    """The pages whose title, path or summary fit the query best."""
    pages = _pages()
    if not pages:
        return _unreachable()
    best = _best_pages(query, pages.values(), min(max(limit, 1), MAX_RESULTS))
    if not best:
        return ToolResult(
            content=(
                "No documentation page has these words in its title or summary. "
                f"Try other words, or see {DOCS_BASE}."
            ),
            data={"source": "docs-index"},
        )
    lines = [
        f"## Documentation pages that may help ({len(best)})\n",
        "The documentation service cannot be reached from this server, so this is "
        "a list of pages and not an answer. It was made from page titles and "
        "summaries. Read a page with get_docs_page before you answer from it.\n",
    ]
    for i, page in enumerate(best, 1):
        lines.append(f"### {i}. {page.title}\n**Link:** {page.url}")
        if page.summary:
            lines.append(f"\n{page.summary}\n")
    return ToolResult(content="\n".join(lines), data={"source": "docs-index"})


def _listed_page(path: str, pages: dict[str, DocsPage]) -> DocsPage | None:
    """The entry for a path or link, with or without its "docs/" and ".mdx"."""
    path = re.sub(rf"^(https?://)?{re.escape(DOCS_HOST)}/?", "", path.strip())
    path = re.split(r"[?#]", path)[0].strip("/")
    path = re.sub(r"(^|/)index$", "", re.sub(r"\.mdx?$", "", path))
    return pages.get(path) or pages.get(f"docs/{path}".rstrip("/"))


def _page_text(html: str) -> str:
    """The text of a docs page as plain Markdown, without menus and scripts."""
    article = BeautifulSoup(html, "lxml").find("article")
    if article is None:
        return ""
    for node in article.select(
        "[data-pagefind-ignore], [hidden], .sr-only, nav, script, style, svg, "
        "button, template"
    ):
        node.decompose()
    # "\1" is a line break made here: those of the HTML source are only spaces.
    # Code keeps its spaces and line breaks, so it waits outside the text below.
    code = []
    for pre in article.find_all("pre"):
        source = pre.get_text().strip("\n")
        code.append(f"```{pre.get('data-language') or ''}\n{source}\n```")
        pre.replace_with(f"\1\1\0{len(code) - 1}\0\1\1")
    for node in article.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
        node.insert(0, f"\1\1{'#' * int(node.name[1])} ")
        node.append("\1\1")
    for node in article.find_all("li"):
        node.insert(0, "\1- ")
    for node in article.find_all(["td", "th"]):
        node.append(" | ")
    for node in article.find_all("p"):
        node.insert_after("\1\1")
    for node in article.find_all(["div", "tr", "br", "ul", "ol"]):
        node.insert_after("\1")
    lines = (" ".join(line.split()) for line in article.get_text().split("\1"))
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return re.sub(r"\0(\d+)\0", lambda match: code[int(match[1])], text)


def read_public_page(path: str) -> ToolResult:
    """One page of the docs site as Markdown.

    Only a page on the list is requested, so nothing a user wrote can end up in
    an address.
    """
    pages = _pages()
    if not pages:
        return _unreachable()
    page = _listed_page(path, pages)
    if page is None:
        return ToolResult(
            content=f"Page not found: {path}. Use search_docs to find the right path.",
            is_error=True,
            error_code="NOT_FOUND",
        )
    html = _fetch(page.url)
    text = _page_text(html) if html else ""
    if not text:
        return ToolResult(
            content=f"This page could not be read from this server: {page.url}",
            is_error=True,
            error_code="SERVICE_UNAVAILABLE",
        )
    if len(text) > MAX_PAGE_CHARS:
        text = f"{text[:MAX_PAGE_CHARS]}\n\n(The page is longer: {page.url})"
    return ToolResult(
        content=f"**Link:** {page.url}\n\n{text}", data={"source": "docs-site"}
    )
