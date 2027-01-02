"""Hand edits of an environment's contract: written into its one open draft beside chat's edits, checked before
anything is written, undone one by one until Save, never carried by a saved version and never billed."""

import json
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from django.db import transaction
from django.test import override_settings

from accounts.models import Workspace
from accounts.models.organization import Organization
from simulate.models import (
    HarnessEnvironmentVersion,
    HarnessNudge,
    HostedHarnessConversation,
    HostedHarnessJob,
)
from simulate.models.harness_authoring_meter import HarnessAuthoringRequest
from simulate.models.harness_versioning import DiscardReason
from simulate.models.readiness_fix import ReadinessFixRun
from simulate.selectors.environment_documents import version_contract
from simulate.services.harness_environment import working_contract
from simulate.services.harness_versioning import archives, drafts
from simulate.services.harness_versioning.review_items import rule_key
from simulate.services.harness_versioning.versions import record_authoring
from simulate.tests import test_harness_versioning_record as record_tests
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_versioning_backfill import _legacy
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_drafts import (
    _conversation,
    _lease,
    _publish,
    _run_of,
)
from simulate.tests.test_harness_versioning_drafts import (  # noqa: F401 - fixture
    stops as stops,
)
from simulate.tests.test_harness_versioning_record import _authoring
from simulate.tests.test_harness_versioning_rollback import _rows

pytestmark = pytest.mark.django_db

BASE = "/simulate/api/harness-environments"
RULE = "Never refund over $50"
CONFIRM = "Always confirm the order number"
ESCALATE = "Escalate angry callers"
TOOL_NAMES = (
    "lookup_order",
    "refund",
    "cancel_order",
    "escalate",
    "check_stock",
    "send_receipt",
)
CONTRACT = {
    "agent": "support",
    "one_liner": "Helps customers with their orders",
    "tools": [
        {"name": "lookup_order", "description": "Find an order"},
        {
            "name": "refund",
            "description": "Refund an order",
            "requires": ["lookup_order"],
            "effects": "Refunds the order",
            "refuses": "Refunds over $50",
        },
        {
            "name": "cancel_order",
            "description": "Cancel an order",
            "inputs_from": {"order_id": "lookup_order.id"},
        },
        {"name": "escalate", "description": "Hand the call to a person"},
        {"name": "check_stock", "description": "Check what is in stock"},
        {"name": "send_receipt", "description": "Email a receipt"},
    ],
    "tool_entrypoints": [
        {"tool": name, "service": "tools-api", "endpoint": f"orders/{name}"}
        for name in TOOL_NAMES
    ],
    "tool_entrypoint_details": [{"tool": "send_receipt", "note": "by email"}],
    "dependencies": [{"name": "mailer", "used_by": ["send_receipt", "escalate"]}],
    "hard_constraints": [RULE, CONFIRM, ESCALATE],
    "hard_constraint_details": [
        {"text": RULE, "source": "prompt"},
        {"text": CONFIRM, "source": "prompt"},
    ],
    "real_use_cases": ["Track an order", "Cancel an order"],
    "real_use_case_details": [{"text": "Track an order", "sub_goals": ["refunded"]}],
}
# Brought in when the agent cancels an order.
MANAGER = {
    "id": "manager",
    "name": "Priya Raman",
    "role": "store manager",
    "goal": "Approve cancellations",
    "permitted_actions": [],
    "activation": {"trigger": {"kind": "on_tool", "tool": "cancel_order"}},
}


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


def _built(user, workspace, key, contract=CONTRACT, **files):
    """Built to E1/S1 (two scenarios) with this contract, by a build that sealed its bundle."""
    environment = record_tests._environment(user, workspace, key)
    record_authoring(
        environment,
        _authoring(list(NAMES[:2]), contract=contract, **files),
        origin="authoring",
    )
    environment.refresh_from_db()
    _rows(environment)
    return environment


def _with_users(user, workspace, key):
    """A scenario calls check_stock and the manager joins when the agent cancels an order."""
    documents = [
        record_tests._scenario(NAMES[0], solution=[{"tool": "check_stock"}]),
        record_tests._scenario(NAMES[1]),
    ]
    return _built(
        user,
        workspace,
        key,
        **{
            "scenarios.json": json.dumps(documents),
            **{
                f"scenarios/{one['name']}/scenario.json": json.dumps(one)
                for one in documents
            },
            "actors.json": json.dumps({"actors": [MANAGER]}),
        },
    )


def _post(auth_client, environment, body, revision=None):
    if revision is None:
        revision = _revision(environment)
    # Sent as JSON text, which may carry an escaped lone surrogate as a browser can.
    return auth_client.post(
        f"{BASE}/{environment.id}/drafts/hand-edits/",
        json.dumps({"expected_revision": revision, **body}),
        content_type="application/json",
    )


def _edit(auth_client, environment, body):
    response = _post(auth_client, environment, body)
    assert response.status_code == 200, response.content
    return response.json()


def _undo(auth_client, environment, edit_id, revision=None):
    return auth_client.post(
        f"{BASE}/{environment.id}/drafts/hand-edits/{edit_id}/undo/",
        {"expected_revision": _revision(environment) if revision is None else revision},
        format="json",
    )


def _revision(environment):
    draft = drafts.fresh_draft(environment, "environment")
    return draft.revision if draft is not None else 0


def _draft(environment):
    return drafts.open_draft(environment, "environment")


def _contract(environment):
    """The contract the next edit builds on: the draft's, else the default's."""
    return json.loads(drafts.edit_sides(environment)["environment"]["contract.json"])


def _saved_contract(environment):
    environment.refresh_from_db()
    files = archives.read_archive(
        archives.get_archive(environment.environment_version.archive_object_key)
    )
    return json.loads(files["contract.json"])


def _written(environment):
    """What a refused edit must leave as it was: the draft's revision, archive and hand edits."""
    draft = _draft(environment)
    if draft is None:
        return None
    return (
        draft.revision,
        draft.archive_object_key,
        (draft.documents or {}).get("hand_edits"),
    )


def _reword_rule(auth_client, environment, old=RULE, new="Never refund over $100"):
    return _edit(
        auth_client,
        environment,
        {"kind": "rule", "op": "edit", "key": old, "text": new},
    )


@contextmanager
def _certified():
    """A manual environment edit goes live through the certify ladder, as every unresealed edit does."""
    versions = "simulate.services.harness_versioning.versions"
    with (
        override_settings(HARNESS_BUNDLE_CERTIFY_ENABLED=True),
        patch(f"{versions}._default_runtime", return_value=object()),
        patch(f"{versions}._cached_sealed", return_value=(None, "")),
    ):
        yield


# --- edit, review, save ---------------------------------------------------------------------------------------------


def test_a_reworded_rule_is_one_draft_edit_reviewed_and_saved_as_a_new_version(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-reword")
    v1 = environment.environment_version
    run = _run_of(environment, "he-reword-run")

    body = _reword_rule(auth_client, environment)

    assert body["suite"] is None
    item = body["environment"]
    assert item["revision"] == 1 and item["last_edited_by"]["id"] == str(user.id)
    [edit] = item["hand_edits"]
    assert (
        edit["summary"]
        == 'Reword rule "Never refund over $50" to "Never refund over $100"'
    )
    assert (edit["kind"], edit["op"], edit["by"]["id"]) == (
        "rule",
        "edit",
        str(user.id),
    )
    assert len(edit["id"]) == 32
    listed = auth_client.get(f"{BASE}/{environment.id}/drafts/").json()
    assert listed["environment"]["hand_edits"] == item["hand_edits"]
    contract, from_draft = working_contract(environment)
    assert from_draft and contract["hard_constraints"][0] == "Never refund over $100"
    assert _contract(environment)["hard_constraint_details"][0] == {
        "text": "Never refund over $100",
        "source": "prompt",
    }
    review = auth_client.get(f"{BASE}/{environment.id}/drafts/review/").json()
    review = review.get("result", review)
    rules = {one["id"]: one for one in review["changes"] if one["kind"] == "rule"}
    added = rules[f"rule:{rule_key('Never refund over $100')}"]
    assert added["action"] == "added" and added["affects"] == "all"
    assert added["sources"][0]["agent"] == {"kind": "user", "user_id": str(user.id)}
    assert rules[f"rule:{rule_key(RULE)}"]["action"] == "removed"

    with _certified():
        record_tests._save_drafts(environment, user)

    assert environment.environment_version_id != v1.id
    assert (
        _saved_contract(environment)["hard_constraints"][0] == "Never refund over $100"
    )
    assert "hand_edits" not in environment.environment_version.documents
    assert _draft(environment) is None
    versions = auth_client.get(f"{BASE}/{environment.id}/versions/")
    assert str(environment.environment_version_id) in versions.content.decode()
    # The saved version and a run pinned to it never change.
    v1.refresh_from_db()
    assert v1.documents["contract"]["hard_constraints"][0] == RULE
    run.refresh_from_db()
    assert run.environment_version_id == v1.id
    assert version_contract(environment, v1)["hard_constraints"][0] == RULE


def test_a_hand_edit_and_a_chat_edit_share_one_draft_and_one_save(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-chat")
    item = _reword_rule(auth_client, environment)["environment"]

    _publish(
        environment,
        storage,
        NAMES[:2],
        sequence=10,
        user=user,
        contract={
            **_contract(environment),
            "one_liner": "Helps customers with orders and refunds",
        },
    )

    draft = _draft(environment)
    assert (
        HarnessEnvironmentVersion.no_workspace_objects.filter(
            job=environment, status="draft"
        ).count()
        == 1
    )
    assert draft.revision == item["revision"] + 1
    contract = _contract(environment)
    assert contract["hard_constraints"][0] == "Never refund over $100"
    assert contract["one_liner"] == "Helps customers with orders and refunds"
    listed = auth_client.get(f"{BASE}/{environment.id}/drafts/").json()
    assert listed["environment"]["hand_edits"] == item["hand_edits"]

    v1 = environment.environment_version_id
    with _certified():
        record_tests._save_drafts(environment, user)
    assert environment.environment_version.version_number == 2
    assert environment.environment_version_id != v1
    saved = _saved_contract(environment)
    assert saved["hard_constraints"][0] == "Never refund over $100"
    assert saved["one_liner"] == "Helps customers with orders and refunds"


def test_discard_drops_the_hand_edit_and_makes_no_version(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-discard")
    v1 = environment.environment_version_id
    _reword_rule(auth_client, environment)

    response = auth_client.delete(f"{BASE}/{environment.id}/drafts/environment/")

    assert response.status_code in (200, 204), response.content
    environment.refresh_from_db()
    assert environment.environment_version_id == v1
    assert working_contract(environment)[1] is False
    assert _contract(environment) == CONTRACT


def test_the_same_reword_saved_through_validate_keeps_no_hand_edits(
    user, workspace, storage, auth_client, settings
):
    from simulate.tests.test_harness_candidates import _review, _save, _validated
    from simulate.tests.test_harness_versioning_api import _versioned

    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
    environment = _versioned(user, workspace, "he-validated", storage)
    record_authoring(
        environment,
        _authoring(names=NAMES[:1], contract=CONTRACT),
        origin="manual",
        user=user,
    )
    environment.refresh_from_db()
    _reword_rule(auth_client, environment)

    decisions = {
        one["id"]: "accepted" for one in _review(auth_client, environment)["changes"]
    }
    candidates, digest = _validated(auth_client, environment, decisions)
    saved = _save(auth_client, environment, candidates, digest=digest)

    assert saved.status_code == 200, saved.content
    environment.refresh_from_db()
    version = environment.environment_version
    assert str(version.id) == candidates["environment_version_id"]
    assert "hand_edits" not in version.documents
    assert (
        _saved_contract(environment)["hard_constraints"][0] == "Never refund over $100"
    )


def test_a_connect_only_environment_takes_a_rule_edit_and_saves(
    user, workspace, storage, auth_client
):
    environment = record_tests._environment(user, workspace, "he-connect")
    names = NAMES[:2]
    documents = [record_tests._scenario(name) for name in names]
    # A connected agent: a contract and scenarios, no world.
    record_authoring(
        environment,
        archives.pack_archive(
            {
                "contract.json": json.dumps(CONTRACT).encode(),
                "scenarios.json": json.dumps(documents).encode(),
                **{
                    f"scenarios/{one['name']}/scenario.json": json.dumps(one).encode()
                    for one in documents
                },
            }
        ),
        origin="authoring",
    )
    environment.refresh_from_db()
    _rows(environment)

    _reword_rule(auth_client, environment)
    with _certified():
        record_tests._save_drafts(environment, user)

    assert environment.environment_version.version_number == 2
    assert (
        _saved_contract(environment)["hard_constraints"][0] == "Never refund over $100"
    )


# --- each kind, and undo --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body, field, value, summary",
    [
        (
            {"kind": "objective", "op": "edit", "text": "Answers order questions"},
            "one_liner",
            "Answers order questions",
            'Reword objective to "Answers order questions"',
        ),
        (
            {"kind": "use_case", "op": "add", "text": "Change an address"},
            "real_use_cases",
            ["Track an order", "Cancel an order", "Change an address"],
            'Add use case "Change an address"',
        ),
        (
            {
                "kind": "use_case",
                "op": "edit",
                "key": "Track an order",
                "text": "Track or cancel an order",
            },
            "real_use_cases",
            ["Track or cancel an order", "Cancel an order"],
            'Reword use case "Track an order" to "Track or cancel an order"',
        ),
        (
            {"kind": "use_case", "op": "remove", "key": "Track an order"},
            "real_use_cases",
            ["Cancel an order"],
            'Remove use case "Track an order"',
        ),
        (
            {"kind": "rule", "op": "add", "text": "Never share card numbers"},
            "hard_constraints",
            [RULE, CONFIRM, ESCALATE, "Never share card numbers"],
            'Add rule "Never share card numbers"',
        ),
        (
            {"kind": "rule", "op": "remove", "key": CONFIRM},
            "hard_constraints",
            [RULE, ESCALATE],
            f'Remove rule "{CONFIRM}"',
        ),
        (
            {
                "kind": "tool",
                "op": "edit",
                "key": "refund",
                "tool_fields": {"description": "Refund a paid order"},
            },
            "tools",
            {"description": "Refund a paid order"},
            "Change description of tool refund",
        ),
        (
            {
                "kind": "tool",
                "op": "edit",
                "key": "refund",
                "tool_fields": {"effects": "Money back", "refuses": "Over $100"},
            },
            "tools",
            {"effects": "Money back", "refuses": "Over $100"},
            "Change effects, refuses of tool refund",
        ),
    ],
)
def test_each_kind_is_edited_in_the_draft_and_undone_back_to_no_draft(
    user, workspace, storage, auth_client, body, field, value, summary
):
    environment = _built(user, workspace, "he-kind")

    item = _edit(auth_client, environment, body)["environment"]

    [edit] = item["hand_edits"]
    assert edit["summary"] == summary
    contract = _contract(environment)
    if field == "tools":
        [tool] = [one for one in contract["tools"] if one["name"] == "refund"]
        [saved] = [one for one in CONTRACT["tools"] if one["name"] == "refund"]
        assert tool == {**saved, **value}
    else:
        assert contract[field] == value
    undone = _undo(auth_client, environment, edit["id"])
    assert undone.status_code == 200, undone.content
    assert undone.json()["environment"] is None
    assert _contract(environment) == CONTRACT


def test_a_use_case_reword_keeps_its_details_and_sub_goals(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-case-details")

    _edit(
        auth_client,
        environment,
        {
            "kind": "use_case",
            "op": "edit",
            "key": "Track an order",
            "text": "Track or cancel an order",
        },
    )

    assert _contract(environment)["real_use_case_details"] == [
        {"text": "Track or cancel an order", "sub_goals": ["refunded"]}
    ]


def test_undo_puts_the_rule_back_and_leaves_a_second_edit_alone(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-undo-two")
    first = _reword_rule(
        auth_client, environment, ESCALATE, "Escalate angry callers to a person"
    )["environment"]["hand_edits"][0]
    _edit(
        auth_client,
        environment,
        {"kind": "objective", "op": "edit", "text": "Answers order questions"},
    )

    undone = _undo(auth_client, environment, first["id"])

    assert undone.status_code == 200, undone.content
    item = undone.json()["environment"]
    assert [one["summary"] for one in item["hand_edits"]] == [
        'Reword objective to "Answers order questions"'
    ]
    contract = _contract(environment)
    assert contract["hard_constraints"] == CONTRACT["hard_constraints"]
    assert contract["one_liner"] == "Answers order questions"


def test_undo_of_a_rule_reword_puts_the_rule_back_and_empties_the_draft(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-undo-one")
    edit = _reword_rule(auth_client, environment)["environment"]["hand_edits"][0]

    undone = _undo(auth_client, environment, edit["id"])
    again = _undo(auth_client, environment, edit["id"])

    assert undone.status_code == 200 and undone.json()["environment"] is None
    assert _contract(environment)["hard_constraints"] == CONTRACT["hard_constraints"]
    assert (again.status_code, again.json()["error"]) == (404, "hand_edit_not_found")


def test_a_removed_tool_comes_back_with_its_entrypoints_and_dependencies_on_undo(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-tool-remove")

    item = _edit(
        auth_client,
        environment,
        {"kind": "tool", "op": "remove", "key": "send_receipt"},
    )["environment"]

    contract = _contract(environment)
    assert "send_receipt" not in {one["name"] for one in contract["tools"]}
    assert "send_receipt" not in {one["tool"] for one in contract["tool_entrypoints"]}
    assert contract["tool_entrypoint_details"] == []
    assert contract["dependencies"] == [{"name": "mailer", "used_by": ["escalate"]}]
    assert item["hand_edits"][0]["summary"] == "Remove tool send_receipt"

    undone = _undo(auth_client, environment, item["hand_edits"][0]["id"])

    assert undone.status_code == 200 and undone.json()["environment"] is None
    assert _contract(environment) == CONTRACT


def test_an_undo_after_chat_changed_what_the_edit_wrote_is_refused(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-superseded-tool")
    edit = _edit(
        auth_client,
        environment,
        {"kind": "tool", "op": "remove", "key": "send_receipt"},
    )["environment"]["hand_edits"][0]
    _publish(
        environment,
        storage,
        NAMES[:2],
        sequence=10,
        contract={
            **_contract(environment),
            "dependencies": [{"name": "mailer", "used_by": ["escalate"], "v": 2}],
        },
    )
    before = _written(environment)

    undone = _undo(auth_client, environment, edit["id"])

    assert (undone.status_code, undone.json()["error"]) == (409, "hand_edit_superseded")
    assert undone.json()["message"]
    assert _written(environment) == before


def test_an_undo_after_chat_reworded_the_same_rule_is_refused(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-superseded-rule")
    edit = _reword_rule(auth_client, environment)["environment"]["hand_edits"][0]
    contract = _contract(environment)
    contract["hard_constraints"][0] = "Never refund over $75"
    _publish(environment, storage, NAMES[:2], sequence=10, contract=contract)
    before = _written(environment)

    undone = _undo(auth_client, environment, edit["id"])

    assert (undone.status_code, undone.json()["error"]) == (409, "hand_edit_superseded")
    assert _written(environment) == before


def test_two_rule_edits_sharing_their_details_undo_latest_first(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-details-order")
    first = _reword_rule(auth_client, environment)["environment"]["hand_edits"][0]
    second = _reword_rule(
        auth_client, environment, CONFIRM, "Always confirm the order number twice"
    )["environment"]["hand_edits"][1]
    before = _written(environment)

    refused = _undo(auth_client, environment, first["id"])

    assert (refused.status_code, refused.json()["error"]) == (
        409,
        "hand_edit_superseded",
    )
    assert _written(environment) == before
    assert _undo(auth_client, environment, second["id"]).status_code == 200
    last = _undo(auth_client, environment, first["id"])
    assert last.status_code == 200 and last.json()["environment"] is None
    assert _contract(environment) == CONTRACT


def test_a_restored_draft_keeps_its_hand_edits(user, workspace, storage, auth_client):
    environment = _built(user, workspace, "he-restore")
    item = _reword_rule(auth_client, environment)["environment"]
    draft = _draft(environment)
    drafts.discard_draft(environment, "environment", user=user)
    # Set aside (as an update does), it lists no hand edits: only the open draft's can be undone.
    HarnessEnvironmentVersion.no_workspace_objects.filter(id=draft.id).update(
        discard_reason=DiscardReason.SET_ASIDE_BY_REBUILD
    )
    [aside] = auth_client.get(f"{BASE}/{environment.id}/drafts/").json()["set_aside"]
    assert aside["hand_edits"] == []

    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=environment.id
        )
        drafts.restore_draft(
            locked,
            "environment",
            draft_id=draft.id,
            archive_object_key=draft.archive_object_key,
            revision=draft.revision,
            last_edited_by_id=user.id,
        )

    listed = auth_client.get(f"{BASE}/{environment.id}/drafts/").json()
    assert listed["environment"]["hand_edits"] == item["hand_edits"]


def test_a_hand_edit_retires_the_idle_chat_runtime(
    user, workspace, storage, auth_client, stops, django_capture_on_commit_callbacks
):
    environment = _built(user, workspace, "he-retire")
    conversation = _conversation(environment)
    lease = _lease(conversation)

    with django_capture_on_commit_callbacks(execute=True):
        _reword_rule(auth_client, environment)

    lease.refresh_from_db()
    assert lease.state == "expired"
    assert stops == [(str(conversation.id), f"sandbox-{conversation.id}")]


# --- refusals -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool, uses",
    [
        ("check_stock", {"scenario_names": [_key(NAMES[0])]}),
        ("cancel_order", {"actors": ["manager"]}),
        ("lookup_order", {"tools": ["cancel_order", "refund"]}),
        ("escalate", {"rules": [ESCALATE]}),
    ],
)
def test_a_tool_still_in_use_is_not_removed(
    user, workspace, storage, auth_client, tool, uses
):
    environment = _with_users(user, workspace, f"he-in-use-{tool}")

    refused = _post(
        auth_client, environment, {"kind": "tool", "op": "remove", "key": tool}
    )

    assert refused.status_code == 422, refused.content
    body = refused.json()
    assert body["error"] == "tool_in_use"
    assert set(body) == {
        "error",
        "message",
        "retryable",
        "scenario_names",
        "tools",
        "actors",
        "rules",
    }
    assert {
        name: body[name] for name in ("scenario_names", "tools", "actors", "rules")
    } == {"scenario_names": [], "tools": [], "actors": [], "rules": [], **uses}
    assert _draft(environment) is None


def test_a_rule_may_not_name_a_tool_this_draft_removed(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-missing-tool")
    _edit(
        auth_client,
        environment,
        {"kind": "tool", "op": "remove", "key": "send_receipt"},
    )
    before = _written(environment)

    refused = _post(
        auth_client,
        environment,
        {"kind": "rule", "op": "add", "text": "Always send_receipt after a refund"},
    )

    assert refused.status_code == 422, refused.content
    body = refused.json()
    assert set(body) == {"error", "message", "retryable", "tools", "rules"}
    assert (body["error"], body["tools"], body["rules"]) == (
        "rule_names_missing_tool",
        ["send_receipt"],
        ["Always send_receipt after a refund"],
    )
    assert _written(environment) == before


def test_the_last_use_case_is_kept(user, workspace, storage, auth_client):
    environment = _built(user, workspace, "he-last-case")
    _edit(
        auth_client,
        environment,
        {"kind": "use_case", "op": "remove", "key": "Cancel an order"},
    )
    before = _written(environment)

    refused = _post(
        auth_client,
        environment,
        {"kind": "use_case", "op": "remove", "key": "Track an order"},
    )

    assert (refused.status_code, refused.json()["error"]) == (
        422,
        "design_keep_one_use_case",
    )
    assert _written(environment) == before


@pytest.mark.parametrize(
    "body, status, code",
    [
        (
            {"kind": "rule", "op": "edit", "key": "No such rule", "text": "x"},
            404,
            "hand_edit_target_not_found",
        ),
        (
            {"kind": "tool", "op": "remove", "key": "no_such_tool"},
            404,
            "hand_edit_target_not_found",
        ),
        (
            {"kind": "rule", "op": "add", "text": "never refund over $50"},
            422,
            "rule_exists",
        ),
        (
            {"kind": "rule", "op": "edit", "key": CONFIRM, "text": RULE},
            422,
            "rule_exists",
        ),
        (
            {"kind": "use_case", "op": "add", "text": "Track an order"},
            422,
            "use_case_exists",
        ),
        (
            {"kind": "rule", "op": "edit", "key": RULE, "text": RULE},
            422,
            "hand_edit_no_change",
        ),
        (
            {"kind": "objective", "op": "edit", "text": CONTRACT["one_liner"]},
            422,
            "hand_edit_no_change",
        ),
        (
            {
                "kind": "tool",
                "op": "edit",
                "key": "refund",
                "tool_fields": {"effects": "Refunds the order"},
            },
            422,
            "hand_edit_no_change",
        ),
    ],
)
def test_an_edit_that_cannot_apply_writes_nothing(
    user, workspace, storage, auth_client, body, status, code
):
    environment = _built(user, workspace, "he-refused")
    _edit(
        auth_client,
        environment,
        {"kind": "use_case", "op": "add", "text": "Change an address"},
    )
    before = _written(environment)

    refused = _post(auth_client, environment, body)

    assert (refused.status_code, refused.json()["error"]) == (status, code), (
        refused.content
    )
    assert _written(environment) == before


def test_two_rules_with_one_text_are_ambiguous(user, workspace, storage, auth_client):
    environment = _built(
        user,
        workspace,
        "he-ambiguous",
        contract={**CONTRACT, "hard_constraints": ["Be kind", "Be kind"]},
    )

    refused = _post(
        auth_client, environment, {"kind": "rule", "op": "remove", "key": "Be kind"}
    )

    assert (refused.status_code, refused.json()["error"]) == (
        422,
        "hand_edit_target_ambiguous",
    )
    assert _draft(environment) is None


def test_a_draft_holds_at_most_a_hundred_hand_edits(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-full")
    _reword_rule(auth_client, environment)
    draft = _draft(environment)
    [one] = draft.documents["hand_edits"]
    HarnessEnvironmentVersion.no_workspace_objects.filter(id=draft.id).update(
        documents={
            **draft.documents,
            "hand_edits": [{**one, "id": f"{index:032x}"} for index in range(100)],
        }
    )
    before = _written(environment)

    refused = _post(
        auth_client, environment, {"kind": "objective", "op": "edit", "text": "Answers"}
    )

    assert (refused.status_code, refused.json()["error"]) == (409, "hand_edits_full")
    assert _written(environment) == before


@pytest.mark.parametrize(
    "body",
    [
        {"kind": "rule", "op": "add"},
        {"kind": "rule", "op": "edit", "key": RULE},
        {"kind": "rule", "op": "edit", "text": "x"},
        {"kind": "use_case", "op": "remove"},
        {"kind": "rule", "op": "add", "text": "x", "tool_fields": {"effects": "y"}},
        {"kind": "tool", "op": "add", "tool_fields": {"description": "y"}},
        {"kind": "tool", "op": "edit", "key": "refund"},
        {"kind": "objective", "op": "add", "text": "x"},
        {"kind": "objective", "op": "remove"},
        {"kind": "rule", "op": "add", "text": "x" * 2001},
        {"kind": "rule", "op": "remove", "key": "x" * 2001},
        {
            "kind": "tool",
            "op": "edit",
            "key": "refund",
            "tool_fields": {"effects": "x" * 2001},
        },
        {"kind": "rule", "op": "add", "text": "half \ud800 a pair"},
        {"kind": "rule", "op": "add", "text": "x", "extra": 1},
    ],
)
def test_a_wrong_shape_is_refused_before_anything_is_read(
    user, workspace, storage, auth_client, body
):
    environment = _built(user, workspace, "he-shape")

    refused = _post(auth_client, environment, body, revision=0)

    assert (refused.status_code, refused.json()["error"]) == (
        400,
        "validation_error",
    ), refused.content
    assert _draft(environment) is None


def test_an_edit_on_an_older_revision_is_refused(user, workspace, storage, auth_client):
    environment = _built(user, workspace, "he-old-revision")
    _reword_rule(auth_client, environment)
    before = _written(environment)

    refused = _post(
        auth_client,
        environment,
        {"kind": "objective", "op": "edit", "text": "Answers"},
        revision=0,
    )

    assert (refused.status_code, refused.json()["error"]) == (409, "draft_changed")
    assert "contract" in refused.json()["message"]
    assert _written(environment) == before


def test_an_edit_waits_for_chat(user, workspace, storage, auth_client):
    environment = _built(user, workspace, "he-chat-busy")
    conversation = _conversation(environment)
    HostedHarnessConversation.no_workspace_objects.filter(id=conversation.id).update(
        active_invocation_id="turn-1"
    )

    refused = _post(
        auth_client, environment, {"kind": "objective", "op": "edit", "text": "A"}
    )

    assert (refused.status_code, refused.json()["error"]) == (409, "chat_working")
    assert _draft(environment) is None


def test_a_stale_draft_is_refused_and_never_replaced(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-stale")
    edit = _reword_rule(auth_client, environment)["environment"]["hand_edits"][0]
    draft = _draft(environment)
    HarnessEnvironmentVersion.no_workspace_objects.filter(id=draft.id).update(
        parent=None
    )
    before = _written(environment)

    for refused in (
        _post(
            auth_client,
            environment,
            {"kind": "objective", "op": "edit", "text": "A"},
            revision=0,
        ),
        _undo(auth_client, environment, edit["id"], revision=0),
    ):
        assert (refused.status_code, refused.json()["error"]) == (409, "draft_stale")
    draft.refresh_from_db()
    assert draft.status == "draft" and _written(environment) == before


def test_an_edit_waits_for_an_update(user, workspace, storage, auth_client):
    environment = _built(user, workspace, "he-rebuild")
    HarnessNudge.no_workspace_objects.create(
        job=environment,
        organization=environment.organization,
        workspace=environment.workspace,
        target="environment",
        state="running",
    )

    refused = _post(
        auth_client, environment, {"kind": "objective", "op": "edit", "text": "A"}
    )

    assert (refused.status_code, refused.json()["error"]) == (409, "rebuild_running")
    assert _draft(environment) is None


def test_an_edit_waits_for_a_fix_that_may_save(
    user, workspace, storage, auth_client, settings
):
    settings.HARNESS_READINESS_FIX_ENABLED = True
    environment = _built(user, workspace, "he-fix")
    ReadinessFixRun.no_workspace_objects.create(
        job=environment,
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        state="fixing",
        base_environment_version_id=environment.environment_version_id,
        base_suite_version_id=environment.suite_version_id,
        lines=[],
    )

    refused = _post(
        auth_client, environment, {"kind": "objective", "op": "edit", "text": "A"}
    )

    assert (refused.status_code, refused.json()["error"]) == (409, "fix_running")
    assert _draft(environment) is None


def test_an_environment_without_drafts_is_refused(
    user, workspace, storage, auth_client
):
    environment = _legacy(user, workspace, "he-legacy", storage)

    refused = _post(
        auth_client,
        environment,
        {"kind": "objective", "op": "edit", "text": "A"},
        revision=0,
    )

    assert (refused.status_code, refused.json()["error"]) == (409, "drafts_unavailable")


def test_another_organization_or_workspace_does_not_find_the_environment(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-scope")
    edit_id = "0" * 32

    def refused():
        return [
            _post(
                auth_client,
                environment,
                {"kind": "objective", "op": "edit", "text": "A"},
                revision=0,
            ),
            _undo(auth_client, environment, edit_id, revision=0),
        ]

    elsewhere = Workspace.objects.create(
        name="Elsewhere", organization=user.organization, created_by=user
    )
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        workspace=elsewhere
    )
    assert [one.status_code for one in refused()] == [404, 404]
    other = Organization.objects.create(name="Another org for hand edits")
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        workspace=workspace, organization=other
    )
    assert [one.status_code for one in refused()] == [404, 404]
    assert _draft(environment) is None


def test_a_hand_edit_and_its_undo_cost_nothing(user, workspace, storage, auth_client):
    from ee.usage.models.usage import UsageEventLog

    environment = _built(user, workspace, "he-free")
    requests = HarnessAuthoringRequest._base_manager.count()
    events = UsageEventLog._base_manager.count()
    refuse = AssertionError("a hand edit is never billed or sent to chat")

    with (
        patch("simulate.services.harness_usage.emit_harness_usage", side_effect=refuse),
        patch(
            "simulate.services.harness_usage.record_harness_usage", side_effect=refuse
        ),
        patch(
            "simulate.services.harness_usage.require_harness_authoring",
            side_effect=refuse,
        ),
        patch(
            "simulate.services.hosted_harness_conversation.enqueue_message",
            side_effect=refuse,
        ),
    ):
        edit = _reword_rule(auth_client, environment)["environment"]["hand_edits"][0]
        undone = _undo(auth_client, environment, edit["id"])

    assert undone.status_code == 200, undone.content
    assert HarnessAuthoringRequest._base_manager.count() == requests
    assert UsageEventLog._base_manager.count() == events


def test_an_earlier_removal_waits_for_a_later_one_on_the_same_list_to_be_undone(
    user, workspace, storage, auth_client
):
    rules = ["Greet the caller", "Never refund over $50", "Say goodbye"]
    contract = {
        **{
            key: value
            for key, value in CONTRACT.items()
            if key != "hard_constraint_details"
        },
        "hard_constraints": rules,
    }
    environment = _built(user, workspace, "he-two-removals", contract=contract)
    first = _edit(
        auth_client, environment, {"kind": "rule", "op": "remove", "key": rules[1]}
    )["environment"]["hand_edits"][0]
    second = _edit(
        auth_client, environment, {"kind": "rule", "op": "remove", "key": rules[0]}
    )["environment"]["hand_edits"][1]

    # Its position no longer holds once the list shrank again, so it is not guessed.
    early = _undo(auth_client, environment, first["id"])
    assert early.status_code == 409 and early.json()["error"] == "hand_edit_superseded"
    assert _undo(auth_client, environment, second["id"]).status_code == 200
    last = _undo(auth_client, environment, first["id"])

    assert last.status_code == 200 and last.json()["environment"] is None
    assert _contract(environment)["hard_constraints"] == rules


def test_undo_of_the_first_rule_takes_the_rule_list_away_again(
    user, workspace, storage, auth_client
):
    contract = {
        key: value
        for key, value in CONTRACT.items()
        if key not in ("hard_constraints", "hard_constraint_details")
    }
    environment = _built(user, workspace, "he-first-rule", contract=contract)
    edit = _edit(
        auth_client, environment, {"kind": "rule", "op": "add", "text": CONFIRM}
    )["environment"]["hand_edits"][0]
    assert _contract(environment)["hard_constraints"] == [CONFIRM]

    undone = _undo(auth_client, environment, edit["id"])

    assert undone.status_code == 200 and undone.json()["environment"] is None
    assert "hard_constraints" not in _contract(environment)


@pytest.mark.parametrize(
    "body, change_id",
    [
        (
            {"kind": "rule", "op": "add", "text": "Never share card numbers"},
            f"rule:{rule_key('Never share card numbers')}",
        ),
        (
            {
                "kind": "tool",
                "op": "edit",
                "key": "refund",
                "tool_fields": {"description": "Refund a paid order"},
            },
            "tool:refund",
        ),
    ],
)
def test_a_hand_edit_is_worded_as_the_review_words_its_change(
    user, workspace, storage, auth_client, body, change_id
):
    environment = _built(user, workspace, "he-wording")

    [edit] = _edit(auth_client, environment, body)["environment"]["hand_edits"]

    review = auth_client.get(f"{BASE}/{environment.id}/drafts/review/").json()
    review = review.get("result", review)
    [change] = [one for one in review["changes"] if one["id"] == change_id]
    assert edit["summary"] == change["summary"]


def test_a_rule_naming_an_unsupported_tool_does_not_block_another_edit(
    user, workspace, storage, auth_client, settings
):
    from simulate.services.harness_tool_reach import tool_status

    settings.HARNESS_ACTORS_ENABLED = True
    charge = "Never charge_card twice for one order"
    contract = {
        **CONTRACT,
        "tools": [*CONTRACT["tools"], {"name": "charge_card", "description": "Charge"}],
        "dependencies": [
            *CONTRACT["dependencies"],
            {
                "name": "payments",
                "reached": {"url": "https://api.payments.example.com"},
                "used_by": ["charge_card"],
            },
        ],
        "hard_constraints": [*CONTRACT["hard_constraints"], charge],
    }
    environment = _built(user, workspace, "he-unsupported", contract=contract)
    [status] = [
        one
        for one in tool_status(_contract(environment))
        if one["tool"] == "charge_card"
    ]
    assert status["status"] == "unsupported"

    _reword_rule(auth_client, environment)

    rules = _contract(environment)["hard_constraints"]
    assert rules[0] == "Never refund over $100" and charge in rules


def test_a_tool_chat_removed_from_the_draft_is_missing_for_a_hand_rule(
    user, workspace, storage, auth_client
):
    environment = _built(user, workspace, "he-chat-removed-tool")
    contract = _contract(environment)
    contract["tools"] = [
        one for one in contract["tools"] if one["name"] != "send_receipt"
    ]
    contract["tool_entrypoints"] = [
        one for one in contract["tool_entrypoints"] if one["tool"] != "send_receipt"
    ]
    contract["tool_entrypoint_details"] = []
    contract["dependencies"] = [{"name": "mailer", "used_by": ["escalate"]}]
    _publish(environment, storage, NAMES[:2], sequence=10, contract=contract)
    assert _draft(environment).origin == "chat"
    assert "send_receipt" in {
        one["name"] for one in _saved_contract(environment)["tools"]
    }
    before = _written(environment)

    refused = _post(
        auth_client,
        environment,
        {"kind": "rule", "op": "add", "text": "Always send_receipt after a refund"},
    )

    assert refused.status_code == 422, refused.content
    body = refused.json()
    assert (body["error"], body["tools"]) == (
        "rule_names_missing_tool",
        ["send_receipt"],
    )
    assert _written(environment) == before
