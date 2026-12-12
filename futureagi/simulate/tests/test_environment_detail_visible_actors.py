"""Held-back scenario actors stay out of a coding agent's environment detail read."""

from __future__ import annotations

import json

import pytest

from simulate.selectors.held_back import detail_without
from simulate.services.harness_environment import environment_detail
from simulate.tests.test_agent_fix_services import KEYS
from simulate.tests.test_harness_agent_versions import _environment
from simulate.tests.test_harness_amend_archive import NAMES
from simulate.tests.test_harness_verify import BASE, _api_key, _as, _hold
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_record import _authoring, _scenario
from simulate.tests.test_harness_versioning_rollback import _rows

pytestmark = pytest.mark.django_db

BILLING_CONTRACT = {
    "agent": "billing",
    "tools": [
        {"name": "issue_refund", "description": "Issue a refund"},
        {"name": "lookup_order", "description": "Look up an order"},
    ],
    "tool_entrypoints": [
        {
            "tool": "issue_refund",
            "mode": "service",
            "service": "tools-api",
            "endpoint": "billing/issue_refund",
            "method": "POST",
        },
        {
            "tool": "lookup_order",
            "mode": "service",
            "service": "tools-api",
            "endpoint": "orders/lookup",
            "method": "GET",
        },
    ],
}


def _actor(
    actor_id: str,
    name: str,
    *,
    role: str = "internal reviewer",
    channel: str = "audio_mix",
    permitted_actions: list[str] | None = None,
    goal: str = "Review the request",
    prompt: str = "Stay concise",
    knowledge: list[dict[str, str]] | None = None,
) -> dict:
    return {
        "id": actor_id,
        "name": name,
        "role": role,
        "channel": channel,
        "persona": {"name": name, "gender": "female"},
        "goal": goal,
        "prompt": prompt,
        "knowledge": knowledge or [{"title": f"{name} notes", "text": f"{name} guide"}],
        "activation": {"trigger": {"kind": "on_tool", "tool": "issue_refund"}},
        "permitted_actions": list(permitted_actions or []),
    }


@pytest.fixture(autouse=True)
def actors_and_versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    settings.HARNESS_ACTORS_ENABLED = True


def _build_env(
    user,
    workspace,
    storage,
    key: str,
    *,
    documents: list[dict],
    actors: list[dict],
):
    archive = _authoring(
        contract=BILLING_CONTRACT,
        **{
            "scenarios.json": json.dumps(documents),
            **{
                f"scenarios/{doc['name']}/scenario.json": json.dumps(doc)
                for doc in documents
            },
            "actors.json": json.dumps({"actors": actors}),
        },
    )
    environment = _environment(user, workspace, key, storage, body=archive)
    _rows(environment)
    return environment


def _keys_for(user, workspace, environment):
    return (
        _api_key(user, workspace, "coding_agent", environment),
        _api_key(user, workspace, "user"),
    )


def _approval_mode(detail: dict, tool: str = "issue_refund") -> dict | None:
    target = next(
        one for one in detail["contract"]["fault_targets"] if one["tool"] == tool
    )
    return next(
        (mode for mode in target["modes"] if mode["mode"] == "approval_required"),
        None,
    )


@pytest.mark.parametrize("contract_version", [1, 2])
def test_coding_agent_detail_hides_held_back_only_actors_and_recounts_visible(
    api_client, user, workspace, storage, contract_version
):
    auditor = _actor(
        "auditor_secret",
        "Auditor Alice",
        goal="Audit hidden refunds only",
        prompt="Inspect private compliance log",
        knowledge=[{"title": "Secret audit manual", "text": "Escalation rules"}],
        permitted_actions=["billing.audit_approve", "billing.shared_approve"],
    )
    manager = _actor(
        "manager_shared",
        "Manager Bob",
        permitted_actions=["orders.manager_approve", "billing.shared_approve"],
    )
    helper = _actor("helper_visible", "Helper Carol")
    documents = [
        _scenario(
            NAMES[0],
            actors=[
                {"id": "manager_shared", "instruction": "Confirm visible refund"},
                {"id": "helper_visible", "instruction": "Assist caller"},
            ],
        ),
        _scenario(
            NAMES[1],
            actors=[
                {"id": "auditor_secret", "instruction": "Audit hidden case"},
                {"id": "manager_shared", "instruction": "Approve hidden case"},
            ],
        ),
    ]
    environment = _build_env(
        user,
        workspace,
        storage,
        f"held-actors-v{contract_version}",
        documents=documents,
        actors=[auditor, manager, helper],
    )
    _hold(environment, [KEYS[1]])
    coder_key, person_key = _keys_for(user, workspace, environment)
    path = f"{BASE}/{environment.id}/"

    coder = _as(
        api_client, coder_key, "get", path, {"contract_version": contract_version}
    )
    person = _as(
        api_client, person_key, "get", path, {"contract_version": contract_version}
    )

    assert coder.status_code == person.status_code == 200, coder.content
    coder_body = coder.json()
    person_body = person.json()
    coder_text = coder.content.decode()

    coder_actors = {
        entry["id"]: entry for entry in coder_body["contract"]["call_actors"]
    }
    person_actors = {
        entry["id"]: entry for entry in person_body["contract"]["call_actors"]
    }
    assert set(coder_actors) == {"manager_shared", "helper_visible"}
    assert coder_actors["manager_shared"]["scenarios_count"] == 1
    assert coder_actors["helper_visible"]["scenarios_count"] == 1

    for hidden_marker in (
        "auditor_secret",
        "Auditor Alice",
        "Audit hidden refunds only",
        "Inspect private compliance log",
        "Secret audit manual",
        "billing.audit_approve",
    ):
        assert hidden_marker not in coder_text

    assert set(person_actors) == {"auditor_secret", "manager_shared", "helper_visible"}
    assert person_actors["auditor_secret"]["scenarios_count"] == 1
    assert person_actors["manager_shared"]["scenarios_count"] == 2
    assert person_actors["helper_visible"]["scenarios_count"] == 1
    if contract_version == 1:
        assert person_actors["auditor_secret"]["goal"] == "Audit hidden refunds only"
        assert (
            person_actors["auditor_secret"]["prompt"]
            == "Inspect private compliance log"
        )

    coder_approval = _approval_mode(coder_body)
    person_approval = _approval_mode(person_body)
    assert coder_approval is not None
    assert person_approval is not None
    assert coder_approval["approval_options"] == [
        {
            "value": "billing.shared_approve",
            "label": "billing.shared_approve, by Manager Bob",
        },
        {
            "value": "orders.manager_approve",
            "label": "orders.manager_approve, by Manager Bob",
        },
    ]
    assert person_approval["approval_options"] == [
        {
            "value": "billing.audit_approve",
            "label": "billing.audit_approve, by Auditor Alice",
        },
        {
            "value": "billing.shared_approve",
            "label": "billing.shared_approve, by Auditor Alice, Manager Bob",
        },
        {
            "value": "orders.manager_approve",
            "label": "orders.manager_approve, by Manager Bob",
        },
    ]


@pytest.mark.parametrize("contract_version", [1, 2])
def test_coding_agent_detail_drops_approval_mode_when_only_hidden_actor_approves(
    api_client, user, workspace, storage, contract_version
):
    auditor = _actor(
        "auditor_only",
        "Auditor Alice",
        permitted_actions=["billing.audit_approve"],
    )
    helper = _actor("helper_only", "Helper Carol")
    documents = [
        _scenario(NAMES[0], actors=[{"id": "helper_only", "instruction": "Assist"}]),
        _scenario(NAMES[1], actors=[{"id": "auditor_only", "instruction": "Audit"}]),
    ]
    environment = _build_env(
        user,
        workspace,
        storage,
        f"held-actors-only-approver-v{contract_version}",
        documents=documents,
        actors=[auditor, helper],
    )
    _hold(environment, [KEYS[1]])
    coder_key, person_key = _keys_for(user, workspace, environment)
    path = f"{BASE}/{environment.id}/"

    coder = _as(
        api_client, coder_key, "get", path, {"contract_version": contract_version}
    )
    person = _as(
        api_client, person_key, "get", path, {"contract_version": contract_version}
    )

    assert coder.status_code == person.status_code == 200, coder.content
    assert _approval_mode(coder.json()) is None
    assert "Auditor Alice" not in coder.content.decode()
    assert "billing.audit_approve" not in coder.content.decode()
    person_approval = _approval_mode(person.json())
    assert person_approval is not None
    assert person_approval["approval_options"] == [
        {
            "value": "billing.audit_approve",
            "label": "billing.audit_approve, by Auditor Alice",
        }
    ]


def test_coding_agent_detail_hides_actors_named_only_in_hidden_pre_run_and_starts_with(
    api_client, user, workspace, storage
):
    caller = _actor("caller", "Customer Caller")
    pre_run_actor = _actor(
        "pre_run_only",
        "Prep Dana",
        permitted_actions=["billing.prep_approve"],
    )
    starter_actor = _actor(
        "starts_with_only",
        "Trigger Eve",
        permitted_actions=["billing.trigger_approve"],
    )
    documents = [
        _scenario(NAMES[0]),
        _scenario(
            NAMES[1],
            pre_run=[
                {
                    "actors": ["pre_run_only", "caller"],
                    "where": "slack",
                    "about": "prior escalation",
                }
            ],
            starts_with={"actor": "starts_with_only", "kind": "event"},
        ),
    ]
    environment = _build_env(
        user,
        workspace,
        storage,
        "held-actors-prerun-start",
        documents=documents,
        actors=[caller, pre_run_actor, starter_actor],
    )
    _hold(environment, [KEYS[1]])
    coder_key, person_key = _keys_for(user, workspace, environment)
    path = f"{BASE}/{environment.id}/"

    coder = _as(api_client, coder_key, "get", path)
    person = _as(api_client, person_key, "get", path)

    assert coder.status_code == person.status_code == 200, coder.content
    coder_ids = {entry["id"] for entry in coder.json()["contract"]["call_actors"]}
    person_ids = {entry["id"] for entry in person.json()["contract"]["call_actors"]}
    assert coder_ids == {"caller"}
    assert person_ids == {"caller", "pre_run_only", "starts_with_only"}
    assert _approval_mode(coder.json()) is None
    assert _approval_mode(person.json()) is not None
    coder_text = coder.content.decode()
    for hidden_marker in (
        "pre_run_only",
        "Prep Dana",
        "starts_with_only",
        "Trigger Eve",
        "billing.prep_approve",
        "billing.trigger_approve",
    ):
        assert hidden_marker not in coder_text


def test_detail_without_filters_actors_counts_fault_targets_and_actors_tab_directly(
    user, workspace, storage, settings
):
    auditor = _actor(
        "auditor_direct",
        "Auditor Alice",
        permitted_actions=["billing.audit_approve", "billing.shared_approve"],
    )
    manager = _actor(
        "manager_direct",
        "Manager Bob",
        permitted_actions=["billing.shared_approve"],
    )
    documents = [
        _scenario(
            NAMES[0],
            actors=[{"id": "manager_direct", "instruction": "Visible"}],
        ),
        _scenario(
            NAMES[1],
            actors=[
                {"id": "auditor_direct", "instruction": "Hidden"},
                {"id": "manager_direct", "instruction": "Hidden"},
            ],
        ),
    ]
    environment = _build_env(
        user,
        workspace,
        storage,
        "held-actors-direct",
        documents=documents,
        actors=[auditor, manager],
    )
    full = environment_detail(environment)

    assert detail_without(full, ()) is full
    filtered = detail_without(full, [KEYS[1]])

    actors = {entry["id"]: entry for entry in filtered["contract"]["call_actors"]}
    assert set(actors) == {"manager_direct"}
    assert actors["manager_direct"]["scenarios_count"] == 1
    approval = _approval_mode(filtered)
    assert approval is not None
    assert approval["approval_options"] == [
        {
            "value": "billing.shared_approve",
            "label": "billing.shared_approve, by Manager Bob",
        }
    ]

    # When versioning is off and every listed actor belongs only to hidden cases,
    # actors_tab drops from "list" to None.
    only_hidden_env = _build_env(
        user,
        workspace,
        storage,
        "held-actors-tab-none",
        documents=[
            _scenario(NAMES[0]),
            _scenario(
                NAMES[1],
                actors=[{"id": "auditor_direct", "instruction": "Hidden only"}],
            ),
        ],
        actors=[auditor],
    )
    settings.HARNESS_VERSIONING_ENABLED = False
    unfiltered_tab = environment_detail(only_hidden_env)
    assert unfiltered_tab["actors_tab"] == "list"
    filtered_tab = detail_without(unfiltered_tab, [KEYS[1]])
    assert filtered_tab["contract"]["call_actors"] == []
    assert filtered_tab["actors_tab"] is None
    scoped_tab = environment_detail(only_hidden_env, hidden_scenarios=[KEYS[1]])
    assert scoped_tab["contract"]["call_actors"] == []
    assert scoped_tab["actors_tab"] is None
