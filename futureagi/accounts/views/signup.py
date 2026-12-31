import binascii
import hashlib
import ipaddress
import os
import uuid
from datetime import timedelta
from functools import partial

import requests
import structlog
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from accounts import key_cache
from accounts.authentication import (
    _CACHE_UNAVAILABLE_ERRORS,
    _cache_transport_category,
    _cache_unavailable_metadata,
    decrypt_message,
    login_service_unavailable_result,
)
from accounts.invite_tokens import invite_token_generator
from accounts.models import OrgApiKey, User
from accounts.models.auth_token import (
    PASSWORD_RESET_PURPOSE,
    PASSWORD_RESET_TOKEN_EXPIRATION_MINUTES,
    SOS_ORIGIN,
    WELCOME_LINK_CLAIM,
    WELCOME_LINK_EXPIRATION_MINUTES,
    AuthToken,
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
from accounts.services.auth_security_rate import (
    account_attempt_keys,
    clear_signin_pair,
    login_attempt_keys,
)
from accounts.services.builder_plan_limit import (
    enforce_new_builder_seats,
    is_builder_level,
    is_builder_role_string,
)
from accounts.services.cache_after_commit import cache_after_commit
from accounts.services.credentials_since_invite import (
    INVITE_PASSWORD_SET_AT,
    PASSWORD_RESET_AT,
    send_password_changed_notice,
    stamp_config,
)
from accounts.services.invite_grants import InviteGrantRefused
from accounts.services.password_reset import (
    PasswordResetUnavailable,
    enqueue_password_reset,
    issue_password_reset,
)
from accounts.services.password_reset import (
    signs_in_with_sso as _signs_in_with_sso,
)
from accounts.services.token_service import issue_tokens
from accounts.services.two_factor_challenge import (
    clear_account_limits,
    invalidate_challenges,
)
from accounts.utils import (
    EmailDomainBlocked,
    WorkEmailRequired,
    build_password_reset_link,
    check_signup_values,
    first_signup,
    invite_resend_skip_event,
    mark_invite_acceptance_reporting_pending,
    refresh_pending_invite_expiration,
    schedule_invite_acceptance_reporting,
)
from accounts.views.workspace_management import (
    clear_user_redis_cache,
    is_last_active_owner,
)
from analytics.utils import track_mixpanel_event as track_mixpanel_event
from tfc.constants.email import (
    EmailDomainKind,
    classify_email_domain,
    normalize_email_domain,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.ee_gating import FeatureUnavailable, is_oss
from tfc.permissions.rbac import IsOrganizationAdmin
from tfc.permissions.utils import get_org_membership
from tfc.settings.settings import RECAPTCHA_ENABLED, RECAPTCHA_SECRET_KEY, ssl
from tfc.utils.api_contracts import validated_api_request
from tfc.utils.client_ip import get_auth_peer, get_client_ip
from tfc.utils.email import email_delivery_configured, email_helper
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.install_setup import manage_py_command
from tfc.utils.signup_mode import is_oss_public_signup_open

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
    """What a self-hosted install without email delivery answers a reset
    request with: the recovery command for the setup it runs in."""
    command = manage_py_command("reset_password --email <address>")
    return (
        "Email delivery is not configured on this deployment, so the reset link "
        "cannot be sent. An administrator can set a new password from the host "
        f"with `{command}`, or configure email (MAILGUN_API_KEY). Setting "
        "OSS_RETURN_PASSWORD_RESET_LINK=true returns reset links in the browser "
        "instead — only on a network where every caller is already trusted, "
        "since the link takes over the account it names."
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


SIGNUP_UNCONFIRMED_WINDOW_SECONDS = 3600
SIGNUP_PENDING_CONFIRM_PREFIX = "signup_pending_domain_confirm:"


def _signup_domain_limit(domain: str) -> int:
    return (
        settings.SIGNUP_MAX_PER_FREE_MAIL_DOMAIN_PER_DAY
        if classify_email_domain(domain) is EmailDomainKind.SHARED_PROVIDER
        else getattr(settings, "SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY", 5)
    )


def _unconfirmed_domain_limit(domain_limit: int) -> int:
    if domain_limit <= 0:
        return 0
    return getattr(
        settings,
        "SIGNUP_UNCONFIRMED_MAX_PER_EMAIL_DOMAIN",
        max(domain_limit * 5, 25),
    )


def _take_signup_slot(key):
    """Atomically count one signup against ``key``; returns the new count."""
    timeout = (
        SIGNUP_UNCONFIRMED_WINDOW_SECONDS
        if key.startswith("signup_unconfirmed_domain_")
        else SIGNUP_RATE_LIMIT_WINDOW_SECONDS
    )
    cache.add(key, 0, timeout)
    try:
        return cache.incr(key)
    except ValueError:
        # The window expired between add and incr: start a new one.
        cache.add(key, 0, timeout)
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


def _signup_email_domain(email: str) -> str:
    return normalize_email_domain(email.rsplit("@", 1)[-1])


def _domain_rate_limited_response():
    return _gm.custom_error_response(
        status.HTTP_403_FORBIDDEN,
        {
            "error": SIGNUP_CAP_MESSAGES["SIGNUP_DOMAIN_RATE_LIMITED"],
            "error_code": "SIGNUP_DOMAIN_RATE_LIMITED",
        },
    )


def _reserve_signup_slots(
    request,
    email,
    *,
    recaptcha_verified: bool,
    count_confirmed_domain: bool = False,
):
    """Count this signup against the client IP cap and email domain caps.

    The confirmed per-domain bucket (``signup_created_domain_<domain>``) is only
    incremented when an account confirms control of its address (or on an
    immediately activated self-hosted owner signup). Unconfirmed signups still
    check whether the confirmed cap is already exhausted, and count against a
    separate higher, shorter-lived unconfirmed bucket so unverified requests
    cannot lock out a domain for 24 hours.
    """
    client_ip, routable = get_client_ip(request)
    domain = _signup_email_domain(email)
    ip_limit = getattr(settings, "SIGNUP_MAX_PER_IP_PER_DAY", 3)
    if recaptcha_verified and ip_limit > 0:
        ip_limit = settings.SIGNUP_VERIFIED_MAX_PER_IP_PER_DAY
    domain_limit = _signup_domain_limit(domain)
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

    confirmed_domain_key = f"signup_created_domain_{domain}"
    reserved = []
    try:
        if ip_limit > 0:
            ip_key = f"signup_created_ip_{ip_bucket}"
            ip_count = _take_signup_slot(ip_key)
            reserved.append(ip_key)
            if ip_count > ip_limit:
                taken, reserved = reserved, []
                _refund_signup_slots(taken)
                logger.warning(
                    "signup_rate_limited", reason="ip", domain=domain, ip=client_ip
                )
                return (
                    _gm.custom_error_response(
                        status.HTTP_403_FORBIDDEN,
                        {
                            "error": SIGNUP_CAP_MESSAGES["SIGNUP_IP_RATE_LIMITED"],
                            "error_code": "SIGNUP_IP_RATE_LIMITED",
                        },
                    ),
                    [],
                )

        if domain_limit > 0:
            if count_confirmed_domain:
                domain_count = _take_signup_slot(confirmed_domain_key)
                reserved.append(confirmed_domain_key)
                if domain_count > domain_limit:
                    taken, reserved = reserved, []
                    _refund_signup_slots(taken)
                    logger.warning(
                        "signup_rate_limited",
                        reason="domain",
                        domain=domain,
                        ip=client_ip,
                    )
                    return _domain_rate_limited_response(), []
            else:
                confirmed_count = cache.get(confirmed_domain_key)
                if isinstance(confirmed_count, int) and confirmed_count >= domain_limit:
                    taken, reserved = reserved, []
                    _refund_signup_slots(taken)
                    logger.warning(
                        "signup_rate_limited",
                        reason="domain",
                        domain=domain,
                        ip=client_ip,
                    )
                    return _domain_rate_limited_response(), []
                unconfirmed_limit = _unconfirmed_domain_limit(domain_limit)
                if unconfirmed_limit > 0:
                    unconfirmed_key = f"signup_unconfirmed_domain_{domain}"
                    unconfirmed_count = _take_signup_slot(unconfirmed_key)
                    reserved.append(unconfirmed_key)
                    if unconfirmed_count > unconfirmed_limit:
                        taken, reserved = reserved, []
                        _refund_signup_slots(taken)
                        logger.warning(
                            "signup_rate_limited",
                            reason="domain_unconfirmed",
                            domain=domain,
                            ip=client_ip,
                        )
                        return _domain_rate_limited_response(), []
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


def record_confirmed_signup_domain(user) -> None:
    """Move a newly confirmed self-serve signup into the per-domain confirmed bucket."""
    if (
        user is None
        or not getattr(user, "pk", None)
        or not getattr(user, "email", None)
    ):
        return
    pending_key = f"{SIGNUP_PENDING_CONFIRM_PREFIX}{user.pk}"
    try:
        domain = cache.get(pending_key)
        if not domain:
            return
        if not cache.delete(pending_key):
            return
        if _signup_rate_limit_enabled() and _signup_domain_limit(domain) > 0:
            _take_signup_slot(f"signup_created_domain_{domain}")
    except _CACHE_UNAVAILABLE_ERRORS as exc:
        if _cache_transport_category(exc) is None:
            raise
        logger.warning(
            "auth_rate_limit_cache_unavailable",
            component="signup_rate_limit",
            fallback="confirm_skipped",
            **_cache_unavailable_metadata(exc),
        )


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
    from accounts.utils import is_owner_membership

    new_org = bool(
        org and org.is_new and membership and is_owner_membership(membership)
    )

    # This sign-up set the password, where one was given.
    tokens = issue_tokens(user, interactive=user.has_usable_password())
    return {**tokens, "new_org": new_org}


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


PASSWORD_NOT_CHANGED = (
    "Your password was not changed. Please try again in a few minutes."
)
INVITATION_NOT_ACCEPTED = (
    "The invitation was not accepted. Please open the link again in a few minutes."
)


def _forget_tokens(refresh_ids, access_ids):
    """The steps that drop retired tokens from the cache."""
    keys = [f"refresh_token_{pk}" for pk in refresh_ids]
    keys += [f"access_token_{pk}" for pk in access_ids]
    return [partial(cache.delete, key) for key in keys]


def _change_password_attempt_key(user_id) -> str:
    return f"change_password_failures:{user_id}"


def _signup_email_domain_kind(email: str) -> str:
    """Return a non-PII domain category for structured sign-up logging."""
    if not isinstance(email, str) or "@" not in email:
        return "invalid"
    domain = _signup_email_domain(email)
    if not domain:
        return "invalid"
    return classify_email_domain(domain).name.lower()


def _signup_error_fields(errors) -> list[str]:
    """Return sorted field names from a DRF validation error mapping without values."""
    if isinstance(errors, dict):
        return sorted(str(key) for key in errors)
    return ["non_field_errors"]


def _signup_serializer_validation_error(errors):
    """Log request-serializer validation refusals without PII and keep the error shape."""
    logger.warning(
        "signup_rejected",
        reason="serializer_validation",
        status_code=status.HTTP_400_BAD_REQUEST,
        error_fields=_signup_error_fields(errors),
    )
    return _gm.bad_request(errors)


@swagger_auto_schema(
    method="post",
    request_body=SignupRequestSerializer,
    responses={200: SignupResponseSerializer, **_THROTTLED_ERROR_RESPONSES},
)
@api_view(["POST"])
@validated_api_request(
    request_serializer=SignupRequestSerializer,
    responses={200: SignupResponseSerializer, **_THROTTLED_ERROR_RESPONSES},
    validation_error_response=_signup_serializer_validation_error,
    document=False,
)
def user_signup(request):
    email = ""
    domain_kind = "invalid"
    try:
        data = request.validated_data
        recaptcha_token = data.get("recaptcha_response", "")
        email = data.get("email", "").lower()
        domain_kind = _signup_email_domain_kind(email)

        logger.info(
            "signup_request",
            host=request.get_host(),
            email_domain_kind=domain_kind,
            has_recaptcha=bool(recaptcha_token),
            has_password=bool(data.get("password")),
            has_company_name=bool(data.get("company_name")),
        )

        local_part, sep, _domain = email.partition("@")
        if not sep or not local_part or not local_part.isascii():
            return _gm.bad_request("Please enter a valid email address.")

        # Log and reject deprecated account-update parameters (security hardening)
        if request.data.get("update_true") or request.data.get("old_email"):
            logger.warning(
                "signup_blocked_update_attempt",
                ip=get_client_ip(request)[0],
                email_domain_kind=domain_kind,
                old_email=bool(request.data.get("old_email")),
            )

        if not verify_recaptcha(recaptcha_token, action="signup"):
            logger.warning("signup_recaptcha_failed")
            logger.warning(
                "signup_rejected",
                reason="recaptcha_failed",
                status_code=status.HTTP_400_BAD_REQUEST,
                email_domain_kind=domain_kind,
            )
            return _gm.bad_request("reCAPTCHA verification failed")
        recaptcha_verified = bool(RECAPTCHA_ENABLED)
        if recaptcha_verified:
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
                reason="signup_closed",
                status_code=status.HTTP_403_FORBIDDEN,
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
        count_confirmed_domain = bool(
            oss_mode and not (oss_open_mode and any_user_exists)
        )
        if _signup_rate_limit_enabled():
            refused, reserved_slots = _reserve_signup_slots(
                request,
                email,
                recaptcha_verified=recaptcha_verified,
                count_confirmed_domain=count_confirmed_domain,
            )
            if refused is not None:
                return refused

        # Only the listed fields reach account creation.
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

        # A refusal follows from the submitted values alone. The address is
        # looked up only once they pass.
        try:
            check_signup_values(sanitized_data)
        except Exception:
            # No account was created, so this signup does not count.
            _refund_signup_slots(reserved_slots)
            raise

        # An account is stored under the normalized form of its address, so an
        # internationalized domain is looked up in both spellings.
        stored_email = User.objects.normalize_email(email)

        # An existing account reserves its mailbox, including a legacy spelling.
        # Return a uniform response without confirming account existence.
        if (
            User.objects.using("default")
            .filter(Q(email__iexact=email) | Q(email__iexact=stored_email))
            .exists()
        ):
            uniform_response = oss_open_mode or not oss_mode
            if uniform_response:
                # Hash once, as creating an account does.
                make_password(sanitized_data.get("password") or None)
            else:
                _refund_signup_slots(reserved_slots)
            logger.info(
                "signup_rejected",
                reason="existing_email",
                status_code=(
                    status.HTTP_200_OK
                    if uniform_response
                    else status.HTTP_400_BAD_REQUEST
                ),
                email_domain_kind=domain_kind,
                oss_mode=oss_mode,
            )
            if uniform_response:
                # Open-mode OSS and Cloud return the exact same response for known
                # and unknown emails and retain reserved slots consistently.
                return _gm.success_response({"message": _UNIFORM_OPEN_SIGNUP_MESSAGE})
            return _gm.bad_request(
                "Unable to complete sign-up with the provided details."
            )

        try:
            # Off OSS the password is emailed, never set here, so only the
            # inbox owner can sign in: the address counts as verified.
            user = first_signup(
                sanitized_data, self_serve=True, email_verified=not is_oss()
            )
        except Exception:
            # No account was created, so this signup does not count.
            _refund_signup_slots(reserved_slots)
            raise

        if not count_confirmed_domain and _signup_rate_limit_enabled():
            try:
                cache.set(
                    f"{SIGNUP_PENDING_CONFIRM_PREFIX}{user.pk}",
                    _signup_email_domain(user.email),
                    SIGNUP_RATE_LIMIT_WINDOW_SECONDS,
                )
            except _CACHE_UNAVAILABLE_ERRORS as exc:
                if _cache_transport_category(exc) is None:
                    raise
                logger.warning(
                    "auth_rate_limit_cache_unavailable",
                    component="signup_rate_limit",
                    fallback="pending_marker_skipped",
                    **_cache_unavailable_metadata(exc),
                )

        logger.info(
            "signup_succeeded",
            oss_mode=oss_mode,
            email_domain_kind=domain_kind,
        )

        if oss_mode:
            if oss_open_mode and any_user_exists:
                # Open-mode OSS after first owner returns the exact same
                # uniform envelope for both known and unknown emails.
                return _gm.success_response({"message": _UNIFORM_OPEN_SIGNUP_MESSAGE})
            logger.info("signup_auto_login", user_id=str(user.id))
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

    except EmailDomainBlocked as exc:
        logger.warning(
            "signup_rejected_blocked_domain",
            reason="email_domain_blocked",
            status_code=status.HTTP_400_BAD_REQUEST,
            email_domain_kind=domain_kind,
        )
        return _gm.bad_request(
            {
                "error": str(exc),
                "error_code": "SIGNUP_VALIDATION_FAILED",
                "field_errors": {"email": [str(exc)]},
            }
        )

    except WorkEmailRequired as exc:
        logger.info(
            "signup_rejected_personal_email",
            reason="work_email_required",
            status_code=status.HTTP_400_BAD_REQUEST,
            email_domain_kind=domain_kind,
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
            reason="model_validation",
            status_code=status.HTTP_400_BAD_REQUEST,
            email_domain_kind=domain_kind,
            error_fields=_signup_error_fields(exc.detail),
        )
        return _gm.bad_request(
            {
                "error": "Signup validation failed",
                "error_code": "SIGNUP_VALIDATION_FAILED",
                "field_errors": exc.detail,
            }
        )

    except Exception as exc:  # noqa: BLE001 - request boundary; any failure is a 400
        # Exception type only, no traceback or message: database errors (for
        # example a unique-constraint error from first_signup) can carry the
        # submitted email address in their text.
        logger.error(
            "Error during signup",
            reason="unexpected_error",
            status_code=status.HTTP_400_BAD_REQUEST,
            email_domain_kind=domain_kind,
            error_type=type(exc).__name__,
        )
        return _gm.bad_request("An error occurred during signup.")


@swagger_auto_schema(
    method="post",
    request_body=LogoutRequestSerializer,
    responses={200: AccountsMessageResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
)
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

        from sockets.membership import close_sockets_for_tokens

        retired_access_ids = {auth_token_obj.id}
        retired_refresh_ids = set()

        # Retire the session's refresh credential whether or not the client
        # sent it in the body. Collect both an explicit refresh token and the
        # refresh_id bound into the access token at issuance/refresh time.
        refresh_ids_to_retire: list[str] = []
        paired_refresh_id = decrypted_token_obj.get("refresh_id")
        if paired_refresh_id:
            refresh_ids_to_retire.append(str(paired_refresh_id))

        encrypted_refresh = request.validated_data.get("refresh")
        if encrypted_refresh:
            try:
                explicit_refresh_id = decrypt_message(encrypted_refresh).get("id")
                if explicit_refresh_id:
                    refresh_ids_to_retire.append(str(explicit_refresh_id))
            except (
                AuthenticationFailed,
                AttributeError,
                TypeError,
                ValueError,
                ValidationError,
            ) as e:
                # Not a refresh token of ours (undecryptable, or an id that is
                # not a UUID): nothing to retire.
                logger.warning("logout_refresh_not_retired", error=type(e).__name__)

        with transaction.atomic():
            # Match refresh and pair issuance lock order: user first, then tokens.
            User.objects.select_for_update(no_key=True).filter(
                pk=auth_token_obj.user_id
            ).first()
            family_ids = set()
            if auth_token_obj.refresh_family is not None:
                family_ids.add(auth_token_obj.refresh_family)

            AuthToken.objects.filter(id=auth_token_obj.id, is_active=True).update(
                is_active=False
            )

            # Only a refresh row of this same account is retired, so other
            # sessions keep working; anything unreadable is ignored.
            for refresh_id in dict.fromkeys(refresh_ids_to_retire):
                try:
                    refresh_row = (
                        AuthToken.objects.select_for_update()
                        .filter(
                            id=refresh_id,
                            auth_type=AuthTokenType.REFRESH.value,
                            user_id=auth_token_obj.user_id,
                        )
                        .first()
                    )
                except (TypeError, ValueError, ValidationError) as e:
                    logger.warning("logout_refresh_not_retired", error=type(e).__name__)
                    continue
                if refresh_row is None:
                    continue
                family_ids.add(refresh_row.refresh_family or refresh_row.id)
                if refresh_row.is_active:
                    AuthToken.objects.filter(id=refresh_row.id, is_active=True).update(
                        is_active=False
                    )
                    retired_refresh_ids.add(refresh_row.id)

            # Legacy non-SOS access tokens issued before refresh_id binding still
            # retire the account's active regular refresh row when refresh is
            # omitted, without touching independent support (SOS) sessions.
            if not refresh_ids_to_retire and auth_token_obj.auth_origin != SOS_ORIGIN:
                stale_refresh_ids = list(
                    AuthToken.objects.filter(
                        user_id=auth_token_obj.user_id,
                        auth_type=AuthTokenType.REFRESH.value,
                        is_active=True,
                    )
                    .exclude(auth_origin=SOS_ORIGIN)
                    .values_list("id", flat=True)
                )
                if stale_refresh_ids:
                    AuthToken.objects.filter(
                        id__in=stale_refresh_ids, is_active=True
                    ).update(is_active=False)
                    retired_refresh_ids.update(stale_refresh_ids)

            if family_ids:
                sibling_access_ids = list(
                    AuthToken.objects.filter(
                        user_id=auth_token_obj.user_id,
                        auth_type=AuthTokenType.ACCESS.value,
                        refresh_family__in=family_ids,
                        is_active=True,
                    ).values_list("id", flat=True)
                )
                if sibling_access_ids:
                    AuthToken.objects.filter(id__in=sibling_access_ids).update(
                        is_active=False
                    )
                    retired_access_ids.update(sibling_access_ids)

            close_sockets_for_tokens(auth_token_obj.user_id, retired_access_ids)

        # The tokens are retired in the database, and a cached sign-in is always
        # checked there. A cache failure (including read-only replicas) does not
        # undo the sign-out.
        cache_after_commit(
            "logout",
            *(
                partial(cache.delete, f"access_token_{rid}")
                for rid in retired_access_ids
            ),
            *(
                partial(cache.delete, f"refresh_token_{rid}")
                for rid in retired_refresh_ids
            ),
        )

        return _gm.success_response({"message": "User logged out successfully."})
    except Exception:
        logger.exception("Error in user logout")
        return _gm.bad_request("Error in user logout.")


ACTIVATION_ATTEMPTS_PER_WINDOW = 10
ACTIVATION_WINDOW_SECONDS = 60


def _admit_activation_attempt(rate_key) -> bool:
    """Count one activation attempt under ``rate_key``; False once over the limit.

    The add and the increment are each a single cache operation, so attempts
    that arrive at the same time each get their own count and only the ones
    within the limit are admitted. A refused attempt is given back, so the
    count stays at the limit; an admitted one keeps the count for another
    ``ACTIVATION_WINDOW_SECONDS``.
    """
    cache.add(rate_key, 0, ACTIVATION_WINDOW_SECONDS)
    try:
        attempts = cache.incr(rate_key)
    except ValueError:
        # The count expired between the two calls: start a new one.
        cache.add(rate_key, 0, ACTIVATION_WINDOW_SECONDS)
        attempts = cache.incr(rate_key)
    if attempts > ACTIVATION_ATTEMPTS_PER_WINDOW:
        try:
            cache.decr(rate_key)
        except ValueError:
            # The count already expired; nothing to give back.
            pass
        return False
    cache.touch(rate_key, ACTIVATION_WINDOW_SECONDS)
    return True


@api_view(["GET"])
@permission_classes([AllowAny])
def activate_account(request, uidb64, token):
    # Rate-limit by IP: 10 requests per minute. Skipped in OSS mode where all
    # traffic shares a single IP (localhost / Docker gateway). The address is
    # the connection's, or the client's behind a proxy listed in
    # AUTH_TRUSTED_PROXY_CIDRS.
    if not is_oss():
        ip = get_client_ip(request)[0]
        rate_key = f"activate_account_rate:{ip}"
        # Admitted or refused before the account is looked up.
        if not _admit_activation_attempt(rate_key):
            return _gm.too_many_requests(
                "Too many activation attempts. Please try again later."
            )

    try:
        # Malformed base64, UTF-8 or UUID identifiers are an invalid link.
        try:
            uid = force_str(urlsafe_base64_decode(uidb64))
            user = User.objects.get(pk=uid)
        except (
            binascii.Error,
            TypeError,
            UnicodeDecodeError,
            ValueError,
            ValidationError,
        ):
            return _gm.bad_request("Activation link is invalid or has expired.")

        # Check if the token is valid
        if account_activation_token.check_token(user, token):
            # Use transaction to ensure atomicity of account activation
            with transaction.atomic():
                # Only an account that has never been active is activated here.
                # Re-read it under a lock so a concurrent activation is seen; a
                # deactivated account stays inactive and gets the same answer
                # as an invalid link. Nothing has been written yet.
                user = User.objects.select_for_update(no_key=True).get(pk=user.pk)
                if user.is_active or user.ever_activated:
                    return _gm.bad_request("Activation link is invalid or has expired.")

                if _signup_rate_limit_enabled():
                    act_domain = _signup_email_domain(user.email)
                    act_limit = _signup_domain_limit(act_domain)
                    if act_limit > 0:
                        act_key = f"signup_created_domain_{act_domain}"
                        act_count = _take_signup_slot(act_key)
                        if act_count > act_limit:
                            _refund_signup_slots([act_key])
                            logger.warning(
                                "signup_rate_limited",
                                reason="domain",
                                domain=act_domain,
                                ip=get_client_ip(request)[0],
                            )
                            return _domain_rate_limited_response()
                        cache.delete(f"{SIGNUP_PENDING_CONFIRM_PREFIX}{user.pk}")

                # Activate the user and save the new status
                user.is_active = True

                # Extract initials from the email
                username, domain = user.email.split("@")
                initials = username + " Org"

                # Create a new organization with the initials
                organization = Organization.objects.create(
                    name=initials, region=settings.REGION
                )

                user.organization = organization
                user.organization_role = OrganizationRoles.OWNER.value
                try:
                    from omega_rollout.service import seed_selfhost_defaults

                    seed_selfhost_defaults()
                except Exception:  # noqa: BLE001 - rollout seeding must not block signup
                    logger.warning("omega_rollout_signup_seed_failed", exc_info=True)
                user.save()

                # Create OrganizationMembership for RBAC (1-user-1-org invariant)
                from accounts.models.organization_membership import (
                    OrganizationMembership,
                )
                from tfc.constants.levels import Level

                OrganizationMembership.objects.get_or_create(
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
                # Use .exists() for efficiency instead of len()
                if not OrgApiKey.no_workspace_objects.filter(
                    organization=organization, type="system", enabled=True
                ).exists():
                    OrgApiKey.no_workspace_objects.create(
                        organization=organization, type="system"
                    )
            from agentcc.services.config_push import OrgConfigRejected
            from agentcc.services.org_config_service import (
                seed_selfhost_mcp_default,
            )

            try:
                seed_selfhost_mcp_default(organization)
            except (DatabaseError, OrgConfigRejected, ValueError):
                logger.warning(
                    "agentcc_selfhost_mcp_seed_failed",
                    org_id=str(organization.id),
                    exc_info=True,
                )
            return Response(
                {"message": "Account successfully activated."},
                status=status.HTTP_200_OK,
            )
        else:
            return _gm.bad_request("Activation link is invalid or has expired.")

    except User.DoesNotExist:
        return _gm.bad_request("User does not exist.")
    except Exception:
        logger.exception("Error during account activation")
        return _gm.internal_server_error_response(
            "An error occurred during account activation."
        )


PASSWORD_RESET_ACCOUNT_COOLDOWN_SECONDS = 60
PASSWORD_RESET_ACCOUNT_DAILY_WINDOW_SECONDS = 86400
PASSWORD_RESET_ACCOUNT_DAILY_LIMIT = 5


def _password_reset_email_hash(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:16]


def _check_and_record_password_reset_rate_limit(email: str) -> tuple[str | None, str]:
    """Enforce address-independent per-account cooldown and daily cap for
    password-reset emails. Returns ``(reason, email_hash)`` where ``reason`` is
    ``None`` when allowed, or one of ``'cooldown'``, ``'daily_limit'``, or
    ``'cache_unavailable'`` when suppressed."""
    email_hash = _password_reset_email_hash(email)
    cooldown_seconds = int(
        getattr(
            settings,
            "PASSWORD_RESET_ACCOUNT_COOLDOWN_SECONDS",
            PASSWORD_RESET_ACCOUNT_COOLDOWN_SECONDS,
        )
    )
    daily_limit = int(
        getattr(
            settings,
            "PASSWORD_RESET_ACCOUNT_DAILY_LIMIT",
            PASSWORD_RESET_ACCOUNT_DAILY_LIMIT,
        )
    )
    cooldown_key = f"pw_reset:cooldown:{email_hash}"
    daily_key = f"pw_reset:daily:{email_hash}"
    try:
        if cooldown_seconds > 0 and not cache.add(cooldown_key, 1, cooldown_seconds):
            return "cooldown", email_hash
        if daily_limit > 0:
            cache.add(daily_key, 0, PASSWORD_RESET_ACCOUNT_DAILY_WINDOW_SECONDS)
            try:
                count = cache.incr(daily_key)
            except ValueError:
                cache.add(daily_key, 0, PASSWORD_RESET_ACCOUNT_DAILY_WINDOW_SECONDS)
                count = cache.incr(daily_key)
            if count > daily_limit:
                return "daily_limit", email_hash
    except Exception as exc:
        logger.exception(
            "password_reset_rate_limit_cache_unavailable",
            email_hash=email_hash,
            error_type=type(exc).__name__,
        )
        return "cache_unavailable", email_hash
    return None, email_hash


@swagger_auto_schema(
    method="post",
    request_body=PasswordResetInitiateRequestSerializer,
    responses={
        200: PasswordResetInitiateResponseSerializer,
        **_THROTTLED_ERROR_RESPONSES,
    },
)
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
    # The entered spelling tells apart accounts that differ only in letter case.
    raw_email = request.validated_data.get("email")
    if not raw_email:
        return _gm.bad_request("Email is required.")
    email = raw_email.lower()
    address = "this address"
    if is_oss():
        if oss_reset_link_in_response():
            # The self-hosted opt-in needs the actual link in this response.
            issued = issue_password_reset(raw_email)
            if issued is None:
                return _gm.bad_request(f"No account found for {email}.")
            return _gm.success_response(
                {
                    "message": "Use the link below to reset your password.",
                    "reset_link": build_password_reset_link(issued.uid, issued.token),
                }
            )
        if not email_delivery_configured():
            return _gm.success_response({"message": oss_reset_unavailable_message()})
        address = email

    # Enforce an address-independent per-account cooldown and daily cap before
    # enqueueing mail. When suppressed, return the identical generic response so
    # account status is never disclosed.
    limit_reason, email_hash = _check_and_record_password_reset_rate_limit(email)
    if limit_reason is not None:
        logger.warning(
            "password_reset_account_rate_limited",
            reason=limit_reason,
            email_hash=email_hash,
        )
        return _gm.success_response(
            {
                "message": (
                    f"If an account matches {address}, you will receive an email with "
                    "instructions on how to reset your password shortly."
                )
            }
        )

    # Do not look up the account here. The worker decides whether to send.
    try:
        enqueue_password_reset(raw_email)
    except PasswordResetUnavailable:
        return _gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Password reset is temporarily unavailable. Please try again later.",
        )
    return _gm.success_response(
        {
            "message": (
                f"If an account matches {address}, you will receive an email with "
                "instructions on how to reset your password shortly."
            )
        }
    )


@swagger_auto_schema(
    method="post",
    request_body=PasswordResetConfirmRequestSerializer,
    responses={200: AccountsMessageResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
)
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
    saved = False

    try:
        # Malformed base64, UTF-8 or UUID identifiers are an invalid link.
        try:
            uid = force_str(urlsafe_base64_decode(uidb64))
            user = User.objects.get(pk=uid)
        except (
            binascii.Error,
            TypeError,
            UnicodeDecodeError,
            ValueError,
            ValidationError,
        ):
            return _gm.bad_request("Invalid reset link.")

        # A token that does not decrypt (e.g. the literal "None") is an
        # invalid link, answered like the other malformed-token cases.
        try:
            decrypted_token_obj = decrypt_message(str(token))
        except AuthenticationFailed:
            return _gm.bad_request("Invalid token.")
        user_id = decrypted_token_obj.get("user_id")
        token_id = decrypted_token_obj.get("id")

        # Only a token minted for a reset link sets a password here. A sign-in
        # access or refresh token, or a link minted before links carried a
        # purpose, gets the same answer as a token that does not decrypt.
        if decrypted_token_obj.get("purpose") != PASSWORD_RESET_PURPOSE:
            return _gm.bad_request("Invalid token.")

        if not user_id or not token_id:
            return _gm.bad_request("Invalid token.")

        try:
            auth_token_obj = AuthToken.objects.get(
                id=token_id, auth_type=AuthTokenType.ACCESS.value
            )
        except AuthToken.DoesNotExist:
            return _gm.forbidden_response("Invalid token id.")

        if auth_token_obj.auth_origin == "saml":
            return _gm.forbidden_response("Invalid token.")

        if str(user_id) != str(user.id):
            return _gm.forbidden_response("Invalid token.")

        # The welcome email's link lives as long as that email says; every
        # other reset link keeps the short reset lifetime. The claim sits in
        # the authenticated encrypted payload, so a client cannot add it.
        if decrypted_token_obj.get(WELCOME_LINK_CLAIM) is True:
            lifetime = timedelta(minutes=WELCOME_LINK_EXPIRATION_MINUTES)
        else:
            lifetime = timedelta(minutes=PASSWORD_RESET_TOKEN_EXPIRATION_MINUTES)
        if (
            not auth_token_obj.is_active
            or auth_token_obj.last_used_at is None
            or auth_token_obj.last_used_at <= timezone.now() - lifetime
        ):
            return _gm.forbidden_response("Token has expired.")

        if new_password != repeat_password:
            return _gm.bad_request("Passwords do not match.")

        with transaction.atomic():
            # Recheck the account under the same user-first lock used by pair
            # issuance and refresh before consuming the link or retiring sessions.
            user = User.objects.select_for_update(no_key=True).get(pk=user.pk)

            # A deactivated account, or one that now signs in through SSO, has
            # no password to set here. The link is spent and the account is
            # left exactly as it was.
            if not user.is_active or _signs_in_with_sso(user):
                AuthToken.objects.filter(id=auth_token_obj.id).update(is_active=False)
                return _gm.forbidden_response("Invalid token.")

            if not AuthToken.objects.filter(
                id=auth_token_obj.id,
                user=user,
                is_active=True,
                last_used_at__gt=timezone.now() - lifetime,
            ).exists():
                return _gm.forbidden_response("Token has expired.")

            try:
                validate_password(new_password, user=user)
            except ValidationError as e:
                return _gm.bad_request("\n".join(e.messages))

            if check_password(new_password, user.password):
                return _gm.bad_request(
                    "New password cannot be the same as the old password."
                )

            # The link sets a password once. Two uses of it are ordered by the
            # account lock above; only the first still finds its row active.
            consumed: int = AuthToken.objects.filter(
                id=auth_token_obj.id,
                user=user,
                is_active=True,
                last_used_at__gt=timezone.now() - lifetime,
            ).update(is_active=False)
            if consumed != 1:
                return _gm.forbidden_response("Token has expired.")

            # Mark open second-step challenges as ended before the password
            # changes: if the mark cannot be written the reset is rolled back.
            # It is written again after commit, below.
            invalidate_challenges(user)

            # Setting a password never reactivates an account an admin deactivated.
            user.password = make_password(new_password)
            # A completed reset shows the account's owner reads its mail; after
            # an invite-link password it unlocks the review of what was made.
            user.config = stamp_config(user.config, PASSWORD_RESET_AT)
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

            # Read after the refresh rows are retired, so this also covers an
            # access row a concurrent refresh created meanwhile.
            access_ids = list(
                AuthToken.objects.filter(
                    user=user, is_active=True, auth_type=AuthTokenType.ACCESS.value
                ).values_list("id", flat=True)
            )
            AuthToken.objects.filter(id__in=access_ids).update(is_active=False)

            # Close the sessions' open sockets once this commits.
            from sockets.membership import revalidate_user_sockets

            revalidate_user_sockets(user.pk)

            # Once the reset commits, this peer signs in to the account again
            # at once: its admission sign-in pair for the email is cleared.
            # Other peers' pairs and every peer budget keep their counts.
            transaction.on_commit(
                partial(clear_signin_pair, user.email, get_auth_peer(request))
            )

        saved = True
        cache_after_commit(
            "password_reset",
            # A sign-in that passed the old password and still waits for its
            # second factor cannot finish now (marked again, after the commit).
            partial(invalidate_challenges, user),
            *_forget_tokens(refresh_ids, access_ids),
            # Verification attempts counted before the reset no longer count
            # against the account's second-factor limits.
            partial(clear_account_limits, user),
            # It also clears the account's sign-in count and block, and those of
            # this peer for the account, so the owner signs in with the new
            # password at once, from this peer as from any other.
            partial(
                cache.delete_many,
                [
                    *account_attempt_keys(user.email),
                    *login_attempt_keys(user.email, get_auth_peer(request)),
                ],
            ),
        )
        # Lists, by name and time, what the account made since an invite-link
        # password, if anything. Best effort: never fails the reset.
        send_password_changed_notice(user)

        return _gm.success_response(
            {"message": "Password has been reset with the new password."}
        )

    except User.DoesNotExist:
        return _gm.bad_request("User does not exist.")
    except (ValueError, TypeError):
        # Invalid UUID format or type error
        return _gm.bad_request("Invalid reset link.")
    except _CACHE_UNAVAILABLE_ERRORS:
        logger.exception("password_reset_cache_unavailable", saved=saved)
        return _gm.internal_server_error_response(
            "An unexpected error occurred." if saved else PASSWORD_NOT_CHANGED
        )
    except Exception as e:
        # Check if it's a base64 decoding error
        if "binascii" in str(type(e).__module__) or "Incorrect padding" in str(e):
            return _gm.bad_request("Invalid reset link.")
        logger.exception("Error during password reset confirmation")
        return _gm.internal_server_error_response("An unexpected error occurred.")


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

    saved = False
    try:
        with transaction.atomic():
            user = User.objects.select_for_update(no_key=True).get(pk=request.user.pk)

            if not user.is_active or _signs_in_with_sso(user):
                return _gm.forbidden_response(
                    "Password cannot be changed for this account."
                )
            if not user.has_usable_password():
                # A session alone never sets a first password: the emailed
                # link proves the address, as for a forgotten one.
                return _gm.forbidden_response(
                    "This account has no password yet. Use Reset Password to get "
                    "an email with a link that sets one."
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

            # The current password was checked above.
            tokens = issue_tokens(user, accept_invites=False, interactive=True)

            # Close the retired sessions' open sockets once this commits.
            from sockets.membership import revalidate_user_sockets

            revalidate_user_sockets(user.pk)

            transaction.on_commit(
                partial(clear_signin_pair, user.email, get_auth_peer(request))
            )

        saved = True
        cache_after_commit(
            "password_change",
            partial(invalidate_challenges, user),
            *_forget_tokens(refresh_ids, access_ids),
            partial(cache.delete, attempt_key),
            partial(clear_account_limits, user),
            partial(
                cache.delete_many,
                [
                    *account_attempt_keys(user.email),
                    *login_attempt_keys(user.email, get_auth_peer(request)),
                ],
            ),
        )

        return _gm.success_response(
            {
                "message": "Password changed successfully.",
                "access": tokens["access"],
                "refresh": tokens["refresh"],
            }
        )
    except User.DoesNotExist:
        return _gm.bad_request("User does not exist.")
    except _CACHE_UNAVAILABLE_ERRORS:
        logger.exception("password_change_cache_unavailable", saved=saved)
        return _gm.internal_server_error_response(
            "An unexpected error occurred." if saved else PASSWORD_NOT_CHANGED
        )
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
@api_view(["GET", "POST"])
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
    saved = False
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.select_related("organization").get(pk=uid)

        if not invite_token_generator.check_token(user, token):
            return _gm.bad_request("Invitation link is invalid or has expired.")

        # A deactivated account stays inactive. Its link gets the same answer
        # as an invalid one, so the response does not tell the two apart.
        if user.is_deactivated:
            return _gm.bad_request("Invitation link is invalid or has expired.")

        # An active account already has a password, and an invite link never
        # sets it. Only the account itself, signed in, may still accept its
        # pending invite here; any other caller gets the invalid link answer.
        caller = request.user
        is_invitee = caller.is_authenticated and str(caller.pk) == str(user.pk)
        if user.is_active and not is_invitee:
            return _gm.bad_request("Invitation link is invalid or has expired.")

        # ------------------------------------------------------------------
        # Check if invite was cancelled - OrganizationInvite must be pending
        # ------------------------------------------------------------------
        from accounts.models.organization_invite import OrganizationInvite

        # A link from another organization than the account's home accepts the
        # invitation it names; every other link accepts the home's own.
        named_offer = invite_token_generator.offer_from_elsewhere(user, token)
        org = named_offer.organization if named_offer else user.organization
        if org is None or not user.organization:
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
            is_new_invitee = not user.is_active and bool(user.invited_by_id)
            if user.is_deactivated or (user.is_active and not is_invitee):
                return _gm.bad_request("Invitation link is invalid or has expired.")

            offers = OrganizationInvite.pending_for(user).select_for_update()
            if named_offer is not None:
                invite = offers.filter(pk=named_offer.pk).first()
            elif user.organization_id == org.pk:
                invite = offers.filter(organization_id=org.pk).first()
            else:
                invite = None
            if invite is None:
                return _gm.bad_request("This invitation has been cancelled or expired.")
            if not invite_token_generator.check_token(user, token, offer=invite):
                return _gm.bad_request("Invitation link is invalid or has expired.")

            # Only a pending invite inside its validity window is accepted. An
            # expired one activates and creates no membership and issues no
            # tokens: it gets the invalid link answer. The invite is the
            # offer bound to this account, found above.
            if invite.is_expired:
                return _gm.bad_request("Invitation link is invalid or has expired.")

            # Accept the invite before activating the account so accept() sees
            # whether the account has ever been active before this link.
            try:
                invite.accept(user)
            except ValueError:
                # accept() re-reads the invite under its lock. One that expired,
                # left Pending, or targets a removed membership grants nothing.
                transaction.set_rollback(True)
                return _gm.bad_request("Invitation link is invalid or has expired.")

            # accept() stored the invited workspace in config with its own
            # UPDATE; re-read so the save below does not put the old config back.
            # An account that is already active (the signed-in invitee) keeps
            # its password; only a first activation sets it.
            retired_refresh_ids: list = []
            retired_access_ids: list = []
            activated_password = False
            user.refresh_from_db()
            if not user.is_active:
                invalidate_challenges(user)
                if is_new_invitee:
                    mark_invite_acceptance_reporting_pending(user)
                user.password = make_password(new_password)
                user.is_active = True
                new_home = user.organization_id != org.pk
                if new_home:
                    # The organization joined first becomes the account's home.
                    user.organization = org
                    user.organization_role = Level.to_org_string(invite.level)
                # Whoever opened the link chose this password. What the account
                # makes from here on is offered for review once the address's
                # owner completes a password reset.
                user.config = stamp_config(user.config, INVITE_PASSWORD_SET_AT)
                user.save()  # this consumes the token
                if new_home:
                    # That save drops the inviter of the former home.
                    user.invited_by_id = invite.invited_by_id
                    user.save(update_fields=["invited_by"])
                activated_password = True

                retired_refresh_ids = list(
                    AuthToken.objects.filter(
                        user=user,
                        is_active=True,
                        auth_type=AuthTokenType.REFRESH.value,
                    ).values_list("id", flat=True)
                )
                AuthToken.objects.filter(id__in=retired_refresh_ids).update(
                    is_active=False
                )

                retired_access_ids = list(
                    AuthToken.objects.filter(
                        user=user,
                        is_active=True,
                        auth_type=AuthTokenType.ACCESS.value,
                    ).values_list("id", flat=True)
                )
                AuthToken.objects.filter(id__in=retired_access_ids).update(
                    is_active=False
                )

                from sockets.membership import revalidate_user_sockets

                revalidate_user_sockets(user.pk)

            user.update_config(
                selected_organization_id=str(org.id),
                currentOrganizationId=str(org.id),
            )
            # An invitee who was already active typed no password here.
            tokens = issue_tokens(
                user, accept_invites=False, interactive=activated_password
            )

        saved = True
        if is_new_invitee:
            try:
                schedule_invite_acceptance_reporting(user)
            except Exception:
                logger.exception(
                    "invite_signup_reporting_schedule_failed",
                    user_id=str(user.id),
                )

        if activated_password:
            cache_after_commit(
                "invite_accept",
                partial(invalidate_challenges, user),
                *_forget_tokens(retired_refresh_ids, retired_access_ids),
            )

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

    except (
        binascii.Error,
        TypeError,
        UnicodeDecodeError,
        ValueError,
        ValidationError,
        User.DoesNotExist,
    ):
        return _gm.bad_request("Invitation link is invalid or has expired.")
    except _CACHE_UNAVAILABLE_ERRORS:
        logger.exception("invite_accept_cache_unavailable", saved=saved)
        return _gm.internal_server_error_response(
            "An error occurred while processing the invitation."
            if saved
            else INVITATION_NOT_ACCEPTED
        )
    except FeatureUnavailable:
        raise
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
    from accounts.models.organization_invite import OrganizationInvite
    from accounts.models.organization_membership import OrganizationMembership

    for user_id in user_ids:
        try:
            # Org-scoping: look up targets by membership or pending invite in
            # the actor's organization rather than the legacy User.organization FK.
            membership = (
                OrganizationMembership.no_workspace_objects.select_related(
                    "user", "organization"
                )
                .filter(
                    user_id=user_id,
                    organization=organization,
                    deleted=False,
                )
                .order_by("-is_active", "-updated_at")
                .first()
            )
            if membership is not None:
                user = membership.user
            else:
                candidate = (
                    User.objects.select_related("organization")
                    .filter(pk=user_id)
                    .first()
                )
                if (
                    candidate is None
                    or not OrganizationInvite.pending_for(candidate)
                    .filter(organization=organization)
                    .exists()
                ):
                    raise User.DoesNotExist
                user = candidate

            # Same rule as the per-member resend: only an account still
            # waiting on a pending invite gets a link. A deactivated or active
            # account, or one without a pending invitation, gets no email and
            # the usual answer.
            skip_event = invite_resend_skip_event(user, organization)
            if skip_event:
                logger.info(skip_event, user_id=user_id)
                responses.append(
                    {"user_id": user_id, "message": "Invitation email has been resent."}
                )
                continue

            # Refresh the matching OrganizationInvite's expiry too, so this
            # bulk path behaves the same as the other resend endpoints (#2437).
            # An invite the caller may not resend is refused here, per user,
            # before any email goes out.
            pending_invite = refresh_pending_invite_expiration(
                organization, user.email, actor=request.user, user=user
            )
            if pending_invite is None:
                logger.info(
                    "invite_email_skipped_no_pending_invite",
                    user_id=user_id,
                )
                responses.append(
                    {"user_id": user_id, "message": "Invitation email has been resent."}
                )
                continue

            logger.info("invite_email_resending", user_id=user_id)

            from accounts.utils import build_invite_accept_link

            invite_link = build_invite_accept_link(user, offer=pending_invite)
            uidb64, token = invite_link.rsplit("/", 2)[1:]

            org_name = organization.display_name or organization.name
            email_helper(
                f"You are invited by {org_name} - Future AGI",
                "member_invite.html",
                {
                    "email": user.email,
                    "uid": str(uidb64),
                    "token": token,
                    "invite_link": invite_link,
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
        except InviteGrantRefused as refused:
            responses.append({"user_id": user_id, "error": refused.message})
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


def _account_deletion_error(
    actor: User,
    target: User,
    organization: Organization,
    *,
    check_dependents: bool = True,
) -> str | None:
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.services.organization_access import (
        can_manage_member,
        pending_invite_levels,
    )

    # The caller holds both account locks. Take invite locks before membership
    # locks, in the same order as organization role changes.
    target_levels = pending_invite_levels(target, organization, for_update=True)
    # Rank and organization scope are decided from the same locked history,
    # including rows that can be restored in place.
    actor_membership = Q(user=actor, organization=organization, deleted=False)
    rows = (
        OrganizationMembership.all_objects.select_for_update()
        .filter(actor_membership | Q(user=target))
        .order_by("pk")
    )
    actor_level = 0
    has_local_history = False
    has_other_membership = False
    for row in rows:
        if row.user_id == actor.pk:
            if row.is_active:
                actor_level = row.level_or_legacy
        elif row.organization_id == organization.pk:
            has_local_history = True
            if not row.deleted:
                target_levels.append(row.level_or_legacy)
        elif not row.deleted:
            has_other_membership = True

    if not has_local_history and target.organization_role:
        legacy_level = Level.ORG_STRING_TO_LEVEL.get(target.organization_role)
        if legacy_level is not None:
            target_levels.append(legacy_level)

    if (
        not target_levels
        or min(target_levels) <= 0
        or not can_manage_member(
            actor,
            target,
            organization,
            actor_level=actor_level,
            target_level=max(target_levels),
        )
    ):
        return "You cannot delete a user at or above your own level."
    if has_other_membership or (
        check_dependents and _account_has_deletion_dependents(target)
    ):
        return "This account cannot be deleted from this organization."
    return None


def _account_has_deletion_dependents(target: User) -> bool:
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import Workspace, WorkspaceMembership

    # Check dependents on the same database that holds the target's row lock.
    db = target._state.db
    if User.objects.using(db).filter(invited_by=target).exclude(pk=target.pk).exists():
        return True
    if (
        OrganizationMembership.all_objects.using(db)
        .filter(invited_by=target)
        .exclude(user=target)
        .exists()
    ):
        return True
    if Workspace._base_manager.using(db).filter(created_by=target).exists():
        return True
    return (
        WorkspaceMembership._base_manager.using(db)
        .filter(invited_by=target)
        .exclude(user=target)
        .exists()
    )


@transaction.atomic
def _delete_organization_user(
    actor_id: str, user_id: str, organization: Organization
) -> tuple[str | None, list[dict[str, str]]]:
    from accounts.services.gateway_key_refs import (
        revoke_member_gateway_keys_in_atomic,
        revoke_member_mcp_oauth_grants,
    )

    try:
        actor_uuid = uuid.UUID(str(actor_id))
        target_uuid = uuid.UUID(str(user_id))
    except (TypeError, ValueError):
        return "User does not exist.", []
    if actor_uuid == target_uuid:
        return "Cannot delete your own account. Please try again.", []

    # Acquire User row locks in ascending pk order so concurrent mutual deletes
    # serialize without deadlocking: actor is only read (FOR NO KEY UPDATE),
    # while target will be deleted (FOR UPDATE).
    if actor_uuid < target_uuid:
        actor = User.objects.select_for_update(no_key=True).filter(pk=actor_id).first()
        target = (
            User.objects.select_for_update()
            .filter(pk=user_id, organization=organization)
            .first()
        )
    else:
        target = (
            User.objects.select_for_update()
            .filter(pk=user_id, organization=organization)
            .first()
        )
        actor = User.objects.select_for_update(no_key=True).filter(pk=actor_id).first()

    if actor is None or not actor.is_active:
        return IsOrganizationAdmin.message, []
    if target is None:
        return "User does not exist.", []
    error = _account_deletion_error(actor, target, organization)
    if error:
        return error, []

    # Lock and revoke active AI Gateway keys owned by target before
    # target.delete() clears AgentccAPIKey.user via SET_NULL, and report the
    # keys target created in this organization in the response.
    created_gateway_keys = revoke_member_gateway_keys_in_atomic(
        None,
        target.pk,
        report_organization=organization,
        actor=actor,
    )
    revoke_member_mcp_oauth_grants(target.pk)

    # Account deletion includes keys in every workspace, whether held directly
    # by the user or minted on their authority.
    keys = list(
        OrgApiKey._base_manager.select_for_update()
        .filter(Q(user=target) | Q(minted_by=target))
        .order_by("pk")
        .values_list("api_key", "secret_key")
    )
    clear_user_redis_cache(user_id)
    target.delete()
    for api_key, secret_key in keys:
        revoke = partial(key_cache.publish_key_revocation, api_key, secret_key)
        transaction.on_commit(revoke)
    return None, created_gateway_keys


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
    user_ids = [str(user_id) for user_id in request.validated_data.get("user_ids", [])]
    responses: list[dict[str, object]] = []

    # Validate that user is not trying to delete themselves
    actor_id = str(request.user.pk)
    for user_id in user_ids:
        if user_id == actor_id:
            return _gm.bad_request("Cannot delete your own account. Please try again.")

    organization = getattr(request, "organization", None) or request.user.organization
    if organization is None:
        return _gm.forbidden_response(IsOrganizationAdmin.message)

    for user_id in user_ids:
        try:
            error, created_gateway_keys = _delete_organization_user(
                actor_id, user_id, organization
            )
            if error:
                responses.append({"user_id": user_id, "error": error})
            else:
                item: dict[str, object] = {
                    "user_id": user_id,
                    "message": "User deleted successfully.",
                }
                if created_gateway_keys:
                    item["created_gateway_keys"] = created_gateway_keys
                responses.append(item)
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
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.services.member_role_service import (
        lock_member_role_rows,
        locked_org_level,
    )
    from tfc.utils.audit import log_audit
    from tfc.utils.error_codes import get_error_message
    from tracer.services.derived_metrics.pg_response_hooks import (
        cooperative_pg_response_writer,
    )

    _gm = GeneralMethods()
    data = request.validated_data
    current_org = getattr(request, "organization", None) or request.user.organization
    role_changes: dict[str, object] | None = None

    try:
        user = User.objects.get(
            pk=data["user_id"],
            organization=current_org,
        )
    except User.DoesNotExist:
        return _gm.bad_request("User does not exist.")

    # Enter cooperative_pg_response_writer() before taking row locks so
    # User.save() never acquires the revision writer while holding DB locks.
    with cooperative_pg_response_writer(), transaction.atomic():
        locked = lock_member_role_rows(
            organization=current_org,
            actor_id=request.user.pk,
            target_user_id=user.pk,
            lock_invites=False,
            lock_seats="organization_role" in data,
            include_owner_rows="organization_role" in data,
        )
        if not locked.active_by_id.get(request.user.pk):
            return _gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))

        actor_level = locked_org_level(
            request.user, current_org, locked.org_memberships
        )
        if actor_level <= 0:
            return _gm.forbidden_response(get_error_message("UNAUTHORIZED_ACCESS"))

        update_fields = []

        if "name" in data:
            # Only allow name change if actor is the target user or actor is Admin+ in the org.
            if request.user.pk != user.pk and actor_level < Level.ADMIN:
                return _gm.bad_request(
                    "You can only change your own name, or you must be an admin."
                )
            user.name = data["name"]
            update_fields.append("name")

        if "organization_role" in data:
            if actor_level < Level.OWNER:
                return _gm.bad_request("Only owners can change roles in organization")

            # Prevent demoting the last owner, read from the database under the
            # locks before anything is written.
            if data[
                "organization_role"
            ] != OrganizationRoles.OWNER and is_last_active_owner(
                user, user.organization
            ):
                return _gm.bad_request("Cannot demote the last owner.")

            # The level this change replaces, read under the locks.
            user.refresh_from_db(fields=["organization_role"])
            old_level = locked_org_level(user, current_org, locked.org_memberships)

            # Only a move up from Viewer takes a new builder seat. A turned-off
            # membership (rows, but level 0) is not changed below, so it takes
            # none; an account with no row holds its role in the legacy field.
            has_membership_row = any(
                row.user_id == user.pk for row in locked.org_memberships
            )
            if (
                is_builder_role_string(data["organization_role"])
                and not is_builder_level(old_level)
                and (old_level or not has_membership_row)
            ):
                enforce_new_builder_seats(current_org, [user.pk])

            # ``user`` is looked up in this organization above, so
            # User.organization_role here describes this organization.
            user.organization_role = data["organization_role"]
            update_fields.append("organization_role")

        if update_fields:
            user.save(update_fields=update_fields)

        if "organization_role" in data:
            # Organization-scope mapping, and the role moves with the level, so
            # a workspace role string never sets organization Admin here.
            new_level = Level.ORG_STRING_TO_LEVEL.get(data["organization_role"])
            if new_level is not None:
                updated = OrganizationMembership.objects.filter(
                    user=user,
                    organization=user.organization,
                    is_active=True,
                ).update(level=new_level, role=Level.to_org_string(new_level))
                # An account with no membership row holds its role in the legacy
                # field. A deactivated member's row, seats and level stay as is.
                if updated or not any(
                    row.user_id == user.pk for row in locked.org_memberships
                ):
                    role_changes = {"org_level": {"old": old_level, "new": new_level}}
                    # Leaving Admin/Owner lowers each of the member's seats in
                    # this organization to at most the new role's workspace
                    # level, as the other role endpoints do. The locked seats
                    # belong to this organization only.
                    seat_level = Level.get_default_ws_level(new_level)
                    seats_to_lower = [
                        seat
                        for seat in locked.workspace_seats
                        if old_level >= Level.ADMIN > new_level
                        and seat.user_id == user.pk
                        and seat.level_or_legacy > seat_level
                    ]
                    for seat in seats_to_lower:
                        seat.level = seat_level
                        seat.role = Level.to_ws_role(seat_level)
                        seat.save(update_fields=["level", "role", "updated_at"])
                    if seats_to_lower:
                        role_changes["lowered_workspaces"] = len(seats_to_lower)

    if role_changes is not None:
        log_audit(
            organization=current_org,
            action="member.role_updated",
            scope="organization",
            target_id=user.pk,
            changes=role_changes,
            actor=request.user,
        )

    return _gm.success_response("User updated successfully.")


@swagger_auto_schema(
    method="post",
    request_body=UserFullNameUpdateRequestSerializer,
    responses={
        200: AccountsDirectMessageResponseSerializer,
        **ACCOUNTS_ERROR_RESPONSES,
    },
)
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
                # The two facts change_password decides by, so the Profile page
                # offers only what the server will do.
                "has_password": user.has_usable_password(),
                "signs_in_with_sso": _signs_in_with_sso(user),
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
