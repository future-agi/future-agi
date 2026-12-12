import binascii
import ipaddress
import os
import uuid
from datetime import timedelta
from functools import partial
from typing import Any

import requests
import structlog
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.decorators import (
    api_view,
    authentication_classes,
    permission_classes,
)
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from accounts.authentication import (
    _CACHE_UNAVAILABLE_ERRORS,
    _cache_transport_category,
    _cache_unavailable_metadata,
    allows_no_organization,
    allows_no_workspace,
    decrypt_message,
    generate_encrypted_message,
    login_service_unavailable_result,
)
from accounts.invitation_authentication import InvitationAuthentication
from accounts.invite_tokens import invite_token_generator
from accounts.models import User
from accounts.models.auth_token import (
    PASSWORD_RESET_ORIGIN,
    PASSWORD_RESET_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    SOS_ORIGIN,
    AuthToken,
    AuthTokenOrigin,
    AuthTokenType,
)
from accounts.models.organization import Organization
from accounts.permissions import RefuseOrgApiKeyChanges
from accounts.serializers.contracts import (
    ACCOUNTS_ERROR_RESPONSES,
    AcceptInvitationPreviewResponseSerializer,
    AcceptInvitationRequestSerializer,
    AccountsBulkUserMutationItemSerializer,
    AccountsDirectMessageResponseSerializer,
    AccountsErrorResponseSerializer,
    AccountsMessageResponseSerializer,
    AccountsStringResultResponseSerializer,
    AccountsTokenPairResponseSerializer,
    AccountsUserProfileResponseSerializer,
    ChangePasswordRequestSerializer,
    ChangePasswordResponseSerializer,
    LogoutRequestSerializer,
    PasswordResetConfirmRequestSerializer,
    PasswordResetInitiateRequestSerializer,
    PasswordResetInitiateResponseSerializer,
    SignupRequestSerializer,
    SignupResponseSerializer,
    UserFullNameUpdateRequestSerializer,
    UserIdsRequestSerializer,
)
from accounts.serializers.user import UpdateUserSerializer
from accounts.services.auth_cache import (
    revoke_cached_access_token,
)
from accounts.services.auth_security_rate import (
    account_attempt_keys,
    clear_signin_pair,
    login_attempt_keys,
)
from accounts.services.hard_erase_lifecycle import identity_keys, lifecycle_lock
from accounts.services.identity_issuance import _exists, issue_membership
from accounts.services.invitation_links import (
    make_invitation_token,
    pending_invitation,
)
from accounts.services.offboarding import actor_outranks, offboard_organization_member
from accounts.services.token_service import issue_tokens
from accounts.services.two_factor_challenge import (
    clear_account_limits,
    invalidate_challenges,
)
from accounts.utils import (
    WorkEmailRequired,
    build_password_reset_link,
    first_signup,
    refresh_pending_invite_expiration,
)
from analytics.utils import (
    MixpanelEvents,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from saml2_auth.models import SAMLMetadataModel
from tfc.constants.email import SHARED_MAIL_PROVIDER_DOMAINS
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.ee_gating import is_oss
from tfc.permissions.rbac import IsOrganizationAdmin
from tfc.permissions.utils import get_org_membership
from tfc.settings.settings import RECAPTCHA_ENABLED, RECAPTCHA_SECRET_KEY, ssl
from tfc.utils.api_contracts import validated_api_request
from tfc.utils.client_ip import get_auth_peer, get_client_ip, trusted_proxies_configured
from tfc.utils.email import email_delivery_configured, email_helper
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.install_setup import manage_py_command
from tfc.utils.signup_mode import is_oss_public_signup_open
from tfc.utils.tenant_scope import counts_as_member

try:
    from ee.usage.utils.usage_entries import (
        create_organization_subscription_if_not_exists,
    )
except ImportError:
    create_organization_subscription_if_not_exists = None

logger = structlog.get_logger(__name__)
_gm = GeneralMethods()

_THROTTLED_ERROR_RESPONSES = {
    **ACCOUNTS_ERROR_RESPONSES,
    503: AccountsErrorResponseSerializer,
}


def oss_reset_unavailable_message() -> str:
    """What a self-hosted install without email delivery tells the person who
    asked for a reset. They are signed out and usually cannot reach the host,
    so they only learn who can help; the recovery steps go to the server log
    (``log_oss_reset_unavailable``)."""
    return (
        "This site can't send email, so we couldn't send a reset link. "
        "Ask your administrator to reset your password."
    )


def log_oss_reset_unavailable() -> None:
    """Give the host's administrator the recovery steps for the setup this
    install runs in. Names no account and carries no token: the same entry is
    logged whether or not the address has an account here."""
    logger.warning(
        "password_reset_email_unavailable",
        recovery_command=manage_py_command("reset_password --email <address>"),
        email_setting="MAILGUN_API_KEY",
        link_in_response_setting="OSS_RETURN_PASSWORD_RESET_LINK",
        hint=(
            "A password reset was requested but this deployment cannot send "
            "email. Set a new password from the host with the command in "
            "recovery_command, or configure email (MAILGUN_API_KEY). "
            "OSS_RETURN_PASSWORD_RESET_LINK=true returns reset links in the "
            "browser instead; use it only on a network where every caller is "
            "already trusted, since the link takes over the account it names."
        ),
    )


def _oss_reset_unavailable_response():
    log_oss_reset_unavailable()
    return _gm.success_response(
        {"message": oss_reset_unavailable_message(), "email_unavailable": True}
    )


def oss_reset_link_in_response() -> bool:
    """Whether ``initiate_password_reset`` may hand the reset link straight back
    to the caller.

    The endpoint is unauthenticated, and the link sets the password on the named
    account, so returning it makes anyone who can reach the instance able to take
    over any account on it. Off by default: an operator opts in only for a
    deployment where network reach already implies full trust.
    """
    return os.getenv("OSS_RETURN_PASSWORD_RESET_LINK", "false").lower() == "true"


class AccountActivationTokenGenerator(PasswordResetTokenGenerator):
    def _make_hash_value(self, user, timestamp):
        # ``ever_activated`` turns true on the first activation and stays true,
        # so a link stops working for good once the account has been active,
        # even after it is deactivated again.
        return (
            str(user.pk)
            + str(timestamp)
            + str(user.is_active)
            + str(user.ever_activated)
        )


account_activation_token = AccountActivationTokenGenerator()

INVALID_ACTIVATION_LINK_MESSAGE = "Activation link is invalid or has expired."


def _invalid_activation_link():
    # One answer for every refused link (unreadable, naming an account that
    # is not here or someone else's, already used, expired) so the endpoint
    # tells no one which it saw.
    return _gm.bad_request(INVALID_ACTIVATION_LINK_MESSAGE)


def _link_account_id(uidb64):
    """The account id the uid half of an emailed link names, or None when it
    cannot be read. No account is looked up here."""
    try:
        return uuid.UUID(force_str(urlsafe_base64_decode(uidb64)))
    except (binascii.Error, TypeError, UnicodeDecodeError, ValueError):
        return None


class _LinkedAccount:
    """What an activation token is signed over: an account id and whether
    the account was active, so a token can be checked before any read."""

    def __init__(self, pk, is_active):
        self.pk = pk
        self.is_active = is_active


def _activation_link_user_id(uidb64, token):
    """The account id an activation link names once its token checks out for
    that id, or None.

    No account is looked up here: whether the uid names an account stays out
    of the answer, so an unknown uid is refused like any bad token. The caller
    checks the token again on the stored account.
    """
    user_id = _link_account_id(uidb64)
    if user_id is None or not token:
        return None
    for state in (False, True):
        # The generator reads only pk and is_active from what it is given.
        account: Any = _LinkedAccount(user_id, state)
        if account_activation_token.check_token(account, str(token)):
            return user_id
    return None


def _recaptcha_refused(reason, level="warning", **fields):
    """Log one ``recaptcha_rejected`` event naming why a token was refused, and
    return False so callers can ``return _recaptcha_refused(...)``.

    ``fields`` carry only the verdict's own fields (action, score, hostname,
    error codes); never the token, the secret, an email or an IP address.
    """
    getattr(logger, level)("recaptcha_rejected", reason=reason, **fields)
    return False


def verify_recaptcha(token, action=None):
    """Verify the reCAPTCHA (v3) token with Google.

    A token passes only if Google says it is valid, its score is at least
    RECAPTCHA_MIN_SCORE, it was issued for ``action`` (when given) and, when
    RECAPTCHA_HOSTNAMES is set, for one of those hostnames.

    Disabled (the self-hosted default unless RECAPTCHA_SECRET_KEY is set) it
    passes without a network call. Enabled without a secret it fails closed:
    RECAPTCHA_ENABLED=true was asked for explicitly, so a missing key is a
    misconfiguration rather than a reason to skip the check.

    Every refusal logs one ``recaptcha_rejected`` event with a ``reason``:
    ``missing_secret``, ``missing_token``, ``verification_error`` (Google
    unreachable or an unreadable answer, logged at error level), ``invalid``
    (at error level when Google rejects the secret), ``action``, ``score`` or
    ``hostname``.
    """
    if not RECAPTCHA_ENABLED:
        logger.debug("recaptcha verification skipped (disabled)")
        return True

    secret_key = RECAPTCHA_SECRET_KEY
    if not secret_key:
        return _recaptcha_refused(
            "missing_secret",
            level="error",
            hint="set RECAPTCHA_SECRET_KEY or RECAPTCHA_ENABLED=false",
        )
    if not token:
        return _recaptcha_refused("missing_token")

    url = "https://www.google.com/recaptcha/api/siteverify"

    data = {"secret": secret_key, "response": token}

    try:
        response = requests.post(url, data=data, timeout=10)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("reCAPTCHA answer is not a JSON object")
    except Exception:
        # Google unreachable, an HTTP error status, a body that is not JSON or
        # not a JSON object: fail closed, at error level so a spike alerts.
        logger.exception("recaptcha_rejected", reason="verification_error")
        return False

    logger.info(
        "recaptcha_checked",
        success=result.get("success"),
        action=result.get("action"),
        score=result.get("score"),
        hostname=result.get("hostname"),
    )

    if result.get("success") is not True:
        error_codes = result.get("error-codes")
        error_codes = error_codes if isinstance(error_codes, list) else None
        # A rejected secret refuses every request, so log it at error level
        # like an unreachable Google; a bad token stays a warning.
        secret_rejected = any(
            code in ("missing-input-secret", "invalid-input-secret")
            for code in error_codes or ()
        )
        return _recaptcha_refused(
            "invalid",
            level="error" if secret_rejected else "warning",
            error_codes=error_codes,
        )
    if action and result.get("action") != action:
        return _recaptcha_refused(
            "action", expected=action, actual=result.get("action")
        )
    score = result.get("score")
    minimum = float(getattr(settings, "RECAPTCHA_MIN_SCORE", 0.5))
    if action == "signup":
        minimum = float(getattr(settings, "RECAPTCHA_SIGNUP_MIN_SCORE", minimum))
    if not isinstance(score, int | float) or score < minimum:
        return _recaptcha_refused("score", score=score, minimum=minimum)
    hostnames = getattr(settings, "RECAPTCHA_HOSTNAMES", ())
    if hostnames and str(result.get("hostname") or "").lower() not in hostnames:
        return _recaptcha_refused("hostname", hostname=result.get("hostname"))
    return True


SIGNUP_RATE_LIMIT_WINDOW_SECONDS = 24 * 60 * 60

# Shown when a sign-up cap is reached; they do not reveal the counts.
SIGNUP_CAP_MESSAGES = {
    "SIGNUP_IP_RATE_LIMITED": (
        "Too many accounts have been created from your network recently. "
        "Please try again later."
    ),
    "SIGNUP_DOMAIN_RATE_LIMITED": (
        "Too many accounts have been created for your email domain recently. "
        "Please try again later."
    ),
}


def _take_signup_slot(key):
    """Atomically count one signup against ``key``; returns the new count."""
    cache.add(key, 0, SIGNUP_RATE_LIMIT_WINDOW_SECONDS)
    try:
        return cache.incr(key)
    except ValueError:
        # The window expired between add and incr: start a new one.
        cache.add(key, 0, SIGNUP_RATE_LIMIT_WINDOW_SECONDS)
        return cache.incr(key)


def _refund_signup_slots(keys):
    """Give back the slots of a signup that did not create an account."""
    for key in keys:
        try:
            cache.decr(key)
        except ValueError:
            # The window already expired; nothing to give back.
            pass
        except _CACHE_UNAVAILABLE_ERRORS as exc:
            if _cache_transport_category(exc) is None:
                raise
            logger.warning(
                "auth_rate_limit_cache_unavailable",
                component="signup_rate_limit",
                fallback="not_refunded",
                **_cache_unavailable_metadata(exc),
            )
            return


def _signup_ip_bucket(client_ip):
    """The bucket the per-IP cap counts ``client_ip`` in, or None if it has none.

    An IPv4-mapped IPv6 address counts as its IPv4 address. Other IPv6
    addresses count per /64, the block one client is usually given. A
    loopback, link-local or unspecified address has no bucket: it is a hop
    inside the deployment, not a client, and every sign-up would share it.
    """
    try:
        address = ipaddress.ip_address(client_ip)
    except ValueError:
        return None
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.is_loopback or address.is_link_local or address.is_unspecified:
        return None
    if address.version == 6:
        return str(ipaddress.IPv6Network((int(address), 64), strict=False))
    return str(address)


def _signup_email_domain(email):
    """The lowercased domain of ``email``; internationalised names as punycode."""
    domain = email.rsplit("@", 1)[-1].lower()
    try:
        return domain.encode("idna").decode("ascii")
    except UnicodeError:
        return domain


def _reserve_signup_slots(request, email):
    """Count this signup against the caps on its client IP and email domain.

    Returns ``(refusal, reserved_keys)``. ``refusal`` is the response to send
    when a cap is already reached, and then nothing stays reserved. Otherwise
    it is None, and the caller refunds ``reserved_keys`` if no account is
    created, so only successful signups use up the caps.

    Without the cache the caps cannot be enforced, so signup answers 503, as
    the sign-up limit in ``AuthMonitoringMiddleware`` does.
    """
    client_ip, routable = get_client_ip(request)
    domain = _signup_email_domain(email)
    ip_limit = getattr(settings, "SIGNUP_MAX_PER_IP_PER_DAY", 3)
    domain_limit = (
        settings.SIGNUP_MAX_PER_FREE_MAIL_DOMAIN_PER_DAY
        if domain in SHARED_MAIL_PROVIDER_DOMAINS
        else getattr(settings, "SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY", 5)
    )
    # A private address (10/8, 172.16/12, 192.168/16) is what resolution falls
    # back to when it ends on a proxy inside the deployment, such as the
    # ingress pod. Counting it would put every sign-up in one bucket.
    ip_bucket = _signup_ip_bucket(client_ip) if routable else None
    if ip_bucket is None and ip_limit > 0:
        # One shared bucket would cap every such signup site-wide; the domain
        # cap still applies.
        try:
            ipaddress.ip_address(client_ip)
            reason = "non_public_client_ip"
        except ValueError:
            reason = "unreadable_client_ip"
        logger.warning("signup_ip_cap_skipped", reason=reason, domain=domain)
        ip_limit = 0
    caps = (
        (
            "ip",
            f"signup_created_ip_{ip_bucket}",
            ip_limit,
            "SIGNUP_IP_RATE_LIMITED",
        ),
        (
            "domain",
            f"signup_created_domain_{domain}",
            domain_limit,
            "SIGNUP_DOMAIN_RATE_LIMITED",
        ),
    )
    reserved = []
    try:
        for reason, key, limit, error_code in caps:
            if limit <= 0:
                continue
            count = _take_signup_slot(key)
            reserved.append(key)
            if count > limit:
                # Hand the keys over first so the handler below never gives
                # them back a second time.
                taken, reserved = reserved, []
                _refund_signup_slots(taken)
                logger.warning(
                    "signup_rate_limited", reason=reason, domain=domain, ip=client_ip
                )
                message = SIGNUP_CAP_MESSAGES[error_code]
                return (
                    _gm.custom_error_response(
                        status.HTTP_403_FORBIDDEN,
                        {"error": message, "error_code": error_code},
                    ),
                    [],
                )
    except _CACHE_UNAVAILABLE_ERRORS as exc:
        if _cache_transport_category(exc) is None:
            # No account is created on this path either.
            _refund_signup_slots(reserved)
            raise
        logger.warning(
            "auth_rate_limit_cache_unavailable",
            component="signup_rate_limit",
            fallback="service_unavailable",
            **_cache_unavailable_metadata(exc),
        )
        _refund_signup_slots(reserved)
        return (
            _gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                login_service_unavailable_result(),
            ),
            [],
        )
    return None, reserved


SIGNUP_DISABLED_MESSAGE = (
    "Public sign-up is disabled on this instance. "
    "Ask your administrator for an invitation."
)
SIGNUP_UNABLE_MESSAGE = (
    "Unable to complete sign-up. If you already have an account, "
    "please sign in or reset your password."
)
SIGNUP_CLOUD_SUCCESS_MESSAGE = (
    "User Created Successfully, Please Check your email to proceed"
)


def _owner_exists() -> bool:
    """True when at least one active organization Owner exists on this instance."""
    from accounts.models.organization_membership import OrganizationMembership

    if OrganizationMembership.no_workspace_objects.filter(
        role=OrganizationRoles.OWNER.value, is_active=True
    ).exists():
        return True
    return User.objects.filter(
        is_active=True, organization_role=OrganizationRoles.OWNER.value
    ).exists()


def _configured_signup_mode() -> str:
    """Return configured SIGNUP_MODE ('open', 'invite_only', or 'auto').

    Also honors ``AUTH_DISABLE_SIGNUP=true`` (Langfuse parity) as an alias for
    ``invite_only`` when ``SIGNUP_MODE`` is not explicitly set.
    """
    raw = getattr(settings, "SIGNUP_MODE", None)
    if raw is None:
        raw = os.getenv("SIGNUP_MODE", "")
    normalized = str(raw or "").strip().lower()
    if normalized in {"open", "invite_only"}:
        return normalized
    if normalized in {"closed", "disabled", "off", "false"}:
        return "invite_only"
    disable_flag = getattr(settings, "AUTH_DISABLE_SIGNUP", None)
    if disable_flag is None:
        disable_flag = os.getenv("AUTH_DISABLE_SIGNUP", "")
    if str(disable_flag).strip().lower() in {"true", "1", "yes", "on"}:
        return "invite_only"
    return "auto"


def is_public_signup_open() -> bool:
    """Whether unauthenticated public sign-up is currently open.

    - ``SIGNUP_MODE=open`` keeps public sign-up open (admin override).
    - ``SIGNUP_MODE=invite_only`` (or ``AUTH_DISABLE_SIGNUP=true``) closes it.
    - Default (``auto``): open on Cloud; on self-hosted (``is_oss()``), open
      until the first active Owner exists, then automatically locked to
      invite-only so an exposed instance cannot be joined by strangers.
    """
    mode = _configured_signup_mode()
    if mode == "open":
        return True
    if mode == "invite_only":
        return False
    if not is_oss():
        return True
    return not _owner_exists()


def _oss_signup_ip_bucket(request) -> str | None:
    """Client IP bucket for self-hosted OSS signup rate limiting.

    Unlike Cloud's public-only bucket, self-hosted installs frequently run on a
    LAN or behind a local reverse proxy, so private/loopback addresses are still
    bucketed (IPv4 exact, IPv6 /64) when no public IP is present.
    """
    client_ip, _ = get_client_ip(request)
    candidate = client_ip or request.META.get("REMOTE_ADDR") or ""
    try:
        address = ipaddress.ip_address(str(candidate).strip())
    except ValueError:
        return None
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.version == 6:
        return str(ipaddress.IPv6Network((int(address), 64), strict=False))
    return str(address)


def _reserve_oss_signup_ip_slot(request):
    """Apply a looser per-IP daily signup cap on self-hosted OSS installs."""
    raw_limit = getattr(settings, "SIGNUP_OSS_MAX_PER_IP_PER_DAY", None)
    if raw_limit is None:
        raw_env = os.getenv("SIGNUP_OSS_MAX_PER_IP_PER_DAY", "20")
        try:
            ip_limit = int(raw_env)
        except ValueError:
            ip_limit = 20
    else:
        ip_limit = int(raw_limit)
    if ip_limit <= 0:
        return None, []
    bucket = _oss_signup_ip_bucket(request)
    if bucket is None:
        return None, []
    key = f"signup_oss_created_ip_{bucket}"
    try:
        count = _take_signup_slot(key)
        if count > ip_limit:
            _refund_signup_slots([key])
            logger.warning("signup_oss_rate_limited", ip_bucket=bucket)
            return (
                _gm.custom_error_response(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    {
                        "error": SIGNUP_CAP_MESSAGES["SIGNUP_IP_RATE_LIMITED"],
                        "error_code": "SIGNUP_IP_RATE_LIMITED",
                    },
                ),
                [],
            )
    except _CACHE_UNAVAILABLE_ERRORS as exc:
        if _cache_transport_category(exc) is None:
            raise
        logger.warning(
            "auth_rate_limit_cache_unavailable",
            component="signup_oss_rate_limit",
            fallback="service_unavailable",
            **_cache_unavailable_metadata(exc),
        )
        return (
            _gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                login_service_unavailable_result(),
            ),
            [],
        )
    return None, [key]


def _login_payload(user):
    """The body ``POST /accounts/token/`` returns on a successful login, built for
    a user who has just signed up.

    OSS signup logs the new owner straight in, so the frontend should be able to
    treat the signup response exactly as it treats a login response — same
    fields, same routing decision — instead of special-casing the one endpoint.
    Selecting the organization here is part of that: login does it from the first
    active membership, and the auth layer reads it back on the next request.
    """
    org = user.organization
    if org:
        user.update_config(
            selected_organization_id=str(org.id),
            currentOrganizationId=str(org.id),
        )
    membership = get_org_membership(user)
    new_org = bool(
        org
        and org.is_new
        and membership
        and membership.role == OrganizationRoles.OWNER.value
    )

    return {**issue_tokens(user), "new_org": new_org}


_UNIFORM_OPEN_SIGNUP_MESSAGE = (
    "User Created Successfully, Please Check your email to proceed"
)


def _oss_public_signup_open() -> bool:
    """Return whether self-hosted OSS public sign-up is explicitly kept open."""
    return is_oss_public_signup_open()


def _signup_rate_limit_enabled() -> bool:
    """Apply sign-up IP/domain caps outside local dev (and OSS test fixtures)."""
    env_type = os.getenv("ENV_TYPE", "").strip().lower()
    if env_type == "local":
        return False
    if is_oss() and env_type == "test":
        return False
    return True


def _is_sos_access_session(request) -> bool:
    """Return True when the bearer token belongs to an SOS support session."""
    raw_header = request.META.get("HTTP_AUTHORIZATION", "")
    if not raw_header.startswith("Bearer "):
        return False
    token = raw_header[len("Bearer ") :].strip()
    if not token:
        return False
    try:
        decrypted = decrypt_message(token)
    except (AuthenticationFailed, ValueError, TypeError):
        return False
    token_id = decrypted.get("id")
    if not token_id:
        return False
    return AuthToken.objects.filter(
        id=token_id,
        auth_type=AuthTokenType.ACCESS.value,
        auth_origin=SOS_ORIGIN,
    ).exists()


CHANGE_PASSWORD_MAX_ATTEMPTS = 5
CHANGE_PASSWORD_WINDOW_SECONDS = 15 * 60


def _change_password_attempt_key(user_id) -> str:
    return f"change_password_failures:{user_id}"


@swagger_auto_schema(
    method="post",
    request_body=SignupRequestSerializer,
    responses={200: SignupResponseSerializer, **_THROTTLED_ERROR_RESPONSES},
)
@allows_no_organization
@api_view(["POST"])
@validated_api_request(
    request_serializer=SignupRequestSerializer,
    responses={200: SignupResponseSerializer, **_THROTTLED_ERROR_RESPONSES},
    document=False,
)
def user_signup(request):
    try:
        data = request.validated_data
        recaptcha_token = data.get("recaptcha_response", "")
        logger.info(
            "signup_request",
            host=request.get_host(),
            payload={
                k: v
                for k, v in request.data.items()
                if k not in ("password", "recaptcha_response")
            },
        )

        email = data.get("email", "")
        email = email.lower()

        # Log and reject deprecated account-update parameters (security hardening)
        if request.data.get("update_true") or request.data.get("old_email"):
            logger.warning(
                "signup_blocked_update_attempt",
                ip=(
                    get_client_ip(request)[0]
                    if trusted_proxies_configured()
                    else request.META.get(
                        "HTTP_X_FORWARDED_FOR", request.META.get("REMOTE_ADDR")
                    )
                ),
                email=email,
                old_email=bool(request.data.get("old_email")),
            )

        # Refuse public sign-up BEFORE checking whether the email exists, so
        # locked self-hosted installs never leak registered addresses.
        if not is_public_signup_open():
            logger.info("signup_refused_invite_only")
            return _gm.custom_error_response(
                status.HTTP_403_FORBIDDEN,
                {
                    "error": SIGNUP_DISABLED_MESSAGE,
                    "error_code": "SIGNUP_DISABLED",
                },
            )

        is_local = os.getenv("ENV_TYPE") == "local"

        if is_local or is_oss():
            logger.debug(
                "recaptcha verification skipped",
                reason="local environment" if is_local else "oss deployment",
            )
        elif not verify_recaptcha(recaptcha_token, action="signup"):
            # Client outcome; outages are logged by verify_recaptcha.
            logger.warning("signup_recaptcha_failed")
            return _gm.bad_request("reCAPTCHA verification failed")
        else:
            logger.info("recaptcha verification passed")

        oss_mode = is_oss()
        oss_open_mode = oss_mode and _oss_public_signup_open()
        any_user_exists = User.objects.using("default").exists() if oss_mode else False

        # Self-hosted OSS closes public sign-up once the first owner exists
        # unless an operator explicitly opts into SIGNUP_MODE=open or
        # OSS_ALLOW_PUBLIC_SIGNUP=true. Checked before any email lookup so
        # closed installs never enumerate registered addresses.
        if oss_mode and not oss_open_mode and any_user_exists:
            logger.warning(
                "oss_signup_closed_after_owner",
                ip=get_client_ip(request)[0],
            )
            return _gm.custom_error_response(
                status.HTTP_403_FORBIDDEN,
                {
                    "error": (
                        "Sign-up is closed on this instance. "
                        "Ask an administrator for an invitation."
                    ),
                    "error_code": "SIGNUP_CLOSED",
                },
            )

        reserved_slots = []
        if _signup_rate_limit_enabled():
            refused, reserved_slots = _reserve_signup_slots(request, email)
            if refused is not None:
                return refused

        # An existing account reserves its mailbox, including a legacy spelling.
        # Return a uniform response without confirming account existence.
        if User.objects.using("default").filter(email__iexact=email).exists():
            _refund_signup_slots(reserved_slots)
            if oss_open_mode or not oss_mode:
                # Open-mode OSS and Cloud return the exact same response for known
                # and unknown emails so public sign-up cannot enumerate accounts.
                return _gm.success_response({"message": _UNIFORM_OPEN_SIGNUP_MESSAGE})
            return _gm.bad_request(
                "Unable to complete sign-up with the provided details."
            )

        # Allowlist fields to prevent hidden-parameter attacks
        if oss_mode:
            allowed_fields = {
                "email",
                "full_name",
                "company_name",
                "password",
            }
        else:
            allowed_fields = {
                "email",
                "full_name",
                "company_name",
                "allow_email",
            }

        sanitized_data = {k: v for k, v in data.items() if k in allowed_fields}

        try:
            user = first_signup(sanitized_data)
        except Exception:
            # No account was created, so this signup does not count.
            _refund_signup_slots(reserved_slots)
            raise

        if oss_mode:
            if oss_open_mode and any_user_exists:
                # Open-mode OSS after first owner returns the exact same
                # uniform envelope for both known and unknown emails.
                return _gm.success_response({"message": _UNIFORM_OPEN_SIGNUP_MESSAGE})
            logger.info("signup_auto_login", email=email, user_id=str(user.id))
            try:
                from tfc.deployment_telemetry.events import record_event

                record_event(
                    "user_logged_in",
                    actor_type="human_user",
                    actor_id=user.id,
                    source="web",
                    organization_id=user.organization_id,
                )
            except Exception:
                logger.debug(
                    "deployment_telemetry_signup_login_event_failed", exc_info=True
                )
            return _gm.success_response(_login_payload(user), status=status.HTTP_200_OK)

        return _gm.success_response({"message": _UNIFORM_OPEN_SIGNUP_MESSAGE})

    except WorkEmailRequired as exc:
        logger.info(
            "signup_rejected_personal_email",
            email=request.data.get("email", "").lower(),
        )
        return _gm.bad_request(
            {
                "error": str(exc),
                "error_code": "SIGNUP_VALIDATION_FAILED",
                "field_errors": {"email": [str(exc)]},
            }
        )

    except DRFValidationError as exc:
        logger.info(
            "signup_validation_failed",
            email=request.data.get("email", "").lower(),
            errors=exc.detail,
        )
        return _gm.bad_request(
            {
                "error": "Signup validation failed",
                "error_code": "SIGNUP_VALIDATION_FAILED",
                "field_errors": exc.detail,
            }
        )

    except Exception:
        logger.exception("Error during signup")
        return _gm.bad_request("An error occurred during signup.")


@swagger_auto_schema(
    method="post",
    request_body=LogoutRequestSerializer,
    responses={200: AccountsMessageResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
)
@allows_no_organization
@api_view(["POST"])
@validated_api_request(
    request_serializer=LogoutRequestSerializer,
    responses={200: AccountsMessageResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
    document=False,
)
def user_logout(request):
    try:
        auth_token = (
            request.META.get("HTTP_AUTHORIZATION", "")
            .replace("Bearer", "")
            .replace(" ", "")
        )
        if not auth_token:
            return _gm.bad_request("No auth token provided.")

        decrypted_token_obj = decrypt_message(auth_token)
        token_id = decrypted_token_obj.get("id")
        try:
            auth_token_obj = AuthToken.objects.get(
                id=token_id, auth_type=AuthTokenType.ACCESS.value
            )
        except AuthToken.DoesNotExist:
            return _gm.bad_request("Invalid token id.")

        auth_token_obj.is_active = False
        auth_token_obj.save(update_fields=["is_active"])
        revoke_cached_access_token(token_id, cache_backend=cache)

        # Also revoke the presented refresh token if it belongs to this same user
        # (CWE-613: logout must not leave the session's refresh token live for 30 days).
        refresh_token = None
        if isinstance(getattr(request, "validated_data", None), dict):
            refresh_token = request.validated_data.get("refresh")
        if not refresh_token and isinstance(getattr(request, "data", None), dict):
            refresh_token = request.data.get("refresh")
        if isinstance(refresh_token, str) and refresh_token.strip():
            try:
                decrypted_refresh = decrypt_message(refresh_token.strip())
                refresh_id = decrypted_refresh.get("id")
                refresh_user_id = decrypted_refresh.get("user_id")
                if refresh_id and (
                    not refresh_user_id
                    or str(refresh_user_id) == str(auth_token_obj.user_id)
                ):
                    revoked = AuthToken.objects.filter(
                        id=refresh_id,
                        user_id=auth_token_obj.user_id,
                        auth_type=AuthTokenType.REFRESH.value,
                    ).update(is_active=False)
                    if revoked:
                        cache.delete(f"refresh_token_{refresh_id}")
            except Exception:
                # Unreadable or foreign refresh token must not block logging out the access token.
                pass

        return _gm.success_response({"message": "User logged out successfully."})
    except Exception:
        logger.exception("Error in user logout")
        return _gm.bad_request("Error in user logout.")


@allows_no_organization
@api_view(["GET"])
@permission_classes([AllowAny])
def activate_account(request, uidb64, token):
    # Rate-limit by IP: 10 requests per minute. Skipped in OSS mode where all
    # traffic shares a single IP (localhost / Docker gateway).
    if not is_oss():
        if trusted_proxies_configured():
            ip = get_client_ip(request)[0]
        else:
            ip = request.META.get(
                "HTTP_X_FORWARDED_FOR", request.META.get("REMOTE_ADDR", "")
            )
            if ip:
                ip = ip.split(",")[0].strip()
        rate_key = f"activate_account_rate:{ip}"
        attempts = cache.get(rate_key, 0)
        if attempts >= 10:
            return _gm.too_many_requests(
                "Too many activation attempts. Please try again later."
            )
        cache.set(rate_key, attempts + 1, timeout=60)

    try:
        # Malformed, unknown and foreign uids are refused like a bad token.
        user_id = _activation_link_user_id(uidb64, token)
        if user_id is None:
            return _invalid_activation_link()

        # The account is read only once a valid link for it is in hand. The
        # token is checked again on the stored account, so a link that was
        # already used (the account is active now) is refused the same way.
        user = User.objects.filter(pk=user_id).first()

        if user is not None and account_activation_token.check_token(user, token):
            # Allocate the new identity before acquiring the complete entry set.
            organization = Organization(
                name=user.email.split("@")[0] + " Org", region=settings.REGION
            )
            with lifecycle_lock(
                keys=identity_keys(organizations=[organization.pk], people=[user.pk])
            ):
                _exists(User, user.pk, "default")
                # Activate the user and save the new status
                user.is_active = True

                organization.save(force_insert=True)

                user.organization = organization
                user.organization_role = OrganizationRoles.OWNER.value
                user.save()

                # Create OrganizationMembership for RBAC (1-user-1-org invariant)
                from accounts.models.organization_membership import (
                    OrganizationMembership,
                )
                from tfc.constants.levels import Level

                issue_membership(
                    OrganizationMembership.objects,
                    "get_or_create",
                    user=user,
                    organization=organization,
                    defaults={
                        "role": OrganizationRoles.OWNER.value,
                        "level": Level.OWNER,
                        "is_active": True,
                    },
                )

                # create organization subscription (skipped when ee is absent)
                if create_organization_subscription_if_not_exists is not None:
                    create_organization_subscription_if_not_exists(organization)

            return Response(
                {"message": "Account successfully activated."},
                status=status.HTTP_200_OK,
            )
        else:
            return _invalid_activation_link()

    except Exception:
        logger.exception("Error during account activation")
        return _gm.internal_server_error_response(
            "An error occurred during account activation."
        )


def _signs_in_with_sso(user) -> bool:
    """Whether any organization the user is a live member of has an enabled IdP."""
    from accounts.models.organization_membership import OrganizationMembership

    organization_ids = OrganizationMembership.no_workspace_objects.filter(
        user=user, is_active=True
    ).values_list("organization_id", flat=True)
    return SAMLMetadataModel.no_workspace_objects.filter(
        deleted=False, is_enabled=True, organization_id__in=organization_ids
    ).exists()


@swagger_auto_schema(
    method="post",
    request_body=PasswordResetInitiateRequestSerializer,
    responses={
        200: PasswordResetInitiateResponseSerializer,
        **_THROTTLED_ERROR_RESPONSES,
    },
)
@allows_no_organization
@api_view(["POST"])
@validated_api_request(
    request_serializer=PasswordResetInitiateRequestSerializer,
    responses={
        200: PasswordResetInitiateResponseSerializer,
        **_THROTTLED_ERROR_RESPONSES,
    },
    document=False,
    reject_unknown_fields=True,
)
def initiate_password_reset(request):
    email = request.validated_data.get("email", None)
    if not email:
        return _gm.bad_request("Email is required.")
    email = email.lower()
    if email:
        try:
            # Use select_related to avoid N+1 query when accessing user.organization
            user = User.objects.select_related("organization").get(email=email)
            if user:
                # A deactivated account, or one that signs in through SSO (an
                # enabled IdP in any organization it is a live member of), has
                # no password to reset here. It gets the same response as any
                # other address, and no email is sent.
                if not user.is_active or _signs_in_with_sso(user):
                    raise User.DoesNotExist

                properties = get_mixpanel_properties(user=user)
                track_mixpanel_event(MixpanelEvents.RESET_PASS.value, properties)

                # A self-hosted install mails the link like Cloud does once
                # email delivery is configured; without it there is no way to
                # hand the link over short of the opt-in below.
                if (
                    is_oss()
                    and not oss_reset_link_in_response()
                    and not email_delivery_configured()
                ):
                    return _oss_reset_unavailable_response()

                # A reset link is its own token type: no bearer path accepts
                # it, and reset confirmation accepts nothing else.
                reset_token = AuthToken.objects.create(
                    user=user,
                    auth_type=AuthTokenType.PASSWORD_RESET.value,
                    is_active=True,
                    last_used_at=timezone.now(),
                    auth_origin=PASSWORD_RESET_ORIGIN,
                )
                token = generate_encrypted_message(
                    {"user_id": str(user.id), "id": str(reset_token.id)}
                )

                # Generate uidb64
                uidb64 = urlsafe_base64_encode(force_bytes(user.id))

                reset_link = build_password_reset_link(str(uidb64), token)

                # The link sets the account's password, so it is never logged;
                # the row id correlates this event with the confirmation.
                logger.info(
                    "password_reset_link_issued",
                    user_id=str(user.id),
                    reset_token_id=str(reset_token.id),
                )
                if is_oss() and oss_reset_link_in_response():
                    return _gm.success_response(
                        {
                            "message": "Use the link below to reset your password.",
                            "reset_link": reset_link,
                        }
                    )

                email_helper(
                    "Reset Password",
                    "reset_password.html",
                    {
                        "uid": str(uidb64),
                        "token": token,
                        "app_url": settings.APP_URL,
                        "ssl": ssl,
                    },
                    [user.email],
                )

                return _gm.success_response(
                    {
                        "message": f"If an account matches {email}, you will receive an email with instructions on how to reset your password shortly."
                    }
                )
        except User.DoesNotExist:
            if is_oss():
                # Naming the address only helps where the caller can act on the
                # answer. With the link withheld the response is identical for
                # every address, so the endpoint tells an anonymous caller
                # nothing about who has an account here.
                if oss_reset_link_in_response():
                    return _gm.bad_request(f"No account found for {email}.")
                if not email_delivery_configured():
                    return _oss_reset_unavailable_response()
            # Don't disclose that the user doesn't exist ,we just send a sucess response
            return _gm.success_response(
                {
                    "message": f"If an account matches {email}, you will receive an email with instructions on how to reset your password shortly."
                }
            )

    return _gm.bad_request("An error occurred, please try again.")


INVALID_RESET_LINK_MESSAGE = (
    "This password reset link is invalid or has expired. Please request a new one."
)


def _invalid_reset_link():
    # One answer for every refused link (unknown, a login or refresh token,
    # used, expired, someone else's, or naming an account that is not here)
    # so the endpoint tells no one which it saw.
    return _gm.forbidden_response(INVALID_RESET_LINK_MESSAGE)


def _reset_link_ids(uidb64, token):
    """The account id and token row id a reset link names, or None.

    None for a link that cannot be read or whose two halves name different
    accounts. No account is looked up here: whether the uid names an account
    stays out of the answer, so an unknown uid is refused like any bad link.
    """
    user_id = _link_account_id(uidb64)
    if user_id is None:
        return None
    try:
        claims = decrypt_message(str(token))
    except AuthenticationFailed:
        return None
    try:
        token_id = uuid.UUID(str(claims.get("id")))
        claimed_user_id = uuid.UUID(str(claims.get("user_id")))
    except (AttributeError, TypeError, ValueError):
        return None
    if claimed_user_id != user_id:
        return None
    return user_id, token_id


@swagger_auto_schema(
    method="post",
    request_body=PasswordResetConfirmRequestSerializer,
    responses={200: AccountsMessageResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
)
@allows_no_organization
@api_view(["POST"])
@validated_api_request(
    request_serializer=PasswordResetConfirmRequestSerializer,
    responses={200: AccountsMessageResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
    document=False,
    reject_unknown_fields=True,
)
def reset_password_confirm(request, uidb64, token):
    new_password = request.validated_data.get("new_password")
    repeat_password = request.validated_data.get("repeat_password")

    try:
        # Malformed, unknown and foreign uids are refused like a bad token.
        link_ids = _reset_link_ids(uidb64, token)
        if link_ids is None:
            return _invalid_reset_link()
        user_id, token_id = link_ids

        # Only a live reset link issued to this very user: the row's type,
        # owner and age decide, not just what the payload says.
        reset_token = (
            AuthToken.objects.filter(
                id=token_id,
                user_id=user_id,
                auth_type=AuthTokenType.PASSWORD_RESET.value,
                is_active=True,
                created_at__gte=timezone.now()
                - timedelta(minutes=PASSWORD_RESET_TOKEN_EXPIRATION_TIME_IN_MINUTES),
            )
            .exclude(auth_origin=AuthTokenOrigin.SAML)
            .first()
        )
        if reset_token is None:
            return _invalid_reset_link()

        # The account is read only once a live link for it is in hand.
        user = User.objects.filter(pk=user_id).first()
        if user is None:
            return _invalid_reset_link()

        # The user can correct these, so they leave the link usable.
        if new_password != repeat_password:
            return _gm.bad_request("Passwords do not match.")

        try:
            validate_password(new_password)
        except ValidationError as e:
            return _gm.bad_request("\n".join(e.messages))

        with transaction.atomic():
            # Re-read the account under a lock so a deactivation or an SSO
            # change since the link was issued is seen here. ``no_key`` still
            # orders this against other updates of the account, but does not
            # block a concurrent refresh from inserting an access row for it.
            user = User.objects.select_for_update(no_key=True).get(pk=user.pk)

            # A deactivated account, or one that now signs in through SSO, has
            # no password to set here. The link is spent and the account is
            # left exactly as it was.
            if not user.is_active or _signs_in_with_sso(user):
                AuthToken.objects.filter(id=reset_token.id).update(is_active=False)
                return _gm.forbidden_response("Invalid token.")

            if check_password(new_password, user.password):
                return _gm.bad_request(
                    "New password cannot be the same as the old password."
                )

            # The link sets a password once. Two uses of it are ordered by the
            # account lock above; only the first still finds its row active.
            consumed: int = AuthToken.objects.filter(
                id=reset_token.id, is_active=True
            ).update(is_active=False)
            if consumed != 1:
                return _gm.forbidden_response("Token has expired.")

            # Mark open second-step challenges as ended before the password
            # changes: if the mark cannot be written the reset is rolled back.
            # It is written again after commit, below.
            invalidate_challenges(user)

            # Setting a password never reactivates an account an admin deactivated.
            user.password = make_password(new_password)
            user.save()

            # A new password ends every existing session. Refresh credentials
            # go first: this update waits for any refresh in progress, which
            # holds its refresh row locked until its new access row commits.
            refresh_ids = list(
                AuthToken.objects.filter(
                    user=user, is_active=True, auth_type=AuthTokenType.REFRESH.value
                ).values_list("id", flat=True)
            )
            AuthToken.objects.filter(id__in=refresh_ids).update(is_active=False)

            # Any other reset link still out for this user dies with this one.
            AuthToken.objects.filter(
                user=user,
                is_active=True,
                auth_type=AuthTokenType.PASSWORD_RESET.value,
            ).update(is_active=False)

            # Revoke both session credentials so remembered browsers cannot
            # exchange a pre-reset refresh token for a new access token.
            token_ids = list(
                AuthToken.objects.filter(
                    user=user,
                    is_active=True,
                    auth_type__in=[
                        AuthTokenType.ACCESS.value,
                        AuthTokenType.REFRESH.value,
                    ],
                ).values_list("id", flat=True)
            )

            for token_id in token_ids:
                revoke_cached_access_token(str(token_id), cache_backend=cache)
                cache.delete(f"refresh_token_{str(token_id)}")

            AuthToken.objects.filter(id__in=token_ids).update(is_active=False)

        return _gm.success_response(
            {"message": "Password has been reset with the new password."}
        )

    except (ValueError, TypeError):
        # Invalid UUID format or type error
        return _invalid_reset_link()
    except Exception as e:
        # Check if it's a base64 decoding error
        if "binascii" in str(type(e).__module__) or "Incorrect padding" in str(e):
            return _invalid_reset_link()
        logger.exception("Error during password reset confirmation")
        return _gm.internal_server_error_response("An unexpected error occurred.")


# One answer for every invitation link that cannot be read, whatever the
# reason, so the answer never says which check failed. It tells the person
# what to do next.
INVITATION_LINK_REFUSAL = (
    "This invitation link is invalid or has expired. "
    "Ask the person who invited you to send it again from Settings > Members."
)

# A link mailed before invitations were bound to one invite carries a token of
# another shape. It gets its own sentence, chosen from the token alone before
# the account id is read, so the answer is the same whether or not the account
# or an invitation exists.
INVITATION_LINK_OUTDATED = (
    "This invitation link is from before an update. "
    "Ask the person who invited you to send it again."
)
INVITATION_LINK_OUTDATED_CODE = "invitation_link_outdated"


@swagger_auto_schema(
    method="post",
    request_body=ChangePasswordRequestSerializer,
    responses={
        200: ChangePasswordResponseSerializer,
        **_THROTTLED_ERROR_RESPONSES,
        429: AccountsErrorResponseSerializer,
    },
)
@api_view(["POST"])
@permission_classes([IsAuthenticated, RefuseOrgApiKeyChanges])
@validated_api_request(
    request_serializer=ChangePasswordRequestSerializer,
    responses={
        200: ChangePasswordResponseSerializer,
        **_THROTTLED_ERROR_RESPONSES,
        429: AccountsErrorResponseSerializer,
    },
    document=False,
    reject_unknown_fields=True,
)
def change_password(request):
    """Change the signed-in user's password after verifying their current password."""
    current_password = request.validated_data.get("current_password")
    new_password = request.validated_data.get("new_password")
    repeat_password = request.validated_data.get("repeat_password")

    if _is_sos_access_session(request):
        return _gm.forbidden_response(
            "Password cannot be changed during a support session."
        )

    if new_password != repeat_password:
        return _gm.bad_request("Passwords do not match.")

    attempt_key = _change_password_attempt_key(request.user.pk)
    try:
        failures = cache.get(attempt_key) or 0
    except _CACHE_UNAVAILABLE_ERRORS as exc:
        if _cache_transport_category(exc) is None:
            raise
        logger.warning(
            "auth_rate_limit_cache_unavailable",
            component="change_password_rate_limit",
            fallback="service_unavailable",
            **_cache_unavailable_metadata(exc),
        )
        return _gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            login_service_unavailable_result(),
        )

    if failures >= CHANGE_PASSWORD_MAX_ATTEMPTS:
        return _gm.custom_error_response(
            status.HTTP_429_TOO_MANY_REQUESTS,
            {
                "error": (
                    "Too many incorrect password attempts. Please try again later."
                ),
                "error_code": "CHANGE_PASSWORD_RATE_LIMITED",
            },
        )

    try:
        with transaction.atomic():
            user = User.objects.select_for_update(no_key=True).get(pk=request.user.pk)

            if (
                not user.is_active
                or _signs_in_with_sso(user)
                or not user.has_usable_password()
            ):
                return _gm.forbidden_response(
                    "Password cannot be changed for this account."
                )

            if not check_password(current_password, user.password):
                try:
                    cache.add(attempt_key, 0, CHANGE_PASSWORD_WINDOW_SECONDS)
                    cache.incr(attempt_key)
                except ValueError:
                    cache.set(attempt_key, 1, CHANGE_PASSWORD_WINDOW_SECONDS)
                except _CACHE_UNAVAILABLE_ERRORS as exc:
                    if _cache_transport_category(exc) is None:
                        raise
                return _gm.bad_request("Current password is incorrect.")

            try:
                validate_password(new_password, user=user)
            except ValidationError as exc:
                return _gm.bad_request("\n".join(exc.messages))

            if check_password(new_password, user.password):
                return _gm.bad_request(
                    "New password cannot be the same as the old password."
                )

            invalidate_challenges(user)

            user.password = make_password(new_password)
            user.save(update_fields=["password"])

            # Retire all existing sessions (refresh first, then access) before
            # minting a fresh pair for this caller.
            refresh_ids = list(
                AuthToken.objects.filter(
                    user=user, is_active=True, auth_type=AuthTokenType.REFRESH.value
                ).values_list("id", flat=True)
            )
            AuthToken.objects.filter(id__in=refresh_ids).update(is_active=False)

            access_ids = list(
                AuthToken.objects.filter(
                    user=user, is_active=True, auth_type=AuthTokenType.ACCESS.value
                ).values_list("id", flat=True)
            )
            AuthToken.objects.filter(id__in=access_ids).update(is_active=False)

            tokens = issue_tokens(user, accept_invites=False)

            transaction.on_commit(
                partial(clear_signin_pair, user.email, get_auth_peer(request))
            )

        for refresh_id in refresh_ids:
            cache.delete(f"refresh_token_{refresh_id}")
        for access_id in access_ids:
            cache.delete(f"access_token_{access_id}")
        cache.delete(attempt_key)
        clear_account_limits(user)
        cache.delete_many(
            [
                *account_attempt_keys(user.email),
                *login_attempt_keys(user.email, get_auth_peer(request)),
            ]
        )
        invalidate_challenges(user)

        return _gm.success_response(
            {
                "message": "Password changed successfully.",
                "access": tokens["access"],
                "refresh": tokens["refresh"],
            }
        )
    except User.DoesNotExist:
        return _gm.bad_request("User does not exist.")
    except Exception:
        logger.exception("Error during password change")
        return _gm.internal_server_error_response("An unexpected error occurred.")


@swagger_auto_schema(
    method="get",
    responses={
        200: AcceptInvitationPreviewResponseSerializer,
        **ACCOUNTS_ERROR_RESPONSES,
    },
)
@swagger_auto_schema(
    method="post",
    request_body=AcceptInvitationRequestSerializer,
    responses={200: AccountsTokenPairResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
)
@allows_no_organization
@api_view(["GET", "POST"])
@authentication_classes([InvitationAuthentication])
@validated_api_request(
    request_serializer=AcceptInvitationRequestSerializer,
    responses={200: AccountsTokenPairResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
    request_methods=["POST"],
    document=False,
    reject_unknown_fields=True,
)
def accept_invitation_mail(request, uidb64, token):
    """Accept an invitation link.

    GET  — validate the token without consuming it. Returns org info so the
           frontend can render a "Set Password" page.
    POST — set the user's password, activate the account, accept the invite,
           and return JWT tokens for auto-login.
    """
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.select_related("organization").get(pk=uid)

        if not invite_token_generator.check_token(user, token):
            return _gm.bad_request("Invitation link is invalid or has expired.")

        # A deactivated account stays inactive. Its link gets the same answer
        # as an invalid one, so the response does not tell the two apart.
        if user.is_deactivated:
            return _gm.bad_request("Invitation link is invalid or has expired.")

        # ------------------------------------------------------------------
        # Check if invite was cancelled - OrganizationInvite must be pending
        # ------------------------------------------------------------------
        from accounts.models.organization_invite import OrganizationInvite

        org = user.organization
        if not org:
            return _gm.bad_request("Invitation link is invalid or has expired.")

        if not OrganizationInvite.pending_for(user).filter(organization=org).exists():
            return _gm.bad_request("This invitation has been cancelled or expired.")

        # ------------------------------------------------------------------
        # Security check: If another user is logged in, reject the request.
        # This prevents User A from setting User B's password.
        # ------------------------------------------------------------------
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            try:
                access_token = auth_header.split(" ", 1)[1]
                token_data = decrypt_message(access_token)
                authenticated_user_id = token_data.get("user_id")
                if authenticated_user_id and str(authenticated_user_id) != str(user.id):
                    return _gm.custom_error_response(
                        status.HTTP_403_FORBIDDEN,
                        "You are logged in as a different user. Please logout first to use this invitation link.",
                        code="authenticated_user_mismatch",
                    )
            except Exception:
                # Token decryption failed - ignore and continue (treat as unauthenticated)
                pass

        org = user.organization
        org_name = org.display_name if org.display_name else org.name

        # ------------------------------------------------------------------
        # GET — validate only (do NOT call user.save(); that invalidates the
        #       token).
        # ------------------------------------------------------------------
        if request.method == "GET":
            return Response(
                {
                    "valid": True,
                    "email": user.email,
                    "org_name": org_name,
                },
                status=status.HTTP_200_OK,
            )

        # ------------------------------------------------------------------
        # POST — set password, activate, accept invite, return JWT tokens.
        # ------------------------------------------------------------------
        new_password = request.validated_data.get("new_password")
        repeat_password = request.validated_data.get("repeat_password")

        if not new_password or not repeat_password:
            return _gm.bad_request("Both password fields are required.")

        if new_password != repeat_password:
            return _gm.bad_request("Passwords do not match.")

        # The chosen password is checked against the invited account the link
        # names, as one of the checks the locked re-read below comes after.
        try:
            validate_password(new_password, user=user)
        except ValidationError as e:
            return _gm.bad_request("\n".join(e.messages))

        with transaction.atomic():
            # Re-read the account under a lock so a deactivation, or another
            # accept of this link, since the checks above is seen here. Every
            # refusal comes before anything is written.
            user = User.objects.select_for_update(no_key=True).get(pk=user.pk)
            if user.is_deactivated:
                return _gm.bad_request("Invitation link is invalid or has expired.")

            invite = (
                OrganizationInvite.pending_for(user)
                .select_for_update()
                .filter(organization_id=user.organization_id)
                .first()
            )
            if invite is None or org is None or user.organization_id != org.pk:
                return _gm.bad_request("This invitation has been cancelled or expired.")
            if not invite_token_generator.check_token(user, token, offer=invite):
                return _gm.bad_request("Invitation link is invalid or has expired.")

            # Only a pending invite inside its validity window is accepted. An
            # expired one activates and creates no membership and issues no
            # tokens: it gets the invalid link answer. The invite is the
            # offer bound to this account, found above.
            if invite.is_expired:
                return _gm.bad_request("Invitation link is invalid or has expired.")

            user.password = make_password(new_password)
            user.is_active = True
            user.save()  # this consumes the token

            # Accept the invite — activates OrganizationMembership and
            # WorkspaceMembership records created during dual-write.
            try:
                invite.accept(user)
            except ValueError:
                # accept() re-reads the invite under its lock. One that expired
                # or left Pending since the read above grants nothing, and the
                # password and activation written above are rolled back.
                transaction.set_rollback(True)
                return _gm.bad_request("Invitation link is invalid or has expired.")

            user.update_config(
                selected_organization_id=str(org.id),
                currentOrganizationId=str(org.id),
            )
            tokens = issue_tokens(user, accept_invites=False)

        # Determine if user has completed onboarding (role questionnaire).
        # Invited users who haven't set a role yet should be shown the
        # onboarding flow on first login.
        onboarding_completed = bool(user.role)

        return Response(
            {
                **tokens,
                "org_name": org_name,
                "message": f"Welcome to {org_name}!",
                "is_first_login": not onboarding_completed,
            },
            status=status.HTTP_200_OK,
        )

    except (binascii.Error, TypeError, UnicodeDecodeError, ValueError, ValidationError):
        return _gm.bad_request("Invitation link is invalid or has expired.")
    except User.DoesNotExist:
        return _gm.bad_request(
            "An Error Occured! Please ask your Administrator to Resend Invitation Link"
        )
    except Exception:
        logger.exception("Error processing invitation acceptance")
        return _gm.internal_server_error_response(
            "An error occurred while processing the invitation."
        )


@swagger_auto_schema(
    method="post",
    request_body=UserIdsRequestSerializer,
    responses={
        200: AccountsBulkUserMutationItemSerializer(many=True),
        **ACCOUNTS_ERROR_RESPONSES,
    },
)
@api_view(["POST"])
@permission_classes([IsAuthenticated, RefuseOrgApiKeyChanges, IsOrganizationAdmin])
@validated_api_request(
    request_serializer=UserIdsRequestSerializer,
    responses={
        200: AccountsBulkUserMutationItemSerializer(many=True),
        **ACCOUNTS_ERROR_RESPONSES,
    },
    document=False,
    reject_unknown_fields=True,
)
def resend_invitation_emails(request):
    user_ids = [str(user_id) for user_id in request.validated_data.get("user_ids", [])]
    responses = []

    # Resolve the actor's current organization for scoping
    organization = getattr(request, "organization", None) or request.user.organization

    for user_id in user_ids:
        try:
            # Org-scoping: only allow resending for users in the actor's organization
            user = User.objects.select_related("organization").get(
                pk=user_id, organization=organization
            )
            # A member removed from the organization answers as an unknown id,
            # before any token or email is made; a pending invitation still
            # counts.
            if not counts_as_member(user, organization):
                raise User.DoesNotExist

            if user and user.is_deactivated:
                # A deactivated account gets no new link: it comes back only
                # through Reactivate. The answer is the usual one.
                logger.info("invite_email_skipped_deactivated_account", user_id=user_id)
                responses.append(
                    {"user_id": user_id, "message": "Invitation email has been resent."}
                )
            elif user:
                logger.info("invite_email_resending", user_id=user_id)

                # Refresh the matching OrganizationInvite's expiry too, so
                # this bulk path behaves the same as the other resend
                # endpoints (#2437).
                refresh_pending_invite_expiration(organization, user.email)

                # Generate a token
                token = make_invitation_token(
                    user, pending_invitation(user, organization)
                )

                # Generate uidb64
                uidb64 = urlsafe_base64_encode(force_bytes(user.pk))

                email_helper(
                    f"You are invited by {user.organization.display_name if user.organization.display_name else user.organization.name} - Future AGI",
                    "member_invite.html",
                    {
                        "email": user.email,
                        "uid": str(uidb64),
                        "token": token,
                        "app_url": settings.APP_URL,
                        "ssl": ssl,
                    },
                    [user.email],
                )

                if settings.DEBUG:
                    logger.info("invite_email_resent", user_id=user_id)

                responses.append(
                    {"user_id": user_id, "message": "Invitation email has been resent."}
                )
        except User.DoesNotExist:
            responses.append({"user_id": user_id, "error": "User does not exist."})
        except Exception as e:  # noqa: BLE001 - per-user resend boundary
            # Mail errors can repeat the address or the link, so log the
            # failure class only, without the exception text or traceback.
            logger.error(
                "invite_email_resend_failed",
                user_id=user_id,
                error_type=type(e).__name__,
            )
            responses.append(
                {"user_id": user_id, "error": "Failed to send invitation."}
            )

    return Response(responses, status=status.HTTP_200_OK)


@swagger_auto_schema(
    method="delete",
    request_body=UserIdsRequestSerializer,
    responses={
        200: AccountsBulkUserMutationItemSerializer(many=True),
        **ACCOUNTS_ERROR_RESPONSES,
    },
)
@api_view(["DELETE"])
@permission_classes([IsAuthenticated, RefuseOrgApiKeyChanges, IsOrganizationAdmin])
@validated_api_request(
    request_serializer=UserIdsRequestSerializer,
    responses={
        200: AccountsBulkUserMutationItemSerializer(many=True),
        **ACCOUNTS_ERROR_RESPONSES,
    },
    document=False,
    reject_unknown_fields=True,
)
def delete_users(request):
    from tfc.permissions.utils import get_org_membership

    user_ids = [str(user_id) for user_id in request.validated_data.get("user_ids", [])]
    responses = []

    # Validate that user is not trying to delete themselves
    for user_id in user_ids:
        if user_id == str(request.user.id):
            return _gm.bad_request("Cannot delete your own account. Please try again.")

    organization = getattr(request, "organization", None) or request.user.organization
    actor_membership = get_org_membership(request.user)
    actor_role = Level.to_org_string(
        actor_membership.level_or_legacy if actor_membership else 0
    )

    for user_id in user_ids:
        try:
            # Only allow deleting users from the same organization: the
            # legacy organization field alone is not membership, so a member
            # removed from it answers like an id that does not exist; a
            # pending invitation still counts.
            user = User.objects.get(pk=user_id, organization=organization)
            if not counts_as_member(user, organization):
                raise User.DoesNotExist

            # Level check: actor must be strictly above the target's live,
            # stored or legacy rank (Owners can delete other Owners)
            if not actor_outranks(actor_role, user, organization):
                responses.append(
                    {
                        "user_id": user_id,
                        "error": "You cannot delete a user at or above your own level.",
                    }
                )
                continue

            offboard_organization_member(user, organization, actor=request.user)
            responses.append(
                {"user_id": user_id, "message": "User deleted successfully."}
            )
        except User.DoesNotExist:
            responses.append({"user_id": user_id, "error": "User does not exist."})
        except Exception:
            logger.exception("Failed to delete user_id=%s", user_id)
            responses.append({"user_id": user_id, "error": "Failed to delete user."})

    return Response(responses, status=status.HTTP_200_OK)


@swagger_auto_schema(
    method="post",
    request_body=UpdateUserSerializer,
    responses={
        200: AccountsStringResultResponseSerializer,
        **ACCOUNTS_ERROR_RESPONSES,
    },
)
@api_view(["POST"])
@permission_classes([IsAuthenticated, RefuseOrgApiKeyChanges])
@validated_api_request(
    request_serializer=UpdateUserSerializer,
    responses={
        200: AccountsStringResultResponseSerializer,
        **ACCOUNTS_ERROR_RESPONSES,
    },
    document=False,
    reject_unknown_fields=True,
)
def update_user(request):
    _gm = GeneralMethods()
    data = request.validated_data

    organization = getattr(request, "organization", None) or request.user.organization
    try:
        user = User.objects.get(pk=data["user_id"], organization=organization)
        # The legacy organization field alone is not membership: a member
        # removed from the organization answers as an unknown id.
        if not counts_as_member(user, organization):
            raise User.DoesNotExist
    except User.DoesNotExist:
        return _gm.bad_request("User does not exist.")

    update_fields = []

    if "name" in data:
        # Issue 2 fix: only allow name change if actor is the target user
        # or actor is Admin+ in the org.
        actor_membership = get_org_membership(request.user)
        actor_level = actor_membership.level_or_legacy if actor_membership else 0
        if request.user.pk != user.pk and actor_level < Level.ADMIN:
            return _gm.bad_request(
                "You can only change your own name, or you must be an admin."
            )
        user.name = data["name"]
        update_fields.append("name")

    if "organization_role" in data:
        from accounts.services.member_role_service import write_org_level
        from accounts.services.offboarding import organization_level
        from accounts.services.team_members import active_owner_count
        from accounts.utils import resolve_org_role

        # Only an Owner changes roles here, ranked by the live membership in
        # this organization, never by the account's organization_role or by
        # role text an older write left on the membership row.
        if resolve_org_role(request.user, organization) != OrganizationRoles.OWNER:
            return _gm.bad_request("Only owners can change roles in organization")

        # Organization roles only; a workspace role is not one.
        if data["organization_role"] not in Level.LEVEL_TO_ORG_STRING.values():
            return _gm.bad_request("Unknown organization role.")
        new_level = Level.STRING_TO_LEVEL[data["organization_role"]]

        with transaction.atomic():
            # Serialize the owner census with the other role routes.
            type(organization).objects.select_for_update().get(pk=organization.pk)
            if (
                new_level < Level.OWNER
                and organization_level(user, organization) >= Level.OWNER
                and active_owner_count(organization) <= 1
            ):
                return _gm.bad_request("Cannot demote the last owner.")
            if update_fields:
                user.save(update_fields=update_fields)
            # The level, the row's role text and the account field move together.
            write_org_level(
                organization=organization, target_user=user, new_level=new_level
            )
        return _gm.success_response("User updated successfully.")

    if update_fields:
        user.save(update_fields=update_fields)

    return _gm.success_response("User updated successfully.")


@swagger_auto_schema(
    method="post",
    request_body=UserFullNameUpdateRequestSerializer,
    responses={
        200: AccountsDirectMessageResponseSerializer,
        **ACCOUNTS_ERROR_RESPONSES,
    },
)
@allows_no_workspace("POST")
@api_view(["POST"])
@permission_classes([IsAuthenticated])
@validated_api_request(
    request_serializer=UserFullNameUpdateRequestSerializer,
    responses={
        200: AccountsDirectMessageResponseSerializer,
        **ACCOUNTS_ERROR_RESPONSES,
    },
    document=False,
    reject_unknown_fields=True,
)
def update_user_full_name(request):
    try:
        user = User.objects.get(pk=request.user.id)
    except User.DoesNotExist:
        return _gm.not_found("User does not exist.")

    # Extract data from the request
    name = request.validated_data.get("name")

    # Update user fields if provided
    if name:
        user.name = name
        user.save(update_fields=["name"])

    return Response(
        {"message": "User updated successfully."}, status=status.HTTP_200_OK
    )


@swagger_auto_schema(
    method="get",
    responses={200: AccountsUserProfileResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
)
@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_user_profile_details(request):
    try:
        # Use select_related to avoid N+1 query when accessing user.organization
        user = User.objects.select_related("organization").get(pk=request.user.id)
        # Handle case where user has no organization
        org_name = None
        if user.organization:
            org_name = user.organization.display_name or user.organization.name
        return Response(
            {
                "name": user.name,
                "email": user.email,
                "org_name": org_name,
            },
            status=status.HTTP_200_OK,
        )
    except User.DoesNotExist:
        return _gm.not_found("User does not exist.")
    except Exception:
        logger.exception("Error retrieving user profile")
        return _gm.internal_server_error_response(
            "An error occurred while retrieving profile."
        )
