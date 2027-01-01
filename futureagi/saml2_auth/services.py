"""HTTP-free SAML services and trust-boundary helpers."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID
from xml.etree import ElementTree

import structlog
from django.conf import settings
from django.db import connection, models, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from accounts.authentication import generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenOrigin, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.services.token_service import record_last_login
from tfc.settings.settings import get_assertion_url, get_entity_id, get_name_id_format

if TYPE_CHECKING:
    from accounts.models.organization import Organization
    from saml2_auth.models import SAMLMetadataModel

security_logger = structlog.get_logger("saml2_auth.security")

# Starts the relay key of an attempt whose page redeems a one-time code. "." is
# never in secrets.token_urlsafe output, so no other relay key can start this way.
CODE_RELAY_PREFIX = "c."


class SamlDenied(Exception):
    """A deliberately non-sensitive failure reason for the SAML boundary."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class AssertionFacts:
    """The assertion facts that must stay true through final issuance."""

    not_on_or_after: datetime | None


def _match_ascii_users(raw_email: str, *, active_only: bool = False) -> list[User]:
    """Return stored accounts whose email is plain ASCII and equals raw_email ignoring ASCII case."""

    email = raw_email.strip()
    if not email or not email.isascii():
        return []
    wanted = email.lower()
    qs = User.objects.filter(email__iexact=email)
    if active_only:
        qs = qs.filter(is_active=True)
    pks = [
        pk
        for pk, stored in qs.values_list("pk", "email")
        if stored.isascii() and stored.lower() == wanted
    ]
    if len(pks) != 1:
        return []
    return list(User.objects.filter(pk=pks[0]))


def resolve_login_user(raw_email: str) -> User | None:
    """Resolve one active user without making user enumeration observable."""

    users = _match_ascii_users(raw_email, active_only=True)
    return users[0] if len(users) == 1 else None


def resolve_login_idp(user: User) -> SAMLMetadataModel | None:
    """Choose only an enabled IdP in one of the user's live organizations."""

    from saml2_auth.models import SAMLMetadataModel

    membership_org_ids = list(
        OrganizationMembership.no_workspace_objects.filter(
            user=user, is_active=True
        ).values_list("organization_id", flat=True)
    )
    candidates = list(
        SAMLMetadataModel.no_workspace_objects.filter(
            deleted=False,
            is_enabled=True,
            organization_id__in=membership_org_ids,
        )
    )
    if user.organization_id in membership_org_ids:
        preferred = next(
            (
                candidate
                for candidate in candidates
                if candidate.organization_id == user.organization_id
            ),
            None,
        )
        if preferred is not None:
            return preferred
    return candidates[0] if len(candidates) == 1 else None


def build_sp_client(idp_row: SAMLMetadataModel, acs_url: str | None = None) -> Any:
    """Build a strict client from the IdP row's metadata, entirely in memory."""

    from saml2 import BINDING_HTTP_POST, BINDING_HTTP_REDIRECT
    from saml2.client import Saml2Client
    from saml2.config import Config as Saml2Config

    assertion_url = acs_url or get_assertion_url
    settings = {
        "accepted_time_diff": 60,
        "entityid": get_entity_id,
        "metadata": {"inline": [idp_row.meta]},
        "service": {
            "sp": {
                "allow_unsolicited": False,
                "authn_requests_signed": False,
                "endpoints": {
                    "assertion_consumer_service": [
                        (assertion_url, BINDING_HTTP_REDIRECT),
                        (assertion_url, BINDING_HTTP_POST),
                    ]
                },
                "logout_requests_signed": True,
                "name_id_format": get_name_id_format,
                "want_assertions_or_response_signed": False,
                "want_assertions_signed": True,
                "want_response_signed": False,
            }
        },
    }
    try:
        config = Saml2Config().load(settings)
        config.allow_unknown_attributes = True
        return Saml2Client(config=config)
    except Exception:
        raise SamlDenied("idp_unavailable") from None


def resolve_assertion_user(identity: dict[str, list[str]], name_id: str | None) -> User:
    """Resolve a single account from a parsed assertion without provisioning."""

    email_values = identity.get("email", []) if identity else []
    email = email_values[0] if email_values else name_id
    if not email:
        raise SamlDenied("identity_missing")
    users = _match_ascii_users(email, active_only=False)
    if len(users) != 1:
        raise SamlDenied("identity_missing")
    return users[0]


def require_active_membership(
    user: User, organization: Organization
) -> OrganizationMembership:
    """Return the one live membership that permits an IdP-scoped login."""

    try:
        return OrganizationMembership.no_workspace_objects.get(
            user=user, organization=organization, is_active=True
        )
    except OrganizationMembership.DoesNotExist:
        raise SamlDenied("no_membership") from None


def _saml_deadline(value: Any) -> datetime | None:
    if value in (None, 0, "0"):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=UTC)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    raise ValueError("Unsupported SAML deadline")


def verify_assertion_bindings(
    authn_response: Any, attempt: Any, idp: SAMLMetadataModel
) -> AssertionFacts:
    """Check bindings pysaml2 does not enforce when no request context is given.

    The function intentionally receives a duck-typed attempt so it can be used
    after the login-state migration without coupling this trust primitive to a
    persistence implementation.
    """

    response = getattr(authn_response, "response", None)
    assertion = getattr(response, "assertion", None)
    assertions = assertion if isinstance(assertion, list) else [assertion]
    if len(assertions) != 1 or assertions[0] is None:
        raise SamlDenied("response_invalid")
    if getattr(response, "in_response_to", None) != attempt.request_id:
        raise SamlDenied("response_invalid")
    if getattr(response, "destination", None) != get_assertion_url:
        raise SamlDenied("response_invalid")
    if getattr(authn_response, "issuer", lambda: None)() != _metadata_entity_id(idp):
        raise SamlDenied("response_invalid")

    assertion_value = assertions[0]
    conditions = getattr(assertion_value, "conditions", None)
    restrictions = (
        getattr(conditions, "audience_restriction", None) if conditions else None
    )
    audiences = [
        audience.text
        for restriction in restrictions or []
        for audience in (getattr(restriction, "audience", None) or [])
        if getattr(audience, "text", None)
    ]
    if not conditions or get_entity_id not in audiences:
        raise SamlDenied("response_invalid")

    confirmations = (
        getattr(getattr(assertion_value, "subject", None), "subject_confirmation", None)
        or []
    )
    bearer_data = [
        confirmation.subject_confirmation_data
        for confirmation in confirmations
        if getattr(confirmation, "method", None)
        == "urn:oasis:names:tc:SAML:2.0:cm:bearer"
        and getattr(confirmation, "subject_confirmation_data", None) is not None
    ]
    if not bearer_data:
        raise SamlDenied("response_invalid")
    if any(
        data.in_response_to != attempt.request_id
        or data.recipient != get_assertion_url
        or not data.not_on_or_after
        for data in bearer_data
    ):
        raise SamlDenied("response_invalid")
    # pysaml2's aggregate not_on_or_after is 0 when Conditions has no expiry;
    # it is not the Unix epoch, nor does it include bearer confirmation expiry.
    # Carry the earliest explicit signed deadline through to final issuance.
    deadlines = [data.not_on_or_after for data in bearer_data]
    if getattr(conditions, "not_on_or_after", None):
        deadlines.append(conditions.not_on_or_after)
    try:
        expiries = [_saml_deadline(value) for value in deadlines]
        expiries = [expiry for expiry in expiries if expiry is not None]
        if not expiries:
            raise ValueError("Missing SAML expiry")
    except (ValueError, TypeError, AttributeError, OverflowError):
        raise SamlDenied("response_invalid") from None
    not_on_or_after = min(expiries).astimezone(UTC)
    if not_on_or_after <= timezone.now():
        raise SamlDenied("response_invalid")
    return AssertionFacts(not_on_or_after=not_on_or_after)


def _metadata_entity_id(idp: SAMLMetadataModel) -> str | None:
    """Read only the IdP entity identifier from the row's inline metadata."""

    try:
        return ElementTree.fromstring(idp.meta).attrib.get("entityID")
    except Exception:
        raise SamlDenied("idp_unavailable") from None


def validate_next_path(value: str | None) -> str:
    """Accept only a bounded, same-origin relative post-login path."""

    default = "/dashboard/develop"
    if not value or len(value) > 512:
        return default
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return default
    return value


def stale_binder_cookies(cookies: Mapping[str, str]) -> list[str]:
    """Find stale browser binders without scanning the attempt table or evicting rows.

    Check at most one browser-cap batch per request. Unchecked cookies continue
    to count toward capacity, and a denied start still clears the checked stale
    ones. UUID prefix ranges use the primary-key index, not a text prefix cast.
    """

    from saml2_auth.models import SamlLoginAttempt
    from saml2_auth.oauth_state import saml_binder_cookie_prefix

    now = timezone.now()
    cookie_prefix = saml_binder_cookie_prefix()
    names = [name for name in cookies if name.startswith(cookie_prefix)]
    stale = []
    for name in names[: settings.SAML_MAX_PENDING_COOKIES_PER_BROWSER]:
        prefix = name.removeprefix(cookie_prefix)
        if len(prefix) != 16 or any(char not in "0123456789abcdef" for char in prefix):
            stale.append(name)
            continue
        attempts = list(
            SamlLoginAttempt.objects.filter(
                id__gte=UUID(hex=prefix + "0" * 16),
                id__lte=UUID(hex=prefix + "f" * 16),
            ).only("binder_hash", "state", "expires_at")[:2]
        )
        # Preserve an ambiguous prefix rather than risk clearing a live binder.
        if len(attempts) > 1:
            continue
        attempt = attempts[0] if attempts else None
        if (
            attempt is None
            or attempt.expires_at <= now
            or attempt.state
            not in {
                SamlLoginAttempt.State.PENDING,
                SamlLoginAttempt.State.CLAIMED,
            }
            or not hmac.compare_digest(
                hashlib.sha256(cookies[name].encode()).hexdigest(), attempt.binder_hash
            )
        ):
            stale.append(name)
    return stale


def attempt_redeems_code(attempt: Any) -> bool:
    """Whether the page that started ``attempt`` redeems a one-time code.

    Read from the stored attempt. A RelayState changed on the way names no
    attempt, so it is refused before this is asked.
    """

    return bool(attempt.relay_key.startswith(CODE_RELAY_PREFIX))


def admit_attempt(
    *,
    user: User,
    idp: SAMLMetadataModel,
    binder: str,
    next_path: str,
    redeems_code: bool = False,
) -> Any:
    """TX-I: bound, per-user admission for a new login attempt."""

    from saml2_auth.models import SamlLoginAttempt, SamlResponseCandidate

    now = timezone.now()
    retention_cutoff = now - timedelta(seconds=settings.SAML_ATTEMPT_RETENTION_SECONDS)
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                ["saml_attempt_capacity"],
            )
        _delete_limited(SamlResponseCandidate, "expires_at__lt", now)
        _delete_limited(SamlLoginAttempt, "expires_at__lt", retention_cutoff)
        if SamlLoginAttempt.objects.count() >= settings.SAML_MAX_ATTEMPT_ROWS:
            raise SamlDenied("capacity")
        # Initiation needs only an email, so refusing at the cap would let
        # anyone lock a user out of SSO. Drop the user's oldest attempts
        # instead; the user's row count stays bounded either way.
        window = SamlLoginAttempt.objects.filter(
            user_hint=user,
            created_at__gt=now - timedelta(seconds=settings.SAML_ATTEMPT_TTL_SECONDS),
        ).order_by("created_at", "id")
        excess = window.count() - settings.SAML_MAX_ATTEMPTS_PER_USER_PER_TTL + 1
        if excess > 0:
            no_candidates = ~Exists(
                SamlResponseCandidate.objects.filter(attempt_id=OuterRef("pk"))
            )
            evict_ids = list(
                window.filter(no_candidates)
                .select_for_update(skip_locked=True)
                .values_list("id", flat=True)[:excess]
            )
            if evict_ids:
                SamlLoginAttempt.objects.filter(
                    no_candidates, id__in=evict_ids
                ).delete()
        return SamlLoginAttempt.objects.create(
            relay_key=(CODE_RELAY_PREFIX if redeems_code else "")
            + secrets.token_urlsafe(32),
            request_id=f"pending-{secrets.token_urlsafe(32)}",
            idp=idp,
            organization_id=idp.organization_id,
            user_hint=user,
            binder_hash=hashlib.sha256(binder.encode()).hexdigest(),
            next_path=validate_next_path(next_path),
            expires_at=now + timedelta(seconds=settings.SAML_ATTEMPT_TTL_SECONDS),
        )


def update_attempt_request_id(attempt: Any, request_id: str) -> None:
    """Persist the request id returned by pysaml2 after TX-I commits."""

    from saml2_auth.models import SamlLoginAttempt

    if not request_id or len(request_id) > 128:
        raise SamlDenied("response_invalid")
    SamlLoginAttempt.objects.filter(id=attempt.id, state="pending").update(
        request_id=request_id
    )
    attempt.request_id = request_id


def store_candidate(*, attempt: Any, payload: bytes) -> Any:
    """TX-C: save bounded response material without consuming the attempt."""

    from saml2_auth.models import SamlLoginAttempt, SamlResponseCandidate

    now = timezone.now()
    if len(payload) > settings.SAML_MAX_RESPONSE_BYTES:
        raise SamlDenied("acs_malformed")
    with transaction.atomic():
        locked_attempt = SamlLoginAttempt.objects.select_for_update().get(id=attempt.id)
        if (
            locked_attempt.state != SamlLoginAttempt.State.PENDING
            or locked_attempt.expires_at <= now
        ):
            raise SamlDenied("attempt_unavailable")
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                ["saml_candidate_capacity"],
            )
        _delete_limited(SamlResponseCandidate, "expires_at__lt", now)
        live_candidates = SamlResponseCandidate.objects.filter(expires_at__gt=now)
        candidate_rows = live_candidates.count()
        candidate_bytes = (
            live_candidates.aggregate(total=models.Sum("payload_bytes"))["total"] or 0
        )
        if (
            candidate_rows >= settings.SAML_MAX_CANDIDATE_ROWS
            or candidate_bytes + len(payload) > settings.SAML_MAX_CANDIDATE_BYTES
        ):
            raise SamlDenied("capacity")
        if (
            locked_attempt.candidate_count
            >= settings.SAML_MAX_CANDIDATES_PER_ATTEMPT_LIFETIME
            or SamlResponseCandidate.objects.filter(
                attempt=locked_attempt, expires_at__gt=now
            ).count()
            >= settings.SAML_MAX_CANDIDATES_PER_ATTEMPT
        ):
            raise SamlDenied("candidate_capacity")
        locked_attempt.candidate_count += 1
        locked_attempt.save(update_fields=["candidate_count"])
        return SamlResponseCandidate.objects.create(
            candidate_key=secrets.token_urlsafe(32),
            attempt=locked_attempt,
            payload=payload,
            payload_bytes=len(payload),
            expires_at=now + timedelta(seconds=settings.SAML_CANDIDATE_TTL_SECONDS),
        )


def claim_attempt(*, candidate_key: str, binder: str) -> tuple[Any, bytes]:
    """TX-A: atomically prove browser possession and claim one response."""

    from saml2_auth.models import SamlLoginAttempt, SamlResponseCandidate

    now = timezone.now()
    with transaction.atomic():
        try:
            candidate = SamlResponseCandidate.objects.select_for_update().get(
                candidate_key=candidate_key
            )
        except SamlResponseCandidate.DoesNotExist:
            raise SamlDenied("candidate_unavailable") from None
        attempt = SamlLoginAttempt.objects.select_for_update().get(
            id=candidate.attempt_id
        )
        if candidate.expires_at <= now:
            raise SamlDenied("candidate_unavailable")
        if attempt.state != SamlLoginAttempt.State.PENDING or attempt.expires_at <= now:
            raise SamlDenied("attempt_unavailable")
        binder_hash = hashlib.sha256(binder.encode()).hexdigest()
        if not hmac.compare_digest(binder_hash, attempt.binder_hash):
            raise SamlDenied("browser_mismatch")
        payload = bytes(candidate.payload)
        metadata_sha256 = hashlib.sha256(attempt.idp.meta.encode()).hexdigest()
        idp_generation = attempt.idp.security_generation
        updated = SamlLoginAttempt.objects.filter(
            id=attempt.id,
            state=SamlLoginAttempt.State.PENDING,
            expires_at__gt=now,
        ).update(
            state=SamlLoginAttempt.State.CLAIMED,
            claimed_at=now,
            idp_meta_sha256=metadata_sha256,
            idp_generation=idp_generation,
        )
        candidate.delete()
        if updated != 1:
            raise SamlDenied("attempt_unavailable")
        attempt.state = SamlLoginAttempt.State.CLAIMED
        attempt.idp_meta_sha256 = metadata_sha256
        attempt.idp_generation = idp_generation
        return attempt, payload


def record_failure(attempt_id: Any, reason: str) -> None:
    """TX-F: terminally record a failed claim without exposing raw data."""

    from saml2_auth.models import SamlLoginAttempt

    SamlLoginAttempt.objects.filter(
        id=attempt_id, state=SamlLoginAttempt.State.CLAIMED
    ).update(
        state=SamlLoginAttempt.State.FAILED,
        deny_reason=reason[:32],
        finished_at=timezone.now(),
    )


def issue_token(
    *, attempt_id: Any, user: User, not_on_or_after: datetime | None
) -> str:
    """TX-B: revalidate the login's live tenancy state and mint one credential."""

    from saml2_auth.models import SamlLoginAttempt, SAMLMetadataModel

    with transaction.atomic():
        try:
            idp_id = SamlLoginAttempt.objects.only("idp_id").get(id=attempt_id).idp_id
            idp = SAMLMetadataModel.objects.select_for_update().get(id=idp_id)
            attempt = SamlLoginAttempt.objects.select_for_update().get(id=attempt_id)
        except SamlLoginAttempt.DoesNotExist:
            raise SamlDenied("attempt_unavailable") from None
        except SAMLMetadataModel.DoesNotExist:
            raise SamlDenied("idp_changed") from None
        now = timezone.now()
        if (
            attempt.state != SamlLoginAttempt.State.CLAIMED
            or attempt.expires_at <= now
            or (not_on_or_after is not None and not_on_or_after <= now)
        ):
            raise SamlDenied("attempt_unavailable")
        if (
            idp.deleted
            or not idp.is_enabled
            or idp.organization_id != attempt.organization_id
            or hashlib.sha256(idp.meta.encode()).hexdigest() != attempt.idp_meta_sha256
            or idp.security_generation != attempt.idp_generation
        ):
            raise SamlDenied("idp_changed")
        _tx_b_barrier("after_idp")
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM accounts_user WHERE id = %s AND is_active FOR SHARE",
                [str(user.id)],
            )
            if cursor.fetchone() is None:
                raise SamlDenied("user_inactive")
        _tx_b_barrier("after_user")
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id FROM accounts_organization_membership
                WHERE user_id = %s AND organization_id = %s
                  AND is_active AND deleted = false
                FOR SHARE
                """,
                [str(user.id), str(attempt.organization_id)],
            )
            if cursor.fetchone() is None:
                raise SamlDenied("no_membership")
        _tx_b_barrier("after_member")
        # User/membership locks can block past the deadline checked above.
        # Re-read the clock only after all authorization locks are held.
        now = timezone.now()
        if attempt.expires_at <= now or (
            not_on_or_after is not None and not_on_or_after <= now
        ):
            raise SamlDenied("attempt_unavailable")
        token = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            last_used_at=now,
            is_active=True,
            auth_origin=AuthTokenOrigin.SAML,
            scoped_organization_id=attempt.organization_id,
            origin_idp=idp,
            origin_idp_generation=idp.security_generation,
        )
        record_last_login(user, at=now)
        SamlLoginAttempt.objects.filter(id=attempt.id).update(
            state=SamlLoginAttempt.State.CONSUMED,
            finished_at=now,
        )
        organization_id = attempt.organization_id
    security_logger.info(
        "saml_login_succeeded",
        org_id=str(organization_id),
        user_id=str(user.id),
    )
    return generate_encrypted_message({"user_id": str(user.id), "id": str(token.id)})


def _tx_b_barrier(stage: str) -> None:
    """Opt-in test-only TX-B interleaving hook; a no-op in production."""

    if os.getenv("SAML_TX_B_BARRIERS_ENABLED", "").lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_lock(hashtext(%s))", [f"saml_tx_b_barrier:{stage}"]
        )
        cursor.execute(
            "SELECT pg_advisory_unlock(hashtext(%s))", [f"saml_tx_b_barrier:{stage}"]
        )


def delete_expired_batch(model: Any, before: datetime, limit: int) -> int:
    """Delete up to ``limit`` unlocked expired rows inside the active transaction.

    For ``SamlLoginAttempt``, skips any attempt that still has an attached
    ``SamlResponseCandidate`` and re-checks that predicate at delete time so
    cleanup never cascade-deletes stored SAML responses.
    """
    from saml2_auth.models import SamlLoginAttempt, SamlResponseCandidate

    filters: dict[str, Any] = {"expires_at__lt": before}
    if model is SamlLoginAttempt:
        no_candidates = ~Exists(
            SamlResponseCandidate.objects.filter(attempt_id=OuterRef("pk"))
        )
        ids = list(
            model.objects.select_for_update(skip_locked=True)
            .filter(no_candidates, **filters)
            .order_by("expires_at", "id")
            .values_list("id", flat=True)[:limit]
        )
        if not ids:
            return 0
        count, _ = model.objects.filter(no_candidates, id__in=ids, **filters).delete()
        return int(count)

    ids = list(
        model.objects.select_for_update(skip_locked=True)
        .filter(**filters)
        .order_by("expires_at", "id")
        .values_list("id", flat=True)[:limit]
    )
    if not ids:
        return 0
    count, _ = model.objects.filter(id__in=ids, **filters).delete()
    return int(count)


def _delete_limited(model: Any, lookup: str, before: datetime) -> None:
    delete_expired_batch(model, before, settings.SAML_INLINE_CLEANUP_ROWS)
