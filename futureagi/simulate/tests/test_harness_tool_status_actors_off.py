"""While actors are off, a tool that reaches someone else's API is not shown as simulated or reset."""

from __future__ import annotations

from simulate.services.harness_tool_reach import production_only, tool_status

CONTRACT = {
    "runtime": {"language": "python"},
    "tools": [{"name": "create_issue"}, {"name": "lookup"}],
    "tool_entrypoints": [
        {
            "tool": "create_issue",
            "mode": "import",
            "module": "app.tools",
            "callable": "create_issue",
        },
        {
            "tool": "lookup",
            "mode": "import",
            "module": "app.tools",
            "callable": "lookup",
        },
    ],
    "dependencies": [
        {
            "name": "github",
            "engine": "https",
            "reached": {"host": "api.github.com"},
            "used_by": ["create_issue"],
        }
    ],
}


def _by_tool(rows):
    return {row["tool"]: row for row in rows}


def test_an_outside_api_tool_is_not_simulated_while_actors_are_off(settings):
    settings.HARNESS_ACTORS_ENABLED = False

    rows = _by_tool(tool_status(CONTRACT))

    assert rows["create_issue"]["status"] == "in_process"
    assert rows["create_issue"]["reset_between_trials"] is False
    # A tool with no outside dependency is still behind the door, and nothing is blocked.
    assert rows["lookup"]["status"] == "simulated"
    assert rows["lookup"]["reset_between_trials"] is True
    assert production_only(CONTRACT) == []


def test_an_outside_api_tool_is_unsupported_while_actors_are_on(settings):
    settings.HARNESS_ACTORS_ENABLED = True

    rows = _by_tool(tool_status(CONTRACT))

    assert rows["create_issue"]["status"] == "unsupported"
    assert rows["create_issue"]["reset_between_trials"] is None
    assert production_only(CONTRACT) == ["create_issue"]
