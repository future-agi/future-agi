"""Which MCP tools of the simulation area always answer 404 while environment versioning is
off. The catalog hides exactly these, so a tool that starts or stops asking for the setting
has to change its catalog entry too."""

from __future__ import annotations

from uuid import uuid4

import pytest

from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import registry
from simulate.tests.test_harness_versioning_api import (  # noqa: F401 - a fixture
    _versioned,
    storage,
)

pytestmark = pytest.mark.django_db

ID = str(uuid4())
KEY = {"key": "k"}
AGENT_PIECE = {"version_id": ID}

# What each tool needs besides the environment, so that nothing else refuses it first.
ACTOR_TOOLS = {
    "list_environment_actors": {},
    "get_environment_actor": {"actor_id": "friend"},
    "create_environment_actor": {"environment_id": None, "changes": {"name": "Priya"}},
    "update_environment_actor": {
        "environment_id": None,
        "actor_id": "friend",
        "changes": {"name": "Priya"},
    },
    "delete_environment_actor": {"actor_id": "friend"},
    "validate_environment_actor": {
        "environment_id": None,
        "op": "delete",
        "actor_id": "friend",
    },
    "set_environment_actor_limits": {"limits": {"max_active": 2}},
    "accept_environment_actor_unresolved": {"policy": "Supervisors approve refunds."},
}
VERSIONING_TOOLS = {
    **ACTOR_TOOLS,
    "list_environment_versions": {},
    "get_environment_version_diff": {"piece": "suite", "version_id": ID},
    "set_environment_default_version": {
        "piece": "suite",
        "version_id": ID,
        "expected_default_id": None,
    },
    "list_suite_version_members": {"version_id": ID},
    "get_environment_source_changes": {"version_id": ID},
    "create_environment_agent_version": {"prompt": "Be kind."},
    "retry_environment_agent_version": AGENT_PIECE,
    "discard_environment_agent_version": AGENT_PIECE,
    "set_environment_agent_policy": {"policy": "follow"},
    "preview_environment_lock": {},
    "lock_environment_versions": {
        "environment_version_id": ID,
        "suite_version_id": ID,
    },
    "list_environment_drafts": {},
    "review_environment_drafts": {},
    "decide_environment_draft_changes": {
        "expected_revisions": {"suite": 1},
        "decisions": [{"id": "c", "decision": "accepted"}],
    },
    "validate_environment_drafts": {"expected_revisions": {"suite": 1}},
    "save_environment_drafts": {
        "drafts": [
            {"piece": "suite", "expected_parent_id": ID, "expected_revision": 1}
        ],
        "idempotency_key": "one",
    },
    "discard_environment_draft": {"piece": "suite"},
    "validate_environment_scenarios": {},
    "get_scenario_validation": {"job_id": ID},
    "get_running_scenario_validation": {},
    "archive_environment_scenario": KEY,
    "restore_environment_scenario": KEY,
    "list_scenario_revisions": KEY,
    "get_scenario_records": {**KEY, "table": "orders"},
    "get_environment_readiness": {},
    "get_environment_readiness_for_scenarios": {"scenario_ids": ["k"]},
    "list_environment_readiness_cases": {"bucket": "blocked"},
    "recheck_environment_readiness": {},
    "list_certified_pairings": {},
    "list_environment_nudges": {},
    "answer_environment_nudge": {"nudge_id": ID, "answer": "no"},
    "stop_environment_nudge": {"nudge_id": ID},
}


def _refusal(user, workspace, name, environment):
    arguments = {"id": str(environment.id), **VERSIONING_TOOLS[name]}
    if "environment_id" in arguments:
        arguments["environment_id"] = arguments.pop("id")
    try:
        executor.execute_sync(
            registry.get(name),
            arguments,
            MCPRequestContext(user, user.organization, workspace),
        )
    except APIExecutionError as refused:
        data = refused.data if isinstance(refused.data, dict) else {}
        return refused.status_code, data.get("error") or data.get(
            "code"
        ) or refused.data
    return 200, None


@pytest.mark.parametrize("name", sorted(VERSIONING_TOOLS))
def test_the_tool_answers_404_exactly_while_versioning_is_off(
    user,
    workspace,
    storage,  # noqa: F811
    settings,
    name,
):
    settings.HARNESS_VERSIONING_ENABLED = True
    environment = _versioned(user, workspace, "flags", storage)
    settings.HARNESS_ACTORS_ENABLED = True
    settings.HARNESS_VERSIONING_ENABLED = False
    assert _refusal(user, workspace, name, environment) == (404, "versioning_disabled")

    settings.HARNESS_VERSIONING_ENABLED = True
    assert _refusal(user, workspace, name, environment)[1] != "versioning_disabled"

    settings.HARNESS_ACTORS_ENABLED = False
    actors_off = _refusal(user, workspace, name, environment)
    assert (actors_off == (404, "actors_disabled")) is (name in ACTOR_TOOLS)


def test_the_catalog_names_the_settings_of_exactly_these_tools():
    named = {
        tool.name: set(tool.requires_settings)
        for tool in registry.list_all()
        if tool.group in ("simulation", "agents") and tool.requires_settings
    }

    assert named == {
        name: {"HARNESS_VERSIONING_ENABLED"}
        | ({"HARNESS_ACTORS_ENABLED"} if name in ACTOR_TOOLS else set())
        for name in VERSIONING_TOOLS
    } | {
        # No refusal, but it reads agent versions' saved keys, which only builds with
        # versioning on store: with it off, it finds nothing.
        "find_connected_agent": {"HARNESS_VERSIONING_ENABLED"}
    }


@pytest.mark.parametrize(
    ("versioning", "actors"), [(True, True), (True, False), (False, True)]
)
def test_a_tool_is_offered_only_while_its_settings_are_on(
    user, workspace, settings, versioning, actors
):
    from mcp_server.usage_helpers import get_enabled_tools, get_or_create_connection

    settings.HARNESS_VERSIONING_ENABLED = versioning
    settings.HARNESS_ACTORS_ENABLED = actors
    offered = get_enabled_tools(
        get_or_create_connection(user, user.organization, workspace)
    )

    for name in VERSIONING_TOOLS:
        on = versioning and (actors or name not in ACTOR_TOOLS)
        assert (name in offered) is on, name
    assert {"run_environment", "get_environment_run_plan"} <= offered
