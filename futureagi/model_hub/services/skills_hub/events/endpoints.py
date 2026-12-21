"""Workspace-admin settings for Skills webhook endpoints and their deliveries.

Every read and write requires an effective workspace-admin level, decided on
the primary database so a replica that has not yet seen a demotion cannot
grant access. The signing secret is returned once at creation and never again;
replays and listings show only its last characters.
"""

from __future__ import annotations

import time
from math import ceil
from urllib.parse import urlsplit
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models.workspace import Workspace
from model_hub.models.skills_hub_v12 import HubSkillContextOperation
from model_hub.models.skills_hub_webhooks import (
    HubSkillWebhookDelivery,
    HubSkillWebhookEndpoint,
)
from model_hub.selectors.skills_hub_webhooks import (
    deliveries_for_endpoint,
    endpoint_for_scope,
    endpoints_for_scope,
)
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.events.outbox import (
    EVENT_TYPES,
    LABEL_MOVED,
    MAX_ENDPOINTS_PER_WORKSPACE,
)
from model_hub.services.skills_hub.events.signing import (
    encrypt_secret,
    encrypt_url,
    new_secret,
    secret_hint,
)
from model_hub.services.skills_hub.v11.principals import effective_scope_level
from model_hub.services.skills_hub.v11.types import SkillPrincipal
from model_hub.services.skills_hub.v12.credentials import canonical_digest
from tfc.constants.levels import Level
from tfc.routers import force_primary
from tfc.utils.ssrf_guard import SsrfBlocked
from tfc.utils.webhook_delivery import validate_webhook_url

OPERATION = "webhook_endpoint"
Status = HubSkillWebhookDelivery.Status
# Registration waits at most this long for the destination's DNS answer.
DNS_TIMEOUT_SECONDS = 5


def require_webhook_admin(*, principal: SkillPrincipal) -> None:
    # Membership, user and key reads go to the primary: a lagging replica could
    # still show a recently demoted admin.
    with force_primary():
        level = effective_scope_level(principal=principal)
    if level < Level.WORKSPACE_ADMIN:
        raise SkillsHubError(
            "webhook_operation_forbidden",
            "A workspace administrator is required.",
            status=403,
        )


def _not_found() -> SkillsHubError:
    return SkillsHubError("resource_not_found", "Resource not found.", status=404)


def url_display(url: str) -> str:
    """scheme://host[:port] only. A path can carry a receiver token, as a query can."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        port = parsed.port
    except ValueError:
        return ""
    netloc = f"{host}:{port}" if port else host
    return f"{parsed.scheme}://{netloc}"


def url_redacted(url: str) -> bool:
    """Whether url_display hides a path or a query."""
    parsed = urlsplit(url)
    return parsed.path not in ("", "/") or bool(parsed.query)


def endpoint_metadata(endpoint: HubSkillWebhookEndpoint) -> dict:
    return {
        "id": str(endpoint.pk),
        "url_display": endpoint.url_display,
        "url_redacted": endpoint.url_redacted,
        "description": endpoint.description,
        "event_types": list(endpoint.event_types),
        "enabled": endpoint.enabled,
        "disabled_at": endpoint.disabled_at,
        "revision": endpoint.revision,
        "secret_hint": endpoint.secret_hint,
        "created_at": endpoint.created_at,
        "updated_at": endpoint.updated_at,
    }


def delivery_metadata(delivery: HubSkillWebhookDelivery) -> dict:
    payload = delivery.event.payload if isinstance(delivery.event.payload, dict) else {}
    label = payload.get("label")
    return {
        "id": str(delivery.pk),
        "event_id": str(delivery.event_id),
        "event_type": delivery.event.event_type,
        "skill_id": str(delivery.event.skill_id) if delivery.event.skill_id else None,
        "label": label if isinstance(label, str) else None,
        "status": delivery.status,
        "attempts": delivery.attempts,
        "last_status_code": delivery.last_status_code,
        "last_error_code": delivery.last_error_code,
        "next_attempt_at": delivery.next_attempt_at,
        "last_attempt_at": delivery.last_attempt_at,
        "delivered_at": delivery.delivered_at,
        "created_at": delivery.created_at,
    }


def _invalid_url() -> SkillsHubError:
    return SkillsHubError(
        "invalid_webhook_url",
        "Use a public HTTPS URL without credentials or a fragment.",
        status=400,
    )


def _event_types(value: object) -> list[str]:
    if value is None:
        return [LABEL_MOVED]
    if (
        not isinstance(value, list)
        or not value
        or any(not isinstance(item, str) or item not in EVENT_TYPES for item in value)
        or len(set(value)) != len(value)
    ):
        raise SkillsHubError(
            "invalid_webhook_events",
            "Choose one or more supported event types.",
            status=400,
        )
    return sorted(value)


def _lock_workspace(principal: SkillPrincipal) -> None:
    """Serialize create/replay/enable/disable on the scope row, then re-authorize.

    The first check ran before DNS or before waiting for this lock. Access can
    be revoked meanwhile (a demotion, a disabled key, a deleted workspace), so
    the principal is checked again on the primary while the lock is held and
    before anything is written or replayed. The lock is FOR NO KEY UPDATE: it
    conflicts with itself, but not with the foreign key checks that other
    transactions inserting workspace rows run at COMMIT.
    """
    Workspace.no_workspace_objects.select_for_update(no_key=True).get(
        pk=principal.scope.workspace_id,
        organization_id=principal.scope.organization_id,
    )
    require_webhook_admin(principal=principal)


def _enabled_count(principal: SkillPrincipal) -> int:
    return HubSkillWebhookEndpoint.objects.filter(
        organization_id=principal.scope.organization_id,
        workspace_id=principal.scope.workspace_id,
        enabled=True,
    ).count()


def _limit_reached() -> SkillsHubError:
    return SkillsHubError(
        "webhook_limit_reached",
        f"A workspace can have up to {MAX_ENDPOINTS_PER_WORKSPACE} enabled webhooks.",
        status=400,
    )


def _replay(*, principal: SkillPrincipal, lookup: dict, digest: str) -> dict | None:
    existing = HubSkillContextOperation.objects.filter(**lookup).first()
    if existing is None:
        return None
    if existing.request_digest != digest:
        raise SkillsHubError(
            "idempotency_conflict",
            "This operation key has a different request.",
            status=409,
        )
    endpoint = endpoint_for_scope(
        scope=principal.scope, endpoint_id=existing.result_resource_id
    )
    if endpoint is None:
        raise _not_found()
    return {
        "endpoint": endpoint_metadata(endpoint),
        "secret": None,
        "secret_available": False,
    }


def _authorized_replay(
    *, principal: SkillPrincipal, lookup: dict, digest: str
) -> dict | None:
    """Authorize, then look up an existing receipt, in one short primary
    transaction that ends before any DNS lookup. A replay is returned only to a
    principal who is a workspace admin now."""
    with force_primary(), transaction.atomic():
        require_webhook_admin(principal=principal)
        return _replay(principal=principal, lookup=lookup, digest=digest)


def create_endpoint(
    *, principal: SkillPrincipal, request: dict, idempotency_key: UUID
) -> dict:
    """Authorize and check for a replay on the primary, validate (with DNS)
    outside any transaction, then lock, re-authorize, re-check and create."""
    require_webhook_admin(principal=principal)
    if not set(request) <= {"url", "description", "event_types"} or not isinstance(
        request.get("url"), str
    ):
        raise _invalid_url()
    url = request["url"]
    description = request.get("description") or ""
    event_types = _event_types(request.get("event_types"))
    digest = canonical_digest(
        {"url": url, "description": description, "event_types": event_types}
    )
    lookup = {
        "organization_id": principal.scope.organization_id,
        "workspace_id": principal.scope.workspace_id,
        "principal_key": f"{principal.kind}:{principal.api_key_id or principal.user_id}",
        "operation": OPERATION,
        "idempotency_key": idempotency_key,
    }
    replay = _authorized_replay(principal=principal, lookup=lookup, digest=digest)
    if replay is not None:
        return replay
    if len(url) > 2048 or len(description) > 200:
        raise _invalid_url()
    try:
        # Resolves DNS: never inside a transaction or while holding a row lock,
        # and never for longer than the bounded lookup allows.
        validate_webhook_url(
            url,
            require_https=True,
            deadline=time.monotonic() + DNS_TIMEOUT_SECONDS,
        )
    except (SsrfBlocked, TimeoutError):
        raise _invalid_url() from None
    secret = new_secret()
    try:
        ciphertext = encrypt_secret(secret)
        url_ciphertext = encrypt_url(url)
    except ValueError:
        raise SkillsHubError(
            "webhook_secret_unavailable",
            "Webhook signing is not configured on this installation.",
            status=503,
        ) from None
    with force_primary(), transaction.atomic():
        _lock_workspace(principal)
        # A concurrent submission of the same key may have committed meanwhile.
        replay = _replay(principal=principal, lookup=lookup, digest=digest)
        if replay is not None:
            return replay
        if _enabled_count(principal) >= MAX_ENDPOINTS_PER_WORKSPACE:
            raise _limit_reached()
        endpoint = HubSkillWebhookEndpoint.objects.create(
            organization_id=principal.scope.organization_id,
            workspace_id=principal.scope.workspace_id,
            url_ciphertext=url_ciphertext,
            url_display=url_display(url),
            url_redacted=url_redacted(url),
            description=description,
            event_types=event_types,
            secret_ciphertext=ciphertext,
            secret_hint=secret_hint(secret),
            created_by_id=principal.user_id,
        )
        HubSkillContextOperation.objects.create(
            **lookup,
            request_digest=digest,
            result_resource_id=endpoint.pk,
            # The receipt never holds the secret or the URL.
            response={"id": str(endpoint.pk)},
            completed_at=timezone.now(),
        )
    return {
        "endpoint": endpoint_metadata(endpoint),
        "secret": secret,
        "secret_available": True,
    }


def update_endpoint(
    *, principal: SkillPrincipal, endpoint_id: UUID, enabled: bool, revision: int
) -> dict:
    require_webhook_admin(principal=principal)
    with force_primary(), transaction.atomic():
        return _update_endpoint_locked(
            principal=principal,
            endpoint_id=endpoint_id,
            enabled=enabled,
            revision=revision,
        )


def _update_endpoint_locked(
    *, principal: SkillPrincipal, endpoint_id: UUID, enabled: bool, revision: int
) -> dict:
    # Lock order: workspace, endpoint, then its deliveries (the same order the
    # worker's dispatch check and failure recording use).
    _lock_workspace(principal)
    endpoint = (
        HubSkillWebhookEndpoint.objects.select_for_update()
        .filter(
            pk=endpoint_id,
            organization_id=principal.scope.organization_id,
            workspace_id=principal.scope.workspace_id,
        )
        .first()
    )
    if endpoint is None:
        raise _not_found()
    if endpoint.revision != revision:
        raise SkillsHubError(
            "webhook_conflict",
            "This webhook changed. Reload it before trying again.",
            status=409,
            detail={"current_revision": endpoint.revision},
        )
    if endpoint.enabled == enabled:
        return endpoint_metadata(endpoint)
    now = timezone.now()
    if enabled:
        if _enabled_count(principal) >= MAX_ENDPOINTS_PER_WORKSPACE:
            raise _limit_reached()
        endpoint.disabled_at = None
    else:
        endpoint.disabled_at = now
        # Cancel only what has not been sent: pending retries and claims whose
        # send has not started. A started send records its own outcome; the
        # worker does not retry it once the endpoint is off.
        HubSkillWebhookDelivery.objects.filter(
            Q(status=Status.PENDING)
            | Q(status=Status.IN_FLIGHT, dispatched_at__isnull=True),
            endpoint_id=endpoint.pk,
        ).update(status=Status.CANCELLED, lease_until=None, claim_token=None)
    endpoint.enabled = enabled
    endpoint.revision += 1
    endpoint.save(update_fields=["enabled", "disabled_at", "revision", "updated_at"])
    return endpoint_metadata(endpoint)


def _page(queryset, *, page: int, page_size: int, render) -> dict:
    count = queryset.count()
    start = (page - 1) * page_size
    return {
        "results": [render(row) for row in queryset[start : start + page_size]],
        "count": count,
        "page": page,
        "page_size": page_size,
        "total_pages": ceil(count / page_size),
    }


def list_endpoints(*, principal: SkillPrincipal, page: int, page_size: int) -> dict:
    # Authorization and the listing both read the primary.
    with force_primary():
        require_webhook_admin(principal=principal)
        return _page(
            endpoints_for_scope(scope=principal.scope),
            page=page,
            page_size=page_size,
            render=endpoint_metadata,
        )


def list_deliveries(
    *, principal: SkillPrincipal, endpoint_id: UUID, page: int, page_size: int
) -> dict:
    with force_primary():
        require_webhook_admin(principal=principal)
        endpoint = endpoint_for_scope(scope=principal.scope, endpoint_id=endpoint_id)
        if endpoint is None:
            raise _not_found()
        return _page(
            deliveries_for_endpoint(scope=principal.scope, endpoint=endpoint),
            page=page,
            page_size=page_size,
            render=delivery_metadata,
        )
