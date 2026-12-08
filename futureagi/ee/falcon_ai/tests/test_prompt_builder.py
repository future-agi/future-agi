"""The system prompt anchors relative time windows.

Tool time filters are absolute. Without the current date in the prompt the
model cannot resolve "the last seven days" and guesses at relative syntax
('7D', an invented 'period' field) that the schemas reject.
"""

import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from ee.falcon_ai.prompt_builder import PromptBuilder
from mcp_server.generated_registry import GeneratedToolRegistry

FIXED_NOW = datetime(2026, 10, 1, 9, 30, 15, tzinfo=UTC)


@pytest.fixture
def prompt(monkeypatch):
    monkeypatch.setattr("ee.falcon_ai.prompt_builder.timezone.now", lambda: FIXED_NOW)
    return PromptBuilder().build(
        mode="general",
        skill=None,
        memories=[],
        tools=[],
        context=None,
        workspace_name="Default Workspace",
        user_email="qa@futureagi.com",
    )


def test_current_time_is_present_and_exact(prompt):
    assert "2026-10-01T09:30:15Z" in prompt


def test_iso_8601_is_the_stated_format_for_datetime_filters(prompt):
    assert "ISO 8601" in prompt
    assert "started_after" in prompt


@pytest.mark.parametrize("available", [False, True])
def test_usage_overview_is_only_described_when_available(available):
    tools = [SimpleNamespace(name="get_usage_overview")] if available else []
    section = PromptBuilder()._current_time(tools)
    assert ("get_usage_overview" in section) is available
    assert ("YYYY-MM" in section) is available


def test_cost_workflow_uses_portable_tools():
    section = PromptBuilder()._tools([SimpleNamespace(name="list_dashboard_metrics")])
    assert "list_dashboard_metrics → query_dashboard_metrics" in section
    assert "get_usage_overview" not in section


@pytest.mark.parametrize(
    "workflow",
    ["Agents", "Platform agent environments", "Environments", "Environment runs"],
)
def test_simulation_workflows_name_only_catalog_tools(workflow):
    section = PromptBuilder()._tools([SimpleNamespace(name="list_agents")])
    line = next(one for one in section.splitlines() if one.startswith(f"- {workflow}:"))
    named = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", line))
    registry = GeneratedToolRegistry.from_manifest()
    assert named
    assert {name for name in named if registry.get(name) is None} == set()


def test_rejected_shorthand_is_named_explicitly(prompt):
    """The three forms seen failing against the live catalog."""
    assert "7d" in prompt or "7D" in prompt
    assert "period" in prompt


def test_time_section_tracks_the_clock(monkeypatch):
    later = datetime(2027, 3, 14, 1, 2, 3, tzinfo=UTC)
    monkeypatch.setattr("ee.falcon_ai.prompt_builder.timezone.now", lambda: later)
    built = PromptBuilder().build(
        mode="general",
        skill=None,
        memories=[],
        tools=[],
        context=None,
        workspace_name="W",
        user_email="e@f.com",
    )
    assert "2027-03-14T01:02:03Z" in built
    assert "2026-10-01" not in built


# Every dashboard link the prompt asks the model to write, <id> standing for an
# id. Falcon's dataset completion card already deep-links to
# /dashboard/develop/{id}. The frontend test "Falcon-recommended dashboard
# links" runs each of these through the real route matcher, so a link added to
# the prompt goes into both lists.
PROMPT_DASHBOARD_LINKS = {"/dashboard/develop/<id>", "/dashboard/observe"}
LINK_RE = re.compile(r"/dashboard/[A-Za-z0-9_<>/\-]*[A-Za-z0-9_>]")
ROUTE_MATCHER_TEST = (
    Path(__file__).resolve().parents[4]
    / "frontend"
    / "src"
    / "routes"
    / "sections"
    / "__tests__"
    / "dashboard-routes.test.jsx"
)


def test_dataset_links_use_the_dataset_detail_route(prompt):
    assert "/dashboard/develop/<id> for datasets" in prompt
    # No route serves /dashboard/data; links to it open the 404 page.
    assert "/dashboard/data" not in prompt


def test_the_prompt_writes_exactly_the_route_checked_links(prompt):
    assert set(LINK_RE.findall(prompt)) == PROMPT_DASHBOARD_LINKS


def test_the_frontend_route_matcher_checks_every_prompt_link():
    if not ROUTE_MATCHER_TEST.exists():
        pytest.skip("frontend sources are not part of this checkout")
    source = ROUTE_MATCHER_TEST.read_text()
    for link in sorted(PROMPT_DASHBOARD_LINKS):
        assert f'"{link}"' in source, link
