"""Documentation lookup for an install without a documentation service.

The public docs site publishes a list of its pages (llms.txt), so the search runs
here, over that list. The requests made here are for the list itself, for a page
that is on it, and for a reference file that such a page links to. They carry
nothing of the question.
"""

import os
import re
import threading
import time
from collections.abc import Iterable

import structlog
from bs4 import BeautifulSoup
from urllib3.exceptions import HTTPError

from ai_tools.base import ToolResult
from ai_tools.tools.docs._page_search import DocsPage, PageSearch
from tfc.utils.ssrf_guard import safe_fetch

logger = structlog.get_logger(__name__)

# Errors name the host without "https://": Falcon takes links out of error texts
# before the model reads them.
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
# The site has more than 2,000 pages. A much shorter list is a fault of the site,
# for example an error page with a link in it, and must not replace a good one
# unless the same short list comes twice in a row.
MIN_PAGES = 200
MIN_SHARE_OF_LAST = 0.5
# About five times the real list: longest heading 90 characters, longest entry
# 830, 2,430 entries, 0.7 million characters.
MAX_HEADING_CHARS = 500
MAX_ENTRY_CHARS = 4_000
MAX_ENTRIES = 12_000
MAX_INDEXED_CHARS = 3_500_000
MAX_RESULTS = 20
MAX_PAGE_CHARS = 40_000

_INDEX_LINE = re.compile(
    rf"^- \[(?P<title>.+?)\]\({re.escape(DOCS_BASE)}/(?P<path>[^)\s]*)\)"
    r"(?: \([^)]*\))?(?::\s*(?P<summary>.*))?$"
)


class _PageIndex:
    """The list of pages, kept in this process. The last good copy is kept too."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_fetch = 0.0
        # Cleared while one caller loads the list.
        self._loaded = threading.Event()
        self._loaded.set()
        self._refused: set[str] = set()
        self.pages: dict[str, DocsPage] = {}
        self.search = PageSearch([])

    def refresh(self) -> None:
        """Load the list when it is due. One caller does, and the others go on
        with the last list. Only without any list they wait for the first one."""
        with self._lock:
            due = time.monotonic() >= self._next_fetch
            if due:
                self._next_fetch = time.monotonic() + INDEX_RETRY_SECONDS
                self._loaded.clear()
        if not due:
            if not self.pages:
                self._loaded.wait(FETCH_TIMEOUT_SECONDS + 1)
            return
        try:
            self._load()
        finally:
            self._loaded.set()

    def _load(self) -> None:
        pages = _parse_index((_fetch(INDEX_URL) or "").splitlines())
        enough = len(pages) >= MIN_PAGES
        shorter = len(pages) < len(self.pages) * MIN_SHARE_OF_LAST
        if not enough or (shorter and pages.keys() != self._refused):
            if pages:
                logger.warning(
                    "public_docs_list_refused", pages=len(pages), last=len(self.pages)
                )
            self._refused = set(pages) if enough else set()
            return
        search = PageSearch(pages.values())
        with self._lock:
            self.pages, self.search, self._refused = pages, search, set()
            self._next_fetch = time.monotonic() + INDEX_TTL_SECONDS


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
            # The site has more IPv6 addresses than are tried.
            resolver_order=True,
        )
        response.raise_for_status()
    except (ValueError, OSError, HTTPError) as e:
        logger.warning("public_docs_unreachable", url=url, error=str(e))
        return None
    return str(response.content, "utf-8", errors="replace")


def _parse_index(lines: Iterable[str]) -> dict[str, DocsPage]:
    """Every page of the list by its path, with the headings it stands under.

    Empty when the list is larger than any real one. Each page keeps a copy of
    its headings, so the limits are checked before anything is built.
    """
    pages = {}
    part = section = ""
    entries = size = 0
    for line in map(str.strip, lines):
        heading = line.startswith(("## ", "### "))
        if not heading and not line.startswith("- ["):
            continue
        entries += not heading
        if (
            len(line) > (MAX_HEADING_CHARS if heading else MAX_ENTRY_CHARS)
            or entries > MAX_ENTRIES
            or size > MAX_INDEXED_CHARS
        ):
            logger.warning("public_docs_list_too_large", entries=entries, size=size)
            return {}
        if line.startswith("## "):
            # "Monitor: Trace, debug and alert": the name, not its description.
            part, section = line[3:].split(":")[0], ""
        elif heading:
            section = line[4:]
        elif match := _INDEX_LINE.match(line):
            path = match["path"].strip("/")
            page = DocsPage(
                match["title"], path, match["summary"] or "", f"{part} {section}"
            )
            pages[path] = page
            size += len(line) + len(page.section)
    return pages


def _available() -> bool:
    """Whether this server has a list of pages to search."""
    if os.environ.get(DISABLED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    _index.refresh()
    return bool(_index.pages)


def _no_access() -> ToolResult:
    return ToolResult(
        content=(
            "This server has no access to the Future AGI documentation. Open "
            f"{DOCS_HOST} in a browser to read it."
        ),
        is_error=True,
        error_code="SERVICE_UNAVAILABLE",
    )


def find_public_pages(query: str, limit: int = 5) -> ToolResult:
    """The pages whose title, section, path or summary fit the query best."""
    if not _available():
        return _no_access()
    best = _index.search.best(query, min(max(limit, 1), MAX_RESULTS))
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
        "This server has no documentation service, so this is a list of pages and "
        "not an answer. It was made from page titles and summaries. Read a page "
        "with get_docs_page before you answer from it.\n",
    ]
    for i, page in enumerate(best, 1):
        lines.append(f"### {i}. {page.title}\n**Link:** {DOCS_BASE}/{page.path}")
        if page.summary:
            lines.append(f"\n{page.summary}\n")
    return ToolResult(content="\n".join(lines), data={"source": "docs-index"})


def _site_path(path: str) -> str:
    """The path of a page from a path or a link to it."""
    path = re.sub(rf"^(https?://)?{re.escape(DOCS_HOST)}/?", "", path.strip())
    return re.split(r"[?#]", path)[0].strip("/")


def _listed_page(path: str) -> DocsPage | None:
    """The entry for a path, with or without its "docs/" and its ending."""
    name = re.sub(r"(^|/)index$", "", re.sub(r"\.mdx?$", "", path))
    for known in (path, name, f"docs/{name}".rstrip("/"), f"{name}.md"):
        if page := _index.pages.get(known):
            return page
    return None


def _linked_page(path: str) -> DocsPage | None:
    """A reference file that the listed file above it links to.

    The list names one file for each reference, such as /reference/cli/omega.md,
    and that file links to its parts, such as /reference/cli/omega/setup.md.
    """
    name = path.removesuffix(".md")
    above = name.rpartition("/")[0]
    while above.startswith("reference/"):
        if page := _index.pages.get(f"{above}.md"):
            linked = f"]({DOCS_BASE}/{name}.md)" in _read(page)
            return DocsPage(name, f"{name}.md") if linked else None
        above = above.rpartition("/")[0]
    return None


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


def _read(page: DocsPage) -> str:
    """The text of a page, or "" when it cannot be read."""
    body = (_fetch(f"{DOCS_BASE}/{page.path}") or "").strip()
    if not page.path.endswith(".md"):
        return _page_text(body) if body else ""
    # The reference files are Markdown already. HTML here is an error page.
    return "" if body.startswith("<") else body


def read_public_page(path: str) -> ToolResult:
    """One page of the docs site as Markdown.

    Only a page on the list, or a reference file that one links to, is requested.
    So nothing a user wrote can end up in an address.
    """
    if not _available():
        return _no_access()
    asked = _site_path(path)
    page = _listed_page(asked) or _linked_page(asked)
    if page is None:
        return ToolResult(
            content=f"Page not found: {path}. Use search_docs to find the right path.",
            is_error=True,
            error_code="NOT_FOUND",
        )
    text = _read(page)
    if not text:
        return ToolResult(
            content=(
                "This page could not be read from this server. Open "
                f"{DOCS_HOST}/{page.path} in a browser."
            ),
            is_error=True,
            error_code="SERVICE_UNAVAILABLE",
        )
    url = f"{DOCS_BASE}/{page.path}"
    if len(text) > MAX_PAGE_CHARS:
        text = f"{text[:MAX_PAGE_CHARS]}\n\n(The page is longer: {url})"
    return ToolResult(
        content=f"**Link:** {url}\n\n{text}", data={"source": "docs-site"}
    )
