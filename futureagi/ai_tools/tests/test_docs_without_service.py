"""The docs tools on a server without a documentation service.

Only the network is replaced: DOCS_AGENT_URL is not set, as on a self-hosted
install, and the public docs site answers from ``site``.
"""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from ai_tools.base import ToolContext
from ai_tools.tools.docs import _proxy, _public_docs
from ai_tools.tools.docs.ask_docs import AskDocsInput, AskDocsTool
from ai_tools.tools.docs.get_page import GetPageInput, GetPageTool
from ai_tools.tools.docs.search_docs import SearchDocsInput, SearchDocsTool
from tfc.utils.ssrf_guard import SsrfResponse

CONTEXT = ToolContext(user=None, organization=None, workspace=None)
BASE = "https://docs.futureagi.com"
INDEX = f"""# Future AGI Documentation

> Documentation for AI agents.

- [Overview]({BASE}/docs): The platform for AI agents.
- [Setup alerts]({BASE}/docs/observe/guides/setup-alerts): Choose how to hear about slow spans: by email or in Slack.
- [Datasets [beta]]({BASE}/docs/dataset/overview): Rows and columns for your tests.
- [Helm (Kubernetes)]({BASE}/docs/self-hosting/helm)
- [Elsewhere](https://example.com/docs/alerts): Alerts of another site.

## API Reference

- [omega](https://docs.futureagi.com/reference/cli/omega.md) (CLI): The command line.
"""
# The real list has more than 2,000 pages, and a short one is not believed.
REST = [f"- [Filler {n}]({BASE}/docs/filler/{n}): Nothing." for n in range(400)]
INDEX += "\n".join(REST)
PAGE = """<html><body><nav>Site menu</nav><article data-pagefind-body>
<nav data-pagefind-ignore>Home / Guides</nav>
<header><h1>Setup alerts</h1><span class="sr-only" hidden>search words</span></header>
<p>An alert can
post to <a href="/docs/slack">Slack</a>.</p><h2>Steps</h2>
<ol><li>Open <strong>Alerts</strong></li><li>Click <em>New</em></li></ol>
<button>Copy</button><script>track()</script>
<pre data-language="python"><code><span>    def send():</span>
<span>        return 1</span></code></pre>
<table><tr><th>Name</th><th>Use</th></tr><tr><td>a</td><td>b</td></tr></table>
</article><aside>On this page</aside></body></html>"""


@pytest.fixture
def site(monkeypatch):
    """Addresses the public docs site answers; ``requested`` lists every request."""

    class Site(dict):
        requested: list[str] = []

    pages = Site({f"{BASE}/llms.txt": INDEX})
    pages.requested = []

    def safe_fetch(url, **options):
        pages.requested.append(url)
        assert options["allowed_hosts"] == {"docs.futureagi.com"}
        assert options["allowed_schemes"] == {"https"}
        assert options["total_timeout"] <= 5
        if url not in pages:
            raise ValueError("Cannot access URL: no route")
        return SsrfResponse(200, {}, pages[url].encode(), url)

    monkeypatch.setattr(_proxy, "DOCS_AGENT_URL", "")
    # No address is tried when none is set.
    monkeypatch.setattr(_proxy.httpx, "Client", None)
    monkeypatch.setattr(_public_docs, "safe_fetch", safe_fetch)
    monkeypatch.setattr(_public_docs, "_index", _public_docs._PageIndex())
    monkeypatch.delenv(_public_docs.DISABLED_ENV, raising=False)
    return pages


def _search(query="slack alerts", limit=5):
    return SearchDocsTool().execute(SearchDocsInput(query=query, limit=limit), CONTEXT)


def _ask(question="How do I get an alert in Slack?"):
    return AskDocsTool().execute(AskDocsInput(question=question), CONTEXT)


def _read(path):
    return GetPageTool().execute(GetPageInput(path=path), CONTEXT)


@pytest.mark.parametrize("call", [_search, _ask])
def test_a_question_gets_a_list_of_pages_that_says_it_is_one(site, call):
    result = call()

    assert result.is_error is False
    assert result.data == {"source": "docs-index"}
    assert "a list of pages and not an answer" in " ".join(result.content.split())
    assert (
        f"### 1. Setup alerts\n**Link:** {BASE}/docs/observe/guides/setup-alerts"
        in result.content
    )
    assert "by email or in Slack" in result.content
    assert "try again later" not in result.content.lower()
    assert "example.com" not in result.content


def test_the_question_never_leaves_the_server(site):
    _search("private project apollo alert")
    _ask("Why does customer Acme get an alert?")
    _read("observe/apollo?customer=acme")

    assert site.requested == [f"{BASE}/llms.txt"]


def test_the_list_is_downloaded_once_and_again_when_it_is_old(site, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(_public_docs.time, "monotonic", lambda: now[0])
    _search()
    _search("datasets")
    assert len(site.requested) == 1

    now[0] += _public_docs.INDEX_TTL_SECONDS
    del site[f"{BASE}/llms.txt"]
    result = _search()

    assert len(site.requested) == 2
    assert "Setup alerts" in result.content  # the last good copy stays


def test_a_failed_download_is_not_repeated_for_every_question(site, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(_public_docs.time, "monotonic", lambda: now[0])
    index = site.pop(f"{BASE}/llms.txt")
    _search()
    _search()
    assert len(site.requested) == 1

    site[f"{BASE}/llms.txt"] = index
    now[0] += _public_docs.INDEX_RETRY_SECONDS
    assert _search().is_error is False


@pytest.mark.parametrize(
    "call", [_search, _ask, lambda: _read("observe/guides/setup-alerts")]
)
def test_without_any_access_the_message_is_honest(site, call):
    del site[f"{BASE}/llms.txt"]

    result = call()

    assert result.is_error is True
    assert result.error_code == "SERVICE_UNAVAILABLE"
    assert "no access to the Future AGI documentation" in result.content
    assert "docs.futureagi.com" in result.content
    assert "try again" not in result.content.lower()


ERROR_PAGE = f"<html>Back soon. See\n- [Overview]({BASE}/docs): Home\n</html>"
HALF = "\n".join(REST[:210])
SHORT = "\n".join(REST[:201])  # less than half of INDEX
OTHER_SHORT = "\n".join(REST[100:301])


@pytest.mark.parametrize(
    ("answers", "believed"),
    [
        ([HALF], True),
        ([SHORT], False),
        ([SHORT, SHORT], True),
        ([SHORT, OTHER_SHORT], False),
        ([SHORT, None, SHORT], False),
        ([ERROR_PAGE, ERROR_PAGE], False),
    ],
)
def test_a_much_shorter_list_must_come_twice_in_a_row(
    site, monkeypatch, answers, believed
):
    now = [1000.0]
    monkeypatch.setattr(_public_docs.time, "monotonic", lambda: now[0])
    assert "Setup alerts" in _search().content

    for answer in answers:
        site.pop(f"{BASE}/llms.txt", None)
        if answer:
            site[f"{BASE}/llms.txt"] = answer
        now[0] += _public_docs.INDEX_TTL_SECONDS
        content = _search().content

    assert ("Setup alerts" in content) is not believed
    assert len(site.requested) == 1 + len(answers)


def _big_list(limit):
    """A list that goes over one limit and is fine otherwise."""
    entries = [f"- [Page {n}]({BASE}/docs/big/{n}): Words." for n in range(300)]
    if limit == "heading":
        entries.insert(0, "## " + "h" * _public_docs.MAX_HEADING_CHARS)
    elif limit == "entry":
        entries.append(f"- [x]({BASE}/docs/x): " + "s" * _public_docs.MAX_ENTRY_CHARS)
    elif limit == "entries":
        entries *= _public_docs.MAX_ENTRIES // 300 + 1
    else:
        # Each heading and entry is short enough, but every entry copies both.
        name = "h" * (_public_docs.MAX_HEADING_CHARS - 10)
        entries = [f"## {name}", f"### {name}"] + [
            f"- [Page {n}]({BASE}/docs/big/{n}): Words." for n in range(6000)
        ]
    return "\n".join(entries)


@pytest.mark.parametrize("limit", ["heading", "entry", "entries", "text"])
def test_a_list_over_a_limit_is_a_failed_refresh(site, monkeypatch, limit):
    now = [1000.0]
    monkeypatch.setattr(_public_docs.time, "monotonic", lambda: now[0])
    assert "Setup alerts" in _search().content

    site[f"{BASE}/llms.txt"] = _big_list(limit)
    for _ in range(2):  # also when the same one comes again
        now[0] += _public_docs.INDEX_TTL_SECONDS
        assert "Setup alerts" in _search().content
    assert len(site.requested) == 3


def test_a_huge_heading_over_many_entries_builds_nothing(monkeypatch):
    built = []
    monkeypatch.setattr(_public_docs, "DocsPage", lambda *page: built.append(page))
    entries = [f"- [Page {n}]({BASE}/docs/{n}): Words." for n in range(2000)]

    assert _public_docs._parse_index(["### " + "h" * 1024 * 1024, *entries]) == {}
    assert built == []


def _in_threads(calls):
    with ThreadPoolExecutor(len(calls)) as pool:
        return [done.result(timeout=10) for done in [pool.submit(c) for c in calls]]


def test_a_slow_refresh_holds_up_no_lookup(site, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(_public_docs.time, "monotonic", lambda: now[0])
    _search()
    now[0] += _public_docs.INDEX_TTL_SECONDS
    answer, started, finish = (
        _public_docs.safe_fetch,
        threading.Event(),
        threading.Event(),
    )

    def slow(url, **options):
        started.set()
        assert finish.wait(10)
        return answer(url, **options)

    monkeypatch.setattr(_public_docs, "safe_fetch", slow)
    with ThreadPoolExecutor(1) as pool:
        refreshing = pool.submit(_search)
        assert started.wait(10)
        # The refresh hangs, and the last list answers at once.
        results = _in_threads([_search] * 4)
        assert not refreshing.done()
        finish.set()
        results.append(refreshing.result(timeout=10))

    assert all("Setup alerts" in result.content for result in results)
    assert len(site.requested) == 2


def test_the_first_lookups_wait_for_one_download(site):
    results = _in_threads([_search] * 5)

    assert all("Setup alerts" in result.content for result in results)
    assert site.requested == [f"{BASE}/llms.txt"]


def test_a_first_list_that_is_too_short_is_not_used(site):
    site[f"{BASE}/llms.txt"] = "\n".join(REST[: _public_docs.MIN_PAGES - 1])

    assert _search("filler").error_code == "SERVICE_UNAVAILABLE"


def test_an_install_can_switch_the_public_site_off(site, monkeypatch):
    monkeypatch.setenv("FUTURE_AGI_PUBLIC_DOCS_DISABLED", "true")

    assert _search().is_error is True
    assert _read("observe/guides/setup-alerts").is_error is True
    assert site.requested == []


def test_words_match_in_other_forms_and_titles_count_most(site):
    assert "### 1. Setup alerts" in _search("alerting").content
    assert "### 1. Datasets [beta]" in _search("dataset").content
    assert "### 1. Helm (Kubernetes)" in _search("How do I use Helm?").content


@pytest.mark.parametrize("query", ["zebra", "how do I", "???", ""])
def test_a_query_without_a_match_says_so(site, query):
    result = _search(query)

    assert result.is_error is False
    assert result.content.startswith("No documentation page has these words")


@pytest.mark.parametrize(("limit", "pages"), [(1, 1), (0, 1), (-3, 1), (500, 2)])
def test_the_limit_is_kept(site, limit, pages):
    content = _search("alerts datasets", limit).content
    assert content.count("**Link:**") == pages


@pytest.mark.parametrize(
    "path",
    [
        "observe/guides/setup-alerts",
        "docs/observe/guides/setup-alerts.mdx",
        "/docs/observe/guides/setup-alerts/",
        f"{BASE}/docs/observe/guides/setup-alerts/#steps",
        "docs.futureagi.com/docs/observe/guides/setup-alerts?x=1",
    ],
)
def test_a_page_is_read_from_the_docs_site(site, path):
    site[f"{BASE}/docs/observe/guides/setup-alerts"] = PAGE

    result = _read(path)

    assert result.is_error is False
    assert result.data == {"source": "docs-site"}
    assert result.content == (
        f"**Link:** {BASE}/docs/observe/guides/setup-alerts\n\n"
        "# Setup alerts\n\n"
        "An alert can post to Slack.\n\n"
        "## Steps\n\n"
        "- Open Alerts\n"
        "- Click New\n\n"
        "```python\n    def send():\n        return 1\n```\n\n"
        "Name | Use |\na | b |"
    )


@pytest.mark.parametrize("path", ["docs", "", "index", "docs/index.mdx", BASE])
def test_the_first_page_has_many_names(site, path):
    site[f"{BASE}/docs"] = "<article><h1>Overview</h1></article>"

    assert "# Overview" in _read(path).content


@pytest.mark.parametrize(
    "path",
    [
        "observe/no-such-page",
        "https://example.com/docs/observe/guides/setup-alerts",
        "https://docs.futureagi.com.example.com/docs",
        "https://docs.futureagi.com@example.com/docs",
        "../../etc/passwd",
    ],
)
def test_only_a_listed_page_is_requested(site, path):
    result = _read(path)

    assert result.is_error is True
    assert result.error_code == "NOT_FOUND"
    assert site.requested == [f"{BASE}/llms.txt"]


@pytest.mark.parametrize(
    "path",
    ["reference/cli/omega.md", "reference/cli/omega", f"{BASE}/reference/cli/omega.md"],
)
def test_a_reference_file_is_read_as_it_is(site, path):
    site[f"{BASE}/reference/cli/omega.md"] = "# omega\n\n```bash\n  omega run\n```\n"

    result = _read(path)

    assert "Link:** https://docs.futureagi.com/reference/cli/omega.md" in result.content
    assert result.content.endswith("# omega\n\n```bash\n  omega run\n```")


def test_a_reference_file_that_a_listed_one_links_to_is_read(site):
    site[f"{BASE}/reference/cli/omega.md"] = (
        f"- [setup]({BASE}/reference/cli/omega/setup.md)\n"
        f"- [deep]({BASE}/reference/cli/omega/-/deep.md)\n"
    )
    site[f"{BASE}/reference/cli/omega/setup.md"] = "# omega setup"
    site[f"{BASE}/reference/cli/omega/-/deep.md"] = "# deep"

    for path, text in (
        ("reference/cli/omega/setup.md", "# omega setup"),
        ("reference/cli/omega/setup", "# omega setup"),
        (f"{BASE}/reference/cli/omega/-/deep.md", "# deep"),
    ):
        assert _read(path).content.endswith(text)


@pytest.mark.parametrize(
    "path",
    [
        "reference/cli/omega/secret-word.md",  # its listed file has no such link
        "reference/cli/other/setup.md",  # no listed file above it
        "docs/observe/guides/setup-alerts/more",
    ],
)
def test_a_page_that_nothing_links_to_is_not_requested(site, path):
    site[f"{BASE}/reference/cli/omega.md"] = "# omega"

    assert _read(path).error_code == "NOT_FOUND"
    assert f"{BASE}/{path}" not in site.requested


def test_an_error_page_is_not_taken_for_a_reference_file(site):
    site[f"{BASE}/reference/cli/omega.md"] = "<!DOCTYPE html><html>Busy</html>"

    assert _read("reference/cli/omega.md").error_code == "SERVICE_UNAVAILABLE"


@pytest.mark.parametrize("html", [None, "<html><body>Moved</body></html>"])
def test_a_page_that_cannot_be_read_names_its_link(site, html):
    if html:
        site[f"{BASE}/docs/self-hosting/helm"] = html

    result = _read("self-hosting/helm")

    assert result.is_error is True
    assert "docs.futureagi.com/docs/self-hosting/helm" in result.content
    assert "try again" not in result.content.lower()


def test_a_very_long_page_is_cut_with_a_link(site):
    site[f"{BASE}/docs"] = f"<article><p>{'word ' * 20_000}</p></article>"

    content = _read("docs").content

    assert len(content) < _public_docs.MAX_PAGE_CHARS + 200
    assert content.endswith(f"(The page is longer: {BASE}/docs)")
