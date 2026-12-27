"""Maintenance activities for bounded SAML login state."""

from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from saml2_auth.models import SamlLoginAttempt, SamlResponseCandidate
from saml2_auth.services import delete_expired_batch
from tfc.temporal.drop_in import temporal_activity


@temporal_activity(time_limit=300, queue="default")
def purge_login_state():
    """Reclaim expired response material and retained terminal attempts."""

    now = timezone.now()
    attempt_cutoff = now - timedelta(seconds=settings.SAML_ATTEMPT_RETENTION_SECONDS)
    deleted_candidates = _purge_in_batches(SamlResponseCandidate, now)
    deleted_attempts = _purge_in_batches(SamlLoginAttempt, attempt_cutoff)
    return {"candidates": deleted_candidates, "attempts": deleted_attempts}


def _purge_in_batches(model, before):
    deleted = 0
    for _ in range(50):
        with transaction.atomic():
            count = delete_expired_batch(model, before, 1000)
        if not count:
            break
        deleted += count
    return deleted
