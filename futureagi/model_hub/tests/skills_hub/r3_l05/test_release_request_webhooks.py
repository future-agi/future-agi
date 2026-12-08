"""Release-request webhooks: only the execution is announced, as skill facts.

A request's id, revision, status, decisions, reviewers and evidence are
readable only by its author and assigned reviewers, while any workspace admin
can subscribe an endpoint. Submitting, deciding and renewing therefore write no
event, and the execution carries only what any workspace member reads on the
skill once the label has moved: never reviewer comments, external-pipeline
links or text, or anyone's id, name or email.
"""

import json
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet
from django.db import transaction

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.skills_hub_r3 import (
    HubSkillReleasePacket,
    HubSkillReleaseRequest,
)
from model_hub.models.skills_hub_webhooks import (
    HubSkillWebhookDelivery,
    HubSkillWebhookEvent,
)
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.events import outbox
from model_hub.services.skills_hub.events.delivery import deliver_due_webhooks
from model_hub.services.skills_hub.events.endpoints import create_endpoint
from model_hub.services.skills_hub.labels import set_label
from model_hub.services.skills_hub.r3.release_requests import (
    decide_release_request,
    get_release_request,
    release_renewal_preview,
    renew_release_request,
)
from model_hub.tests.skills_hub.r3_l05 import test_release_requests as fixtures
from model_hub.tests.skills_hub.webhook_support import (
    PUBLIC_ADDRESS,
    address_info,
    make_endpoint,
    principal_for,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

actors = fixtures.actors
candidate = fixtures.candidate
pytestmark = pytest.mark.django_db(transaction=True)
URL_SENTINEL = "pipeline-sentinel-7d21"
CONFIGURATION_SENTINEL = "configuration-sentinel-91ab"
DECISION_SENTINEL = "decision-sentinel-c4e0"
COMMENT_SENTINEL = "comment-sentinel-5f38"
NAME_SENTINEL = "Name Sentinel 6a0c"
# Withdrawn types: they carried participant-only request metadata.
SUBMITTED = "skill.release_request.submitted"
DECIDED = "skill.release_request.decided"
ENVELOPE = {
    "id",
    "type",
    "schema_version",
    "occurred_at",
    "organization_id",
    "workspace_id",
}
# The whole execution payload: every top-level key, and every key of each
# nested object. Anything request-scoped is absent by construction.
EXECUTED_KEYS = ENVELOPE | {"skill", "label", "version", "compare"}
EXECUTED_NESTED_KEYS = {
    "skill": {"id", "name"},
    "version": {"version", "version_id", "digest"},
    "compare": {"identical", "direction"},
}


@pytest.fixture(autouse=True)
def encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


@pytest.fixture
def pool():
    connection = MagicMock()
    connection.request.return_value.status = 204
    with (
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            return_value=address_info(PUBLIC_ADDRESS),
        ),
        patch(
            "tfc.utils.webhook_delivery._open_pinned_pool", return_value=connection
        ),
    ):
        yield connection


@pytest.fixture
def outsider(organization, workspace):
    """A workspace admin who is neither the author nor a reviewer."""
    user = User.objects.create_user(
        email=f"outsider-{uuid4()}@example.test",
        name="Outsider",
        organization=organization,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    return principal_for(user, workspace)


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


def assert_allowlisted(payload):
    assert set(payload) == EXECUTED_KEYS
    for key, allowed in EXECUTED_NESTED_KEYS.items():
        assert set(payload[key]) == allowed
    for key in EXECUTED_KEYS - set(EXECUTED_NESTED_KEYS):
        assert not isinstance(payload[key], dict | list)


def assert_nothing_written():
    assert not HubSkillWebhookEvent.objects.exists()
    assert not HubSkillWebhookDelivery.objects.exists()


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


def test_a_non_participant_admin_receives_only_the_execution(
    actors, hub_skill, candidate, outsider
):
    author, reviewer = actors
    with patch(
        "tfc.utils.ssrf_guard.socket.getaddrinfo",
        return_value=address_info(PUBLIC_ADDRESS),
    ):
        created = create_endpoint(
            principal=outsider,
            request={
                "url": "https://outsider.invalid/hook",
                "event_types": sorted(outbox.EVENT_TYPES),
            },
            idempotency_key=uuid4(),
        )
    endpoint_id = UUID(created["endpoint"]["id"])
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
    request = fixtures.submit(author, reviewer, review)
    # The admin cannot read the request, so nothing they receive may reveal it.
    with pytest.raises(SkillsHubError) as caught:
        get_release_request(principal=outsider, request_id=UUID(request["id"]))
    assert caught.value.code == "resource_not_found"
    assert_nothing_written()
    approval = decide(reviewer, request, review, "approve")
    assert_nothing_written()
    fixtures.execute(reviewer, request, review)
    delivered = HubSkillWebhookDelivery.objects.filter(endpoint_id=endpoint_id)
    types = sorted(delivered.values_list("event__event_type", flat=True))
    # The label move is the visible change; the execution is its one companion.
    assert types == [outbox.LABEL_MOVED, outbox.RELEASE_REQUEST_EXECUTED]
    [executed] = events(outbox.RELEASE_REQUEST_EXECUTED)
    assert endpoints_of(executed) == {endpoint_id}
    assert_allowlisted(executed.payload)
    assert_absent(
        executed.payload,
        request["id"],
        approval["id"],
        review["fingerprint"],
        URL_SENTINEL,
        CONFIGURATION_SENTINEL,
        DECISION_SENTINEL,
        COMMENT_SENTINEL,
        *identities(actors),
    )


def test_the_execution_is_delivered_with_allowlisted_keys_only(
    actors, hub_skill, candidate, workspace, pool
):
    author, reviewer = actors
    review = fixtures.preview(author, hub_skill, candidate[1])
    request = fixtures.submit(author, reviewer, review)
    approval = decide(reviewer, request, review, "approve")
    User.objects.filter(pk__in=[author.user_id, reviewer.user_id]).update(
        name=NAME_SENTINEL
    )
    endpoint = subscribe(workspace, outbox.RELEASE_REQUEST_EXECUTED)
    key = uuid4()
    receipt = fixtures.execute(reviewer, request, review, idempotency_key=key)
    assert fixtures.execute(reviewer, request, review, idempotency_key=key) == receipt
    # The receipt names people; the payload never does.
    assert receipt["executed_by_name"] == NAME_SENTINEL
    [executed] = events()
    packet = HubSkillReleasePacket.objects.get(request_id=request["id"], revision=1)
    assert executed.source_id == packet.pk
    assert executed.skill_id == hub_skill.pk
    assert endpoints_of(executed) == {endpoint.pk}
    assert deliver_due_webhooks()["succeeded"] == 1
    _, kwargs = pool.request.call_args
    headers = kwargs["headers"]
    assert headers["X-FutureAGI-Event-Type"] == outbox.RELEASE_REQUEST_EXECUTED
    payload = json.loads(kwargs["body"])
    assert payload == executed.payload
    assert_allowlisted(payload)
    assert payload["type"] == "skill.release_request.executed"
    assert payload["skill"] == {"id": str(hub_skill.pk), "name": hub_skill.name}
    assert payload["label"] == "production"
    assert payload["version"] == {
        "version": candidate[1].number,
        "version_id": str(candidate[1].pk),
        "digest": candidate[1].digest,
    }
    assert payload["compare"] == {"identical": False, "direction": "forward"}
    assert_absent(
        payload,
        request["id"],
        str(packet.pk),
        packet.fingerprint,
        approval["id"],
        NAME_SENTINEL,
        COMMENT_SENTINEL,
        *identities(actors),
    )


def test_a_noop_execution_has_direction_none(actors, hub_skill, candidate, workspace):
    author, reviewer = actors
    # Production already points at the reviewed version.
    review = fixtures.preview(author, hub_skill, candidate[0])
    request = fixtures.submit(author, reviewer, review)
    fixtures.approve(reviewer, request, review)
    subscribe(workspace, outbox.RELEASE_REQUEST_EXECUTED, outbox.LABEL_MOVED)
    receipt = fixtures.execute(reviewer, request, review)
    assert receipt["post_move_state"]["event_id"] is None
    # Nothing moved, so there is no label event and the execution says so.
    [executed] = events()
    assert executed.event_type == "skill.release_request.executed"
    assert_allowlisted(executed.payload)
    assert executed.payload["version"]["version_id"] == str(candidate[0].pk)
    assert executed.payload["compare"] == {"identical": True, "direction": "none"}


def test_submit_decide_and_resubmit_write_nothing(
    actors, hub_skill, candidate, workspace
):
    author, reviewer = actors
    subscribe(workspace, *sorted(outbox.EVENT_TYPES))
    review = fixtures.preview(author, hub_skill, candidate[1])
    request = fixtures.submit(author, reviewer, review)
    decide(reviewer, request, review, "request_changes")
    revised = fixtures.submit(
        author, reviewer, review, request_id=UUID(request["id"]), revision=1
    )
    assert revised["revision"] == 2
    assert_nothing_written()


def test_renewal_writes_nothing(actors, hub_skill, candidate, hub_actor, workspace):
    author, reviewer = actors
    review = fixtures.preview(author, hub_skill, candidate[1])
    request = fixtures.submit(author, reviewer, review)
    fixtures.approve(reviewer, request, review)
    make_stale(hub_skill, hub_actor, candidate)
    subscribe(workspace, *sorted(outbox.EVENT_TYPES))
    _, receipt = renew(reviewer, request)
    assert receipt["revision"] == 2
    assert_nothing_written()


def test_stored_subscriptions_to_withdrawn_types_never_fire(
    actors, hub_skill, candidate, workspace
):
    """A row that still lists a withdrawn type is never matched by a producer."""
    author, reviewer = actors
    make_endpoint(workspace=workspace, event_types=(SUBMITTED, DECIDED))
    review = fixtures.preview(author, hub_skill, candidate[1])
    request = fixtures.submit(author, reviewer, review)
    decide(reviewer, request, review, "approve")
    fixtures.execute(reviewer, request, review)
    assert_nothing_written()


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


def test_rolled_back_execution_leaves_nothing_to_send(
    actors, hub_skill, candidate, workspace
):
    author, reviewer = actors
    review = fixtures.preview(author, hub_skill, candidate[1])
    request = fixtures.submit(author, reviewer, review)
    fixtures.approve(reviewer, request, review)
    subscribe(workspace, outbox.RELEASE_REQUEST_EXECUTED)
    with pytest.raises(RuntimeError, match="synthetic rollback"):
        with transaction.atomic():
            fixtures.execute(reviewer, request, review)
            assert HubSkillWebhookEvent.objects.count() == 1
            assert HubSkillWebhookDelivery.objects.count() == 1
            raise RuntimeError("synthetic rollback")
    assert_nothing_written()
    statuses = HubSkillReleaseRequest.objects.values_list("status", flat=True)
    assert list(statuses) == ["approved"]
    assert hub_skill.labels.get(name="production").version_id == candidate[0].pk
    with patch("model_hub.services.skills_hub.events.delivery.post_webhook") as post:
        result = deliver_due_webhooks()
    post.assert_not_called()
    assert result["claimed"] == 0
