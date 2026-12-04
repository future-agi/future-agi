import binascii
import ipaddress
import os
from dataclasses import dataclass
from datetime import timedelta

import requests
import structlog
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import (
    PasswordResetTokenGenerator,
    default_token_generator,
)
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from accounts.authentication import (
    _CACHE_UNAVAILABLE_ERRORS,
    _cache_transport_category,
    _cache_unavailable_metadata,
    decrypt_message,
    generate_encrypted_message,
    login_service_unavailable_result,
)
from accounts.models import OrgApiKey, User
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    AuthToken,
    AuthTokenType,
)
from accounts.models.organization import Organization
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
from accounts.services.token_service import issue_tokens
from accounts.services.two_factor_challenge import clear_account_limits
from accounts.utils import (
    WorkEmailRequired,
    build_password_reset_link,
    first_signup,
    refresh_pending_invite_expiration,
)
from accounts.views.workspace_management import clear_user_redis_cache
from analytics.utils import (
    MixpanelEvents,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from saml2_auth.models import SAMLMetadataModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.ee_gating import is_oss
from tfc.permissions.rbac import IsOrganizationAdmin
from tfc.permissions.utils import get_org_membership
from tfc.settings.settings import RECAPTCHA_ENABLED, RECAPTCHA_SECRET_KEY, ssl
from tfc.utils.api_contracts import validated_api_request
from tfc.utils.client_ip import get_client_ip, trusted_proxies_configured
from tfc.utils.email import email_delivery_configured, email_helper
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.install_setup import manage_py_command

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
        return str(user.pk) + str(timestamp) + str(user.is_active)


account_activation_token = AccountActivationTokenGenerator()


@dataclass(frozen=True)
class RecaptchaResult:
    """The verdict on one reCAPTCHA token.

    ``ok`` is whether the token passes. ``score`` is the score Google gave it
    (0.0 to 1.0), or None when there is none: verification disabled or not
    reached, or an answer without a numeric score. ``reason`` names why a
    token was refused (the ``reason`` of its ``recaptcha_rejected`` event),
    is ``"disabled"`` when verification is switched off, and None on a pass.
    """

    ok: bool
    score: float | None = None
    reason: str | None = None

    def __bool__(self):
        return self.ok


def _recaptcha_score(answer):
    """The numeric score in Google's ``answer`` as a float, or None."""
    score = answer.get("score")
    if isinstance(score, bool) or not isinstance(score, int | float):
        return None
    return float(score)


def _recaptcha_refused(reason, level="warning", *, result_score=None, **fields):
    """Log one ``recaptcha_rejected`` event naming why a token was refused, and
    return the refusal so callers can ``return _recaptcha_refused(...)``.

    ``result_score`` is the numeric score Google gave the token, when it gave
    one; it goes on the returned result, not in the log.
    ``fields`` carry only the verdict's own fields (action, score, hostname,
    error codes); never the token, the secret, an email or an IP address.
    """
    getattr(logger, level)("recaptcha_rejected", reason=reason, **fields)
    return RecaptchaResult(ok=False, score=result_score, reason=reason)


def verify_recaptcha_result(token, action=None):
    """Verify the reCAPTCHA (v3) token with Google; returns a ``RecaptchaResult``.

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
        return RecaptchaResult(ok=True, reason="disabled")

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
        return RecaptchaResult(ok=False, reason="verification_error")

    logger.info(
        "recaptcha_checked",
        success=result.get("success"),
        action=result.get("action"),
        score=result.get("score"),
        hostname=result.get("hostname"),
    )
    numeric_score = _recaptcha_score(result)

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
            result_score=numeric_score,
            error_codes=error_codes,
        )
    if action and result.get("action") != action:
        return _recaptcha_refused(
            "action",
            result_score=numeric_score,
            expected=action,
            actual=result.get("action"),
        )
    score = result.get("score")
    minimum = float(getattr(settings, "RECAPTCHA_MIN_SCORE", 0.5))
    if action == "signup":
        minimum = float(getattr(settings, "RECAPTCHA_SIGNUP_MIN_SCORE", minimum))
    if not isinstance(score, int | float) or score < minimum:
        # The log keeps the score as Google sent it (it may be missing or not
        # a number); the result carries only a numeric one.
        return _recaptcha_refused(
            "score", result_score=numeric_score, score=score, minimum=minimum
        )
    hostnames = getattr(settings, "RECAPTCHA_HOSTNAMES", ())
    if hostnames and str(result.get("hostname") or "").lower() not in hostnames:
        return _recaptcha_refused(
            "hostname",
            result_score=numeric_score,
            hostname=result.get("hostname"),
        )
    return RecaptchaResult(ok=True, score=numeric_score)


def verify_recaptcha(token, action=None):
    """Whether the reCAPTCHA (v3) token passes, as a bool.

    The same check as ``verify_recaptcha_result``, for callers that need only
    the verdict; use that function to read the score as well.
    """
    return verify_recaptcha_result(token, action=action).ok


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


def _signup_ip_prefix(ip_bucket):
    """The IPv4 /24 the per-network cap counts ``ip_bucket`` in, or None.

    ``ip_bucket`` is what ``_signup_ip_bucket`` returned. Only an IPv4 bucket
    has a /24; an IPv6 client is already counted per /64 by the per-IP cap.
    """
    if ip_bucket is None:
        return None
    try:
        address = ipaddress.ip_address(ip_bucket)
    except ValueError:
        # An IPv6 bucket is a /64 network, not an address.
        return None
    if address.version != 4:
        return None
    return str(ipaddress.IPv4Network((int(address), 24), strict=False))


# Public suffixes of two labels under which the registered domain is the last
# three labels (``example.co.uk``) rather than the last two. A built-in subset
# of the Public Suffix List, one line per country code: the common company,
# network, organisation, education and government second levels. No
# public-suffix library is a direct dependency, and one that downloads the list
# at run time is not wanted on the signup path. Add only entries that are on
# the Public Suffix List: a wrong entry gives every subdomain of one registered
# domain under that suffix its own count, so subdomains no longer add up.
_MULTI_LABEL_PUBLIC_SUFFIXES = frozenset(
    """
    com.ar edu.ar gob.ar net.ar org.ar
    asn.au com.au edu.au gov.au id.au net.au org.au
    com.br edu.br gov.br net.br org.br
    ac.cn com.cn edu.cn gov.cn net.cn org.cn
    com.co edu.co gov.co org.co
    com.eg edu.eg gov.eg org.eg
    com.hk edu.hk gov.hk net.hk org.hk
    ac.id co.id go.id or.id
    ac.il co.il gov.il net.il org.il
    ac.in co.in edu.in gov.in net.in org.in res.in
    ac.jp ad.jp co.jp ed.jp go.jp gr.jp lg.jp ne.jp or.jp
    ac.ke co.ke go.ke or.ke
    ac.kr co.kr go.kr ne.kr or.kr
    com.mx edu.mx gob.mx net.mx org.mx
    com.my edu.my gov.my net.my org.my
    com.ng edu.ng gov.ng org.ng
    ac.nz co.nz govt.nz net.nz org.nz
    com.pe edu.pe gob.pe
    com.ph edu.ph gov.ph net.ph org.ph
    com.pk edu.pk gov.pk net.pk org.pk
    com.sa edu.sa gov.sa org.sa
    com.sg edu.sg gov.sg net.sg org.sg
    ac.th co.th go.th or.th
    com.tr edu.tr gov.tr net.tr org.tr
    com.tw edu.tw gov.tw net.tw org.tw
    com.ua edu.ua gov.ua
    ac.uk co.uk gov.uk ltd.uk me.uk net.uk nhs.uk org.uk plc.uk police.uk
    com.vn edu.vn gov.vn net.vn org.vn
    ac.za co.za gov.za net.za org.za
    """.split()
)

# Two-letter top-level domains that are sold and used like generic ones
# (``example.io``). Under them the last two labels are grouped as under
# ``.com``, unless the second level is one of ``_GENERIC_SECOND_LEVEL_LABELS``.
_GENERIC_USE_COUNTRY_CODES = frozenset({"ai", "io", "me", "tv"})

# Second-level labels that are public suffixes under many country codes
# (``com.io``, ``org.ai``, ``co.me``).
_GENERIC_SECOND_LEVEL_LABELS = frozenset(
    {"ac", "co", "com", "edu", "gov", "net", "org"}
)

# Shared hosting parents where each subdomain belongs to a different owner
# (``contoso.onmicrosoft.com``, ``someone.github.io``), so they count apart:
# the full domain is counted, never the parent.
_SHARED_PARENT_DOMAINS = frozenset(
    {
        "amazonaws.com",
        "appspot.com",
        "azurewebsites.net",
        "blogspot.com",
        "cloudfront.net",
        "github.io",
        "gitlab.io",
        "herokuapp.com",
        "netlify.app",
        "onmicrosoft.com",
        "pages.dev",
        "vercel.app",
    }
)


def _is_country_code_label(label):
    """Whether the top-level ``label`` is a country code: two ASCII letters."""
    return len(label) == 2 and label.isascii() and label.isalpha()


def _signup_registered_domain(domain):
    """The domain the registered-domain cap counts the email ``domain`` in.

    ``domain`` is what ``_signup_email_domain`` returned. With its labels
    (empty ones from a trailing dot dropped), the first rule that applies
    gives the answer:

    1. Two labels or fewer: the domain itself (``example.de``, ``co.uk``).
    2. The last two labels are one of ``_MULTI_LABEL_PUBLIC_SUFFIXES``: the
       last three (``mail.example.co.uk`` gives ``example.co.uk``).
    3. The top-level label is a country code (``_is_country_code_label``)
       not in ``_GENERIC_USE_COUNTRY_CODES``: the whole domain
       (``a.example.com.uy`` and ``a.example.de`` give themselves).
    4. The top-level label is in ``_GENERIC_USE_COUNTRY_CODES`` and the second
       level is one of ``_GENERIC_SECOND_LEVEL_LABELS``: the whole domain
       (``a.example.com.io``).
    5. The last two labels are one of ``_SHARED_PARENT_DOMAINS``: the whole
       domain (``contoso.onmicrosoft.com`` gives itself).
    6. Otherwise the last two labels: ``a.example.com`` and ``a.example.io``
       give ``example.com`` and ``example.io``.

    Rules 3 and 4 cover country codes whose second levels are not all in the
    set: there the last two labels may be a public suffix (``com.pl``,
    ``net.ua``) shared by unrelated organisations, so they are never used as
    one count. The cost is that subdomains under such a country code
    (``a.example.de``, ``b.example.de``) are counted apart, each also under
    the exact-domain cap.

    Limitation: rule 6 still takes any shared parent not in
    ``_SHARED_PARENT_DOMAINS`` for a registered domain, so every address
    under it shares one count.
    Internationalised (``xn--``) country codes are treated as generic
    top-level domains too.
    """
    labels = [label for label in domain.split(".") if label]
    if len(labels) <= 2:
        return ".".join(labels)
    last_two = ".".join(labels[-2:])
    if last_two in _MULTI_LABEL_PUBLIC_SUFFIXES:
        return ".".join(labels[-3:])
    top, second = labels[-1], labels[-2]
    if _is_country_code_label(top) and (
        top not in _GENERIC_USE_COUNTRY_CODES or second in _GENERIC_SECOND_LEVEL_LABELS
    ):
        return ".".join(labels)
    if last_two in _SHARED_PARENT_DOMAINS:
        return ".".join(labels)
    return last_two


def _reserve_signup_slots(request, email):
    """Count this signup against the sign-up limits.

    Four caps apply: per client IP (an IPv6 client per /64), per IPv4 /24,
    per exact email domain and per registered email domain (the domain
    ``_signup_registered_domain`` gives; its rules say when subdomains share
    a count). The keys carry the IP bucket or the domain, never the email
    address.

    Two callers use it: ``user_signup`` for the sign-up form, and
    ``create_capped_account`` for a first sign-in with Google, GitHub or
    Microsoft.

    Returns ``(refusal, reserved_keys)``. ``refusal`` is the response to send
    when a cap is already reached, and then nothing stays reserved. Otherwise
    it is None, and the caller refunds ``reserved_keys`` if no account is
    created, so only successful signups use up the caps.

    Without the cache the caps cannot be enforced, so signup answers 503, as
    the sign-up limit in ``AuthMonitoringMiddleware`` does.
    """
    client_ip, routable = get_client_ip(request)
    domain = _signup_email_domain(email)
    registered_domain = _signup_registered_domain(domain)
    ip_limit = getattr(settings, "SIGNUP_MAX_PER_IP_PER_DAY", 3)
    prefix_limit = getattr(settings, "SIGNUP_MAX_PER_IP_PREFIX_PER_DAY", 0)
    # A private address (10/8, 172.16/12, 192.168/16) is what resolution falls
    # back to when it ends on a proxy inside the deployment, such as the
    # ingress pod. Counting it would put every sign-up in one bucket.
    ip_bucket = _signup_ip_bucket(client_ip) if routable else None
    if ip_bucket is None and (ip_limit > 0 or prefix_limit > 0):
        # One shared bucket would cap every such signup site-wide; the domain
        # caps still apply.
        try:
            ipaddress.ip_address(client_ip)
            reason = "non_public_client_ip"
        except ValueError:
            reason = "unreadable_client_ip"
        logger.warning("signup_ip_cap_skipped", reason=reason, domain=domain)
        ip_limit = 0
        prefix_limit = 0
    ip_prefix = _signup_ip_prefix(ip_bucket)
    if ip_prefix is None:
        # IPv6: the per-IP cap already counts the client's whole /64.
        prefix_limit = 0
    caps = (
        (
            "ip",
            f"signup_created_ip_{ip_bucket}",
            ip_limit,
            "SIGNUP_IP_RATE_LIMITED",
        ),
        (
            "ip_prefix",
            f"signup_created_net_{ip_prefix}",
            prefix_limit,
            "SIGNUP_IP_RATE_LIMITED",
        ),
        (
            "domain",
            f"signup_created_domain_{domain}",
            getattr(settings, "SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY", 5),
            "SIGNUP_DOMAIN_RATE_LIMITED",
        ),
        (
            "registered_domain",
            f"signup_created_regdomain_{registered_domain}",
            getattr(settings, "SIGNUP_MAX_PER_REGISTERED_DOMAIN_PER_DAY", 0),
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
                logger.warning("signup_rate_limited", reason=reason, domain=domain)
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


def signup_caps_apply():
    """Whether the sign-up caps apply on this deployment.

    Under the same condition as reCAPTCHA: an OSS or local install serves its
    own users, often from one address, so it is never capped.
    """
    return not (os.getenv("ENV_TYPE") == "local" or is_oss())


class SignupCapReached(Exception):
    """The sign-up caps refused a new account; the message is the one to show.

    ``error_code`` says why: the ``error_code`` of the refusal, such as
    ``SIGNUP_DOMAIN_RATE_LIMITED`` for a reached cap or
    ``LOGIN_SERVICE_UNAVAILABLE`` when the cache could not be reached.
    """

    def __init__(self, message="", error_code=None):
        super().__init__(message)
        self.error_code = error_code


def create_capped_account(request, data, **signup_kwargs):
    """``first_signup(data, **signup_kwargs)`` under the sign-up caps.

    For paths that create an account outside ``user_signup``, such as a first
    sign-in with Google, GitHub or Microsoft. The slots are taken as there and
    given back when no account is created. Raises ``SignupCapReached`` with the
    message ``user_signup`` would send when a cap is reached or the cache is
    unavailable.
    """
    reserved = []
    if signup_caps_apply():
        refused, reserved = _reserve_signup_slots(request, data["email"])
        if refused is not None:
            result = refused.data.get("result") or {}
            raise SignupCapReached(
                result.get("error") or "", error_code=result.get("error_code")
            )
    try:
        return first_signup(data, **signup_kwargs)
    except Exception:
        # No account was created, so this sign-up does not count.
        _refund_signup_slots(reserved)
        raise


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


@swagger_auto_schema(
    method="post",
    request_body=SignupRequestSerializer,
    responses={200: SignupResponseSerializer, **_THROTTLED_ERROR_RESPONSES},
)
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

        is_local = os.getenv("ENV_TYPE") == "local"

        # The reCAPTCHA score of this signup, kept on the request for later
        # checks; None when verification is skipped or gave no score. It is
        # not stored anywhere yet.
        request.recaptcha_score = None
        if is_local or is_oss():
            logger.debug(
                "recaptcha verification skipped",
                reason="local environment" if is_local else "oss deployment",
            )
        else:
            verdict = verify_recaptcha_result(recaptcha_token, action="signup")
            request.recaptcha_score = verdict.score
            if not verdict.ok:
                logger.error("recaptcha verification failed", reason=verdict.reason)
                return _gm.bad_request("reCAPTCHA verification failed")
            logger.info("recaptcha verification passed", score=verdict.score)

        # Check if a user with the provided email already exists
        if User.objects.filter(email=email).exists():
            return _gm.bad_request("User with this email already exists.")

        # Allowlist fields to prevent hidden-parameter attacks
        if is_oss():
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

        # Cap the accounts one client IP or network, or one email domain, can
        # create (never on an OSS or local install, see signup_caps_apply).
        reserved_slots = []
        if signup_caps_apply():
            refused, reserved_slots = _reserve_signup_slots(request, email)
            if refused is not None:
                return refused
        try:
            user = first_signup(sanitized_data)
        except Exception:
            # No account was created, so this signup does not count.
            _refund_signup_slots(reserved_slots)
            raise

        if is_oss():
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

        return _gm.success_response(
            {"message": "User Created Successfully, Please Check your email to proceed"}
        )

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
        auth_token_obj.save()
        cache.delete(f"access_token_{token_id}")

        # The session's refresh credential, when the client sends it, ends with
        # it. Only a refresh row of this same account is retired, so other
        # sessions keep working; anything unreadable is ignored.
        encrypted_refresh = request.validated_data.get("refresh")
        if encrypted_refresh:
            try:
                refresh_id = decrypt_message(encrypted_refresh).get("id")
                if refresh_id and AuthToken.objects.filter(
                    id=refresh_id,
                    auth_type=AuthTokenType.REFRESH.value,
                    user_id=auth_token_obj.user_id,
                    is_active=True,
                ).update(is_active=False):
                    cache.delete(f"refresh_token_{refresh_id}")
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

        return _gm.success_response({"message": "User logged out successfully."})
    except Exception:
        logger.exception("Error in user logout")
        return _gm.bad_request("Error in user logout.")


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
                    return _gm.success_response(
                        {"message": oss_reset_unavailable_message()}
                    )

                # Send reset password email
                # Generate a token
                access_token = AuthToken.objects.create(
                    user=user,
                    auth_type=AuthTokenType.ACCESS.value,
                    is_active=True,
                    last_used_at=timezone.now(),
                )
                token = generate_encrypted_message(
                    {"user_id": str(user.id), "id": str(access_token.id)}
                )

                # Generate uidb64
                uidb64 = urlsafe_base64_encode(force_bytes(user.id))

                reset_link = build_password_reset_link(str(uidb64), token)

                # The link sets the account's password, so it is never logged;
                # the row id correlates this event with the confirmation.
                logger.info(
                    "password_reset_link_issued",
                    user_id=str(user.id),
                    reset_token_id=str(access_token.id),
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
                    return _gm.success_response(
                        {"message": oss_reset_unavailable_message()}
                    )
            # Don't disclose that the user doesn't exist ,we just send a sucess response
            return _gm.success_response(
                {
                    "message": f"If an account matches {email}, you will receive an email with instructions on how to reset your password shortly."
                }
            )

    return _gm.bad_request("An error occurred, please try again.")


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

        if new_password != repeat_password:
            return _gm.bad_request("Passwords do not match.")

        if (
            not auth_token_obj.is_active
            or auth_token_obj.last_used_at
            < timezone.now() - timedelta(minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES)
        ):
            return _gm.forbidden_response("Token has expired.")

        if str(user_id) != str(user.id):
            return _gm.forbidden_response("Invalid token.")

        # Set the new password and save the user object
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
                AuthToken.objects.filter(id=auth_token_obj.id).update(is_active=False)
                return _gm.forbidden_response("Invalid token.")

            if check_password(new_password, user.password):
                return _gm.bad_request(
                    "New password cannot be the same as the old password."
                )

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

            # Read after the refresh rows are retired, so this also covers an
            # access row a concurrent refresh created meanwhile.
            access_ids = list(
                AuthToken.objects.filter(
                    user=user, is_active=True, auth_type=AuthTokenType.ACCESS.value
                ).values_list("id", flat=True)
            )
            AuthToken.objects.filter(id__in=access_ids).update(is_active=False)

        for refresh_id in refresh_ids:
            cache.delete(f"refresh_token_{refresh_id}")
        for access_id in access_ids:
            cache.delete(f"access_token_{access_id}")
        # Verification attempts counted before the reset no longer count
        # against the account's second-factor limits.
        clear_account_limits(user)

        return _gm.success_response(
            {"message": "Password has been reset with the new password."}
        )

    except User.DoesNotExist:
        return _gm.bad_request("User does not exist.")
    except (ValueError, TypeError):
        # Invalid UUID format or type error
        return _gm.bad_request("Invalid reset link.")
    except Exception as e:
        # Check if it's a base64 decoding error
        if "binascii" in str(type(e).__module__) or "Incorrect padding" in str(e):
            return _gm.bad_request("Invalid reset link.")
        logger.exception("Error during password reset confirmation")
        return _gm.internal_server_error_response("An unexpected error occurred.")


def _activate_memberships(user):
    """Activate org & workspace memberships for *user* (fallback when invite is
    missing or expired)."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership

    OrganizationMembership.all_objects.filter(
        user=user,
        organization=user.organization,
        is_active=False,
    ).update(is_active=True)

    WorkspaceMembership.no_workspace_objects.filter(
        user=user,
        workspace__organization=user.organization,
        is_active=False,
    ).update(is_active=True)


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
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.select_related("organization").get(pk=uid)

        if not default_token_generator.check_token(user, token):
            return _gm.bad_request("Invitation link is invalid or has expired.")

        # ------------------------------------------------------------------
        # Check if invite was cancelled - OrganizationInvite must be pending
        # ------------------------------------------------------------------
        from accounts.models.organization_invite import InviteStatus, OrganizationInvite

        org = user.organization
        if not org:
            return _gm.bad_request("Invitation link is invalid or has expired.")

        invite_exists = OrganizationInvite.objects.filter(
            target_email__iexact=user.email,
            organization=org,
            status=InviteStatus.PENDING,
        ).exists()

        if not invite_exists:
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

        try:
            validate_password(new_password)
        except ValidationError as e:
            return _gm.bad_request("\n".join(e.messages))

        user.password = make_password(new_password)
        user.is_active = True
        user.save()  # this consumes the token

        # Accept the invite — activates OrganizationMembership and
        # WorkspaceMembership records created during dual-write.
        from accounts.models.organization_invite import InviteStatus, OrganizationInvite

        invite = OrganizationInvite.objects.filter(
            target_email__iexact=user.email,
            organization=org,
            status=InviteStatus.PENDING,
        ).first()
        if invite:
            try:
                invite.accept(user)
            except ValueError:
                invite.status = InviteStatus.EXPIRED
                invite.save(update_fields=["status"])
                _activate_memberships(user)
        else:
            _activate_memberships(user)

        # Set selected org so the auth layer picks it up on first request.
        user.update_config(
            selected_organization_id=str(org.id),
            currentOrganizationId=str(org.id),
        )

        # Generate JWT tokens (same pattern as CustomTokenObtainPairView).
        AuthToken.objects.filter(
            user=user, auth_type=AuthTokenType.REFRESH.value, is_active=True
        ).update(is_active=False)

        refresh_obj = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.REFRESH.value,
            last_used_at=timezone.now(),
            is_active=True,
        )
        refresh_encrypted = generate_encrypted_message(
            {"user_id": str(user.id), "id": str(refresh_obj.id)}
        )
        cache.set(
            f"refresh_token_{refresh_obj.id}",
            {"token": refresh_encrypted, "user": user},
            timeout=7 * 24 * 60 * 60,  # 7 days in seconds
        )

        access_obj = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            last_used_at=timezone.now(),
            is_active=True,
        )
        access_encrypted = generate_encrypted_message(
            {"user_id": str(user.id), "id": str(access_obj.id)}
        )
        cache.set(
            f"access_token_{access_obj.id}",
            {"token": access_encrypted, "user": user},
            timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
        )

        # Determine if user has completed onboarding (role questionnaire).
        # Invited users who haven't set a role yet should be shown the
        # onboarding flow on first login.
        onboarding_completed = bool(user.role)

        return Response(
            {
                "access": access_encrypted,
                "refresh": refresh_encrypted,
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
@permission_classes([IsAuthenticated, IsOrganizationAdmin])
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

            if user:
                logger.info(f"Resending invitation email to {user.email}")

                # Refresh the matching OrganizationInvite's expiry too, so
                # this bulk path behaves the same as the other resend
                # endpoints (#2437).
                refresh_pending_invite_expiration(organization, user.email)

                # Generate a token
                token = default_token_generator.make_token(user)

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
                    logger.info(f"Invitation email resent to {user.email}")

                responses.append(
                    {"user_id": user_id, "message": "Invitation email has been resent."}
                )
        except User.DoesNotExist:
            responses.append({"user_id": user_id, "error": "User does not exist."})
        except Exception:
            logger.exception(
                "Failed to resend invitation email for user_id=%s", user_id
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
@permission_classes([IsAuthenticated, IsOrganizationAdmin])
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
    from accounts.models.organization_membership import OrganizationMembership
    from tfc.constants.levels import Level
    from tfc.permissions.utils import get_org_membership

    user_ids = [str(user_id) for user_id in request.validated_data.get("user_ids", [])]
    responses = []

    # Validate that user is not trying to delete themselves
    for user_id in user_ids:
        if user_id == str(request.user.id):
            return _gm.bad_request("Cannot delete your own account. Please try again.")

    organization = getattr(request, "organization", None) or request.user.organization
    actor_membership = get_org_membership(request.user)
    actor_level = actor_membership.level_or_legacy if actor_membership else 0

    for user_id in user_ids:
        try:
            # Only allow deleting users from the same organization
            user = User.objects.get(pk=user_id, organization=organization)

            # Level check: actor must be strictly above target's level
            # (Owners can delete other Owners)
            try:
                target_membership = OrganizationMembership.objects.get(
                    user=user, organization=organization, is_active=True
                )
                target_level = target_membership.level_or_legacy
            except OrganizationMembership.DoesNotExist:
                target_level = 0  # no membership — actor can manage

            if actor_level < Level.OWNER and actor_level <= target_level:
                responses.append(
                    {
                        "user_id": user_id,
                        "error": "You cannot delete a user at or above your own level.",
                    }
                )
                continue

            # Clear Redis cache for immediate logout before deleting user
            clear_user_redis_cache(user_id)

            user.delete()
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
@permission_classes([IsAuthenticated])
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

    try:
        user = User.objects.get(
            pk=data["user_id"],
            organization=getattr(request, "organization", None)
            or request.user.organization,
        )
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
        # Check if the REQUEST USER is an owner in the current org
        current_org = (
            getattr(request, "organization", None) or request.user.organization
        )
        _membership = None
        if current_org:
            from accounts.models.organization_membership import OrganizationMembership

            _membership = OrganizationMembership.no_workspace_objects.filter(
                user=request.user, organization=current_org, is_active=True
            ).first()
        _org_role = _membership.role if _membership else request.user.organization_role
        if _org_role != OrganizationRoles.OWNER:
            return _gm.bad_request("Only owners can change roles in organization")

        # Prevent demoting the last owner
        if data["organization_role"] != OrganizationRoles.OWNER:
            owner_count = User.objects.filter(
                organization=user.organization,
                organization_role=OrganizationRoles.OWNER,
                is_active=True,
            ).count()
            if owner_count <= 1 and user.organization_role == OrganizationRoles.OWNER:
                return _gm.bad_request("Cannot demote the last owner.")
        user.organization_role = data["organization_role"]
        update_fields.append("organization_role")

    if update_fields:
        user.save(update_fields=update_fields)

    if "organization_role" in data:
        from accounts.models.organization_membership import OrganizationMembership

        new_level = Level.STRING_TO_LEVEL.get(data["organization_role"])
        if new_level is not None:
            OrganizationMembership.objects.filter(
                user=user,
                organization=user.organization,
                is_active=True,
            ).update(level=new_level)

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
