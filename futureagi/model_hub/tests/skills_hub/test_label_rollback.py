"""Rolling a label back goes through the ordinary label or release-request path."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection
from django.urls import include, path, resolve
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.authentication import generate_encrypted_message
from accounts.models import OrgApiKey
from accounts.models.auth_token import AuthToken
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.skills_hub import HubSkill, HubSkillLabelEvent
from model_hub.models.skills_hub_r3 import HubSkillReleaseRequest
from model_hub.models.skills_hub_v12 import HubSkillContextOperation
from model_hub.services.skills_hub.consequences import settle
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.labels import set_label
from model_hub.services.skills_hub.rollback import (
    rollback_label,
    rollback_preview,
    rollback_receipt,
)
from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db
urlpatterns = [path("model-hub/skills/", include("model_hub.urls_skills_hub"))]
BASE = "/model-hub/skills/"


@pytest.fixture
def principal(organization, workspace, user):
    return SkillPrincipal(
        SkillScope(organization.pk, workspace.pk), user.pk, None, "human"
    )


@pytest.fixture
def reviewer(organization):
    other = User.objects.create_user(
        email=f"rollback-reviewer-{uuid4()}@example.test",
        name="Reviewer",
        organization=organization,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=other,
        organization=organization,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    return other


@pytest.fixture
def moved(hub_skill, hub_actor, publish_skill, make_skill_files):
    """v1 assigned to production, then production moved to v2."""
    first = publish_skill(hub_skill, labels=["production"]).version
    second = publish_skill(
        hub_skill, files=make_skill_files(hub_skill.name, body="Second contents.")
    ).version
    set_label(skill=hub_skill, actor=hub_actor, name="production", version_number=2)
    event = HubSkillLabelEvent.objects.get(
        skill=hub_skill, label="production", from_version=1, to_version=2
    )
    return hub_skill, first, second, event


@pytest.fixture
def protected(moved):
    skill = moved[0]
    skill.protected_label_names = ["production"]
    skill.save(update_fields=["protected_label_names"])
    return moved


def revision(skill):
    return HubSkill.no_workspace_objects.get(pk=skill.pk).release_revision


def pointer(skill, label="production"):
    return skill.labels.select_related("version").get(name=label).version.number


def send(principal, hub_actor, moved, **changes):
    skill, first, _, event = moved
    args = {
        "principal": principal,
        "actor": hub_actor,
        "skill": skill,
        "label": "production",
        "event_id": event.pk,
        "expected_version": 2,
        "expected_release_revision": revision(skill),
        "expected_digest": first.digest,
    }
    args.update(changes)
    return rollback_label(**args)


def refused(code, status, call, *args, **kwargs):
    with pytest.raises(SkillsHubError) as error:
        call(*args, **kwargs)
    assert (error.value.code, error.value.status) == (code, status)
    return error.value


# --- Unprotected labels move through set_label --------------------------------


def test_unprotected_rollback_moves_the_label_back_with_a_new_event(
    principal, hub_actor, moved
):
    skill, _, _, event = moved
    before = revision(skill)
    result = send(principal, hub_actor, moved)
    assert result["path"] == "label_move"
    assert result["label"].version.number == 1
    assert pointer(skill) == 1
    rolled = HubSkillLabelEvent.objects.get(pk=result["event_id"])
    assert (rolled.from_version, rolled.to_version) == (2, 1)
    assert rolled.note == "Rolled back the move from v1 to v2."
    assert rolled.release_revision == before + 1 == revision(skill)
    assert rolled.pk != event.pk


def test_a_note_is_kept_on_the_rollback_event(principal, hub_actor, moved):
    result = send(principal, hub_actor, moved, note="  Failed requests rose.  ")
    assert HubSkillLabelEvent.objects.get(pk=result["event_id"]).note == (
        "Failed requests rose."
    )


def test_service_bounds_label_and_untrimmed_note(principal, hub_actor, moved):
    skill = moved[0]
    for version in (1, 2):
        set_label(skill=skill, actor=hub_actor, name="a", version_number=version)
    event = skill.label_events.get(label="a", from_version=1)

    def rollback(label, note):
        return send(
            principal, hub_actor, moved, label=label, event_id=event.pk, note=note
        )

    note = "n" * 500
    refused("invalid_label", 400, rollback, "", note)
    refused("payload_too_large", 413, rollback, "a", " " + note)
    assert pointer(skill, "a") == 2
    result = rollback("a", note)
    assert skill.label_events.get(pk=result["event_id"]).note == note
    assert pointer(skill, "a") == 1


@pytest.mark.parametrize(
    "change,code",
    [
        ({"expected_version": 1}, "label_conflict"),
        ({"expected_digest": "sha256:" + "0" * 64}, "candidate_changed"),
    ],
)
def test_stale_preconditions_change_nothing(principal, hub_actor, moved, change, code):
    skill = moved[0]
    events = HubSkillLabelEvent.objects.filter(skill=skill).count()
    before = revision(skill)
    refused(code, 409, send, principal, hub_actor, moved, **change)
    assert pointer(skill) == 2
    assert HubSkillLabelEvent.objects.filter(skill=skill).count() == events
    assert revision(skill) == before


def test_a_stale_release_revision_is_a_release_conflict(principal, hub_actor, moved):
    skill = moved[0]
    stale = revision(skill)
    # Another label's move advances the release revision.
    set_label(skill=skill, actor=hub_actor, name="staging", version_number=1)
    events = HubSkillLabelEvent.objects.filter(skill=skill).count()
    error = refused(
        "release_conflict",
        409,
        send,
        principal,
        hub_actor,
        moved,
        expected_release_revision=stale,
    )
    assert error.detail["release_revision"] == revision(skill)
    assert pointer(skill) == 2
    assert HubSkillLabelEvent.objects.filter(skill=skill).count() == events


def test_only_the_latest_move_can_be_rolled_back(
    principal, hub_actor, moved, publish_skill, make_skill_files
):
    skill, _, _, _ = moved
    publish_skill(skill, files=make_skill_files(skill.name, body="Third contents."))
    set_label(skill=skill, actor=hub_actor, name="production", version_number=3)
    error = refused("rollback_stale", 409, send, principal, hub_actor, moved)
    assert error.detail["current_version"] == 3
    assert pointer(skill) == 3
    refused(
        "rollback_stale",
        409,
        rollback_preview,
        principal=principal,
        skill=skill,
        label="production",
        event_id=moved[3].pk,
    )


def test_a_first_assignment_has_nothing_to_roll_back_to(principal, hub_actor, moved):
    skill = moved[0]
    first = HubSkillLabelEvent.objects.get(
        skill=skill, label="production", from_version=None
    )
    refused(
        "rollback_unavailable",
        409,
        send,
        principal,
        hub_actor,
        moved,
        event_id=first.pk,
    )


def test_an_event_of_another_label_or_skill_is_not_found(principal, hub_actor, moved):
    skill = moved[0]
    set_label(skill=skill, actor=hub_actor, name="staging", version_number=1)
    set_label(skill=skill, actor=hub_actor, name="staging", version_number=2)
    staging = HubSkillLabelEvent.objects.get(
        skill=skill, label="staging", from_version=1
    )
    for event_id in (staging.pk, uuid4()):
        refused(
            "label_event_not_found",
            404,
            send,
            principal,
            hub_actor,
            moved,
            event_id=event_id,
        )
    assert pointer(skill) == 2


def test_a_viewer_can_preview_but_not_roll_back(
    principal, hub_actor, moved, user, organization, workspace
):
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(level=Level.VIEWER)
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace
    ).update(level=Level.WORKSPACE_VIEWER)
    skill, _, _, event = moved
    preview = rollback_preview(
        principal=principal, skill=skill, label="production", event_id=event.pk
    )
    assert preview["can_rollback"] is False
    assert preview["reason"] == "permission_denied"
    refused("permission_denied", 403, send, principal, hub_actor, moved)
    assert pointer(skill) == 2


def test_preview_describes_the_move_and_its_recorded_consequence(principal, moved):
    skill, first, second, event = moved
    settle(
        event,
        "regressed",
        {
            "verdict": "worse",
            "trigger": {
                "metric": "failed_requests",
                "agents": 1,
                "before": [{"agent_key": ("project", "service", "agent"), "value": 0}],
                "after": [{"agent_key": ("project", "service", "agent"), "value": 1}],
            },
            "complete": True,
            "before_traces": 40,
            "after_traces": 40,
            "agents": 2,
            "truncated": False,
        },
        now=timezone.now(),
    )
    preview = rollback_preview(
        principal=principal, skill=skill, label="production", event_id=event.pk
    )
    assert preview["path"] == "label_move" and preview["is_protected"] is False
    assert preview["from"] == {
        "version": 2,
        "version_id": second.pk,
        "digest": second.digest,
    }
    assert preview["to"] == {
        "version": 1,
        "version_id": first.pk,
        "digest": first.digest,
    }
    assert preview["expected_version"] == 2
    assert preview["release_revision"] == revision(skill)
    assert preview["can_rollback"] is True and preview["release"] is None
    assert preview["consequence"]["outcome"] == "regressed"
    # No project, service or agent identity or per-agent value is returned.
    assert preview["consequence"]["trigger"] == {
        "metric": "failed_requests",
        "agents": 1,
    }


# --- Protected labels become release requests --------------------------------


def review(principal, protected):
    skill, _, _, event = protected
    return rollback_preview(
        principal=principal, skill=skill, label="production", event_id=event.pk
    )


def test_protected_preview_returns_the_release_packet(principal, protected):
    skill, first, _, _ = protected
    preview = review(principal, protected)
    assert preview["path"] == "release_request" and preview["is_protected"] is True
    assert preview["can_rollback"] is True
    packet = preview["release"]["packet"]
    assert packet["candidate_version_id"] == str(first.pk)
    assert packet["candidate_digest"] == first.digest
    assert packet["transition"]["label"] == "production"
    assert packet["transition"]["version"] == 1
    assert packet["transition"]["expected_version"] == 2
    assert packet["transition"]["expected_release_revision"] == revision(skill)


def test_protected_rollback_needs_a_reviewed_packet(principal, hub_actor, protected):
    skill = protected[0]
    refused(
        "release_precondition_required",
        428,
        send,
        principal,
        hub_actor,
        protected,
    )
    assert pointer(skill) == 2
    assert not HubSkillReleaseRequest.objects.exists()


def test_protected_rollback_sends_a_request_and_never_moves_the_label(
    principal, hub_actor, protected, reviewer
):
    skill = protected[0]
    events = HubSkillLabelEvent.objects.filter(skill=skill).count()
    preview = review(principal, protected)
    key = uuid4()
    reviewed = {
        "packet": preview["release"]["packet"],
        "expected_fingerprint": preview["release"]["fingerprint"],
        "recipient_ids": [reviewer.pk],
        "idempotency_key": key,
    }
    result = send(principal, hub_actor, protected, **reviewed)
    assert result["path"] == "release_request"
    assert result["request"]["status"] == "pending"
    request = HubSkillReleaseRequest.objects.get(pk=result["request"]["id"])
    assert request.skill_id == skill.pk and request.author_id == principal.user_id
    # The label waits for approval and execution through the release request.
    assert pointer(skill) == 2
    assert HubSkillLabelEvent.objects.filter(skill=skill).count() == events
    replay = send(principal, hub_actor, protected, **reviewed)
    assert replay == result
    assert HubSkillReleaseRequest.objects.count() == 1


def reviewed_send(principal, protected, reviewer, key):
    preview = review(principal, protected)
    return {
        "packet": preview["release"]["packet"],
        "expected_fingerprint": preview["release"]["fingerprint"],
        "recipient_ids": [reviewer.pk],
        "idempotency_key": key,
    }


def test_a_key_replayed_for_another_move_is_an_idempotency_conflict(
    principal, hub_actor, protected, reviewer
):
    skill = protected[0]
    reviewed = reviewed_send(principal, protected, reviewer, uuid4())
    send(principal, hub_actor, protected, **reviewed)
    first_assignment = HubSkillLabelEvent.objects.get(
        skill=skill, label="production", from_version=None
    )
    for change in (
        {"event_id": first_assignment.pk},
        {"event_id": uuid4()},
        {"expected_version": 1},
    ):
        refused(
            "idempotency_conflict",
            409,
            send,
            principal,
            hub_actor,
            protected,
            **reviewed,
            **change,
        )
    assert HubSkillReleaseRequest.objects.count() == 1


def test_an_exact_replay_returns_the_receipt_after_the_label_moved(
    principal, hub_actor, protected, reviewer, publish_skill, make_skill_files
):
    skill = protected[0]
    # The replay repeats the original body, including the revision it reviewed.
    reviewed = {
        **reviewed_send(principal, protected, reviewer, uuid4()),
        "expected_release_revision": revision(skill),
    }
    result = send(principal, hub_actor, protected, **reviewed)
    # Production moves on while the request waits (protection lifted briefly).
    skill.protected_label_names = []
    skill.save(update_fields=["protected_label_names"])
    publish_skill(skill, files=make_skill_files(skill.name, body="Third contents."))
    set_label(skill=skill, actor=hub_actor, name="production", version_number=3)
    skill.protected_label_names = ["production"]
    skill.save(update_fields=["protected_label_names"])
    assert send(principal, hub_actor, protected, **reviewed) == result
    assert HubSkillReleaseRequest.objects.count() == 1


def test_a_key_used_by_another_release_request_is_a_conflict(
    principal, hub_actor, protected, reviewer
):
    from model_hub.services.skills_hub.r3.release_requests import (
        submit_release_request,
    )

    key = uuid4()
    reviewed = reviewed_send(principal, protected, reviewer, key)
    submit_release_request(
        principal=principal,
        packet=reviewed["packet"],
        expected_fingerprint=reviewed["expected_fingerprint"],
        recipient_ids=reviewed["recipient_ids"],
        idempotency_key=key,
    )
    refused(
        "idempotency_conflict",
        409,
        send,
        principal,
        hub_actor,
        protected,
        **reviewed,
    )
    assert HubSkillReleaseRequest.objects.count() == 1


def test_an_exact_replay_returns_the_request_while_the_label_stays_unprotected(
    principal, hub_actor, protected, reviewer
):
    skill = protected[0]
    reviewed = {
        **reviewed_send(principal, protected, reviewer, uuid4()),
        "expected_release_revision": revision(skill),
    }
    result = send(principal, hub_actor, protected, **reviewed)
    events = HubSkillLabelEvent.objects.filter(skill=skill).count()
    # Protection is removed after the request was accepted, and stays off.
    skill.protected_label_names = []
    skill.save(update_fields=["protected_label_names"])
    # The review submission is recognized by its shape and answered from its
    # receipt; it is never sent down the direct-move path.
    assert send(principal, hub_actor, protected, **reviewed) == result
    assert pointer(skill) == 2
    assert HubSkillLabelEvent.objects.filter(skill=skill).count() == events
    assert HubSkillReleaseRequest.objects.count() == 1


def test_a_new_review_submission_for_an_unprotected_label_is_stale(
    principal, hub_actor, protected, reviewer
):
    skill = protected[0]
    reviewed = reviewed_send(principal, protected, reviewer, uuid4())
    skill.protected_label_names = []
    skill.save(update_fields=["protected_label_names"])
    # The preview said "send for review"; the path changed, so the operator
    # must review again. Nothing moves and no request is created.
    refused("review_stale", 409, send, principal, hub_actor, protected, **reviewed)
    assert pointer(skill) == 2
    assert not HubSkillReleaseRequest.objects.exists()


def test_an_ordinary_request_that_wins_the_lock_makes_the_rollback_a_conflict(
    principal, hub_actor, protected, reviewer, monkeypatch
):
    """Overlap: an ordinary send with the same key commits while the rollback waits.

    The stand-in lock lets that send run just before the rollback acquires the
    workspace lock, as a concurrent transaction that held it first would. Both
    receipts are read only after the lock, so the rollback sees the ordinary
    request and refuses instead of adopting it.
    """
    from model_hub.services.skills_hub import rollback as rollback_service
    from model_hub.services.skills_hub.r3 import release_requests

    key = uuid4()
    reviewed = reviewed_send(principal, protected, reviewer, key)
    real_lock = release_requests._workspace_lock
    competing = []

    def contended(locked_principal):
        if not competing:
            competing.append(
                release_requests.submit_release_request(
                    principal=principal,
                    packet=reviewed["packet"],
                    expected_fingerprint=reviewed["expected_fingerprint"],
                    recipient_ids=reviewed["recipient_ids"],
                    idempotency_key=key,
                )
            )
        real_lock(locked_principal)

    monkeypatch.setattr(rollback_service, "_workspace_lock", contended)
    refused(
        "idempotency_conflict", 409, send, principal, hub_actor, protected, **reviewed
    )
    assert len(competing) == 1
    # The stand-in ran inside the refused transaction, so it rolled back with
    # it; no rollback receipt was ever written for the ordinary request.
    assert not HubSkillContextOperation.objects.filter(
        operation="label_rollback", idempotency_key=key
    ).exists()


# --- Receipts: what one keyed send recorded ----------------------------------


def receipt(principal, skill, key, label="production"):
    return rollback_receipt(
        principal=principal, skill=skill, label=label, operation_key=key
    )


def test_the_receipt_names_the_request_this_key_created(
    principal, hub_actor, protected, reviewer
):
    skill = protected[0]
    key = uuid4()
    result = send(
        principal,
        hub_actor,
        protected,
        **reviewed_send(principal, protected, reviewer, key),
    )
    found = receipt(principal, skill, key)
    assert found["path"] == "release_request"
    assert found["request"] == result["request"]
    assert found["recipient_ids"] == [str(reviewer.pk)]
    assert found["rolled_back_event_id"] == protected[3].pk
    # A later send of the same packet, perhaps to another reviewer, whose
    # request never arrived has its own key and no receipt: the earlier
    # request with the same packet is not taken for it.
    refused("rollback_receipt_not_found", 404, receipt, principal, skill, uuid4())
    # Only the sender can read it, and only through its own skill and label.
    someone_else = SkillPrincipal(principal.scope, reviewer.pk, None, "human")
    refused("rollback_receipt_not_found", 404, receipt, someone_else, skill, key)
    refused("rollback_receipt_not_found", 404, receipt, principal, skill, key, "canary")


def test_the_receipt_reports_the_request_status_now(
    principal, hub_actor, protected, reviewer
):
    skill = protected[0]
    key = uuid4()
    result = send(
        principal,
        hub_actor,
        protected,
        **reviewed_send(principal, protected, reviewer, key),
    )
    HubSkillReleaseRequest.objects.filter(pk=result["request"]["id"]).update(
        status="approved"
    )
    assert receipt(principal, skill, key)["request"]["status"] == "approved"


def test_a_keyed_direct_rollback_records_its_move_and_replays_it(
    principal, hub_actor, moved
):
    skill, _, _, event = moved
    key = uuid4()
    body = {"expected_release_revision": revision(skill), "idempotency_key": key}
    result = send(principal, hub_actor, moved, note="Failed requests rose.", **body)
    found = receipt(principal, skill, key)
    assert found["path"] == "label_move"
    assert found["event_id"] == result["event_id"]
    assert found["rolled_back_event_id"] == event.pk
    events = HubSkillLabelEvent.objects.filter(skill=skill).count()
    replay = send(principal, hub_actor, moved, note="Failed requests rose.", **body)
    assert replay == {"path": "label_move", "event_id": result["event_id"]}
    assert HubSkillLabelEvent.objects.filter(skill=skill).count() == events
    assert pointer(skill) == 1
    refused(
        "idempotency_conflict",
        409,
        send,
        principal,
        hub_actor,
        moved,
        note="Another note.",
        **body,
    )


@pytest.mark.django_db(transaction=True)
def test_concurrent_rollbacks_commit_one_event_and_receipt(principal, hub_actor, moved):
    skill, _, _, event = moved
    before = revision(skill)
    start = Barrier(2)

    def worker(key):
        close_old_connections()
        try:
            preview = rollback_preview(
                principal=principal, skill=skill, label="production", event_id=event.pk
            )
            # Both senders reviewed the same move, but these are not retries.
            start.wait(timeout=10)
            result = rollback_label(
                principal=principal,
                skill=skill,
                actor=hub_actor,
                label="production",
                idempotency_key=key,
                **body(preview),
            )
            return result["path"], result["event_id"]
        except SkillsHubError as error:
            return error.code, error.status
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {key: pool.submit(worker, key) for key in (uuid4(), uuid4())}
        outcomes = {key: future.result(timeout=30) for key, future in futures.items()}

    rolled = skill.label_events.get(label="production", from_version=2, to_version=1)
    operation = HubSkillContextOperation.objects.get(
        operation="label_rollback", workspace_id=skill.workspace_id
    )
    assert outcomes.pop(operation.idempotency_key) == ("label_move", rolled.pk)
    assert list(outcomes.values()) == [("rollback_stale", 409)]
    assert operation.result_resource_id == rolled.pk
    assert operation.response["rolled_back_event_id"] == str(event.pk)
    assert rolled.release_revision == revision(skill) == before + 1
    assert pointer(skill) == 1


def test_a_keyed_direct_rollback_replays_after_the_label_became_protected(
    principal, hub_actor, moved
):
    skill = moved[0]
    key = uuid4()
    body = {"expected_release_revision": revision(skill), "idempotency_key": key}
    result = send(principal, hub_actor, moved, note="Failed requests rose.", **body)
    # The response is lost, and production is protected before the retry.
    skill.protected_label_names = ["production"]
    skill.save(update_fields=["protected_label_names"])
    events = HubSkillLabelEvent.objects.filter(skill=skill).count()
    replay = send(principal, hub_actor, moved, note="Failed requests rose.", **body)
    assert replay == {"path": "label_move", "event_id": result["event_id"]}
    assert receipt(principal, skill, key)["event_id"] == result["event_id"]
    assert pointer(skill) == 1
    assert HubSkillLabelEvent.objects.filter(skill=skill).count() == events
    assert not HubSkillReleaseRequest.objects.exists()
    # Another body under the key is still a conflict, and a new direct send
    # to the protected label still needs a reviewed request.
    refused(
        "idempotency_conflict",
        409,
        send,
        principal,
        hub_actor,
        moved,
        note="Another note.",
        **body,
    )
    refused(
        "release_precondition_required",
        428,
        send,
        principal,
        hub_actor,
        moved,
        idempotency_key=uuid4(),
    )
    assert pointer(skill) == 1


def test_another_persons_identical_move_is_not_this_sends_receipt(
    principal, hub_actor, moved
):
    skill = moved[0]
    # Someone moves production from v2 back to v1 by hand. The label is now
    # where this rollback would have put it, but this key recorded nothing.
    set_label(skill=skill, actor=hub_actor, name="production", version_number=1)
    assert pointer(skill) == 1
    refused("rollback_receipt_not_found", 404, receipt, principal, skill, uuid4())


def test_a_protected_rollback_rejects_a_note_it_cannot_keep(
    principal, hub_actor, protected, reviewer
):
    reviewed = reviewed_send(principal, protected, reviewer, uuid4())
    refused(
        "rollback_note_unsupported",
        400,
        send,
        principal,
        hub_actor,
        protected,
        note="Failed requests rose.",
        **reviewed,
    )
    assert not HubSkillReleaseRequest.objects.exists()
    # A blank note is no note.
    assert send(principal, hub_actor, protected, note="  ", **reviewed)["path"] == (
        "release_request"
    )


def test_a_packet_for_another_move_is_review_stale(
    principal, hub_actor, protected, reviewer
):
    preview = review(principal, protected)
    packet = deepcopy(preview["release"]["packet"])
    packet["transition"]["version"] = 2
    refused(
        "review_stale",
        409,
        send,
        principal,
        hub_actor,
        protected,
        packet=packet,
        expected_fingerprint=preview["release"]["fingerprint"],
        recipient_ids=[reviewer.pk],
        idempotency_key=uuid4(),
    )
    assert not HubSkillReleaseRequest.objects.exists()


def test_a_system_key_cannot_send_a_protected_rollback(
    principal, hub_actor, protected, reviewer
):
    preview = review(principal, protected)
    system = SkillPrincipal(principal.scope, None, uuid4(), "system_key")
    refused(
        "principal_not_supported",
        403,
        send,
        system,
        hub_actor,
        protected,
        packet=preview["release"]["packet"],
        expected_fingerprint=preview["release"]["fingerprint"],
        recipient_ids=[reviewer.pk],
        idempotency_key=uuid4(),
    )
    assert pointer(protected[0]) == 2


# --- HTTP --------------------------------------------------------------------


@pytest.fixture
def routes(settings):
    settings.ROOT_URLCONF = __name__
    settings.MIDDLEWARE = [
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
        *settings.MIDDLEWARE,
    ]


@pytest.fixture
def make_client(routes, user, organization, workspace):
    def make(kind="jwt"):
        client = APIClient()
        if kind == "jwt":
            token = AuthToken.objects.create(
                user=user, auth_type="access", last_used_at=timezone.now()
            )
            value = generate_encrypted_message(
                {"user_id": str(user.pk), "id": str(token.pk)}
            )
            client.credentials(
                HTTP_AUTHORIZATION=f"Bearer {value}",
                HTTP_X_WORKSPACE_ID=str(workspace.pk),
            )
        else:
            key = OrgApiKey.objects.create(
                name="Synthetic rollback test",
                api_key=f"test-{uuid4()}",
                secret_key=f"test-{uuid4()}",
                type=kind,
                user=None if kind == "system" else user,
                organization=organization,
                workspace=workspace,
            )
            client.credentials(
                HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key
            )
        return client

    return make


def url(skill, label="production"):
    return f"{BASE}{skill.pk}/labels/{label}/rollback/"


def body(preview, **changes):
    return {
        "event_id": preview["event_id"],
        "expected_version": preview["expected_version"],
        "expected_release_revision": preview["release_revision"],
        "expected_digest": preview["to"]["digest"],
        **changes,
    }


def assert_error(response, status, code):
    assert response.status_code == status, response.data
    assert response.data["code"] == code, response.data


def test_http_rollback_label_and_note_limits(make_client, moved, hub_actor):
    skill = moved[0]
    label = "a" * 40
    for version in (2, 1):
        set_label(skill=skill, actor=hub_actor, name=label, version_number=version)
    event = skill.label_events.get(label=label, from_version=2)
    client = make_client()
    query = {"event_id": str(event.pk)}
    response = client.get(url(skill, label), query)
    assert response.status_code == 200, response.data
    preview = response.data["result"]
    assert preview["label"] == label and preview["expected_version"] == 1
    long_url = url(skill, label + "a")
    assert_error(client.get(long_url, query), 400, "invalid_label")
    rejected = client.post(long_url, body(preview), format="json")
    assert_error(rejected, 400, "invalid_label")

    path = url(skill, label)
    note = "n" * 500
    over = client.post(path, body(preview, note=note + "n"), format="json")
    assert_error(over, 413, "payload_too_large")
    assert pointer(skill, label) == 1
    sent = client.post(path, body(preview, note=note), format="json")
    assert sent.status_code == 200, sent.data
    rolled = skill.label_events.get(pk=sent.data["result"]["event_id"])
    assert rolled.note == note and pointer(skill, label) == 2


def test_http_rollback_precondition_bounds(make_client, moved):
    skill, first, _, event = moved
    client = make_client()
    path = url(skill)
    preview = client.get(path, {"event_id": str(event.pk)}).data["result"]
    assert len(first.digest) == len("sha256:") + 64
    key = str(uuid4())

    def post(op_key=key, **changes):
        data = body(preview, **changes)
        return client.post(path, data, format="json", HTTP_IDEMPOTENCY_KEY=op_key)

    for change in (
        {"expected_version": 0},
        {"expected_release_revision": -1},
        {"expected_digest": first.digest[:-1]},
        {"expected_digest": first.digest + "a"},
        {"event_id": str(event.pk) + "0"},
        {"op_key": key + "0"},
    ):
        assert_error(post(**change), 400, "invalid_selector")
    # Zero is a valid revision, but it predates this move.
    assert_error(post(expected_release_revision=0), 409, "release_conflict")
    assert pointer(skill) == 2
    assert not HubSkillContextOperation.objects.filter(idempotency_key=key).exists()
    sent = post()
    assert sent.status_code == 200, sent.data
    assert pointer(skill) == 1


def test_route_is_mounted_beside_the_label_routes(moved):
    match = resolve(url(moved[0]), urlconf=__name__)
    assert match.url_name == "skills-label-rollback"
    assert match.kwargs["label"] == "production"


def test_http_rollback_beyond_a_full_history_page(make_client, moved):
    skill, _, _, event = moved
    verdict = {"verdict": "no_change", "complete": True}
    settle(event, "held", verdict, now=timezone.now())
    # Later moves of another label fill a page, but do not supersede production.
    HubSkillLabelEvent.objects.bulk_create(
        [
            HubSkillLabelEvent(
                skill=skill,
                label="staging",
                from_version=1 + index % 2,
                to_version=2 - index % 2,
            )
            for index in range(100)
        ]
    )
    client = make_client()
    history = f"{BASE}{skill.pk}/labels/history/"
    for query in ({"page_size": 101}, {"page_size": 0}, {"page": 0}):
        assert_error(client.get(history, query), 400, "invalid_selector")
    first = client.get(history, {"page_size": 100, "page": 1}).data["result"]
    assert len(first["results"]) == 100 and first["total_pages"] == 2
    assert all(row["label"] == "staging" for row in first["results"])
    page = client.get(history, {"page_size": 100, "page": 2}).data["result"]
    move = page["results"][0]
    assert move["event_id"] == str(event.pk)
    assert move["consequence"]["outcome"] == "held"
    single = client.get(history, {"page_size": 1, "page": 101}).data["result"]
    assert single["results"] == [move]
    preview = client.get(url(skill), {"event_id": move["event_id"]}).data["result"]
    assert preview["consequence"] == move["consequence"]
    sent = client.post(url(skill), body(preview), format="json")
    assert sent.status_code == 200 and pointer(skill) == 1


def test_http_preview_then_rollback_moves_an_unprotected_label(make_client, moved):
    skill, first, _, event = moved
    client = make_client()
    response = client.get(url(skill), {"event_id": str(event.pk)})
    assert response.status_code == 200, response.data
    assert response["Cache-Control"] == "private, no-store"
    preview = response.data["result"]
    assert preview["from"]["version"] == 2 and preview["to"]["version"] == 1
    assert preview["consequence"] is None and preview["release"] is None
    moved_back = client.post(url(skill), body(preview), format="json")
    assert moved_back.status_code == 200, moved_back.data
    result = moved_back.data["result"]
    assert result["path"] == "label_move" and result["label"]["version"] == 1
    assert pointer(skill) == 1
    # The same reviewed preview cannot be replayed once the label moved again.
    again = client.post(url(skill), body(preview), format="json")
    assert again.status_code == 409 and again.data["code"] == "rollback_stale"


def test_http_protected_rollback_requires_a_key_and_creates_a_request(
    make_client, protected, reviewer
):
    skill = protected[0]
    client = make_client()
    preview = client.get(url(skill), {"event_id": str(protected[3].pk)}).data["result"]
    assert preview["path"] == "release_request"
    reviewed = body(
        preview,
        packet=preview["release"]["packet"],
        expected_fingerprint=preview["release"]["fingerprint"],
        recipient_ids=[str(reviewer.pk)],
    )
    missing = client.post(url(skill), reviewed, format="json")
    assert missing.status_code == 428, missing.data
    assert missing.data["code"] == "release_precondition_required"
    sent = client.post(
        url(skill), reviewed, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid4())
    )
    assert sent.status_code == 201, sent.data
    assert sent.data["result"]["path"] == "release_request"
    assert sent.data["result"]["request"]["status"] == "pending"
    assert pointer(skill) == 2


def test_http_rollback_reviewer_and_fingerprint_limits(
    make_client, protected, principal, hub_actor, actor_for_workspace, workspace
):
    skill, _, _, event = protected
    client = make_client()
    path = url(skill)
    preview = client.get(path, {"event_id": str(event.pk)}).data["result"]
    packet = preview["release"]["packet"]
    fingerprint = preview["release"]["fingerprint"]
    assert len(fingerprint) == len("sha256:") + 64
    reviewers = [actor_for_workspace(workspace).user.pk for _ in range(21)]
    key = uuid4()

    def post(ids, expected=fingerprint, note=""):
        data = body(
            preview,
            packet=packet,
            expected_fingerprint=expected,
            recipient_ids=ids,
            note=note,
        )
        return client.post(path, data, format="json", HTTP_IDEMPOTENCY_KEY=str(key))

    assert_error(post(reviewers[:1], note="n"), 400, "rollback_note_unsupported")
    for ids in ([], reviewers):
        assert_error(post(ids), 400, "invalid_selector")
    for invalid in (fingerprint[:-1], fingerprint + "a"):
        assert_error(post(reviewers[:1], invalid), 400, "invalid_selector")
    # The release service has its own reviewer bound below the wire contract.
    refused(
        "invalid_release_request",
        400,
        send,
        principal,
        hub_actor,
        protected,
        packet=packet,
        expected_fingerprint=fingerprint,
        recipient_ids=reviewers,
        idempotency_key=key,
    )
    assert not HubSkillReleaseRequest.objects.exists()
    assert not HubSkillContextOperation.objects.filter(idempotency_key=key).exists()

    sent = post(reviewers[:20])
    assert sent.status_code == 201, sent.data
    found = client.get(f"{path}receipts/{key}/")
    assert found.status_code == 200, found.data
    assert found.data["result"]["recipient_ids"] == sorted(map(str, reviewers[:20]))
    assert HubSkillReleaseRequest.objects.count() == 1 and pointer(skill) == 2


def test_http_rollback_accepts_a_full_release_packet(
    make_client, protected, principal, reviewer
):
    from model_hub.tests.skills_hub.r3_l05 import test_release_requests as reviews

    skill, target, _, _ = protected
    runs = [reviews.text_run(principal, skill, target) for _ in range(20)]
    external = {
        "url": "https://ci.example.test/".ljust(2000, "a"),
        "configuration_identity": "c" * 255,
        "decision": "d" * 2000,
        "trust": "operator_recorded_unimported",
    }
    release = reviews.preview(
        principal,
        skill,
        target,
        evidence=[
            {"source": "skills_text", "source_id": run.pk, "annotation_revision": 0}
            for run in runs
        ],
        external_pipeline=external,
    )
    preview = review(principal, protected)
    client = make_client()
    key = str(uuid4())

    def post(packet):
        data = body(
            preview,
            packet=packet,
            expected_fingerprint=release["fingerprint"],
            recipient_ids=[reviewer.pk],
        )
        return client.post(url(skill), data, format="json", HTTP_IDEMPOTENCY_KEY=key)

    packet = release["packet"]
    for field in ("url", "configuration_identity", "decision"):
        over = deepcopy(packet)
        over["external_pipeline"][field] += "a"
        assert_error(post(over), 400, "invalid_selector")
    extra = {**packet["evidence"][0], "source_id": str(uuid4())}
    over = {**packet, "evidence": [*packet["evidence"], extra]}
    assert_error(post(over), 400, "invalid_selector")
    for schema in (0, 2):
        assert_error(post({**packet, "schema": schema}), 400, "invalid_selector")
    assert not HubSkillReleaseRequest.objects.exists()
    sent = post(packet)
    assert sent.status_code == 201, sent.data
    assert HubSkillReleaseRequest.objects.count() == 1 and pointer(skill) == 2


def test_http_status_read_returns_this_keys_request_only(
    make_client, protected, reviewer
):
    skill = protected[0]
    client = make_client()
    preview = client.get(url(skill), {"event_id": str(protected[3].pk)}).data["result"]
    reviewed = body(
        preview,
        packet=preview["release"]["packet"],
        expected_fingerprint=preview["release"]["fingerprint"],
        recipient_ids=[str(reviewer.pk)],
    )
    key = str(uuid4())
    sent = client.post(url(skill), reviewed, format="json", HTTP_IDEMPOTENCY_KEY=key)
    assert sent.status_code == 201, sent.data
    found = client.get(f"{url(skill)}receipts/{key}/")
    assert found.status_code == 200, found.data
    assert found["Cache-Control"] == "private, no-store"
    result = found.data["result"]
    assert result["path"] == "release_request"
    assert result["request"]["id"] == sent.data["result"]["request"]["id"]
    assert result["recipient_ids"] == [str(reviewer.pk)]
    missing = client.get(f"{url(skill)}receipts/{uuid4()}/")
    assert missing.status_code == 404, missing.data
    assert missing.data["code"] == "rollback_receipt_not_found"


def test_http_system_key_cannot_send_a_protected_rollback(
    make_client, protected, reviewer
):
    skill = protected[0]
    preview = make_client().get(url(skill), {"event_id": str(protected[3].pk)})
    reviewed = body(
        preview.data["result"],
        packet=preview.data["result"]["release"]["packet"],
        expected_fingerprint=preview.data["result"]["release"]["fingerprint"],
        recipient_ids=[str(reviewer.pk)],
    )
    response = make_client("system").post(
        url(skill), reviewed, format="json", HTTP_IDEMPOTENCY_KEY=str(uuid4())
    )
    assert response.status_code == 403, response.data
    assert response.data["code"] == "principal_not_supported"
    assert pointer(skill) == 2


def test_http_foreign_skill_is_not_found(
    make_client, moved, hub_other_workspace, actor_for_workspace
):
    from model_hub.services.skills_hub.versions import create_skill

    foreign = create_skill(
        organization=hub_other_workspace.organization,
        workspace=hub_other_workspace,
        actor=actor_for_workspace(hub_other_workspace),
        name="foreign-skill",
        description="Use when a support request needs a clear and verifiable next step.",
        tags=[],
    )
    for response in (
        make_client().get(url(foreign), {"event_id": str(moved[3].pk)}),
        make_client().post(
            url(foreign),
            {
                "event_id": str(moved[3].pk),
                "expected_version": 2,
                "expected_release_revision": 0,
                "expected_digest": moved[1].digest,
            },
            format="json",
        ),
    ):
        assert response.status_code == 404, response.data
    assert pointer(moved[0]) == 2
