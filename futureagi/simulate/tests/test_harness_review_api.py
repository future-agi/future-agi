"""The review of a draft: every change listed item by item, decided one by one, before Save."""

import pytest

from simulate.tests.test_harness_actors import BASE, MANAGER
from simulate.tests.test_harness_versioning_api import _versioned
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)

pytestmark = pytest.mark.django_db


def _add(auth_client, environment, actor, revision=None):
    """Add an actor, confirming any action it shares: these tests are about the review, not permission conflicts."""
    return auth_client.post(
        f"{BASE}/{environment.id}/actors/",
        {
            "actor": actor,
            "share_actions": list(actor.get("permitted_actions") or []),
            **({"expected_revision": revision} if revision is not None else {}),
        },
        format="json",
    )


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


def _with_world(user, workspace, key, storage):
    """A versioned environment whose world has the CRM actions an actor can be given."""
    from simulate.services.harness_versioning.versions import record_authoring
    from simulate.tests.test_harness_actors import CRM_CONTRACT, NAMES
    from simulate.tests.test_harness_versioning_record import _authoring

    environment = _versioned(user, workspace, key, storage)
    record_authoring(
        environment,
        _authoring(names=NAMES[:1], contract=CRM_CONTRACT),
        origin="manual",
        user=user,
    )
    environment.refresh_from_db()
    return environment


def _review(auth_client, environment):
    response = auth_client.get(f"{BASE}/{environment.id}/drafts/review/")
    assert response.status_code == 200, response.content
    return response.json().get("result", response.json())


def _decide(auth_client, environment, decisions, revisions):
    return auth_client.post(
        f"{BASE}/{environment.id}/drafts/review/decisions/",
        {"expected_revisions": revisions, "decisions": decisions},
        format="json",
    )


def test_an_added_actor_is_one_change_decided_once_and_undecided_again_when_it_changes(
    user, workspace, storage, auth_client
):
    environment = _with_world(user, workspace, "review-actor", storage)
    added = _add(auth_client, environment, MANAGER, revision=0)
    assert added.status_code == 200, added.content

    review = _review(auth_client, environment)
    [change] = [one for one in review["changes"] if one["kind"] == "actor"]
    assert (change["id"], change["action"], change["decision"]) == (
        "actor:manager",
        "added",
        None,
    )
    assert change["summary"] == "Add actor manager" and not review["can_save"]
    # No scenario includes the new actor yet, and it needs nothing else in the draft.
    assert (change["affects"], change["depends_on"]) == ([], [])
    # Who made the change, through what, at which draft revision.
    [source] = change["sources"]
    assert (source["agent"], source["draft_revision"]) == (
        {"kind": "user", "user_id": str(user.id)},
        1,
    )
    assert source["origin"]
    revision = review["drafts"]["environment"]["revision"]

    decided = _decide(
        auth_client,
        environment,
        [{"id": "actor:manager", "decision": "accepted"}],
        {"environment": revision},
    )
    assert decided.status_code == 200, decided.content
    body = decided.json().get("result", decided.json())
    assert (
        next(one for one in body["changes"] if one["id"] == "actor:manager")["decision"]
        == "accepted"
    )
    assert body["review_digest"] != review["review_digest"]

    # Another write to the draft keeps decisions on items it did not touch.
    second = _add(
        auth_client,
        environment,
        {**MANAGER, "id": "auditor", "name": "Sam Ortiz", "role": "reads refunds"},
        revision=revision,
    )
    assert second.status_code == 200, second.content
    kept = _review(auth_client, environment)
    assert (
        next(one for one in kept["changes"] if one["id"] == "actor:manager")["decision"]
        == "accepted"
    )
    assert (
        next(one for one in kept["changes"] if one["id"] == "actor:auditor")["decision"]
        is None
    )
    revision = kept["drafts"]["environment"]["revision"]

    # The same actor edited again is new content: the earlier decision no longer applies to it.
    edited = auth_client.put(
        f"{BASE}/{environment.id}/actors/manager/",
        {
            "actor": {
                **MANAGER,
                "goal": "Approve only discounts the quarter's budget allows",
            },
            "expected_revision": revision,
        },
        format="json",
    )
    assert edited.status_code == 200, edited.content
    again = _review(auth_client, environment)
    manager = next(one for one in again["changes"] if one["id"] == "actor:manager")
    assert manager["decision"] is None
    # Each write that moved the item adds a source, latest first; the auditor write did not touch it.
    assert [one["draft_revision"] for one in manager["sources"]] == [3, 1]


def test_an_added_sub_actor_is_an_actor_change_and_its_rejection_is_flagged(
    user, workspace, storage, auth_client
):
    environment = _with_world(user, workspace, "review-sub-actor", storage)
    colleague = {
        "id": "colleague",
        "name": "Jordan Taylor",
        "role": "the caller's colleague",
        "side": "caller",
        "channel": "audio_mix",
    }
    added = _add(auth_client, environment, colleague, revision=0)
    assert added.status_code == 200, added.content

    review = _review(auth_client, environment)
    assert [(one["id"], one["action"]) for one in review["changes"]] == [
        ("actor:colleague", "added")
    ]
    [change] = review["changes"]
    assert change["patch"][0]["value"]["name"] == "Jordan Taylor"

    decided = _decide(
        auth_client,
        environment,
        [{"id": "actor:colleague", "decision": "rejected"}],
        {"environment": review["drafts"]["environment"]["revision"]},
    )
    assert decided.status_code == 200, decided.content
    listed = auth_client.get(f"{BASE}/{environment.id}/actors/").json()
    listed = listed.get("result", listed)
    assert {one["id"]: one["review_decision"] for one in listed["actors"]} == {
        "colleague": "rejected"
    }


def test_a_decision_on_a_draft_that_moved_or_on_an_unknown_change_is_refused(
    user, workspace, storage, auth_client
):
    environment = _with_world(user, workspace, "review-refusals", storage)
    added = _add(auth_client, environment, MANAGER, revision=0)
    assert added.status_code == 200, added.content
    revision = _review(auth_client, environment)["drafts"]["environment"]["revision"]

    stale = _decide(
        auth_client,
        environment,
        [{"remaining": True, "decision": "accepted"}],
        {"environment": revision + 1},
    )
    assert stale.status_code == 409 and stale.json()["error"] == "draft_changed"
    unknown = _decide(
        auth_client,
        environment,
        [{"id": "tool:nope", "decision": "rejected"}],
        {"environment": revision},
    )
    assert unknown.status_code == 404 and unknown.json()["error"] == "change_not_found"
    wrong = _decide(
        auth_client,
        environment,
        [{"id": "actor:manager", "decision": "maybe"}],
        {"environment": revision},
    )
    assert wrong.status_code == 400

    # Every remaining change at once, which is how "accept all remaining" works.
    everything = _decide(
        auth_client,
        environment,
        [{"remaining": True, "decision": "accepted"}],
        {"environment": revision},
    )
    body = everything.json().get("result", everything.json())
    assert body["counts"]["undecided"] == 0 and body["can_save"]


def test_accepting_every_remaining_change_decides_a_removed_one_too(
    user, workspace, storage, auth_client
):
    import json

    from simulate.services.harness_versioning.versions import record_authoring
    from simulate.tests.test_harness_actors import CRM_CONTRACT, NAMES
    from simulate.tests.test_harness_versioning_record import _authoring

    environment = _versioned(user, workspace, "review-remove-remaining", storage)
    record_authoring(
        environment,
        _authoring(
            names=NAMES[:1],
            contract=CRM_CONTRACT,
            **{"actors.json": json.dumps({"actors": [MANAGER]})},
        ),
        origin="manual",
        user=user,
    )
    environment.refresh_from_db()
    removed = auth_client.delete(f"{BASE}/{environment.id}/actors/manager/")
    assert removed.status_code == 200, removed.content
    review = _review(auth_client, environment)
    assert [(one["id"], one["action"]) for one in review["changes"]] == [
        ("actor:manager", "removed")
    ]

    decided = _decide(
        auth_client,
        environment,
        [{"remaining": True, "decision": "accepted"}],
        {"environment": review["drafts"]["environment"]["revision"]},
    )
    body = decided.json().get("result", decided.json())
    assert [one["decision"] for one in body["changes"]] == ["accepted"]
    assert body["counts"]["undecided"] == 0 and body["can_save"]


def test_with_no_draft_the_review_is_empty_and_deciding_is_refused(
    user, workspace, storage, auth_client
):
    environment = _versioned(user, workspace, "review-empty", storage)
    review = _review(auth_client, environment)
    assert (review["changes"], review["can_save"]) == ([], False)
    refused = _decide(
        auth_client, environment, [{"remaining": True, "decision": "accepted"}], {}
    )
    assert refused.status_code == 404 and refused.json()["error"] == "draft_not_found"


AUDITOR = {**MANAGER, "id": "auditor", "name": "Sam Ortiz", "role": "reads refunds"}


@pytest.mark.parametrize(
    "selector",
    [
        {},
        {"remaining": False},
        {"id": "actor:manager", "kind": "actor"},
        {"kind": "actor", "remaining": True},
    ],
)
def test_a_decision_must_name_exactly_one_change_kind_or_the_remaining_ones(
    user, workspace, storage, auth_client, selector
):
    environment = _with_world(user, workspace, "review-one-selector", storage)
    assert _add(auth_client, environment, MANAGER, revision=0).status_code == 200
    review = _review(auth_client, environment)

    decided = _decide(
        auth_client,
        environment,
        [{**selector, "decision": "rejected"}],
        {"environment": review["drafts"]["environment"]["revision"]},
    )
    assert decided.status_code == 400, decided.content
    assert decided.json()["error"] == "decision_selector_invalid"
    assert [
        one["decision"] for one in _review(auth_client, environment)["changes"]
    ] == [None]


def _with_many_changes(user, workspace, key, storage):
    """A versioned environment with open drafts on both environment (rules + tool) and suite (5 added scenarios)."""
    from simulate.services.harness_versioning.drafts import record_draft
    from simulate.tests.test_harness_actors import CRM_CONTRACT, NAMES
    from simulate.tests.test_harness_versioning_record import _authoring

    environment = _with_world(user, workspace, key, storage)
    contract = {
        **CRM_CONTRACT,
        "tools": [
            *CRM_CONTRACT.get("tools", []),
            {"name": "escalate_ticket", "description": "Escalate a refund ticket"},
        ],
        "hard_constraints": [
            "Refunds above $50 need manager approval",
            "Verify order ownership before refunding",
            "Log every approved refund to the audit trail",
        ],
    }
    extra_scenarios = [f"extra_scenario_{i}" for i in range(1, 6)]
    record_draft(
        environment,
        _authoring(names=[*NAMES[:1], *extra_scenarios], contract=contract),
        origin="chat",
        user=user,
    )
    environment.refresh_from_db()
    return environment


def test_reviewing_reads_each_stored_version_once(
    user, workspace, storage, auth_client, monkeypatch
):
    from collections import Counter

    from simulate.services.harness_versioning import archives

    environment = _with_many_changes(user, workspace, "review-read-once", storage)
    real_get = archives.get_archive
    keys: list[str] = []

    def counting_get(key):
        keys.append(key)
        return real_get(key)

    monkeypatch.setattr(archives, "get_archive", counting_get)

    review = _review(auth_client, environment)
    assert review["counts"]["total"] >= 8
    assert keys and max(Counter(keys).values()) == 1

    keys.clear()
    revisions = {piece: draft["revision"] for piece, draft in review["drafts"].items()}
    decided = _decide(
        auth_client,
        environment,
        [{"remaining": True, "decision": "accepted"}],
        revisions,
    )
    assert decided.status_code == 200, decided.content
    assert keys and max(Counter(keys).values()) == 1


def test_deciding_reads_storage_before_locking_the_drafts(
    user, workspace, storage, auth_client, monkeypatch
):
    from simulate.services.harness_versioning import archives
    from simulate.services.harness_versioning import review as review_service

    environment = _with_many_changes(
        user, workspace, "review-read-before-lock", storage
    )
    current = _review(auth_client, environment)
    revisions = {piece: draft["revision"] for piece, draft in current["drafts"].items()}

    events: list[str] = []
    real_get = archives.get_archive
    real_open = review_service.open_draft

    def tracked_get(key):
        events.append("read")
        return real_get(key)

    def tracked_open(env, piece, *, lock=False):
        if lock:
            events.append("lock")
        return real_open(env, piece, lock=lock)

    monkeypatch.setattr(archives, "get_archive", tracked_get)
    monkeypatch.setattr(review_service, "open_draft", tracked_open)

    decided = _decide(
        auth_client,
        environment,
        [{"remaining": True, "decision": "accepted"}],
        revisions,
    )
    assert decided.status_code == 200, decided.content
    assert "read" in events and "lock" in events
    first_lock = events.index("lock")
    assert "read" not in events[first_lock:]


def test_accepting_every_remaining_change_twice_changes_nothing_the_second_time(
    user, workspace, storage, auth_client
):
    from simulate.services.harness_versioning.draft_pieces import (
        DRAFT_PIECES,
        open_draft,
    )

    environment = _with_many_changes(user, workspace, "review-idempotent", storage)
    current = _review(auth_client, environment)
    revisions = {piece: draft["revision"] for piece, draft in current["drafts"].items()}

    first = _decide(
        auth_client,
        environment,
        [{"remaining": True, "decision": "accepted"}],
        revisions,
    )
    assert first.status_code == 200, first.content
    first_body = first.json().get("result", first.json())
    first_docs = {
        piece: (open_draft(environment, piece).documents or {}).get("review")
        for piece in DRAFT_PIECES
    }

    second = _decide(
        auth_client,
        environment,
        [{"remaining": True, "decision": "accepted"}],
        revisions,
    )
    assert second.status_code == 200, second.content
    second_body = second.json().get("result", second.json())
    second_docs = {
        piece: (open_draft(environment, piece).documents or {}).get("review")
        for piece in DRAFT_PIECES
    }

    assert second_body["counts"] == first_body["counts"]
    assert second_body["counts"]["undecided"] == 0
    assert second_body["review_digest"] == first_body["review_digest"]
    assert second_docs == first_docs


def test_a_draft_edited_while_its_changes_were_read_is_refused_and_nothing_is_decided(
    user, workspace, storage, auth_client, monkeypatch
):
    from simulate.models import HarnessSuiteVersion
    from simulate.models.harness_versioning import DiscardReason, VersionStatus
    from simulate.services.harness_versioning import archives
    from simulate.services.harness_versioning.draft_pieces import (
        DRAFT_PIECES,
        open_draft,
    )

    # Case 1: draft revision bumps while storage is being read unlocked.
    environment = _with_many_changes(user, workspace, "review-race-bump", storage)
    current = _review(auth_client, environment)
    revisions = {piece: draft["revision"] for piece, draft in current["drafts"].items()}
    real_get = archives.get_archive
    bumped = False

    def read_then_bump(key):
        nonlocal bumped
        body = real_get(key)
        if not bumped:
            bumped = True
            suite_draft = open_draft(environment, "suite")
            suite_draft.revision += 1
            suite_draft.save(update_fields=["revision", "updated_at"])
        return body

    monkeypatch.setattr(archives, "get_archive", read_then_bump)
    refused = _decide(
        auth_client,
        environment,
        [{"remaining": True, "decision": "accepted"}],
        revisions,
    )
    assert refused.status_code == 409, refused.content
    assert refused.json()["error"] == "draft_changed"
    for piece in DRAFT_PIECES:
        assert not ((open_draft(environment, piece).documents or {}).get("review"))

    # Case 2: draft is replaced by a new row with the same revision number (different id).
    monkeypatch.setattr(archives, "get_archive", real_get)
    environment2 = _with_many_changes(user, workspace, "review-race-replace", storage)
    current2 = _review(auth_client, environment2)
    revisions2 = {
        piece: draft["revision"] for piece, draft in current2["drafts"].items()
    }
    replaced = False

    def read_then_replace(key):
        nonlocal replaced
        body = real_get(key)
        if not replaced:
            replaced = True
            old = open_draft(environment2, "suite")
            old_revision = old.revision
            old.status = VersionStatus.DISCARDED
            old.discard_reason = DiscardReason.USER
            old.save(update_fields=["status", "discard_reason", "updated_at"])
            HarnessSuiteVersion.no_workspace_objects.create(
                job=environment2,
                organization_id=old.organization_id,
                workspace_id=old.workspace_id,
                status=VersionStatus.DRAFT,
                parent=old.parent,
                origin=old.origin,
                revision=old_revision,
                archive_object_key=old.archive_object_key,
                archive_sha256=old.archive_sha256,
                archive_size=old.archive_size,
                hash=old.hash,
                hash_kind=old.hash_kind,
                documents=dict(old.documents or {}),
                summary=old.summary,
                diff=old.diff,
                scenario_count=old.scenario_count,
                created_by=user,
                last_edited_by=user,
            )
        return body

    monkeypatch.setattr(archives, "get_archive", read_then_replace)
    refused2 = _decide(
        auth_client,
        environment2,
        [{"remaining": True, "decision": "accepted"}],
        revisions2,
    )
    assert refused2.status_code == 409, refused2.content
    assert refused2.json()["error"] == "draft_changed"
    for piece in DRAFT_PIECES:
        assert not ((open_draft(environment2, piece).documents or {}).get("review"))


def test_actors_added_beside_empty_saved_limits_are_reviewed_one_by_one(
    user, workspace, storage, auth_client
):
    import json

    from simulate.services.harness_actor_rules import ACTORS_FILE, actor_rules
    from simulate.services.harness_versioning.versions import record_authoring
    from simulate.tests.test_harness_actors import CRM_CONTRACT, NAMES
    from simulate.tests.test_harness_versioning_record import _authoring

    # A build saves `limits: {}` and `unresolved: []`; the actors writer leaves empty ones out.
    saved = {
        "schema": actor_rules({})["formats"][ACTORS_FILE],
        "actors": [],
        "limits": {},
        "unresolved": [],
    }
    environment = _versioned(user, workspace, "review-empty-limits", storage)
    record_authoring(
        environment,
        _authoring(
            names=NAMES[:1],
            contract=CRM_CONTRACT,
            **{ACTORS_FILE: json.dumps(saved)},
        ),
        origin="manual",
        user=user,
    )
    environment.refresh_from_db()
    for actor in (MANAGER, AUDITOR):
        added = _add(auth_client, environment, actor)
        assert added.status_code == 200, added.content

    changes = [
        one
        for one in _review(auth_client, environment)["changes"]
        if one["kind"] == "actor" or one["key"] == ACTORS_FILE
    ]
    assert [(one["id"], one["action"], one["summary"]) for one in changes] == [
        ("actor:auditor", "added", "Add actor auditor"),
        ("actor:manager", "added", "Add actor manager"),
    ]
    assert changes[1]["patch"][0]["value"]["name"] == MANAGER["name"]


def test_healing_the_suite_index_keeps_every_decision(
    user, workspace, storage, auth_client
):
    import json

    from django.db import transaction

    from simulate.services.harness_versioning import archives
    from simulate.services.harness_versioning import review as review_service
    from simulate.services.harness_versioning.draft_pieces import open_draft

    environment = _with_many_changes(user, workspace, "review-heal-index", storage)
    # Lag the stored suite archive's scenarios.json behind one scenario's own file.
    suite_draft = open_draft(environment, "suite")
    files = archives.read_archive(archives.get_archive(suite_draft.archive_object_key))
    index_entries = json.loads(files["scenarios.json"])
    target = index_entries[0]
    folder = f"scenarios/{target['name']}/scenario.json"
    doc = json.loads(files[folder])
    doc["instruction"] = "updated in scenario file before index caught up"
    files[folder] = json.dumps(doc).encode()
    lagged_body = archives.pack_archive(files)
    lagged_key = archives.suite_key(
        environment.organization_id, environment.id, lagged_body
    )
    archives.put_archive(lagged_key, lagged_body)
    suite_draft.archive_object_key = lagged_key
    suite_draft.archive_sha256 = archives.sha256_hex(lagged_body)
    suite_draft.archive_size = len(lagged_body)
    suite_draft.save(
        update_fields=[
            "archive_object_key",
            "archive_sha256",
            "archive_size",
            "updated_at",
        ]
    )

    before = _review(auth_client, environment)
    revisions = {piece: draft["revision"] for piece, draft in before["drafts"].items()}
    decided = _decide(
        auth_client,
        environment,
        [{"remaining": True, "decision": "accepted"}],
        revisions,
    )
    assert decided.status_code == 200, decided.content
    decided_body = decided.json().get("result", decided.json())
    assert decided_body["counts"]["undecided"] == 0

    with transaction.atomic():
        review_service.heal_suite_index(environment)

    after = _review(auth_client, environment)
    assert after["counts"] == decided_body["counts"]
    assert after["counts"]["undecided"] == 0


@pytest.mark.django_db(transaction=True)
def test_a_draft_locked_elsewhere_is_refused_as_busy(
    user, workspace, storage, auth_client, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import connection, connections, transaction

    from simulate.models import HarnessEnvironmentVersion
    from simulate.services.harness_versioning import review as review_service
    from simulate.services.harness_versioning.draft_pieces import open_draft

    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL lock_timeout")

    environment = _with_many_changes(user, workspace, "review-lock-busy", storage)
    current = _review(auth_client, environment)
    revisions = {piece: draft["revision"] for piece, draft in current["drafts"].items()}
    env_draft = open_draft(environment, "environment")
    assert env_draft is not None

    monkeypatch.setattr(review_service, "DECISION_LOCK_TIMEOUT_MS", 100)
    locked = Event()
    release = Event()

    def hold_lock():
        try:
            with transaction.atomic():
                HarnessEnvironmentVersion.no_workspace_objects.select_for_update().get(
                    pk=env_draft.pk
                )
                locked.set()
                release.wait(timeout=10)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        holder = executor.submit(hold_lock)
        assert locked.wait(timeout=5)
        try:
            response = _decide(
                auth_client,
                environment,
                [{"remaining": True, "decision": "accepted"}],
                revisions,
            )
        finally:
            release.set()
            holder.result(timeout=5)

    assert response.status_code == 409, response.content
    assert response.json()["error"] == "draft_busy"


def test_storage_unreachable_is_a_typed_503(
    user, workspace, storage, auth_client, monkeypatch
):
    from urllib3.exceptions import ReadTimeoutError

    from simulate.services.harness_versioning import archives

    environment = _with_many_changes(user, workspace, "review-storage-503", storage)

    def timed_out(_key):
        raise ReadTimeoutError(None, "x", "timed out")

    monkeypatch.setattr(archives, "get_archive", timed_out)

    response = auth_client.get(f"{BASE}/{environment.id}/drafts/review/")
    assert response.status_code == 503, response.content
    assert response.json()["error"] == "version_storage_unavailable"


def test_a_non_lock_database_error_is_not_masked_as_draft_busy(
    user, workspace, storage, auth_client, monkeypatch
):
    from django.db import OperationalError

    from simulate.services.harness_versioning import review as review_service

    environment = _with_many_changes(user, workspace, "review-non-lock-db-err", storage)
    current = _review(auth_client, environment)
    revisions = {piece: draft["revision"] for piece, draft in current["drafts"].items()}
    real_open = review_service.open_draft

    def fail_on_lock(env, piece, *, lock=False):
        if lock:
            raise OperationalError("connection lost") from RuntimeError(
                "connection lost"
            )
        return real_open(env, piece, lock=lock)

    monkeypatch.setattr(review_service, "open_draft", fail_on_lock)

    with pytest.raises(OperationalError, match="connection lost"):
        review_service.record_decisions(
            environment,
            [{"remaining": True, "decision": "accepted"}],
            expected_revisions=revisions,
            user=user,
        )
