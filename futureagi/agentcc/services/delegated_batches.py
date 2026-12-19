"""Batch grants and their job links are durable before gateway submission."""

import time
import uuid
from datetime import timedelta

import structlog
from django.db import transaction
from django.utils import timezone

try:
    from accounts.models.service_grant import (
        BatchCancellationIntent,
        BatchSubmissionIntent,
        ServiceGrant,
    )
except ImportError:
    from agentcc._compat.external import (
        BatchCancellationIntent,
        BatchSubmissionIntent,
        ServiceGrant,
    )
try:
    from accounts.services.service_grants import issue_person_grant, revoke_grants
except ImportError:
    from agentcc._compat.external import issue_person_grant, revoke_grants
from agentcc.models.batch_job import AgentccBatchJob
from agentcc.services.delegated_calls import CHAT_TIMEOUT, Delegation
from agentcc.services.gateway_client import GatewayClientError

logger = structlog.get_logger(__name__)

# The gateway runs a grant-backed batch's items as the delegated principal
# "dlg_<grant jti>"; their request logs carry it as api_key_id.
DELEGATED_KEY_PREFIX = "dlg_"


def submit(client, *, organization, user, workspace, requests, max_concurrency):
    from agentcc.services.batch_jobs import record_submitted

    deadline = time.monotonic() + CHAT_TIMEOUT
    batch_ref = uuid.uuid4()
    with transaction.atomic(durable=True):
        token, claims, grant = issue_person_grant(
            kind="batch",
            org=organization.pk,
            user=user.pk,
            workspace=getattr(workspace, "pk", None),
            sub="batch:" + str(batch_ref),
            ttl=86400,
        )
        AgentccBatchJob.objects.create(
            id=batch_ref,
            organization=organization,
            created_by=user,
            gateway_batch_id="pending-" + str(batch_ref),
            gateway_key_id="",
            total=len(requests),
        )
        # Allow the bounded submit and its last request envelope to expire before
        # an empty authoritative listing can establish that this job was lost.
        BatchSubmissionIntent.objects.create(
            grant=grant, next_attempt_at=timezone.now() + timedelta(seconds=120)
        )
    try:
        result = client.submit_delegated_batch(
            Delegation(token, claims, deadline=deadline), requests, max_concurrency
        )
        record_submitted(organization, result, user=user, grant=grant)
    except Exception as exc:
        # A lost response can still mean the batch was accepted. Preserve a
        # durable pending intent; the admin list can recover its dlg_<jti> id.
        revoke_grants(
            ServiceGrant.objects.filter(pk=grant.pk), reason="submission_unconfirmed"
        )
        if (
            isinstance(exc, GatewayClientError)
            and exc.status_code is not None
            and 400 <= exc.status_code < 500
        ):
            AgentccBatchJob.objects.filter(pk=batch_ref).update(
                status=AgentccBatchJob.FAILED,
                finished_at=timezone.now(),
                notified=True,
            )
        raise
    return result


def delegated_key_id(grant):
    """The gateway principal id a batch submitted under ``grant`` runs as."""
    return DELEGATED_KEY_PREFIX + grant.jti


def _answered_principal(result, grant):
    """(key_id, refusal): the answer's key_id when it names ``grant``'s own
    principal, else None with why ("absent" is not a refusal)."""
    key_id = result.get("key_id")
    if key_id is None:
        return None, None
    if not isinstance(key_id, str) or not key_id.startswith(DELEGATED_KEY_PREFIX):
        return None, "malformed"
    if key_id != delegated_key_id(grant):
        return None, "mismatch"
    return key_id, None


def link_submitted(organization, result, grant):
    batch_id = result.get("batch_id") if isinstance(result, dict) else None
    if not isinstance(batch_id, str) or not batch_id.strip() or len(batch_id) > 64:
        raise GatewayClientError(
            "The gateway accepted the batch but returned no batch id"
        )
    with transaction.atomic():
        # Serialize against revocation: an intent created during submission
        # receives the real gateway id here, never a transient memory update.
        grant = ServiceGrant.objects.select_for_update().get(pk=grant.pk)
        job = AgentccBatchJob.objects.select_for_update().get(
            pk=grant.batch_ref, organization=organization
        )
        job.gateway_batch_id = batch_id
        fields = ["gateway_batch_id", "updated_at"]
        # Name the principal the batch's items (and their request logs) ran
        # under. Only this grant's own dlg_<jti> is stored; an answer without
        # one, or naming another principal, still links the accepted batch so
        # it stays tracked and cancellable, and the job keeps "" (readers
        # resolve "" through the grant).
        key_id, refusal = _answered_principal(result, grant)
        if key_id is not None and job.gateway_key_id != key_id:
            job.gateway_key_id = key_id
            fields.append("gateway_key_id")
        job.save(update_fields=fields)
        BatchSubmissionIntent.objects.filter(grant=grant).update(
            resolved_at=timezone.now()
        )
        BatchCancellationIntent.objects.filter(grant=grant).update(
            gateway_batch_id=batch_id, next_attempt_at=timezone.now()
        )
    if refusal is not None:
        # The reason only: never the received value or the grant id.
        logger.warning("delegated_batch_principal_not_stored", reason=refusal)
    return job


def finish_grant(job):
    if getattr(ServiceGrant, "objects", None) is None:
        return
    revoke_grants(
        ServiceGrant.objects.filter(kind="batch", batch_ref=job.pk),
        reason="batch_ended",
    )
    now = timezone.now()
    AgentccBatchJob.objects.filter(pk=job.pk).update(key_revoked_at=now)
    job.key_revoked_at = now
    return True
