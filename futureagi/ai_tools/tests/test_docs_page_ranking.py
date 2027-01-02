"""Everyday questions find their page in the public list of pages.

``data/docs_page_list.txt`` is an excerpt of https://docs.futureagi.com/llms.txt
of 2 January 2027: the pages that compete for these questions, and a sample of
the others, under their headings.
"""

from pathlib import Path

import pytest

from ai_tools.tools.docs._page_search import DocsPage, PageSearch
from ai_tools.tools.docs._public_docs import _parse_index

PAGE_LIST = Path(__file__).parent / "data" / "docs_page_list.txt"

# A question, and the pages that answer it.
QUESTIONS = [
    (
        "How do I install Future AGI with Helm?",
        ["self-hosting/helm"],
    ),
    (
        "How do I trace a Python app?",
        [
            "integrations/traceai/python-auto",
            "sdk/tracing/set-up-tracing",
            "get-started/send-your-first-trace",
        ],
    ),
    (
        "How do I set up Slack alerts?",
        ["error-feed/guides/set-up-slack-alerts"],
    ),
    (
        "How do I upload a CSV to a dataset?",
        [
            "dataset/guides/create-a-dataset",
            "dataset/guides/add-rows",
            "api/datasets/upload-dataset",
        ],
    ),
    (
        "How do I create an API key?",
        ["admin-settings/api-keys"],
    ),
    (
        "How do I run an evaluation on a dataset?",
        [
            "evaluation/guides/running-evaluations",
            "cookbook/quickstart/dataset-management",
        ],
    ),
    (
        "How do I compare two prompts?",
        ["prompt/guides/commit-and-compare-versions"],
    ),
    (
        "How do I connect OpenAI to the gateway?",
        [
            "command-center/features/providers",
            "get-started/route-your-first-llm-request",
        ],
    ),
    (
        "How do I add guardrails to an agent?",
        [
            "evaluation/guides/guardrails",
            "command-center/features/guardrails",
            "protect/guides/turn-on-a-guardrail",
        ],
    ),
    (
        "How do I turn off telemetry on a self-hosted install?",
        ["self-hosting/configuration/telemetry"],
    ),
    (
        "How do I get a Slack message when latency is too high?",
        ["observe/guides/setup-alerts"],
    ),
    (
        "How do I invite a teammate?",
        ["admin-settings/user-management"],
    ),
    (
        "How do I set up SSO with Okta?",
        ["admin-settings/sso-saml"],
    ),
    (
        "How do I write my own eval?",
        ["evaluation/guides/custom-evals"],
    ),
    (
        "How do I run a simulation against my voice agent?",
        ["environments/guides/run-a-simulation"],
    ),
    (
        "How do I generate synthetic data?",
        ["quickstart/generate-synthetic-data"],
    ),
    (
        "How do I back up a self-hosted install?",
        ["self-hosting/production/backups-restore"],
    ),
    (
        "How do I upgrade my self-hosted instance?",
        ["self-hosting/production/upgrades-rollback"],
    ),
    (
        "How do I trace LangChain?",
        ["integrations/traceai/langchain"],
    ),
    (
        "How do I set a monthly budget for a key?",
        ["command-center/features/rate-limiting"],
    ),
    (
        "Can the gateway fall back to another model when a provider fails?",
        ["command-center/features/routing"],
    ),
    (
        "How do I cache LLM responses?",
        ["command-center/features/caching"],
    ),
    (
        "How do I export annotations?",
        ["annotations/guides/export-annotations"],
    ),
    (
        "How do I create a knowledge base?",
        ["knowledge-base/guides/create-knowledge-base"],
    ),
    (
        "How do I connect my IDE to the MCP server?",
        ["falcon-ai/guides/use-the-mcp-server", "admin-settings/mcp-server"],
    ),
    (
        "How do I build a dashboard?",
        ["observe/guides/custom-dashboards", "observe/features/dashboard"],
    ),
    (
        "How do I see all traces of one user?",
        ["observe/features/users"],
    ),
    (
        "How do I optimize a prompt?",
        ["optimization/guides/run-an-optimization"],
    ),
    (
        "How do I hide sensitive data in traces?",
        ["sdk/tracing/mask-span-attributes"],
    ),
    (
        "How long is my data kept?",
        ["admin-settings/data-retention"],
    ),
    (
        "How do I change my plan?",
        ["billing/guides/manage-your-plan"],
    ),
]


@pytest.fixture(scope="module")
def search():
    with PAGE_LIST.open(encoding="utf-8") as lines:
        return PageSearch(_parse_index(lines).values())


@pytest.mark.parametrize(("question", "pages"), QUESTIONS)
def test_the_right_page_is_among_the_first_three(search, question, pages):
    first_three = [page.path.removeprefix("docs/") for page in search.best(question, 3)]

    assert set(first_three) & set(pages), first_three


def _best(query, *pages):
    return [page.path for page in PageSearch(pages).best(query, 5)]


def test_the_section_of_a_page_counts():
    assert _best(
        "gateway caching",
        DocsPage("Caching", "docs/a/caching", section="Build Memory"),
        DocsPage("Caching", "docs/b/caching", section="Deploy AI Gateway"),
    ) == ["docs/b/caching", "docs/a/caching"]


def test_pages_of_omega_come_first_only_when_it_is_named():
    omega = DocsPage("Set up alerts", "docs/omega/alerts")
    platform = DocsPage("Set up alerts", "docs/observe/alerts")

    assert _best("set up alerts", omega, platform)[0] == platform.path
    assert _best("set up alerts in Omega", omega, platform)[0] == omega.path


def test_a_guide_comes_before_an_api_page_unless_the_api_is_asked_for():
    guide = DocsPage("Export the annotations", "docs/annotations/export")
    api = DocsPage("Export annotations", "docs/api/annotations/export")

    assert _best("export annotations", api, guide)[0] == guide.path
    assert _best("export annotations over the API", api, guide)[0] == api.path


def test_no_pages_and_no_words_find_nothing():
    assert _best("alerts") == []
    assert _best("how do I", DocsPage("Alerts", "docs/alerts")) == []
