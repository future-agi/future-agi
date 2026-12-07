"""Release-request webhook producers: submit, decide, execute and renewal.

Each event is written in the transaction of its step, only for subscribed
endpoints, and carries ids, revisions, digests and counts: never reviewer
comments, external-pipeline links or text, or anyone's id, name or email.
"""

import json
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet
from django.db import transaction

from accounts.models.user import User
from model_hub.models.skills_hub import HubSkillLabelEvent
from model_hub.models.skills_hub_r3 import (
    HubSkillReleaseDecision,
    HubSkillReleasePacket,
    HubSkillReleaseRequest,
)
from model_hub.models.skills_hub_webhooks import (
    HubSkillWebhookDelivery,
    HubSkillWebhookEvent,
)
from model_hub.services.skills_hub.events import outbox
from model_hub.services.skills_hub.events.delivery import deliver_due_webhooks
from model_hub.services.skills_hub.labels import set_label
from model_hub.services.skills_hub.r3.release_requests import (
    decide_release_request,
    release_renewal_preview,
    renew_release_request,
)
from model_hub.tests.skills_hub.r3_l05 import test_release_requests as fixtures
from model_hub.tests.skills_hub.webhook_support import make_endpoint

actors = fixtures.actors
candidate = fixtures.candidate
pytestmark = pytest.mark.django_db(transaction=True)
URL_SENTINEL = "pipeline-sentinel-7d21"
CONFIGURATION_SENTINEL = "configuration-sentinel-91ab"
DECISION_SENTINEL = "decision-sentinel-c4e0"
COMMENT_SENTINEL = "comment-sentinel-5f38"
NAME_SENTINEL = "Name Sentinel 6a0c"
ENVELOPE = {
    "id",
    "type",
    "schema_version",
    "occurred_at",
    "organization_id",
    "workspace_id",
}
SUBMITTED_KEYS = ENVELOPE | {
    "skill",
    "label",
    "release_request",
    "packet_fingerprint",
    "from",
    "to",
    "changes",
    "compare",
    "reviewer_count",
    "evidence_count",
    "has_external_pipeline",
    "renewal",
}
DECIDED_KEYS = ENVELOPE | {
    "skill",
    "label",
    "release_request",
    "decision_id",
    "decision",
    "packet_fingerprint",
    "to",
}
EXECUTED_KEYS = ENVELOPE | {
    "skill",
    "label",
    "release_request",
    "decision_id",
    "packet_fingerprint",
    "from",
    "to",
    "changes",
    "compare",
    "release_revision",
    "label_event_id",
    "noop",
}


@pytest.fixture(autouse=True)
def encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


def subscribe(workspace, *event_types):
    return make_endpoint(workspace=workspace, event_types=event_types)


def events(event_type=None):
    rows = HubSkillWebhookEvent.objects.order_by("created_at", "id")
    if event_type is not None:
        rows = rows.filter(event_type=event_type)
    return list(rows)


def endpoints_of(event):
    return set(
        HubSkillWebhookDelivery.objects.filter(event=event).values_list(
            "endpoint_id", flat=True
        )
    )


def identities(pair):
    """Every id and email of the author and reviewer, none of which may leak."""
    ids = [principal.user_id for principal in pair]
    emails = User.objects.filter(pk__in=ids).values_list("email", flat=True)
    return [*(str(user_id) for user_id in ids), *emails]


def assert_absent(payload, *forbidden):
    text = json.dumps(payload)
    for value in forbidden:
        assert value not in text


def decide(reviewer, request, review, decision, *, key=None):
    return decide_release_request(
        principal=reviewer,
        request_id=UUID(request["id"]),
        revision=request["revision"],
        expected_fingerprint=review["fingerprint"],
        decision=decision,
        comment=COMMENT_SENTINEL,
        idempotency_key=key or uuid4(),
    )


def renew(reviewer, request):
    preview = release_renewal_preview(
        principal=reviewer, request_id=UUID(request["id"])
    )
    receipt = renew_release_request(
        principal=reviewer,
        request_id=UUID(request["id"]),
        revision=preview["revision"],
        expected_fingerprint=preview["fingerprint"],
        idempotency_key=uuid4(),
    )
    return preview, receipt


def make_stale(hub_skill, hub_actor, candidate):
    """Moving another label advances the release revision under the packet."""
    hub_skill.refresh_from_db()
    set_label(
        skill=hub_skill,
        actor=hub_actor,
        name="staging",
        version_number=candidate[0].number,
    )


def test_submit_and_resubmit_write_one_event_per_packet_revision(
    actors, hub_skill, candidate, workspace
):
    author, reviewer = actors
    endpoint = subscribe(workspace, outbox.RELEASE_REQUEST_SUBMITTED)
    review = fixtures.preview(
        author,
        hub_skill,
        candidate[1],
        external_pipeline={
            "url": f"https://ci.example.test/{URL_SENTINEL}",
            "configuration_identity": CONFIGURATION_SENTINEL,
            "decision": DECISION_SENTINEL,
            "trust": "operator_recorded_unimported",
            "recorded_by": str(uuid4()),
        },
    )
    key = uuid4()
    request = fixtures.submit(author, reviewer, review, idempotency_key=key)
    # A replay returns the original receipt and announces nothing again.
    assert fixtures.submit(author, reviewer, review, idempotency_key=key) == request
    [submitted] = events()
    packet = HubSkillReleasePacket.objects.get(request_id=request["id"], revision=1)
    assert submitted.source_id == packet.pk
    assert submitted.skill_id == hub_skill.pk
    assert endpoints_of(submitted) == {endpoint.pk}
    payload = submitted.payload
    assert set(payload) == SUBMITTED_KEYS
    assert payload["type"] == "skill.release_request.submitted"
    assert payload["skill"] == {
        "id": str(hub_skill.pk),
        "name": hub_skill.name,
        "kind": "skill",
    }
    assert payload["label"] == "production"
    assert payload["release_request"] == {
        "id": request["id"],
        "revision": 1,
        "status": "pending",
    }
    assert payload["packet_fingerprint"] == packet.fingerprint
    assert payload["from"]["version_id"] == str(candidate[0].pk)
    assert payload["to"]["version_id"] == str(candidate[1].pk)
    assert payload["to"]["digest"] == candidate[1].digest
    assert payload["changes"] == {
        "added": 0,
        "removed": 0,
        "modified": 1,
        "unchanged": 0,
    }
    assert payload["compare"] == {"identical": False, "direction": "forward"}
    assert (payload["reviewer_count"], payload["evidence_count"]) == (1, 0)
    assert payload["has_external_pipeline"] is True
    assert payload["renewal"] is False
    # The packet keeps the operator's record; the payload says only that it exists.
    assert packet.packet["external_pipeline"]["decision"] == DECISION_SENTINEL
    assert_absent(
        payload,
        URL_SENTINEL,
        CONFIGURATION_SENTINEL,
        DECISION_SENTINEL,
        *identities(actors),
    )

    decide(reviewer, request, review, "request_changes")
    revised = fixtures.submit(
        author, reviewer, review, request_id=UUID(request["id"]), revision=1
    )
    assert revised["revision"] == 2
    first, second = events()
    assert first.pk == submitted.pk
    second_packet = HubSkillReleasePacket.objects.get(
        request_id=request["id"], revision=2
    )
    assert second.source_id == second_packet.pk
    assert second.payload["release_request"]["revision"] == 2
    assert second.payload["renewal"] is False


@pytest.mark.parametrize(
    ("decision", "status"),
    [("approve", "approved"), ("request_changes", "changes_requested")],
)
def test_each_decision_writes_one_event_without_the_comment(
    actors, hub_skill, candidate, workspace, decision, status
):
    author, reviewer = actors
    review = fixtures.preview(author, hub_skill, candidate[1])
    request = fixtures.submit(author, reviewer, review)
    endpoint = subscribe(workspace, outbox.RELEASE_REQUEST_DECIDED)
    key = uuid4()
    receipt = decide(reviewer, request, review, decision, key=key)
    assert decide(reviewer, request, review, decision, key=key) == receipt
    [event] = events()
    row = HubSkillReleaseDecision.objects.get()
    assert row.comment == COMMENT_SENTINEL
    assert event.source_id == row.pk
    assert endpoints_of(event) == {endpoint.pk}
    payload = event.payload
    assert set(payload) == DECIDED_KEYS
    assert payload["type"] == "skill.release_request.decided"
    assert payload["decision"] == decision
    assert payload["decision_id"] == receipt["id"] == str(row.pk)
    assert payload["label"] == "production"
    assert payload["release_request"] == {
        "id": request["id"],
        "revision": 1,
        "status": status,
    }
    assert payload["packet_fingerprint"] == review["fingerprint"]
    assert payload["to"]["version_id"] == str(candidate[1].pk)
    assert_absent(payload, COMMENT_SENTINEL, *identities(actors))


def test_execute_writes_one_event_beside_the_label_move(
    actors, hub_skill, candidate, workspace
):
    author, reviewer = actors
    review = fixtures.preview(author, hub_skill, candidate[1])
    request = fixtures.submit(author, reviewer, review)
    approval = fixtures.approve(reviewer, request, review)
    User.objects.filter(pk__in=[author.user_id, reviewer.user_id]).update(
        name=NAME_SENTINEL
    )
    endpoint = subscribe(workspace, outbox.RELEASE_REQUEST_EXECUTED, outbox.LABEL_MOVED)
    key = uuid4()
    receipt = fixtures.execute(reviewer, request, review, idempotency_key=key)
    assert fixtures.execute(reviewer, request, review, idempotency_key=key) == receipt
    # The receipt names people; the payload never does.
    assert receipt["executed_by_name"] == NAME_SENTINEL
    [executed] = events(outbox.RELEASE_REQUEST_EXECUTED)
    [moved] = events(outbox.LABEL_MOVED)
    label_event = HubSkillLabelEvent.objects.get(
        pk=receipt["post_move_state"]["event_id"]
    )
    packet = HubSkillReleasePacket.objects.get(request_id=request["id"], revision=1)
    assert executed.source_id == packet.pk
    assert moved.source_id == label_event.pk
    assert endpoints_of(executed) == endpoints_of(moved) == {endpoint.pk}
    payload = executed.payload
    assert set(payload) == EXECUTED_KEYS
    assert payload["type"] == "skill.release_request.executed"
    assert payload["label"] == "production"
    assert payload["label_event_id"] == str(label_event.pk)
    assert payload["noop"] is False
    assert payload["decision_id"] == approval["id"] == receipt["decision_id"]
    assert payload["packet_fingerprint"] == packet.fingerprint
    assert payload["release_request"] == {
        "id": request["id"],
        "revision": 1,
        "status": "released",
    }
    assert payload["release_revision"] == label_event.release_revision
    assert payload["from"]["version_id"] == str(candidate[0].pk)
    assert payload["to"]["version_id"] == str(candidate[1].pk)
    assert payload["compare"] == {"identical": False, "direction": "forward"}
    assert_absent(payload, NAME_SENTINEL, COMMENT_SENTINEL, *identities(actors))


def test_a_noop_execution_is_announced_without_a_label_event(
    actors, hub_skill, candidate, workspace
):
    author, reviewer = actors
    # Production already points at the reviewed version.
    review = fixtures.preview(author, hub_skill, candidate[0])
    request = fixtures.submit(author, reviewer, review)
    fixtures.approve(reviewer, request, review)
    subscribe(workspace, outbox.RELEASE_REQUEST_EXECUTED, outbox.LABEL_MOVED)
    receipt = fixtures.execute(reviewer, request, review)
    assert receipt["post_move_state"]["event_id"] is None
    [executed] = events()
    assert executed.event_type == "skill.release_request.executed"
    assert executed.payload["label_event_id"] is None
    assert executed.payload["noop"] is True
    assert executed.payload["compare"]["identical"] is True


def test_renewal_is_announced_as_a_submission_of_the_next_revision(
    actors, hub_skill, candidate, hub_actor, workspace
):
    author, reviewer = actors
    subscribe(workspace, outbox.RELEASE_REQUEST_SUBMITTED)
    review = fixtures.preview(author, hub_skill, candidate[1])
    request = fixtures.submit(author, reviewer, review)
    fixtures.approve(reviewer, request, review)
    make_stale(hub_skill, hub_actor, candidate)
    preview, receipt = renew(reviewer, request)
    assert receipt["revision"] == 2
    first, renewed = events()
    packet = HubSkillReleasePacket.objects.get(request_id=request["id"], revision=2)
    assert renewed.source_id == packet.pk
    assert (first.payload["renewal"], renewed.payload["renewal"]) == (False, True)
    assert renewed.payload["release_request"] == {
        "id": request["id"],
        "revision": 2,
        "status": "pending",
    }
    assert renewed.payload["packet_fingerprint"] == preview["fingerprint"]
    assert renewed.payload["to"]["version_id"] == str(candidate[1].pk)
    assert_absent(renewed.payload, *identities(actors))


def test_label_only_endpoints_receive_no_release_request_events(
    actors, hub_skill, candidate, workspace
):
    """Endpoints created before the new types stored label moves only."""
    author, reviewer = actors
    endpoint = make_endpoint(workspace=workspace)
    review = fixtures.preview(author, hub_skill, candidate[1])
    request = fixtures.submit(author, reviewer, review)
    decide(reviewer, request, review, "approve")
    fixtures.execute(reviewer, request, review)
    assert {event.event_type for event in events()} == {"skill.label.moved"}
    assert set(
        HubSkillWebhookDelivery.objects.values_list("endpoint_id", flat=True)
    ) == {endpoint.pk}


@pytest.mark.parametrize(
    "event_type",
    [
        outbox.RELEASE_REQUEST_SUBMITTED,
        outbox.RELEASE_REQUEST_DECIDED,
        outbox.RELEASE_REQUEST_EXECUTED,
    ],
)
def test_an_endpoint_subscribed_to_one_release_type_gets_only_that_type(
    actors, hub_skill, candidate, workspace, event_type
):
    author, reviewer = actors
    subscribe(workspace, event_type)
    review = fixtures.preview(author, hub_skill, candidate[1])
    request = fixtures.submit(author, reviewer, review)
    decide(reviewer, request, review, "approve")
    fixtures.execute(reviewer, request, review)
    [event] = events()
    assert event.event_type == event_type


@pytest.mark.parametrize(
    ("step", "event_type", "status"),
    [
        ("submit", outbox.RELEASE_REQUEST_SUBMITTED, None),
        ("decide", outbox.RELEASE_REQUEST_DECIDED, "pending"),
        ("execute", outbox.RELEASE_REQUEST_EXECUTED, "approved"),
        ("renew", outbox.RELEASE_REQUEST_SUBMITTED, "approved"),
    ],
)
def test_rolled_back_release_step_leaves_nothing_to_send(
    actors, hub_skill, candidate, hub_actor, workspace, step, event_type, status
):
    author, reviewer = actors
    review = fixtures.preview(author, hub_skill, candidate[1])
    request = {}
    if step != "submit":
        request = fixtures.submit(author, reviewer, review)
    if step in {"execute", "renew"}:
        fixtures.approve(reviewer, request, review)
    if step == "renew":
        make_stale(hub_skill, hub_actor, candidate)
    subscribe(workspace, event_type)
    with pytest.raises(RuntimeError, match="synthetic rollback"):
        with transaction.atomic():
            if step == "submit":
                fixtures.submit(author, reviewer, review)
            elif step == "decide":
                fixtures.approve(reviewer, request, review)
            elif step == "execute":
                fixtures.execute(reviewer, request, review)
            else:
                renew(reviewer, request)
            assert HubSkillWebhookEvent.objects.count() == 1
            assert HubSkillWebhookDelivery.objects.count() == 1
            raise RuntimeError("synthetic rollback")
    assert not HubSkillWebhookEvent.objects.exists()
    assert not HubSkillWebhookDelivery.objects.exists()
    assert list(HubSkillReleaseRequest.objects.values_list("status", flat=True)) == (
        [] if status is None else [status]
    )
    assert hub_skill.labels.get(name="production").version_id == candidate[0].pk
    with patch("model_hub.services.skills_hub.events.delivery.post_webhook") as post:
        result = deliver_due_webhooks()
    post.assert_not_called()
    assert result["claimed"] == 0
