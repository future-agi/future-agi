"""Agent context versions and restores are announced with the context kind."""

from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from django.utils import timezone

from model_hub.models.skills_hub import HubSkill
from model_hub.models.skills_hub_webhooks import HubSkillWebhookEvent
from model_hub.services.skills_hub.events import outbox
from model_hub.services.skills_hub.r3.legacy_recovery import (
    review_unarchive,
    unarchive_resource,
)
from model_hub.tests.skills_hub.webhook_support import make_endpoint

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def encryption_key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


def test_context_version_and_restore_carry_the_context_kind(
    context, context_version, principal, workspace
):
    make_endpoint(
        workspace=workspace, event_types=[outbox.RESTORED, outbox.VERSION_CREATED]
    )
    version = context_version(context)
    [created] = HubSkillWebhookEvent.objects.all()
    assert created.event_type == "skill.version.created"
    assert created.source_id == version.pk
    assert created.payload["skill"] == {
        "id": str(context.pk),
        "name": context.name,
        "kind": "agent_context",
    }
    # The fixture's empty provenance maps to the fixed fallback category.
    assert created.payload["source_kind"] == "other"
    assert created.payload["warning_count"] == 0
    HubSkill._base_manager.filter(pk=context.pk).update(
        deleted=True, deleted_at=timezone.now()
    )
    reviewed = review_unarchive(
        principal=principal, resource_id=context.pk, kind="agent_context"
    )
    unarchive_resource(
        principal=principal,
        resource_id=context.pk,
        expected_release_revision=reviewed["resource"]["release_revision"],
        expected_review_fingerprint=reviewed["review_fingerprint"],
        note="",
        idempotency_key=uuid4(),
        kind="agent_context",
    )
    restored = HubSkillWebhookEvent.objects.get(event_type=outbox.RESTORED)
    assert restored.skill_id == context.pk
    assert restored.payload["skill"]["kind"] == "agent_context"
    assert restored.payload["latest"]["version_id"] == str(version.pk)
    assert restored.payload["labels"] == []
