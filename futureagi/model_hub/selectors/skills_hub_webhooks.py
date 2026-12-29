"""Workspace-scoped webhook reads. Ciphertexts are never selected for listings."""

from __future__ import annotations

from django.db.models import QuerySet

from model_hub.models.skills_hub_webhooks import (
    HubSkillWebhookDelivery,
    HubSkillWebhookEndpoint,
)
from model_hub.services.skills_hub.v11.types import SkillScope


def endpoints_for_scope(*, scope: SkillScope) -> QuerySet[HubSkillWebhookEndpoint]:
    # Enabled endpoints first: at most MAX_ENDPOINTS_PER_WORKSPACE of them, so
    # every endpoint that still sends is on the first page however many
    # disabled ones are newer. Disabled history follows on later pages.
    return (
        HubSkillWebhookEndpoint.objects.filter(
            organization_id=scope.organization_id, workspace_id=scope.workspace_id
        )
        .defer("secret_ciphertext", "url_ciphertext")
        .order_by("-enabled", "-created_at", "id")
    )


def endpoint_for_scope(
    *, scope: SkillScope, endpoint_id
) -> HubSkillWebhookEndpoint | None:
    return endpoints_for_scope(scope=scope).filter(pk=endpoint_id).first()


def deliveries_for_endpoint(
    *, scope: SkillScope, endpoint: HubSkillWebhookEndpoint
) -> QuerySet[HubSkillWebhookDelivery]:
    # Both sides are pinned to the scope, not only the endpoint id.
    return (
        HubSkillWebhookDelivery.objects.filter(
            endpoint_id=endpoint.pk,
            organization_id=scope.organization_id,
            workspace_id=scope.workspace_id,
            endpoint__organization_id=scope.organization_id,
            endpoint__workspace_id=scope.workspace_id,
            event__organization_id=scope.organization_id,
            event__workspace_id=scope.workspace_id,
        )
        .select_related("event")
        .order_by("-created_at", "id")
    )
