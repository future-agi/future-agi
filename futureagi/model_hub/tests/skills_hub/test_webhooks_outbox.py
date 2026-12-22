"""Label-move webhook outbox: atomic with the move, metadata-only payloads."""

import json
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from django.db import transaction

from model_hub.models.skills_hub import HubSkillLabelEvent
from model_hub.models.skills_hub_webhooks import (
    HubSkillWebhookDelivery,
    HubSkillWebhookEvent,
)
from model_hub.services.skills_hub.events import outbox
from model_hub.services.skills_hub.events.delivery import deliver_due_webhooks
from model_hub.services.skills_hub.labels import remove_label, set_label
from model_hub.tests.skills_hub.webhook_support import make_endpoint

pytestmark = pytest.mark.django_db
BODY_SENTINEL = "body-sentinel-6b1f"
PATH_SENTINEL = "references/path-sentinel-91c2.md"
NOTE_SENTINEL = "note-sentinel-40de"


@pytest.fixture(autouse=True)
def encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


@pytest.fixture
def endpoint(workspace):
    return make_endpoint(workspace=workspace)


def published(publish_skill, hub_skill, **kwargs):
    return publish_skill(hub_skill, **kwargs).version


def events():
    return list(HubSkillWebhookEvent.objects.order_by("created_at", "id"))


def test_move_writes_one_event_and_one_delivery_per_subscribed_endpoint(
    hub_skill, hub_actor, publish_skill, workspace, hub_other_workspace
):
    first = make_endpoint(workspace=workspace)
    second = make_endpoint(workspace=workspace, url="https://second.invalid/hook")
    make_endpoint(workspace=workspace, enabled=False)
    make_endpoint(workspace=workspace, event_types=[])
    make_endpoint(workspace=hub_other_workspace)
    version = published(publish_skill, hub_skill)

    set_label(skill=hub_skill, actor=hub_actor, name="production", version_number=1)

    [event] = events()
    label_event = HubSkillLabelEvent.objects.get(skill=hub_skill)
    assert event.event_type == "skill.label.moved"
    assert event.source_id == label_event.pk
    assert event.skill_id == hub_skill.pk
    assert (event.organization_id, event.workspace_id) == (
        hub_skill.organization_id,
        hub_skill.workspace_id,
    )
    deliveries = HubSkillWebhookDelivery.objects.filter(event=event)
    assert {row.endpoint_id for row in deliveries} == {first.pk, second.pk}
    assert {row.status for row in deliveries} == {"pending"}
    assert event.payload["to"]["version_id"] == str(version.pk)


def test_unchanged_label_and_unsubscribed_workspace_write_nothing(
    hub_skill, hub_actor, publish_skill
):
    published(publish_skill, hub_skill)
    set_label(skill=hub_skill, actor=hub_actor, name="production", version_number=1)
    # No endpoint: the move is recorded but no outbox row exists.
    assert HubSkillLabelEvent.objects.filter(skill=hub_skill).count() == 1
    assert not HubSkillWebhookEvent.objects.exists()
    make_endpoint(workspace=hub_skill.workspace)
    # Re-setting the same version is a no-op and must not produce an event.
    set_label(skill=hub_skill, actor=hub_actor, name="production", version_number=1)
    assert HubSkillLabelEvent.objects.filter(skill=hub_skill).count() == 1
    assert not HubSkillWebhookEvent.objects.exists()


def test_publish_with_labels_writes_one_event_per_label(
    hub_skill, publish_skill, endpoint
):
    published(publish_skill, hub_skill, labels=["production", "staging"])
    assert sorted(event.payload["label"] for event in events()) == [
        "production",
        "staging",
    ]
    assert HubSkillWebhookDelivery.objects.count() == 2


def test_removal_writes_a_removal_event(hub_skill, hub_actor, publish_skill, endpoint):
    published(publish_skill, hub_skill)
    set_label(skill=hub_skill, actor=hub_actor, name="production", version_number=1)
    remove_label(skill=hub_skill, actor=hub_actor, name="production")
    removal = events()[-1]
    assert removal.payload["action"] == "removed"
    assert removal.payload["to"] is None
    assert removal.payload["compare"]["direction"] == "removal"


@pytest.mark.parametrize("operation", ["set", "remove", "publish"])
def test_rolled_back_move_leaves_nothing_to_send(
    hub_skill, hub_actor, publish_skill, endpoint, operation
):
    published(publish_skill, hub_skill)
    if operation == "remove":
        set_label(skill=hub_skill, actor=hub_actor, name="production", version_number=1)
        HubSkillWebhookDelivery.objects.all().delete()
        HubSkillWebhookEvent.objects.all().delete()
    with pytest.raises(RuntimeError, match="synthetic rollback"):
        with transaction.atomic():
            if operation == "set":
                set_label(
                    skill=hub_skill,
                    actor=hub_actor,
                    name="production",
                    version_number=1,
                )
            elif operation == "remove":
                remove_label(skill=hub_skill, actor=hub_actor, name="production")
            else:
                published(publish_skill, hub_skill, labels=["canary"])
            assert HubSkillWebhookEvent.objects.count() == 1
            raise RuntimeError("synthetic rollback")
    assert not HubSkillWebhookEvent.objects.exists()
    assert not HubSkillWebhookDelivery.objects.exists()
    with patch("model_hub.services.skills_hub.events.delivery.post_webhook") as post:
        result = deliver_due_webhooks()
    post.assert_not_called()
    assert result["claimed"] == 0


def test_outbox_reads_stay_on_the_primary_when_replica_routing_is_on(
    hub_skill, publish_skill, endpoint, settings, monkeypatch
):
    """Publishing with a label reads the new version and its files inside the
    same transaction. With those models opted into the replica, every read the
    outbox makes is still routed to the primary, which can see them."""
    from django.db import router

    from tfc.routers import ReadReplicaRouter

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
    published(publish_skill, hub_skill, labels=["production"])
    [event] = events()
    assert {name for name, _ in routed} == watched
    assert {alias for _, alias in routed} == {"default"}
    assert event.payload["to"] is not None
    assert event.payload["changes"]["added"] == event.payload["to"]["file_count"] > 0


def test_enqueue_refuses_to_run_outside_a_transaction(hub_skill, endpoint):
    with patch.object(outbox.transaction, "get_connection") as connection:
        connection.return_value.in_atomic_block = False
        with pytest.raises(RuntimeError):
            outbox.enqueue_skill_event(
                organization_id=hub_skill.organization_id,
                workspace_id=hub_skill.workspace_id,
                skill=hub_skill,
                event_type=outbox.LABEL_MOVED,
                source_id=None,
                build_payload=dict,
            )
    assert not HubSkillWebhookEvent.objects.exists()


def test_unknown_event_type_is_refused(hub_skill, endpoint):
    with transaction.atomic(), pytest.raises(ValueError):
        outbox.enqueue_skill_event(
            organization_id=hub_skill.organization_id,
            workspace_id=hub_skill.workspace_id,
            skill=hub_skill,
            event_type="skill.unknown",
            source_id=None,
            build_payload=dict,
        )


def test_payload_carries_digests_and_counts_but_no_bodies_paths_or_notes(
    hub_skill, hub_actor, publish_skill, make_skill_files, endpoint
):
    v1 = published(
        publish_skill,
        hub_skill,
        files=make_skill_files(
            body=f"First policy {BODY_SENTINEL}.",
            extra=[{"path": PATH_SENTINEL, "content": f"Kept {BODY_SENTINEL}"}],
        ),
    )
    v2 = published(
        publish_skill,
        hub_skill,
        files=make_skill_files(
            body=f"Second policy {BODY_SENTINEL}.",
            extra=[{"path": "references/added.md", "content": BODY_SENTINEL}],
        ),
    )
    for number in (1, 2, 1):
        set_label(
            skill=hub_skill,
            actor=hub_actor,
            name="production",
            version_number=number,
            note=NOTE_SENTINEL,
        )
    remove_label(
        skill=hub_skill, actor=hub_actor, name="production", note=NOTE_SENTINEL
    )
    initial, forward, rollback, removal = (event.payload for event in events())
    for payload in (initial, forward, rollback, removal):
        text = json.dumps(payload)
        for forbidden in (
            BODY_SENTINEL,
            PATH_SENTINEL,
            "SKILL.md",
            NOTE_SENTINEL,
            hub_actor.user.email,
        ):
            assert forbidden not in text
        assert payload["skill"] == {
            "id": str(hub_skill.pk),
            "name": hub_skill.name,
            "kind": "skill",
        }
        assert payload["schema_version"] == 1
        assert payload["type"] == "skill.label.moved"
        assert payload["label"] == "production"
    assert initial["from"] is None
    assert initial["to"] == {
        "version": 1,
        "version_id": str(v1.pk),
        "digest": v1.digest,
        "file_count": v1.file_count,
        "total_bytes": v1.total_bytes,
    }
    assert initial["changes"] == {
        "added": 2,
        "removed": 0,
        "modified": 0,
        "unchanged": 0,
    }
    assert initial["compare"] == {"identical": False, "direction": "initial"}
    assert forward["from"]["digest"] == v1.digest
    assert forward["to"]["digest"] == v2.digest
    assert forward["changes"] == {
        "added": 1,
        "removed": 1,
        "modified": 1,
        "unchanged": 0,
    }
    assert forward["compare"] == {"identical": False, "direction": "forward"}
    assert rollback["compare"]["direction"] == "rollback"
    assert rollback["changes"] == {
        "added": 1,
        "removed": 1,
        "modified": 1,
        "unchanged": 0,
    }
    assert removal["action"] == "removed"
    assert removal["changes"] == {
        "added": 0,
        "removed": 2,
        "modified": 0,
        "unchanged": 0,
    }
    assert initial["release_revision"] < forward["release_revision"]
    assert initial["id"] != forward["id"]


def test_lifecycle_filtering_replay_and_privacy(
    hub_skill, hub_actor, publish_skill, make_skill_files, endpoint, hub_other_workspace
):
    from model_hub.services.skills_hub.versions import archive_skill, restore_version

    types = ["skill.version.created", "skill.version.restored", "skill.archived"]
    subscriber = make_endpoint(workspace=hub_skill.workspace, event_types=types)
    make_endpoint(workspace=hub_other_workspace, event_types=types)
    make_endpoint(workspace=hub_skill.workspace, event_types=types, enabled=False)
    files = make_skill_files(
        body=BODY_SENTINEL, extra=[{"path": PATH_SENTINEL, "content": BODY_SENTINEL}]
    )
    first = published(publish_skill, hub_skill, files=files, note=NOTE_SENTINEL)
    assert publish_skill(hub_skill, files=files).unchanged
    restored = restore_version(skill=hub_skill, actor=hub_actor, number=1).version
    archive_skill(skill=hub_skill, actor=hub_actor)
    rows = events()
    assert [row.event_type for row in rows] == [types[0], *types]
    assert rows[0].source_id == first.pk
    assert rows[0].payload["version"]["digest"] == first.digest
    assert rows[2].payload["restored_from_version"] == 1
    assert rows[2].source_id == restored.pk
    assert (
        list(HubSkillWebhookDelivery.objects.values_list("endpoint_id", flat=True))
        == [subscriber.pk] * 4
    )
    for row in rows:
        assert row.payload["skill"]["id"] == str(hub_skill.pk)
        for secret in (BODY_SENTINEL, PATH_SENTINEL, NOTE_SENTINEL):
            assert secret not in json.dumps(row.payload)


def test_rollback_discards_lifecycle_deliveries(hub_skill, publish_skill):
    make_endpoint(workspace=hub_skill.workspace, event_types=["skill.version.created"])
    with transaction.atomic():
        published(publish_skill, hub_skill)
        assert HubSkillWebhookDelivery.objects.count() == 1
        transaction.set_rollback(True)
    assert not events()
    assert not HubSkillWebhookDelivery.objects.exists()
    assert not hub_skill.versions.exists()
