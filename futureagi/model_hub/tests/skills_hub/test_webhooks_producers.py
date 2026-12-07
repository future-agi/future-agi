"""Version, archive and restore webhook producers: atomic, scoped, metadata only."""

import hashlib
import hmac
import json
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from django.db import transaction

from model_hub.models.skills_hub import HubSkill
from model_hub.models.skills_hub_v12 import HubSkillContextOperation
from model_hub.models.skills_hub_webhooks import (
    HubSkillWebhookDelivery,
    HubSkillWebhookEvent,
)
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.events import outbox
from model_hub.services.skills_hub.events.delivery import deliver_due_webhooks
from model_hub.services.skills_hub.events.producers import (
    archive_source_id,
    source_kind,
)
from model_hub.services.skills_hub.r3.legacy_recovery import (
    review_unarchive,
    unarchive_resource,
)
from model_hub.services.skills_hub.versions import (
    archive_skill,
    publish_by_name,
    publish_files,
    restore_version,
)
from model_hub.tests.skills_hub.webhook_support import (
    PUBLIC_ADDRESS,
    SECRET,
    address_info,
    make_endpoint,
    principal_for,
)

pytestmark = pytest.mark.django_db
BODY_SENTINEL = "body-sentinel-3c7e"
PATH_SENTINEL = "references/path-sentinel-58ad.md"
NOTE_SENTINEL = "note-sentinel-a91f"
SOURCE_SENTINEL = "source-sentinel-2b64"
ENVELOPE = {
    "id",
    "type",
    "schema_version",
    "occurred_at",
    "organization_id",
    "workspace_id",
}
VERSION_KEYS = ENVELOPE | {
    "skill",
    "version",
    "previous",
    "origin_version",
    "source_kind",
    "release_revision",
    "changes",
    "warning_count",
}
LIFECYCLE_KEYS = ENVELOPE | {"skill", "release_revision", "latest", "labels"}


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


def subscribe(workspace, *event_types, **kwargs):
    return make_endpoint(workspace=workspace, event_types=event_types, **kwargs)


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


def assert_absent(payload, *forbidden):
    text = json.dumps(payload)
    for value in forbidden:
        assert value not in text


def restore_request(user, workspace, skill, *, note=""):
    principal = principal_for(user, workspace)
    reviewed = review_unarchive(principal=principal, resource_id=skill.pk)
    return {
        "principal": principal,
        "resource_id": skill.pk,
        "expected_release_revision": reviewed["resource"]["release_revision"],
        "expected_review_fingerprint": reviewed["review_fingerprint"],
        "note": note,
        "idempotency_key": uuid4(),
    }


def test_publish_writes_one_version_event_with_metadata_only(
    hub_skill, hub_actor, publish_skill, make_skill_files, workspace
):
    endpoint = subscribe(workspace, outbox.VERSION_CREATED)
    first = publish_skill(
        hub_skill,
        files=make_skill_files(
            body=f"First policy {BODY_SENTINEL}.",
            extra=[{"path": PATH_SENTINEL, "content": f"Kept {BODY_SENTINEL}"}],
        ),
        note=NOTE_SENTINEL,
    ).version
    second = publish_skill(
        hub_skill,
        files=make_skill_files(
            body=f"Second policy {BODY_SENTINEL}.",
            extra=[{"path": "references/added.md", "content": BODY_SENTINEL}],
        ),
        note=NOTE_SENTINEL,
    ).version
    initial, forward = events()
    assert (initial.source_id, forward.source_id) == (first.pk, second.pk)
    assert {initial.skill_id, forward.skill_id} == {hub_skill.pk}
    assert endpoints_of(initial) == endpoints_of(forward) == {endpoint.pk}
    for event in (initial, forward):
        payload = event.payload
        assert set(payload) == VERSION_KEYS
        assert payload["type"] == "skill.version.created"
        assert payload["schema_version"] == 1
        assert payload["skill"] == {
            "id": str(hub_skill.pk),
            "name": hub_skill.name,
            "kind": "skill",
        }
        assert payload["source_kind"] == "api"
        assert_absent(
            payload,
            BODY_SENTINEL,
            PATH_SENTINEL,
            "SKILL.md",
            NOTE_SENTINEL,
            hub_actor.user.email,
            str(hub_actor.user.pk),
        )
    assert initial.payload["previous"] is None
    assert initial.payload["origin_version"] is None
    assert initial.payload["version"] == {
        "version": 1,
        "version_id": str(first.pk),
        "digest": first.digest,
        "file_count": 2,
        "total_bytes": first.total_bytes,
    }
    assert initial.payload["changes"] == {
        "added": 2,
        "removed": 0,
        "modified": 0,
        "unchanged": 0,
    }
    assert initial.payload["warning_count"] == first.checks["summary"]["warnings"]
    assert forward.payload["previous"]["version_id"] == str(first.pk)
    assert forward.payload["version"]["digest"] == second.digest
    assert forward.payload["origin_version"] == 1
    assert forward.payload["changes"] == {
        "added": 1,
        "removed": 1,
        "modified": 1,
        "unchanged": 0,
    }


def test_identical_republish_writes_no_version_event(
    hub_skill, publish_skill, workspace
):
    subscribe(workspace, outbox.VERSION_CREATED)
    publish_skill(hub_skill)
    assert len(events()) == 1
    assert publish_skill(hub_skill).unchanged
    assert len(events()) == 1


def test_restore_announces_a_new_version_with_the_restore_kind(
    hub_skill, hub_actor, publish_skill, make_skill_files, workspace
):
    publish_skill(hub_skill)
    publish_skill(hub_skill, files=make_skill_files(body="Second policy."))
    subscribe(workspace, outbox.VERSION_CREATED)
    restored = restore_version(
        skill=hub_skill, actor=hub_actor, number=1, note=NOTE_SENTINEL
    ).version
    [event] = events()
    assert event.source_id == restored.pk
    payload = event.payload
    assert payload["source_kind"] == "restore"
    assert payload["origin_version"] == 1
    assert payload["version"]["version"] == 3
    assert payload["previous"]["version"] == 2
    assert payload["changes"] == {
        "added": 0,
        "removed": 0,
        "modified": 1,
        "unchanged": 0,
    }
    assert_absent(payload, NOTE_SENTINEL)


def test_publish_by_name_announces_the_new_identity_version(
    organization, workspace, hub_actor, make_skill_files
):
    subscribe(workspace, outbox.VERSION_CREATED)
    result = publish_by_name(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        files=make_skill_files("pushed-skill"),
        note="",
        labels=[],
        acknowledge_warnings=True,
    )
    [event] = events()
    assert event.source_id == result.version.pk
    assert event.skill_id == result.version.skill_id
    assert event.payload["skill"]["name"] == "pushed-skill"
    assert event.payload["source_kind"] == "api"
    assert event.payload["previous"] is None


def test_provenance_identifiers_never_reach_the_payload(
    hub_skill, hub_actor, make_skill_files, workspace
):
    subscribe(workspace, outbox.VERSION_CREATED)
    publish_files(
        skill=hub_skill,
        actor=hub_actor,
        files=make_skill_files(),
        note="",
        base_version=None,
        labels=[],
        acknowledge_warnings=True,
        source={
            "type": "import",
            "provider": "github",
            "repo": f"example/{SOURCE_SENTINEL}",
            "path": SOURCE_SENTINEL,
            "ref": SOURCE_SENTINEL,
            "commit_sha": SOURCE_SENTINEL,
            "upstream_digest": SOURCE_SENTINEL,
        },
    )
    [event] = events()
    assert event.payload["source_kind"] == "github"
    assert_absent(event.payload, SOURCE_SENTINEL)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            {
                "type": "import",
                "provider": "github",
                "repo": SOURCE_SENTINEL,
                "commit_sha": SOURCE_SENTINEL,
            },
            "github",
        ),
        (
            {
                "provider": "langfuse",
                "origin": f"https://{SOURCE_SENTINEL}.invalid",
                "project_id": SOURCE_SENTINEL,
                "trace_id": SOURCE_SENTINEL,
            },
            "langfuse",
        ),
        ({"provider": "dataset", "dataset_id": SOURCE_SENTINEL}, "dataset"),
        (
            {
                "origin": f"https://{SOURCE_SENTINEL}.invalid",
                "project": SOURCE_SENTINEL,
                "resource": SOURCE_SENTINEL,
                "revision": SOURCE_SENTINEL,
            },
            "other",
        ),
        (
            {"type": "api", "operation": "reviewed_push", "plan_id": SOURCE_SENTINEL},
            "push",
        ),
        (
            {
                "provider": "github",
                "operation": "restore",
                "restored_from_version": 1,
                "repo": SOURCE_SENTINEL,
            },
            "restore",
        ),
        ({"type": "restore", "version": 2}, "restore"),
        ({"type": "import", "plan_id": SOURCE_SENTINEL}, "import"),
        ({"type": "template", "template_id": SOURCE_SENTINEL}, "template"),
        ({"type": "draft"}, "draft"),
        ({"type": "blank"}, "blank"),
        ({"type": "api"}, "api"),
        (
            {
                "type": SOURCE_SENTINEL,
                "provider": SOURCE_SENTINEL,
                "operation": SOURCE_SENTINEL,
            },
            "other",
        ),
        ({"type": ["api"], "provider": {"name": "github"}}, "other"),
        ({}, "other"),
        (None, "other"),
        ([SOURCE_SENTINEL], "other"),
    ],
)
def test_source_kind_returns_only_allowlisted_categories(source, expected):
    assert source_kind(source) == expected


def test_each_type_reaches_only_its_subscribers_in_the_same_workspace(
    hub_skill, publish_skill, workspace, hub_other_workspace
):
    labels_only = make_endpoint(workspace=workspace)
    versions_only = subscribe(
        workspace, outbox.VERSION_CREATED, url="https://versions.invalid/hook"
    )
    both = subscribe(
        workspace,
        outbox.LABEL_MOVED,
        outbox.VERSION_CREATED,
        url="https://both.invalid/hook",
    )
    foreign = subscribe(hub_other_workspace, *sorted(outbox.EVENT_TYPES))
    version = publish_skill(hub_skill, labels=["production", "staging"]).version
    [created] = events(outbox.VERSION_CREATED)
    moves = events(outbox.LABEL_MOVED)
    assert created.source_id == version.pk
    assert len(moves) == 2
    assert endpoints_of(created) == {versions_only.pk, both.pk}
    for move in moves:
        assert endpoints_of(move) == {labels_only.pk, both.pk}
    assert {event.workspace_id for event in events()} == {workspace.pk}
    assert not HubSkillWebhookDelivery.objects.filter(endpoint=foreign).exists()


def test_existing_label_only_endpoints_receive_no_new_types(
    hub_skill, hub_actor, publish_skill, make_skill_files, user, workspace
):
    """Endpoints created before the new types stored label moves only."""
    endpoint = make_endpoint(workspace=workspace)
    publish_skill(hub_skill, labels=["production"])
    publish_skill(hub_skill, files=make_skill_files(body="Second policy."))
    restore_version(skill=hub_skill, actor=hub_actor, number=1)
    archive_skill(skill=hub_skill, actor=hub_actor)
    unarchive_resource(**restore_request(user, workspace, hub_skill))
    assert {event.event_type for event in events()} == {"skill.label.moved"}
    assert set(
        HubSkillWebhookDelivery.objects.values_list("endpoint_id", flat=True)
    ) == {endpoint.pk}


@pytest.mark.parametrize(
    "event_type", [outbox.VERSION_CREATED, outbox.ARCHIVED, outbox.RESTORED]
)
def test_an_endpoint_subscribed_to_one_new_type_gets_only_that_type(
    hub_skill, hub_actor, publish_skill, make_skill_files, user, workspace, event_type
):
    subscribe(workspace, event_type)
    publish_skill(hub_skill, labels=["production"])
    publish_skill(hub_skill, files=make_skill_files(body="Second policy."))
    archive_skill(skill=hub_skill, actor=hub_actor)
    unarchive_resource(**restore_request(user, workspace, hub_skill))
    written = events()
    assert written
    assert {event.event_type for event in written} == {event_type}


def test_version_event_reads_stay_on_the_primary_when_replica_routing_is_on(
    hub_skill, publish_skill, workspace, settings, monkeypatch
):
    """The new version and its files are read inside the publishing transaction.
    With those models opted into the replica, every read the producer makes is
    still routed to the primary, which can see them."""
    from django.db import router

    from tfc.routers import ReadReplicaRouter

    subscribe(workspace, outbox.VERSION_CREATED)
    watched = {"HubSkillFile", "HubSkillVersion", "HubSkillWebhookEndpoint"}
    inside = {"enqueue": False}
    routed = []

    class RecordingRouter(ReadReplicaRouter):
        def db_for_read(self, model, **hints):
            alias = super().db_for_read(model, **hints)
            if inside["enqueue"] and model.__name__ in watched:
                routed.append((model.__name__, alias))
            # The decision is what is checked; the query stays on the test DB.
            return "default"

    real_enqueue = outbox.enqueue_skill_event

    def recording_enqueue(**kwargs):
        inside["enqueue"] = True
        try:
            return real_enqueue(**kwargs)
        finally:
            inside["enqueue"] = False

    settings.READ_REPLICA_OPT_IN = sorted(watched)
    monkeypatch.setattr("tfc.routers._replica_configured", lambda: True)
    monkeypatch.setattr(router, "routers", [RecordingRouter()])
    monkeypatch.setattr(outbox, "enqueue_skill_event", recording_enqueue)
    publish_skill(hub_skill)
    [event] = events()
    names = {name for name, _ in routed}
    assert {"HubSkillFile", "HubSkillWebhookEndpoint"} <= names <= watched
    assert {alias for _, alias in routed} == {"default"}
    assert event.payload["changes"]["added"] == event.payload["version"]["file_count"]
    assert event.payload["changes"]["added"] > 0


def test_archive_writes_one_event_with_head_and_retained_labels(
    hub_skill, hub_actor, publish_skill, make_skill_files, workspace
):
    first = publish_skill(hub_skill, labels=["production"]).version
    latest = publish_skill(hub_skill, files=make_skill_files(body="Second.")).version
    endpoint = subscribe(workspace, outbox.ARCHIVED)
    archive_skill(skill=hub_skill, actor=hub_actor)
    [event] = events()
    archived = HubSkill._base_manager.get(pk=hub_skill.pk)
    assert archived.deleted
    assert event.source_id == archive_source_id(archived)
    assert event.skill_id == hub_skill.pk
    assert endpoints_of(event) == {endpoint.pk}
    payload = event.payload
    assert set(payload) == LIFECYCLE_KEYS
    assert payload["type"] == "skill.archived"
    assert payload["release_revision"] == archived.release_revision
    assert payload["latest"]["version_id"] == str(latest.pk)
    assert payload["labels"] == [
        {
            "label": "production",
            "version": 1,
            "version_id": str(first.pk),
            "digest": first.digest,
            "protected": False,
        }
    ]
    assert_absent(payload, hub_actor.user.email, str(hub_actor.user.pk))


def test_archive_refused_for_an_attached_skill_writes_nothing(
    hub_skill, hub_actor, publish_skill, workspace
):
    publish_skill(hub_skill)
    subscribe(workspace, outbox.ARCHIVED)
    attached = [{"id": str(uuid4()), "name": "Synthetic agent"}]
    with (
        patch(
            "simulate.services.agent_skills.blocking_agents_for_skill",
            return_value=attached,
        ),
        pytest.raises(SkillsHubError) as refused,
    ):
        archive_skill(skill=hub_skill, actor=hub_actor)
    assert refused.value.code == "skill_in_use"
    assert not HubSkillWebhookEvent.objects.exists()
    assert not HubSkill._base_manager.get(pk=hub_skill.pk).deleted


def test_archive_restore_archive_gives_distinct_archive_events(
    hub_skill, hub_actor, publish_skill, user, workspace
):
    publish_skill(hub_skill)
    subscribe(workspace, outbox.ARCHIVED, outbox.RESTORED)
    archive_skill(skill=hub_skill, actor=hub_actor)
    unarchive_resource(**restore_request(user, workspace, hub_skill))
    archive_skill(skill=hub_skill, actor=hub_actor)
    assert [event.event_type for event in events()] == [
        "skill.archived",
        "skill.restored",
        "skill.archived",
    ]
    first, second = events(outbox.ARCHIVED)
    assert first.source_id != second.source_id
    assert HubSkill._base_manager.get(pk=hub_skill.pk).deleted


def test_restore_writes_one_event_and_a_replay_writes_none(
    hub_skill, hub_actor, publish_skill, user, workspace
):
    version = publish_skill(hub_skill, labels=["production"]).version
    archive_skill(skill=hub_skill, actor=hub_actor)
    endpoint = subscribe(workspace, outbox.RESTORED)
    request = restore_request(user, workspace, hub_skill, note=NOTE_SENTINEL)
    restored = unarchive_resource(**request)
    assert unarchive_resource(**request) == restored
    [event] = events()
    operation = HubSkillContextOperation.objects.get(operation="unarchive")
    assert event.source_id == operation.pk
    assert endpoints_of(event) == {endpoint.pk}
    payload = event.payload
    assert set(payload) == LIFECYCLE_KEYS
    assert payload["type"] == "skill.restored"
    assert payload["release_revision"] == restored["release_revision"]
    assert payload["latest"]["version_id"] == str(version.pk)
    assert payload["labels"] == [
        {
            "label": "production",
            "version": 1,
            "version_id": str(version.pk),
            "digest": version.digest,
            "protected": False,
        }
    ]
    # The recovery note stays on the receipt and never reaches a receiver.
    assert operation.response["note"] == NOTE_SENTINEL
    assert_absent(payload, NOTE_SENTINEL, hub_actor.user.email, str(user.pk))


def test_restore_refused_for_a_taken_name_writes_nothing(
    hub_skill, hub_actor, publish_skill, user, workspace
):
    publish_skill(hub_skill)
    archive_skill(skill=hub_skill, actor=hub_actor)
    subscribe(workspace, outbox.RESTORED)
    request = restore_request(user, workspace, hub_skill)
    HubSkill._base_manager.create(
        organization_id=hub_skill.organization_id,
        workspace_id=hub_skill.workspace_id,
        name=hub_skill.name,
        kind="skill",
    )
    with pytest.raises(SkillsHubError) as refused:
        unarchive_resource(**request)
    assert refused.value.code == "name_taken"
    assert not HubSkillWebhookEvent.objects.exists()


@pytest.mark.parametrize(
    ("change", "event_type"),
    [
        ("version", outbox.VERSION_CREATED),
        ("archive", outbox.ARCHIVED),
        ("restore", outbox.RESTORED),
    ],
)
def test_rolled_back_change_leaves_nothing_to_send(
    hub_skill,
    hub_actor,
    publish_skill,
    make_skill_files,
    user,
    workspace,
    change,
    event_type,
):
    publish_skill(hub_skill)
    request = None
    if change == "restore":
        archive_skill(skill=hub_skill, actor=hub_actor)
        request = restore_request(user, workspace, hub_skill)
    subscribe(workspace, event_type)
    with pytest.raises(RuntimeError, match="synthetic rollback"):
        with transaction.atomic():
            if change == "version":
                publish_skill(hub_skill, files=make_skill_files(body="Rolled back."))
            elif change == "archive":
                archive_skill(skill=hub_skill, actor=hub_actor)
            else:
                unarchive_resource(**request)
            assert HubSkillWebhookEvent.objects.count() == 1
            assert HubSkillWebhookDelivery.objects.count() == 1
            raise RuntimeError("synthetic rollback")
    assert not HubSkillWebhookEvent.objects.exists()
    assert not HubSkillWebhookDelivery.objects.exists()
    current = HubSkill._base_manager.get(pk=hub_skill.pk)
    assert current.latest_version_number == 1
    assert current.deleted is (change == "restore")
    with patch("model_hub.services.skills_hub.events.delivery.post_webhook") as post:
        result = deliver_due_webhooks()
    post.assert_not_called()
    assert result["claimed"] == 0


def test_version_event_is_delivered_signed_with_its_type(
    hub_skill, publish_skill, workspace, pool
):
    subscribe(workspace, outbox.VERSION_CREATED)
    publish_skill(hub_skill)
    [event] = events()
    assert deliver_due_webhooks()["succeeded"] == 1
    _, kwargs = pool.request.call_args
    headers = kwargs["headers"]
    body = kwargs["body"]
    assert json.loads(body) == event.payload
    assert headers["X-FutureAGI-Event-Type"] == "skill.version.created"
    assert headers["X-FutureAGI-Event-Id"] == str(event.pk)
    expected = hmac.new(
        SECRET.encode(),
        headers["X-FutureAGI-Timestamp"].encode() + b"." + body,
        hashlib.sha256,
    ).hexdigest()
    assert headers["X-FutureAGI-Signature"] == f"v1={expected}"
    assert HubSkillWebhookDelivery.objects.get().status == "succeeded"


@pytest.mark.parametrize("missing", ["organization_id", "workspace_id"])
def test_an_event_without_an_organization_or_workspace_is_refused(
    hub_skill, workspace, missing
):
    make_endpoint(workspace=workspace)
    scope = {
        "organization_id": hub_skill.organization_id,
        "workspace_id": hub_skill.workspace_id,
        missing: None,
    }
    with transaction.atomic(), pytest.raises(ValueError):
        outbox.enqueue_skill_event(
            **scope,
            skill=hub_skill,
            event_type=outbox.LABEL_MOVED,
            source_id=uuid4(),
            build_payload=dict,
        )
    assert not HubSkillWebhookEvent.objects.exists()
