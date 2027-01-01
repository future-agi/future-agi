import base64
import binascii
import hashlib
import secrets
import traceback
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import jwt
import requests
import structlog
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponseRedirect
from django.utils import timezone
from django.utils.http import urlsafe_base64_encode
from drf_yasg import openapi
from drf_yasg.utils import no_body, swagger_auto_schema
from rest_framework import viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import (
    access_token_cache_digest,
    generate_encrypted_message,
)
from accounts.gcp_marketplace_utils import (
    onboarding_open as marketplace_onboarding_open,
)
from accounts.gcp_marketplace_utils import process_signup as marketplace_signup
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    OAUTH_GITHUB_ORIGIN,
    OAUTH_GOOGLE_ORIGIN,
    OAUTH_MICROSOFT_ORIGIN,
    AuthToken,
    AuthTokenType,
)
from accounts.models.user import User
from accounts.permissions import (
    RefusesSupportSession,
    RequiresIndependentAuth,
    RequiresUserSignIn,
)
from accounts.services.handoff_exchange import (
    KIND_SAML,
    KIND_SSO,
    new_binder,
)
from accounts.services.handoff_exchange import (
    issue as issue_handoff,
)
from accounts.services.token_service import record_last_login
from accounts.utils import (
    WORK_EMAIL_REQUIRED_MESSAGE,
    EmailDomainBlocked,
    WorkEmailRequired,
    first_signup,
    get_request_organization,
)
from accounts.views.handoff_exchange import set_binder_cookie
from accounts.waitlist.gate import waitlist_active
from analytics.utils import (
    MixpanelEvents,
    MixpanelModes,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from saml2_auth.forms import IDPUploadForm
from saml2_auth.models import (
    GitHubIdentityLink,
    MicrosoftIdentityLink,
    SamlLoginAttempt,
    SAMLMetadataModel,
    SamlResponseCandidate,
)
from saml2_auth.oauth_state import (
    OAuthStateRefused,
    begin_oauth_login,
    consume_oauth_login,
    cookie_path,
    cookie_secure,
    page_redeems_code,
    saml_binder_cookie_name,
    saml_binder_cookie_prefix,
)
from saml2_auth.permissions import SAMLConfigPermission
from saml2_auth.serializers import (
    GoogleOAuthCallbackQuerySerializer,
    SAMLAuthLoginQuerySerializer,
    SAMLErrorResponseSerializer,
    SAMLIDPLoginQuerySerializer,
    SAMLIDPUploadDetailResponseSerializer,
    SAMLIDPUploadListResponseSerializer,
    SAMLOAuthCallbackQuerySerializer,
    SAMLSerializer,
    SAMLStringResponseSerializer,
    SAMLUrlResponseSerializer,
)
from saml2_auth.services import (
    SamlDenied,
    admit_attempt,
    attempt_redeems_code,
    build_sp_client,
    claim_attempt,
    issue_token,
    record_failure,
    require_active_membership,
    resolve_assertion_user,
    resolve_login_idp,
    resolve_login_user,
    stale_binder_cookies,
    store_candidate,
    update_attempt_request_id,
    validate_next_path,
    verify_assertion_bindings,
)
from tfc.ee_gating import EEFeature, FeatureUnavailable, check_ee_feature
from tfc.settings.settings import (
    AUTH0_CALLBACK_URL,
    AUTH0_CLIENT_ID,
    AUTH0_CLIENT_SECRET,
    AUTH0_DOMAIN,
    BASE_DIR,  # noqa: F401 - retained as a non-I/O compatibility hook for integrations
    GITHUB_API_ENDPOINT,
    GITHUB_CALLBACK_URL,
    GITHUB_CLIENT_ID,
    GITHUB_CLIENT_SECRET,
    GITHUB_OAUTH_URL,
    GOOGLE_USERINFO_API,
    MICROSOFT_CALLBACK_URL,
    MICROSOFT_CLIENT_ID,
    MICROSOFT_CLIENT_SECRET,
    MICROSOFT_GRAPH_API,
    MICROSOFT_OAUTH_URL,
    default_error_next_url,
    default_next_url,
    get_assertion_url,
    get_entity_id,
    get_started_url,
    marketplace_signup_next_url,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

if TYPE_CHECKING:
    from accounts.services.two_factor_challenge import SamlChallengeAttempt

logger = structlog.get_logger(__name__)
security_logger = structlog.get_logger("saml2_auth.security")

SAML_REDIRECT_RESPONSES = {
    200: None,
    201: None,
    302: openapi.Response(description="Redirects to the configured frontend URL."),
    400: SAMLErrorResponseSerializer,
}

SAML_ACS_FORM_PARAMETERS = [
    openapi.Parameter(
        "SAMLResponse",
        openapi.IN_FORM,
        type=openapi.TYPE_STRING,
        required=True,
        description="Base64-encoded SAML response from the identity provider.",
    ),
    openapi.Parameter(
        "RelayState",
        openapi.IN_FORM,
        type=openapi.TYPE_STRING,
        required=False,
        description="Relay state configured for the organization IdP.",
    ),
]

SAML_COMPLETE_QUERY_PARAMETERS = [
    openapi.Parameter(
        "c",
        openapi.IN_QUERY,
        type=openapi.TYPE_STRING,
        required=True,
        description="One-time SAML response candidate key.",
    )
]

SAML_IDP_UPLOAD_FORM_PARAMETERS = [
    openapi.Parameter(
        "name",
        openapi.IN_FORM,
        type=openapi.TYPE_STRING,
        required=False,
        description="Display name for the identity provider.",
    ),
    openapi.Parameter(
        "identity_type",
        openapi.IN_FORM,
        type=openapi.TYPE_INTEGER,
        required=True,
        description="Identity provider type.",
    ),
    openapi.Parameter(
        "is_enabled",
        openapi.IN_FORM,
        type=openapi.TYPE_BOOLEAN,
        required=False,
        description="Whether this IdP is enabled.",
    ),
    openapi.Parameter(
        "file",
        openapi.IN_FORM,
        type=openapi.TYPE_FILE,
        required=False,
        description="SAML metadata XML file.",
    ),
]


def get_alias(request):
    return request.get_host().split(".")[0]


def _format_form_errors(errors):
    for field, messages in errors.items():
        if isinstance(messages, (list, tuple)):
            message = messages[0] if messages else "Invalid value."
        else:
            message = messages
        return f"{field}: {message}"
    return "Invalid request."


def _available_2fa_methods(user) -> list[str]:
    device = getattr(user, "totp_device", None)
    methods = ["totp"] if device is not None and device.confirmed else []
    if user.webauthn_credentials.exists():
        methods.append("passkey")
    methods.append("recovery")
    return methods


def _url_with_fragment_params(target_url: str, params: dict[str, str]) -> str:
    """Return target_url with params merged into its fragment, so they never
    reach server logs or the Referer header."""
    parts = urlsplit(target_url)
    fragment_params = dict(parse_qsl(parts.fragment, keep_blank_values=True))
    fragment_params.update(params)
    return urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            parts.path,
            parts.query,
            urlencode(fragment_params),
        )
    )


def _sso_two_factor_redirect(
    user,
    *,
    next_path=None,
    auth=None,
    saml_attempt: "SamlChallengeAttempt | None" = None,
) -> HttpResponseRedirect:
    """Issue only a short-lived 2FA challenge (never an AuthToken) when an
    SSO or social sign-in account has a second factor enrolled.

    The challenge is bound to this browser with a binder cookie; a SAML
    challenge also carries its login attempt, so verify mints the SAML-scoped
    credential."""
    from accounts.services.two_factor_challenge import CHALLENGE_TTL, create_challenge

    methods = _available_2fa_methods(user)
    binder = new_binder()
    challenge_token = create_challenge(
        user, methods, saml_attempt=saml_attempt, binder=binder
    )
    params = {
        "requires_two_factor": "true",
        "challenge_token": challenge_token,
        "methods": ",".join(methods),
    }
    if next_path:
        params["next"] = next_path
    if auth:
        params["auth"] = auth
    response = HttpResponseRedirect(_url_with_fragment_params(default_next_url, params))
    set_binder_cookie(response, challenge_token, binder, max_age=CHALLENGE_TTL)
    return response


def _issue_sso_handoff_redirect(
    *,
    kind: str,
    target_url: str,
    access_token: str,
    params: dict[str, str],
    new_org: str | None = None,
    redeems_code: bool = True,
) -> HttpResponseRedirect:
    """Issue a one-time browser-bound handoff code instead of a query token.

    ``redeems_code`` is what the page said when it started this sign-in. A page
    loaded before one-time codes said nothing and reads only ``sso_token`` in
    the query, so while SSO_LEGACY_TOKEN_REDIRECT_ENABLED is on it still gets
    that. Either way the redirect goes to this app, in the browser that started
    the sign-in: the caller has already checked that browser's cookie.
    """
    if not redeems_code and settings.SSO_LEGACY_TOKEN_REDIRECT_ENABLED:
        # A sign-in lands on the web app now deployed, not on the page that
        # started it: once that app redeems codes, switch the setting off.
        logger.info("sso_legacy_token_redirect", kind=kind)
        query = urlencode({"sso_token": str(access_token), **params})
        response = HttpResponseRedirect(f"{target_url}?{query}")
        if new_org is not None:
            response["new_org"] = new_org
        return response
    binder = new_binder()
    code = issue_handoff(
        kind,
        {"access": str(access_token), "refresh": None},
        binder=binder,
    )
    response = HttpResponseRedirect(
        _url_with_fragment_params(target_url, {"sso_code": code, **params})
    )
    if new_org is not None:
        response["new_org"] = new_org
    set_binder_cookie(response, code, binder)
    return response


def _oauth_handoff_redirect(
    request, *, next_url: str, access_token: str, new_org: str, redeems_code: bool
) -> HttpResponseRedirect:
    params = {"is_new_user": new_org}
    login_next_url = request.session.pop("login_next_url", None)
    if login_next_url:
        params["next"] = login_next_url
    return _issue_sso_handoff_redirect(
        kind=KIND_SSO,
        target_url=next_url,
        access_token=access_token,
        params=params,
        new_org=new_org,
        redeems_code=redeems_code,
    )


def _issue_oauth_access_token(user_model, *, auth_origin: str):
    """Create, encrypt, and cache an OAuth access token atomically so an
    encryption or cache failure leaves no dangling active AuthToken row."""
    with transaction.atomic():
        access_token = AuthToken.objects.create(
            user=user_model,
            auth_type=AuthTokenType.ACCESS.value,
            auth_origin=auth_origin,
            last_used_at=timezone.now(),
            is_active=True,
        )
        record_last_login(user_model)
        access_token_encrypted = generate_encrypted_message(
            {"user_id": str(user_model.id), "id": str(access_token.id)}
        )
        cache.set(
            f"access_token_{str(access_token.id)}",
            {
                "token_digest": access_token_cache_digest(access_token_encrypted),
                "user": user_model,
            },
            timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
        )
    return access_token_encrypted


def _saml_denial_redirect(reason):
    security_logger.warning("saml_completion_denied", reason=reason)
    encoded = urlsafe_base64_encode(
        b"SAML is not enabled for your organization. Please contact your Administrator"
    )
    return HttpResponseRedirect(f"{default_error_next_url}&reason={encoded}")


def _require_saml_sso_entitlement(org_id):
    """Gate Cloud SAML IdP management and ACS on Security Pack (has_saml_sso).

    Self-hosted OSS/EE deployments are allowed via the two-tier capability
    registry (`oss_locked=False`). On Cloud, an org without `has_saml_sso`
    receives HTTP 402 with an 'Add Security Pack' upgrade CTA.
    """
    if org_id is None:
        return
    try:
        check_ee_feature(EEFeature.SAML_SSO, org_id=str(org_id))
    except FeatureUnavailable as exc:
        detail = str(getattr(exc, "detail", "") or "")
        if "Security Pack" not in detail:
            detail = (
                "SAML SSO requires the Security Pack. "
                "Add Security Pack to enable SAML SSO for your organization."
            )
        cta = exc.upgrade_cta or {
            "label": "Add Security Pack",
            "addon": "security_pack",
            "feature": EEFeature.SAML_SSO.value,
        }
        raise FeatureUnavailable(
            EEFeature.SAML_SSO,
            detail=detail,
            code=getattr(exc, "error_code", None),
            upgrade_cta=cta,
            metadata=getattr(exc, "metadata", None),
        ) from exc


OAUTH_DENIED_WORK_EMAIL = "work_email_required"


def _work_email_required_redirect(provider: str) -> HttpResponseRedirect:
    logger.info(
        "oauth_signup_rejected_personal_email",
        provider=provider,
        reason_code=OAUTH_DENIED_WORK_EMAIL,
        email_class="personal",
    )
    # A fixed message, so the login page never shows exception text.
    encoded = urlsafe_base64_encode(WORK_EMAIL_REQUIRED_MESSAGE.encode())
    return HttpResponseRedirect(
        f"{default_error_next_url}&reason={encoded}"
        f"&reason_code={OAUTH_DENIED_WORK_EMAIL}"
    )


OAUTH_FAILED_MESSAGE = "Unable to process OAuth callback"


def _email_domain_blocked_redirect(provider: str) -> HttpResponseRedirect:
    """A sign-up from a domain blocked in admin gets the generic refusal.

    No account is created. The login page shows its usual failed-callback
    text; the email sign-up form is where the specific message is shown.
    """
    logger.warning(
        "oauth_signup_rejected_blocked_domain",
        provider=provider,
        reason_code="email_domain_blocked",
    )
    encoded = urlsafe_base64_encode(OAUTH_FAILED_MESSAGE.encode())
    return HttpResponseRedirect(
        f"{default_error_next_url}&reason={encoded}&reason_code=oauth_callback_failed"
    )


OAUTH_CANCELLED_MESSAGE = "Sign-in was cancelled. Please try again."
OAUTH_CODE_REJECTED_MESSAGE = (
    "This sign-in has expired or was already used. Please sign in again."
)
OAUTH_ACCOUNT_INACTIVE_MESSAGE = (
    "Your account is inactive. Please contact your administrator."
)
OAUTH_ACCOUNT_EXISTS_MESSAGE = "An account with this email already exists"
OAUTH_ACCOUNT_AMBIGUOUS_MESSAGE = (
    "We could not sign you in with this email. Please contact support."
)
# A Marketplace sign-in keeps its onboarding token with the sign-in it started,
# so these two point the user back to where that sign-in began.
OAUTH_INCOMPLETE_MESSAGE = (
    "Google sign-in was not completed. "
    "Restart from your original sign-in or Marketplace setup page."
)
OAUTH_SIGN_IN_UNAVAILABLE_MESSAGE = (
    "This sign-in is no longer available. "
    "Restart from your original sign-in or Marketplace setup page."
)
OAUTH_MARKETPLACE_SIGNUP_EXPIRED = "marketplace_signup_expired"
OAUTH_MARKETPLACE_SIGNUP_EXPIRED_MESSAGE = (
    "This Google Cloud Marketplace sign-up link has expired or was already used."
)


class OAuthDenied(Exception):
    """A sign-in refused because of the user's own action or account state.

    Logged at warning, not error: it is not a server fault. ``reason`` is a
    code-owned constant and ``message`` the text the sign-in page shows; neither
    carries provider data, the email address or a token.
    """

    def __init__(self, reason, message=OAUTH_FAILED_MESSAGE):
        super().__init__(reason)
        self.reason = reason
        self.message = message


def match_sso_account(email):
    """The stored account for a provider email, ignoring case, or None.

    An empty or non-ASCII address is refused before the lookup, so case
    folding never matches more than an ASCII case change. Only accounts that
    are or once were active count: more than one is refused, never resolved by
    picking one. A pending invitee row is not such an account, so it can neither
    make the sign-in ambiguous nor hide the real account. With no live account
    the first row at that address (a pending invitee) is returned, so it is
    never given a second account.
    """
    if not email or not email.isascii():
        raise OAuthDenied("account_ambiguous", OAUTH_ACCOUNT_AMBIGUOUS_MESSAGE)
    # The database may fold non-ASCII letters onto ASCII ones, so keep only
    # stored addresses that are ASCII and equal after an ASCII case change.
    wanted = email.lower()
    pks = [
        pk
        for pk, stored in User.objects.filter(email__iexact=email).values_list(
            "pk", "email"
        )
        if stored.isascii() and stored.lower() == wanted
    ]
    rows = User.objects.filter(pk__in=pks).order_by("pk")
    live = list(rows.filter(Q(is_active=True) | User.ever_activated_q())[:2])
    if len(live) > 1:
        raise OAuthDenied("account_ambiguous", OAUTH_ACCOUNT_AMBIGUOUS_MESSAGE)
    return live[0] if live else rows.first()


# Authorize-step error codes from RFC 6749 section 4.1.2.1, other than
# access_denied. Only these literal values are ever logged.
OAUTH_AUTHORIZE_ERROR_CODES = frozenset(
    {
        "invalid_request",
        "unauthorized_client",
        "unsupported_response_type",
        "invalid_scope",
        "server_error",
        "temporarily_unavailable",
    }
)

# Authorize-step error codes from OpenID Connect Core 1.0 section 3.1.2.6. The
# user did not finish at Google's screens, which is not a fault here, so these
# are a denial. Only these literal values are compared.
OAUTH_INCOMPLETE_ERROR_CODES = frozenset(
    {
        "account_selection_required",
        "consent_required",
        "interaction_required",
        "login_required",
    }
)

# State refusals a user reaches by reloading the callback, waiting too long or
# opening an old link. The sign-in has to start again, so these are a denial.
OAUTH_STATE_RESTART_REASONS = frozenset(
    {"state_expired", "state_unknown", "state_used"}
)


class OAuthStageFailed(Exception):
    """A server-side sign-in failure at a known stage.

    Logged at error under its own event name, so the error tracker titles the
    issue by stage. ``fields`` hold only code-owned values such as a status
    code or an exception class name.
    """

    def __init__(self, event, **fields):
        super().__init__(event)
        self.event = event
        self.fields = fields


def _oauth_error_redirect(message, reason_code=None, login=None):
    marketplace = _marketplace_signup_redirect(login, message, reason_code)
    if marketplace is not None:
        return marketplace
    encoded = urlsafe_base64_encode(message.encode())
    url = f"{default_error_next_url}&reason={encoded}"
    if reason_code:
        url += "&" + urlencode({"reason_code": reason_code})
    return HttpResponseRedirect(url)


def _marketplace_signup_redirect(login, message, reason_code):
    """Where a refused sign-in that carried a Marketplace onboarding token goes.

    While the onboarding can still finish, the buyer returns to the sign-up
    page with its token, as the Marketplace link delivers it, so Google, GitHub
    and the email form there all still finish the Marketplace sign-up. Only a
    callback whose state check passed has a login, so the token goes back only
    to the browser that started this sign-in with it. Once the onboarding can
    no longer finish, the login page sends the buyer back to their Marketplace
    link. Either way the sign-in stays refused.

    Returns None for a sign-in without an onboarding token.
    """
    onboarding_token = login.onboarding_token if login is not None else None
    if not onboarding_token:
        return None
    # Runs inside the callbacks' refusal handlers, so it must not raise.
    try:
        resumable = marketplace_onboarding_open(onboarding_token)
    except Exception as exc:  # noqa: BLE001 - picks the refusal page; must not raise
        logger.error(
            "oauth_marketplace_onboarding_check_failed",
            error_class=type(exc).__name__,
        )
        resumable = False
    if not resumable:
        return _oauth_error_redirect(
            OAUTH_MARKETPLACE_SIGNUP_EXPIRED_MESSAGE,
            reason_code=OAUTH_MARKETPLACE_SIGNUP_EXPIRED,
        )
    query = urlencode(
        {
            "onboarding_gcp_token": onboarding_token,
            "denied": "true",
            "reason": urlsafe_base64_encode(message.encode()),
            "reason_code": reason_code or "oauth_callback_failed",
        }
    )
    return HttpResponseRedirect(f"{marketplace_signup_next_url}?{query}")


def _oauth_denied_redirect(provider, exc, login=None):
    logger.warning("oauth_callback_denied", provider=provider, reason=exc.reason)
    return _oauth_error_redirect(exc.message, reason_code=exc.reason, login=login)


def _ended_oauth_login(request, provider):
    """The sign-in a callback without a code ends, if this browser started it.

    Read only to tell whether it carried a Marketplace onboarding token, so the
    refusal can return the buyer to that onboarding. The refusal does not
    change, and a state this browser did not start gives None.
    """
    state = request.validated_query_data.get("state")
    if not state:
        return None
    try:
        return consume_oauth_login(request, provider, state)
    except OAuthStateRefused:
        return None


def _google_profile_name(access_token):
    """Display name from Google's userinfo, or None when it cannot be read.

    Failures are logged as warnings by stage; they never block a sign-in whose
    identity has already been verified.
    """
    if not access_token:
        logger.warning(
            "oauth_profile_exchange_failed", provider="google", reason="no_token"
        )
        return None
    try:
        # Keep credentials out of URLs, including HTTP debug logs.
        response = requests.get(
            GOOGLE_USERINFO_API,
            params={"alt": "json"},
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10,
        )
    except requests.RequestException as exc:
        logger.warning(
            "oauth_profile_exchange_failed",
            provider="google",
            error_class=type(exc).__name__,
        )
        return None
    logger.info(
        "oauth_profile_exchange_completed",
        provider="google",
        status_code=response.status_code,
    )
    if response.status_code != 200:
        logger.warning(
            "oauth_profile_exchange_failed",
            provider="google",
            status_code=response.status_code,
        )
        return None
    try:
        profile = response.json()
    except ValueError:
        logger.warning(
            "oauth_profile_exchange_failed", provider="google", reason="bad_body"
        )
        return None
    name = profile.get("name") if isinstance(profile, dict) else None
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def _name_from_email(email):
    """Local part of an address as a fallback display name."""
    local_part = (email or "").split("@", 1)[0].strip()
    return local_part or "User"


def _code_refused(response):
    """True when the token endpoint refused the authorization code itself.

    ``invalid_grant`` (RFC 6749 section 5.2) means the code was already used,
    has expired or was revoked: a reloaded or repeated callback, not a fault
    here. Only that literal is compared; the response body is never logged.
    """
    if response.status_code != 400:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("error") == "invalid_grant"


def _saml_sso_entitled() -> bool:
    """True when SAML SSO is permitted on this deployment.

    Cloud deployments manage per-org SAML IdPs via admin onboarding.
    Self-hosted Community OSS (no active Enterprise license) denies SAML SSO,
    matching Error Feed and other Enterprise Security Pack features.
    """
    from tfc.capabilities import service as capability_service
    from tfc.ee_gating import is_oss
    from tfc.licensing.types import DeploymentFlavor, DeploymentLocation

    if capability_service.is_configured():
        if capability_service.get_deployment_location() == DeploymentLocation.CLOUD:
            return True
        if capability_service.get_deployment_flavor() == DeploymentFlavor.OSS:
            return False
        snapshot = capability_service.get_license_snapshot()
        return snapshot is not None and snapshot.is_usable
    return not is_oss()


if TYPE_CHECKING:
    _SamlMixinBase = APIView
else:
    _SamlMixinBase = object


class SamlSSOLicenseRequired(_SamlMixinBase):
    """Mixin denying SAML SSO management APIs without an Enterprise license.

    Raises FeatureUnavailable (HTTP 402 ENTITLEMENT_DENIED) on Community OSS
    or unlicensed self-hosted deployments, matching ErrorFeedLicenseRequired.
    """

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not _saml_sso_entitled():
            from tfc.ee_gating import FeatureUnavailable

            raise FeatureUnavailable(
                "saml_sso",
                detail="SAML SSO needs an Enterprise license.",
            )


class ACSView(APIView):
    _gm = GeneralMethods()
    parser_classes = [FormParser, MultiPartParser]
    permission_classes = (AllowAny,)
    authentication_classes = []

    @swagger_auto_schema(
        request_body=no_body,
        manual_parameters=SAML_ACS_FORM_PARAMETERS,
        runtime_request_validation=True,
        responses={**SAML_REDIRECT_RESPONSES},
    )
    def post(self, request, *args, **kwargs):
        try:
            if not settings.SAML_LOGIN_ENABLED or not _saml_sso_entitled():
                raise SamlDenied("idp_unavailable")
            content_length = request.META.get("CONTENT_LENGTH")
            if (
                content_length is None
                or int(content_length) > settings.SAML_MAX_ACS_BODY_BYTES
            ):
                raise SamlDenied("acs_malformed")
            if len(request.body) > settings.SAML_MAX_ACS_BODY_BYTES:
                raise SamlDenied("acs_malformed")
            relay_state = request.POST.get("RelayState")
            saml_response = request.POST.get("SAMLResponse")
            if not relay_state or not saml_response:
                raise SamlDenied("acs_malformed")
            try:
                payload = base64.b64decode(saml_response, validate=True)
            except (ValueError, binascii.Error):
                raise SamlDenied("acs_malformed") from None
            if len(payload) > settings.SAML_MAX_RESPONSE_BYTES:
                raise SamlDenied("acs_malformed")
            attempt = SamlLoginAttempt.objects.filter(
                relay_key=relay_state,
                state=SamlLoginAttempt.State.PENDING,
                expires_at__gt=timezone.now(),
            ).first()
            if attempt is None:
                raise SamlDenied("attempt_unavailable")
            _require_saml_sso_entitlement(attempt.idp.organization_id)
            candidate = store_candidate(attempt=attempt, payload=payload)
            response = HttpResponseRedirect(
                f"/saml2_auth/complete/?{urlencode({'c': candidate.candidate_key})}"
            )
            response.status_code = 303
            return response
        except SamlDenied as exc:
            return _saml_denial_redirect(exc.reason)
        except ValueError:
            return _saml_denial_redirect("acs_malformed")


class CompleteView(APIView):
    permission_classes = (AllowAny,)
    authentication_classes = []

    @swagger_auto_schema(
        manual_parameters=SAML_COMPLETE_QUERY_PARAMETERS,
        responses={**SAML_REDIRECT_RESPONSES},
    )
    def get(self, request, *args, **kwargs):
        candidate_key = request.GET.get("c", "")
        cookie_name = None
        claimed_attempt_id = None
        try:
            if not settings.SAML_LOGIN_ENABLED or not _saml_sso_entitled():
                raise SamlDenied("idp_unavailable")
            candidate = SamlResponseCandidate.objects.only("attempt_id").get(
                candidate_key=candidate_key
            )
            attempt_ref = SamlLoginAttempt.objects.only("id").get(
                id=candidate.attempt_id
            )
            cookie_name = saml_binder_cookie_name(attempt_ref.id)
            binder = request.COOKIES.get(cookie_name)
            if not binder:
                raise SamlDenied("browser_unbound")
            attempt, payload = claim_attempt(candidate_key=candidate_key, binder=binder)
            claimed_attempt_id = attempt.id
            idp = SAMLMetadataModel.objects.get(
                id=attempt.idp_id,
                deleted=False,
                is_enabled=True,
                organization_id=attempt.organization_id,
                security_generation=attempt.idp_generation,
            )
            if hashlib.sha256(idp.meta.encode()).hexdigest() != attempt.idp_meta_sha256:
                raise SamlDenied("idp_changed")
            from saml2 import BINDING_HTTP_POST

            parsed = build_sp_client(idp).parse_authn_request_response(
                base64.b64encode(payload).decode(),
                BINDING_HTTP_POST,
                outstanding={attempt.request_id: attempt.relay_key},
            )
            facts = verify_assertion_bindings(parsed, attempt, idp)
            subject = parsed.get_subject()
            user = resolve_assertion_user(
                parsed.get_identity() or {}, getattr(subject, "text", None)
            )
            require_active_membership(user, idp.organization)
            if user.has_2fa_enabled:
                security_logger.info(
                    "saml_login_2fa_challenge_issued",
                    org_id=str(idp.organization_id),
                    user_id=str(user.id),
                )
                # The attempt stays CLAIMED until the second factor passes.
                response = _sso_two_factor_redirect(
                    user,
                    next_path=attempt.next_path,
                    auth="saml",
                    saml_attempt={
                        "attempt_id": str(attempt.id),
                        "not_on_or_after": facts.not_on_or_after,
                    },
                )
            else:
                token = issue_token(
                    attempt_id=attempt.id,
                    user=user,
                    not_on_or_after=facts.not_on_or_after,
                )
                response = _issue_sso_handoff_redirect(
                    kind=KIND_SAML,
                    target_url=default_next_url,
                    access_token=token,
                    params={"next": attempt.next_path, "auth": "saml"},
                    redeems_code=attempt_redeems_code(attempt),
                )
        except SamlDenied as exc:
            if claimed_attempt_id:
                record_failure(claimed_attempt_id, exc.reason)
            response = _saml_denial_redirect(exc.reason)
        except (SAMLMetadataModel.DoesNotExist, SamlResponseCandidate.DoesNotExist):
            if claimed_attempt_id:
                record_failure(claimed_attempt_id, "response_invalid")
            response = _saml_denial_redirect("response_invalid")
        except Exception as exc:
            security_logger.warning(
                "saml_completion_rejected", exc_type=type(exc).__name__
            )
            if claimed_attempt_id:
                record_failure(claimed_attempt_id, "response_invalid")
            response = _saml_denial_redirect("response_invalid")
        if cookie_name:
            # One cookie jar entry per name: a second delete would replace
            # this one, so clear it at the path it was set with.
            response.delete_cookie(cookie_name, path=cookie_path())
        return response


class IDPLoginView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=SAMLIDPLoginQuerySerializer,
        responses={200: SAMLUrlResponseSerializer, 400: SAMLErrorResponseSerializer},
        reject_unknown_fields=True,
    )
    def get(self, request, *args, **kwargs):
        msg = "SSO is not enabled for your organisation. Please contact to your administration."
        stale_cookie_names = []
        try:
            if not settings.SAML_LOGIN_ENABLED or not _saml_sso_entitled():
                raise SamlDenied("idp_unavailable")
            stale_cookie_names = stale_binder_cookies(request.COOKIES)
            work_email = request.validated_query_data.get("email", "")
            user = resolve_login_user(work_email)
            if user is None:
                raise SamlDenied("identity_missing")
            idp = resolve_login_idp(user)
            if idp is None:
                raise SamlDenied("idp_unavailable")
            binder_prefix = saml_binder_cookie_prefix()
            cookie_names = [
                name
                for name in request.COOKIES
                if name.startswith(binder_prefix) and name not in stale_cookie_names
            ]
            # All live pending/claimed tabs keep their binders. At capacity the
            # browser must finish a login or wait for expiry; never evict a claim.
            if len(cookie_names) >= settings.SAML_MAX_PENDING_COOKIES_PER_BROWSER:
                raise SamlDenied("browser_capacity")
            binder = secrets.token_urlsafe(32)
            attempt = admit_attempt(
                user=user,
                idp=idp,
                binder=binder,
                next_path=validate_next_path(request.validated_query_data.get("next")),
                redeems_code=page_redeems_code(request),
            )
            request_id, info = build_sp_client(idp).prepare_for_authenticate(
                relay_state=attempt.relay_key
            )
            update_attempt_request_id(attempt, request_id)
            redirect_url = next(
                value for key, value in info["headers"] if key == "Location"
            )
            response = self._gm.success_response({"url": redirect_url})
            response.set_cookie(
                saml_binder_cookie_name(attempt.id),
                binder,
                max_age=settings.SAML_ATTEMPT_TTL_SECONDS,
                httponly=True,
                samesite="Lax",
                secure=cookie_secure(),
                path=cookie_path(),
            )
        except SamlDenied as exc:
            security_logger.warning("saml_login_denied", reason=exc.reason)
            response = self._gm.bad_request(msg)
        except StopIteration:
            security_logger.warning("saml_login_denied", reason="idp_unavailable")
            response = self._gm.bad_request(msg)
        except Exception as exc:
            security_logger.warning(
                "saml_login_denied",
                reason="idp_unavailable",
                exc_type=type(exc).__name__,
            )
            response = self._gm.bad_request(msg)
        for name in stale_cookie_names:
            response.delete_cookie(name, path=cookie_path())
        return response


class AvailableIDPs(APIView):
    _gm = GeneralMethods()
    permission_classes = (AllowAny,)
    authentication_classes = []

    def get(self, request):
        try:
            email = request.GET.get("email")
            if not email:
                return self._gm.bad_request("Email is required")

            # if not is_work_email(email):
            #     return self._gm.bad_request("Only Work email is permitted")

            saml_objects = SAMLMetadataModel.objects.filter(
                organization=get_request_organization(request)
            )

            identity_types = [obj.get_identity_type for obj in saml_objects]

            return self._gm.success_response(identity_types)

        except Exception as e:
            traceback.print_exc()
            logger.error(e)
            return self._gm.bad_request(f"error: {e}")


class IDPUploadViews(SamlSSOLicenseRequired, viewsets.ModelViewSet):
    form = IDPUploadForm
    _gm = GeneralMethods()
    parser_classes = (FormParser, MultiPartParser)
    # authentication_classes = (ProgrammaticAuthentication,)
    permission_classes = (IsAuthenticated, SAMLConfigPermission)
    # rbac = 'idp'
    queryset = SAMLMetadataModel.objects.filter(deleted=False)
    lookup_field = "id"
    lookup_url_kwarg = "id"
    http_method_names = ["get", "post", "head", "delete", "options", "put"]
    parser_classes = (FormParser, MultiPartParser)

    def get_permissions(self):
        permission_classes = list(self.permission_classes)
        if self.request.method not in ("GET", "HEAD", "OPTIONS"):
            # Changing how the organization signs in needs an admin's own sign-in,
            # made with a password or OAuth rather than a session SAML issued.
            permission_classes.append(RequiresUserSignIn)
            permission_classes.append(RefusesSupportSession)
            permission_classes.append(RequiresIndependentAuth)
        return [permission() for permission in permission_classes]

    def get_queryset(self):
        organization = get_request_organization(self.request)
        if organization is None:
            return SAMLMetadataModel.objects.none()
        return SAMLMetadataModel.objects.filter(
            deleted=False, organization=organization
        )

    def check_permissions(self, request):
        try:
            return super().check_permissions(request)
        except PermissionDenied:
            self._log_config_denied(
                request,
                self.kwargs.get(self.lookup_url_kwarg),
                "permission_denied",
            )
            raise

    def _metadata_too_large(self, request):
        content_length = request.META.get("CONTENT_LENGTH")
        maximum = getattr(settings, "SAML_MAX_METADATA_BYTES", 262144)
        try:
            if content_length is not None and int(content_length) > maximum:
                return True
        except ValueError:
            return True
        return len(request.body) > maximum

    def _request_data(self, request):
        """Return the cleaned upload, or None and the message to show."""

        if self._metadata_too_large(request):
            return None, "Metadata file is too large."
        form = IDPUploadForm(request.POST, request.FILES)
        if not form.is_valid():
            return None, _format_form_errors(form.errors)
        data = form.cleaned_data.copy()
        # ChoiceField returns strings, while the persisted field is an integer.
        if data.get("identity_type"):
            try:
                data["identity_type"] = int(data["identity_type"])
            except (TypeError, ValueError):
                return None, "Invalid identity type."
        else:
            data.pop("identity_type", None)
        metadata_file = data.pop("file", None)
        data.pop("organization", None)
        data.pop("relay_state", None)
        if metadata_file is not None:
            try:
                data["meta"] = metadata_file.read().decode()
            except (UnicodeDecodeError, OSError):
                return None, "Please select a XML file."
        return data, None

    @staticmethod
    def _revoke_idp_tokens(idp):
        """Revoke every live SAML credential issued through this IdP.

        Once this commits, the open sockets of each user who held one recheck
        their sign-in, so a socket on a revoked credential closes at once.
        """

        from sockets.membership import revalidate_user_sockets

        tokens = AuthToken.no_workspace_objects.filter(origin_idp=idp, is_active=True)
        # Read before the update: the queryset matches active rows only.
        user_ids = set(tokens.values_list("user_id", flat=True))
        tokens.update(is_active=False)
        for user_id in user_ids:
            revalidate_user_sockets(user_id)

    def _log_config_denied(self, request, target_id, reason):
        security_logger.warning(
            "saml_config_denied",
            actor_id=str(request.user.id),
            target_id=str(target_id) if target_id else None,
            method=request.method,
            reason=reason,
        )

    def get_serializer_class(self):
        if self.request.method == "GET":
            return SAMLSerializer
        # if self.request.method == "PUT":
        #     return WorkspaceTagsSerializer

    @swagger_auto_schema(
        responses={
            200: SAMLIDPUploadListResponseSerializer,
            400: SAMLErrorResponseSerializer,
            500: SAMLErrorResponseSerializer,
        }
    )
    def list(self, request, *args, **kwargs):
        try:
            # Get the response from parent class
            response = super().list(request, *args, **kwargs)
            # Convert response.data to a dictionary we can modify
            data = response.data.copy() if hasattr(response, "data") else {}

            data["acs_url"] = get_assertion_url
            data["audience_url"] = get_entity_id

            # Check if we have results and need to modify the name
            if data.get("results") and len(data["results"]) > 0:
                result = data["results"][0]
                if not result.get("name") or result.get("name") == "null":
                    result["name"] = next(
                        name
                        for val, name in SAMLMetadataModel.IDENTITY_CHOICES
                        if val == 1
                    )

            return self._gm.success_response(data)
        except Exception as e:
            logger.error(f"Error in IDPUploadViews.list: {str(e)}")  # Add logging
            return self._gm.internal_server_error_response(get_error_message("US25"))

    @swagger_auto_schema(
        responses={
            200: SAMLIDPUploadDetailResponseSerializer,
            400: SAMLErrorResponseSerializer,
            500: SAMLErrorResponseSerializer,
        }
    )
    def retrieve(self, request, *args, **kwargs):
        existing_saml_metadata_model = self.get_object()
        name = existing_saml_metadata_model.name
        if not name or name == "null":
            name = existing_saml_metadata_model.get_identity_type
        return self._gm.success_response(
            {
                "is_enabled": existing_saml_metadata_model.is_enabled,
                "identity_type": existing_saml_metadata_model.identity_type,
                "name": name,
                "acs_url": get_assertion_url,
                "audience_url": get_entity_id,
            }
        )

    @swagger_auto_schema(
        request_body=no_body,
        manual_parameters=SAML_IDP_UPLOAD_FORM_PARAMETERS,
        runtime_request_validation=True,
        responses={
            200: SAMLStringResponseSerializer,
            400: SAMLErrorResponseSerializer,
            500: SAMLErrorResponseSerializer,
        },
    )
    def create(self, request, *args, **kwargs):
        organization = get_request_organization(request)
        if organization is not None:
            _require_saml_sso_entitlement(organization.id)
        data, error = self._request_data(request)
        if data is None or organization is None:
            return self._gm.bad_request(error or "Please select a XML file.")
        if "identity_type" not in data:
            return self._gm.bad_request("Please select a valid identity type.")
        if SAMLMetadataModel.objects.filter(
            deleted=False, organization=organization
        ).exists():
            return self._gm.bad_request(
                "Maximum supported identity providers reached. Please edit or delete an existing IdP."
            )
        if (
            "meta" not in data
            and SAMLMetadataModel.all_objects.filter(
                deleted=True, organization=organization
            ).exists()
        ):
            return self._gm.bad_request("Please select a XML file.")
        # relay_state is unique and no longer read for login (each attempt
        # gets its own relay key), so the server assigns an opaque value
        # rather than the empty default every upload would otherwise share.
        relay_state = f"idp-{secrets.token_hex(16)}"
        with transaction.atomic():
            # organization is one-to-one, so a deleted IdP still holds the
            # organization's row: reuse it, keeping its generation rising.
            deleted_row = (
                SAMLMetadataModel.all_objects.select_for_update()
                .filter(organization=organization, deleted=True)
                .first()
            )
            if deleted_row is None:
                SAMLMetadataModel.objects.create(
                    organization=organization, relay_state=relay_state, **data
                )
            else:
                for field, value in data.items():
                    setattr(deleted_row, field, value)
                deleted_row.deleted = False
                deleted_row.deleted_at = None
                deleted_row.relay_state = relay_state
                deleted_row.security_generation += 1
                deleted_row.save()
        return self._gm.success_response("Success")

    @swagger_auto_schema(
        responses={
            200: SAMLStringResponseSerializer,
            400: SAMLErrorResponseSerializer,
            500: SAMLErrorResponseSerializer,
        }
    )
    def destroy(self, request, *args, **kwargs):
        obj = self.get_object()
        # Allow deleting an existing SAML IdP even after Security Pack is
        # detached so organizations can clean up and revoke IdP tokens;
        # create, update, and SAML login remain gated on Security Pack.
        with transaction.atomic():
            obj = self.get_queryset().select_for_update().get(id=obj.id)
            obj.deleted = True
            obj.deleted_at = timezone.now()
            obj.security_generation += 1
            obj.save(update_fields=["deleted", "deleted_at", "security_generation"])
            self._revoke_idp_tokens(obj)
        security_logger.info(
            "saml_config_changed",
            actor_id=str(request.user.id),
            org_id=str(obj.organization_id),
            row_id=str(obj.id),
            changed_fields=["deleted"],
            generation=obj.security_generation,
        )
        return self._gm.success_response("Success")

    @swagger_auto_schema(
        request_body=no_body,
        manual_parameters=SAML_IDP_UPLOAD_FORM_PARAMETERS,
        runtime_request_validation=True,
        responses={
            200: SAMLStringResponseSerializer,
            400: SAMLErrorResponseSerializer,
            500: SAMLErrorResponseSerializer,
        },
    )
    def update(self, request, *args, **kwargs):
        original = self.get_object()
        _require_saml_sso_entitlement(original.organization_id)
        data, error = self._request_data(request)
        if data is None:
            return self._gm.bad_request(error)
        with transaction.atomic():
            row = self.get_queryset().select_for_update().get(id=original.id)
            if (
                "identity_type" in data
                and row.identity_type != data["identity_type"]
                and "meta" not in data
            ):
                return self._gm.bad_request("Please select a XML file.")
            # A concurrent edit may have committed since get_object(). Both
            # validation and the security-generation decision use the locked row.
            # The optional name has historically been stored as either NULL or "".
            current = {field: getattr(row, field) for field in data}
            if "name" in current:
                current["name"] = current["name"] or ""
            changed_fields = [
                field for field, value in data.items() if current[field] != value
            ]
            if changed_fields:
                for field in changed_fields:
                    setattr(row, field, data[field])
                row.security_generation += 1
                row.save(update_fields=[*changed_fields, "security_generation"])
                self._revoke_idp_tokens(row)
        if changed_fields:
            security_logger.info(
                "saml_config_changed",
                actor_id=str(request.user.id),
                org_id=str(original.organization_id),
                row_id=str(original.id),
                changed_fields=changed_fields,
                generation=row.security_generation,
            )
        return self._gm.success_response("Success")


import urllib.parse  # noqa: E402

from saml2_auth.google_oauth import (  # noqa: E402
    UnverifiedEmailError,
    verify_google_id_token,
)
from saml2_auth.microsoft_oauth import (  # noqa: E402
    PERSONAL_ACCOUNTS_TENANT_ID,
    email_domain_owner_verified,
    verify_microsoft_id_token,
)


class Auth0LoginView(APIView):
    _gm = GeneralMethods()
    permission_classes = (AllowAny,)
    authentication_classes = []

    @validated_request(
        query_serializer=SAMLAuthLoginQuerySerializer,
        responses={
            200: SAMLUrlResponseSerializer,
            400: SAMLErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def get(self, request, *args, **kwargs):
        provider = request.validated_query_data.get("provider", None)
        if not provider:
            return self._gm.bad_request("Provider is required")

        onboarding_token = request.validated_query_data.get("onboarding_token") or ""
        select_account = bool(request.validated_query_data.get("select_account"))

        # Marketplace sign-up runs through resolve_sso_user, which the
        # Microsoft callback does not use, so it would build a second free
        # organization and strand the paid one.
        if onboarding_token and provider == "microsoft":
            return self._gm.bad_request(
                "Marketplace sign-up supports Google and GitHub sign-in"
            )

        if provider == "google":
            authorize_url = f"https://{AUTH0_DOMAIN}/auth"
            params = {
                "response_type": "code",
                "client_id": AUTH0_CLIENT_ID,
                "redirect_uri": AUTH0_CALLBACK_URL,
                "scope": "openid profile email",
            }
            if select_account:
                params["prompt"] = "select_account"
        elif provider == "github":
            authorize_url = f"{GITHUB_OAUTH_URL}/authorize"
            params = {
                "client_id": GITHUB_CLIENT_ID,
                "redirect_uri": GITHUB_CALLBACK_URL,
                "scope": "user:email",  # adjust scopes as needed
            }
        elif provider == "microsoft":
            authorize_url = f"{MICROSOFT_OAUTH_URL}/authorize"
            params = {
                "client_id": MICROSOFT_CLIENT_ID,
                "redirect_uri": MICROSOFT_CALLBACK_URL,
                "response_type": "code",
                "scope": "openid profile email User.Read",
            }
        else:
            return self._gm.bad_request("Not Implemented")

        # The state ties the callback to this browser. A Marketplace
        # customer's onboarding token is kept with it on the server, so they
        # still land in the organization the procurement account created.
        login = begin_oauth_login(request, provider, onboarding_token)
        params["state"] = login.state
        if provider == "microsoft":
            params["nonce"] = login.nonce
        auth_url = f"{authorize_url}?" + urllib.parse.urlencode(params)
        logger.info("oauth_redirect_started", provider=provider)
        response = self._gm.success_response({"url": auth_url})
        login.set_cookie(response)
        return response


def resolve_sso_user(
    user_email, name, onboarding_token, mode, *, email_verified: bool = False
):
    """Find or create the user behind a verified SSO identity.

    Shared by the OAuth callbacks so the Marketplace rules hold whichever
    provider the customer picks: an onboarding token makes them the owner of the
    organization their procurement account already created, and an account that
    exists already can never absorb a subscription, because it belongs to an
    organization with its own billing.

    ``email_verified``: the provider proved this exact address; only then may a
    new signup skip the launch waitlist through the domain allow-list.

    Returns (user, next_url, new_org).
    """
    # Sign-up stores lower-case emails, so match without regard to case. Two
    # live accounts that differ only by case are never resolved by picking one.
    # The non-ASCII check runs on the un-lowercased value, because lower()
    # maps some non-ASCII characters (KELVIN SIGN) to ASCII ones.
    user_email = (user_email or "").strip()
    user_model = match_sso_account(user_email)
    user_email = user_email.lower()

    if user_model is not None:
        if not user_model.is_active:
            raise OAuthDenied("account_inactive", OAUTH_ACCOUNT_INACTIVE_MESSAGE)

        if onboarding_token:
            raise OAuthDenied("account_exists", OAUTH_ACCOUNT_EXISTS_MESSAGE)

        properties = get_mixpanel_properties(user=user_model, mode=mode)
        track_mixpanel_event(MixpanelEvents.SSO_LOGIN.value, properties)
        return user_model, default_next_url, "false"
    else:
        if onboarding_token:
            user_model = marketplace_signup(onboarding_token, user_email, name)
            properties = get_mixpanel_properties(user=user_model, mode=mode)
            track_mixpanel_event(MixpanelEvents.SSO_SIGNUP.value, properties)
        else:
            # first_signup emits its own product-analytics event.
            data = {"full_name": name, "email": user_email}
            user_model = first_signup(
                data, mode=mode, self_serve=True, email_verified=email_verified
            )
        return user_model, get_started_url, "true"


def _github_user_id(github_user: object) -> str | None:
    """Extract the stable numeric GitHub user id from /user, or None if invalid."""
    if not isinstance(github_user, dict):
        return None
    raw_id = github_user.get("id")
    if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
        return None
    return str(raw_id)


def _github_email_verified(user_email: str, headers: dict[str, str]) -> bool:
    """True only if GitHub's /user/emails lists this address as verified; fails closed."""
    try:
        response = requests.get(
            f"{GITHUB_API_ENDPOINT}/user/emails", headers=headers, timeout=10
        )
        if response.status_code != 200:
            return False
        emails = response.json()
    except Exception:  # noqa: BLE001 - GitHub API boundary; fail closed
        logger.warning("github_email_verification_unavailable")
        return False
    if not isinstance(emails, list):
        return False
    wanted = user_email.lower()
    return any(
        isinstance(entry, dict)
        and entry.get("verified") is True
        and isinstance(entry.get("email"), str)
        and entry["email"].lower() == wanted
        for entry in emails
    )


class Auth0CallbackView(APIView):
    permission_classes = (AllowAny,)
    authentication_classes = []
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=GoogleOAuthCallbackQuerySerializer,
        responses=SAML_REDIRECT_RESPONSES,
    )
    def get(self, request, *args, **kwargs):
        # The step the callback is on. An unexpected exception is logged with
        # this step and its class, never with its own text.
        fault_reason = "callback_failed"
        # Set once the state check passes; a refusal after that returns a
        # Marketplace sign-up to its onboarding.
        login = None
        try:
            new_org = "false"
            query = request.validated_query_data
            if query.get("error") or not query.get("code"):
                # Exactly the callbacks that end without a code exchange: every
                # branch below this guard raises before the token request. The
                # login is read only so a Marketplace sign-up can return to its
                # onboarding; the one-time state is used up here and nowhere
                # else on these paths.
                login = _ended_oauth_login(request, "google")
            # An authorize error ends the sign-in before any code is exchanged,
            # even when a code came with it. A user who cancels Google's
            # consent screen comes back with error=access_denied (RFC 6749
            # section 4.1.2.1). Only known literals are compared; the value is
            # never logged.
            error = query.get("error")
            if error == "access_denied":
                raise OAuthDenied("authorization_cancelled", OAUTH_CANCELLED_MESSAGE)
            if error in OAUTH_INCOMPLETE_ERROR_CODES:
                raise OAuthDenied("authorization_incomplete", OAUTH_INCOMPLETE_MESSAGE)
            if error:
                # Any other authorize error is a provider or configuration
                # fault, so it stays an error. Only a known RFC code is
                # logged; anything else is logged as "other".
                raise OAuthStageFailed(
                    "oauth_authorize_failed",
                    error_code=(
                        error if error in OAUTH_AUTHORIZE_ERROR_CODES else "other"
                    ),
                )
            code = query.get("code")
            if not code:
                raise OAuthDenied("code_missing")
            logger.info("oauth_callback_received", provider="auth0")

            # Only a sign-in this browser started may exchange its code.
            fault_reason = "state_check_failed"
            try:
                login = consume_oauth_login(request, "google", query.get("state"))
            except OAuthStateRefused as exc:
                # The state store logs the specific refusal at info.
                if exc.reason in OAUTH_STATE_RESTART_REASONS:
                    raise OAuthDenied(
                        exc.reason, OAUTH_SIGN_IN_UNAVAILABLE_MESSAGE
                    ) from None
                raise OAuthStageFailed(
                    "oauth_callback_failed", reason="state_refused"
                ) from None

            fault_reason = "token_exchange_failed"
            # Exchange code for access token
            token_url = f"https://{AUTH0_DOMAIN}/token"
            token_payload = {
                "grant_type": "authorization_code",
                "client_id": AUTH0_CLIENT_ID,
                "client_secret": AUTH0_CLIENT_SECRET,
                "code": code,
                "audience": AUTH0_CLIENT_ID,
                "redirect_uri": AUTH0_CALLBACK_URL,
            }

            response = requests.post(token_url, json=token_payload, timeout=10)
            logger.info(
                "oauth_token_exchange_completed",
                provider="auth0",
                status_code=response.status_code,
            )

            if response.status_code != 200:
                if _code_refused(response):
                    raise OAuthDenied("code_rejected", OAUTH_CODE_REJECTED_MESSAGE)
                raise OAuthStageFailed(
                    "oauth_token_exchange_failed", status_code=response.status_code
                )
            tokens = response.json()
            id_token = tokens.get("id_token")

            if id_token:
                fault_reason = "identity_verification_failed"
                access_token = tokens.get("access_token")
                try:
                    decoded = verify_google_id_token(
                        id_token, AUTH0_CLIENT_ID, access_token
                    )
                except UnverifiedEmailError:
                    # Still refused; only the log level and reason differ.
                    raise OAuthDenied("email_unverified") from None
                except jwt.InvalidTokenError as exc:
                    # The token came straight from Google's token endpoint, so
                    # a refusal here is a key, clock or configuration fault.
                    raise OAuthStageFailed(
                        "oauth_identity_rejected", error_class=type(exc).__name__
                    ) from None
                logger.info("oauth_identity_decoded", provider="auth0")

                user_email = decoded.get("email")
                onboarding_token = login.onboarding_token

                name = decoded.get("name")
                if not name:
                    fault_reason = "profile_exchange_failed"
                    name = _google_profile_name(access_token)
                if not name:
                    # The identity is already verified; a display name is only
                    # cosmetic, so its absence never blocks sign-in.
                    name = _name_from_email(user_email)

                fault_reason = "account_resolution_failed"
                user_model, next_url, new_org = resolve_sso_user(
                    user_email,
                    name,
                    onboarding_token,
                    MixpanelModes.GOOGLE.value,
                    email_verified=True,
                )

                fault_reason = "session_issue_failed"
                if user_model.has_2fa_enabled:
                    login_next_url = request.session.pop("login_next_url", None)
                    return _sso_two_factor_redirect(
                        user_model,
                        next_path=login_next_url,
                        auth="google",
                    )
                access_token_encrypted = _issue_oauth_access_token(
                    user_model, auth_origin=OAUTH_GOOGLE_ORIGIN
                )

                return _oauth_handoff_redirect(
                    request,
                    next_url=next_url,
                    access_token=str(access_token_encrypted),
                    new_org=new_org,
                    redeems_code=login.redeems_code,
                )

            # A 200 from the token endpoint without an ID token used to end
            # here with no log line at all.
            logger.error("oauth_id_token_missing", provider="auth0")
            return _oauth_error_redirect(
                OAUTH_FAILED_MESSAGE, reason_code="oauth_callback_failed", login=login
            )
        except WorkEmailRequired:
            return _work_email_required_redirect("auth0")
        except EmailDomainBlocked:
            return _email_domain_blocked_redirect("auth0")
        except OAuthDenied as exc:
            return _oauth_denied_redirect("auth0", exc, login)
        except OAuthStageFailed as exc:
            logger.error(exc.event, provider="auth0", **exc.fields)
            return _oauth_error_redirect(
                OAUTH_FAILED_MESSAGE, reason_code="oauth_callback_failed", login=login
            )
        except Exception as exc:  # noqa: BLE001 - fixed redirect, no exception text
            # Provider and account exceptions can carry private data, so only
            # the step and the exception class are logged.
            logger.error(
                "oauth_callback_failed",
                provider="auth0",
                reason=fault_reason,
                error_class=type(exc).__name__,
            )
            return _oauth_error_redirect(
                OAUTH_FAILED_MESSAGE, reason_code="oauth_callback_failed", login=login
            )


class GithubCallbackView(APIView):
    _gm = GeneralMethods()
    permission_classes = (AllowAny,)
    authentication_classes = []

    @validated_request(
        query_serializer=SAMLOAuthCallbackQuerySerializer,
        responses=SAML_REDIRECT_RESPONSES,
    )
    def get(self, request, *args, **kwargs):
        # Set once the state check passes; a refusal after that returns a
        # Marketplace sign-up to its onboarding.
        login = None
        try:
            new_org = "false"
            query = request.validated_query_data
            error = query.get("error")
            code = query.get("code")
            if error or not code:
                # Any provider error (even alongside a code) or missing code
                # ends this sign-in.
                login = _ended_oauth_login(request, "github")
                if error:
                    logger.warning(
                        "oauth_callback_denied",
                        provider="github",
                        reason="authorization_error",
                    )
                    raise Exception("OAuth callback returned an error.")
                logger.error("No code provided in callback.")
                # return self._gm.error_response("Authorization code not provided.", status=400)
                raise Exception("Authorization code not provided.")

            logger.info("oauth_callback_received", provider="github")

            # Only a sign-in this browser started may exchange its code.
            login = consume_oauth_login(
                request, "github", request.validated_query_data.get("state")
            )

            token_url = f"{GITHUB_OAUTH_URL}/access_token"
            token_payload = {
                "client_id": GITHUB_CLIENT_ID,
                "client_secret": GITHUB_CLIENT_SECRET,
                "code": code,
                "redirect_uri": GITHUB_CALLBACK_URL,
            }
            headers = {
                "Accept": "application/json",  # Ask GitHub to return JSON
            }

            token_response = requests.post(
                token_url, data=token_payload, headers=headers, timeout=10
            )
            if token_response.status_code != 200:
                # return self._gm.bad_request("Failed to retrieve access token.", status=token_response.status_code)
                raise Exception("Failed to retrieve access token.")

            token_json = token_response.json()
            access_token = token_json.get("access_token")
            if not access_token:
                # return self._gm.bad_request("Access token not found.", status=400)
                raise Exception("Access token not found.")

            user_api_url = f"{GITHUB_API_ENDPOINT}/user"
            user_headers = {
                "Authorization": f"token {access_token}",
                "Accept": "application/json",
            }
            user_response = requests.get(user_api_url, headers=user_headers, timeout=10)
            if user_response.status_code != 200:
                # return self._gm.bad_request("Failed to retrieve user info.", status=user_response.status_code)
                raise Exception("Failed to retrieve user info.")
            # logger.info(f"")

            github_user = user_response.json()
            github_user_id = _github_user_id(github_user)
            if github_user_id is None:
                logger.error("GitHub did not provide a valid numeric user id.")
                raise Exception("GitHub user id not available.")

            link = (
                GitHubIdentityLink.objects.select_related("user")
                .filter(github_user_id=github_user_id)
                .first()
            )
            if link is not None:
                # A linked GitHub user id always signs in as its user,
                # regardless of later email changes on GitHub.
                user_model = link.user
                if not user_model.is_active:
                    raise OAuthDenied(
                        "account_inactive", OAUTH_ACCOUNT_INACTIVE_MESSAGE
                    )
                if login.onboarding_token:
                    raise OAuthDenied("account_exists", OAUTH_ACCOUNT_EXISTS_MESSAGE)
                next_url = default_next_url
                properties = get_mixpanel_properties(
                    user=user_model, mode=MixpanelModes.GITHUB.value
                )
                track_mixpanel_event(MixpanelEvents.SSO_LOGIN.value, properties)
            else:
                # Always read the verified primary email from /user/emails rather
                # than trusting the profile email field on /user.
                emails_api_url = f"{GITHUB_API_ENDPOINT}/user/emails"
                emails_response = requests.get(
                    emails_api_url, headers=user_headers, timeout=10
                )
                user_email = None
                email_verified = False
                if emails_response.status_code == 200:
                    emails = emails_response.json()
                    if isinstance(emails, list):
                        primary_emails = [
                            e["email"].strip()
                            for e in emails
                            if isinstance(e, dict)
                            and e.get("primary") is True
                            and e.get("verified") is True
                            and isinstance(e.get("email"), str)
                            and e["email"].strip()
                        ]
                        if primary_emails:
                            user_email = primary_emails[0]
                            email_verified = True

                # Process the user data: create or update a local user
                if not user_email:
                    logger.error(
                        "GitHub did not provide a verified primary email address."
                    )
                    raise Exception("Verified primary email address not available.")

                name = github_user.get("name")
                if not name:
                    name = github_user.get("login")

                # A public profile email is unproven; only the waitlist needs the check.
                if not email_verified and waitlist_active():
                    email_verified = _github_email_verified(user_email, user_headers)

                with transaction.atomic():
                    user_model, next_url, new_org = resolve_sso_user(
                        user_email,
                        name,
                        login.onboarding_token,
                        MixpanelModes.GITHUB.value,
                        email_verified=email_verified,
                    )
                    existing_for_user = GitHubIdentityLink.objects.filter(
                        user=user_model
                    ).first()
                    if (
                        existing_for_user is not None
                        and existing_for_user.github_user_id != github_user_id
                    ):
                        raise Exception(
                            "Account is already linked to another GitHub user."
                        )
                    link, created = GitHubIdentityLink.objects.get_or_create(
                        github_user_id=github_user_id,
                        defaults={"user": user_model},
                    )
                    if link.user_id != user_model.id:
                        raise Exception("GitHub account is linked to another user.")
                if created:
                    logger.info(
                        "oauth_identity_linked",
                        provider="github",
                        reason="signup" if new_org == "true" else "verified_email",
                    )

            if user_model.has_2fa_enabled:
                login_next_url = request.session.pop("login_next_url", None)
                return _sso_two_factor_redirect(
                    user_model,
                    next_path=login_next_url,
                    auth="github",
                )

            access_token_encrypted = _issue_oauth_access_token(
                user_model, auth_origin=OAUTH_GITHUB_ORIGIN
            )

            return _oauth_handoff_redirect(
                request,
                next_url=next_url,
                access_token=str(access_token_encrypted),
                new_org=new_org,
                redeems_code=login.redeems_code,
            )

        except WorkEmailRequired:
            return _work_email_required_redirect("github")
        except EmailDomainBlocked:
            return _email_domain_blocked_redirect("github")
        except OAuthDenied as exc:
            # Raised by resolve_sso_user, which GitHub shares with Google.
            return _oauth_denied_redirect("github", exc, login)
        except Exception as exc:
            logger.error(
                "oauth_callback_failed",
                provider="github",
                error_class=type(exc).__name__,
            )
            # The login page gets the refusal text without a reason code; a
            # Marketplace sign-up goes back to its onboarding.
            return _oauth_error_redirect(OAUTH_FAILED_MESSAGE, login=login)


MICROSOFT_SIGNIN_REFUSED_MESSAGE = (
    "This Microsoft account can't be used to sign in here. "
    "Sign in another way, or ask your administrator."
)


def _microsoft_refused_redirect(reason):
    # reason is a fixed code; the address and the token's ids stay out of logs.
    logger.info("oauth_signin_refused", provider="microsoft", reason=reason)
    encoded = urlsafe_base64_encode(MICROSOFT_SIGNIN_REFUSED_MESSAGE.encode())
    return HttpResponseRedirect(f"{default_error_next_url}&reason={encoded}")


class MicrosoftGraphUnavailable(Exception):
    """A Graph read needed for the decision failed. Nothing is proven, and the
    user gets the generic error, not the refusal, since a retry may work."""


def _microsoft_graph_get(url, access_token):
    return requests.get(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        },
        timeout=10,
    )


class _MicrosoftProfile:
    """Graph /me, read at most once and only when no proven ID-token address
    matches an account or the token lacks a field."""

    def __init__(self, access_token):
        self._access_token = access_token
        self._profile = None

    def get(self):
        if self._profile is None:
            try:
                response = _microsoft_graph_get(
                    f"{MICROSOFT_GRAPH_API}/me", self._access_token
                )
            except requests.RequestException as error:
                logger.error(
                    "oauth_profile_exchange_failed",
                    provider="microsoft",
                    status_code=None,
                )
                raise MicrosoftGraphUnavailable(
                    "Failed to retrieve user information."
                ) from error
            if response.status_code != 200:
                logger.error(
                    "oauth_profile_exchange_failed",
                    provider="microsoft",
                    status_code=response.status_code,
                )
                raise MicrosoftGraphUnavailable("Failed to retrieve user information.")
            self._profile = response.json()
            logger.info("oauth_profile_loaded", provider="microsoft")
        return self._profile


def _microsoft_addresses(claims, profile):
    """Candidate addresses in order, each with where it came from.

    The token's own claims come first; Graph /me is read only when the caller
    asks for more. None of these is proof of ownership on its own; see
    _microsoft_domain_proven.
    """
    for claim in ("email", "preferred_username"):
        value = claims.get(claim)
        if isinstance(value, str) and "@" in value.strip():
            yield value.strip(), claim
    me = profile.get()
    for field in ("mail", "userPrincipalName"):
        value = me.get(field)
        if isinstance(value, str) and "@" in value.strip():
            yield value.strip(), "graph"


def _microsoft_email(claims, profile, domains):
    """The address to match or create an account with, and the active user it
    matches.

    Each candidate is proven (_microsoft_domain_proven) before any account is
    looked up by it, so an unproven address never changes which address is
    used or whether the sign-in is refused. The first proven candidate that
    matches an active user is used, so a work account whose sign-in name
    differs from its mail still finds its account. With no active match, a
    proven candidate that belongs to an inactive account refuses the sign-in
    (a new account is never made beside it). Otherwise the first proven
    candidate is used for sign-up. With no proven candidate, the address is
    None and no account has been looked up.
    """
    first = (None, None)
    inactive = False
    seen = set()
    for email, source in _microsoft_addresses(claims, profile):
        # The first source of an address carries every proof a later one could.
        if email.lower() in seen:
            continue
        seen.add(email.lower())
        if not _microsoft_domain_proven(claims, email, source, domains):
            continue
        # Case folding is ASCII only: a non-ASCII candidate is never matched
        # or used for sign-up, and the next candidate is tried.
        if not email.isascii():
            continue
        # Live accounts differing only by case: never pick one.
        user = match_sso_account(email)
        if user is not None and user.is_active:
            return email, user
        if user is not None:
            inactive = True
        if first[0] is None:
            first = (email, None)
    if not seen:
        raise Exception("Email not found in Microsoft account.")
    if inactive:
        raise Exception("User is no longer active.")
    return first


def _microsoft_name(claims, profile):
    name = claims.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    me = profile.get()
    name = me.get("displayName")
    if not name:
        name = (me.get("givenName") or "") + " " + (me.get("surname") or "")
        name = name.strip()
    return name


def _microsoft_verified_domains(access_token):
    """Domain names the signed-in directory has verified, lowercased.

    Read with the delegated User.Read token from the sign-in.
    Any failed or malformed read raises MicrosoftGraphUnavailable, so nothing
    is proven.
    """
    try:
        response = _microsoft_graph_get(
            f"{MICROSOFT_GRAPH_API}/organization?$select=verifiedDomains",
            access_token,
        )
        if response.status_code != 200:
            logger.info(
                "oauth_directory_domains_unavailable",
                provider="microsoft",
                status_code=response.status_code,
            )
            raise MicrosoftGraphUnavailable("Directory domains unavailable.")
        names = set()
        for organization in response.json().get("value") or []:
            for domain in organization.get("verifiedDomains") or []:
                name = domain.get("name")
                if isinstance(name, str) and name.strip():
                    names.add(name.strip().lower())
        return names
    except (requests.RequestException, ValueError, AttributeError, TypeError) as error:
        logger.info(
            "oauth_directory_domains_unavailable",
            provider="microsoft",
            status_code=None,
        )
        raise MicrosoftGraphUnavailable("Directory domains unavailable.") from error


class _MicrosoftDirectoryDomains:
    """The directory's verified domains, read at most once per sign-in and
    only when a candidate needs them."""

    def __init__(self, access_token):
        self._access_token = access_token
        self._names = None

    def get(self):
        if self._names is None:
            self._names = _microsoft_verified_domains(self._access_token)
        return self._names


def _microsoft_domain_proven(claims, email, source, domains):
    """Whether the signed-in directory has shown it owns the email's domain.

    Any directory admin can set a profile address they do not own, so an
    address may match or create an account only with one of these proofs:
    the xms_edov claim for the token's email claim; the domain in the
    directory's verified domains; or, for a personal Microsoft account, the
    address being the account's sign-in address, which Microsoft verifies.
    """
    domain = email.rsplit("@", 1)[-1].strip().lower() if "@" in email else ""
    if not domain:
        return False
    if claims["tid"].lower() == PERSONAL_ACCOUNTS_TENANT_ID:
        sign_in = claims.get("preferred_username")
        return isinstance(sign_in, str) and sign_in.strip().lower() == email.lower()
    if source == "email" and email_domain_owner_verified(claims):
        return True
    return domain in domains.get()


class MicrosoftCallbackView(APIView):
    _gm = GeneralMethods()
    permission_classes = (AllowAny,)
    authentication_classes = []

    @validated_request(
        query_serializer=SAMLOAuthCallbackQuerySerializer,
        responses=SAML_REDIRECT_RESPONSES,
    )
    def get(self, request, *args, **kwargs):
        try:
            new_org = "false"
            query = request.validated_query_data
            error = query.get("error")
            code = query.get("code")
            if error or not code:
                _ended_oauth_login(request, "microsoft")
                if error:
                    logger.warning(
                        "oauth_callback_denied",
                        provider="microsoft",
                        reason="authorization_error",
                    )
                    raise Exception("OAuth callback returned an error.")
                logger.error("No code provided in callback.")
                raise Exception("Authorization code not provided.")

            logger.info("oauth_callback_received", provider="microsoft")

            # Only a sign-in this browser started may exchange its code.
            login = consume_oauth_login(
                request, "microsoft", request.validated_query_data.get("state")
            )

            # Exchange code for access token
            token_url = f"{MICROSOFT_OAUTH_URL}/token"
            token_payload = {
                "client_id": MICROSOFT_CLIENT_ID,
                "client_secret": MICROSOFT_CLIENT_SECRET,
                "code": code,
                "redirect_uri": MICROSOFT_CALLBACK_URL,
                "grant_type": "authorization_code",
            }
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
            }

            token_response = requests.post(
                token_url, data=token_payload, headers=headers, timeout=10
            )
            if token_response.status_code != 200:
                logger.error(
                    "oauth_token_exchange_failed",
                    provider="microsoft",
                    status_code=token_response.status_code,
                )
                raise Exception("Failed to retrieve access token.")

            token_json = token_response.json()
            access_token = token_json.get("access_token")
            if not access_token:
                raise Exception("Access token not found.")

            # The account is the (tid, oid) pair from a verified ID token. A
            # profile address is not proof of identity: any directory admin can
            # set it. The token must also carry this sign-in's nonce.
            claims = verify_microsoft_id_token(
                token_json.get("id_token"),
                MICROSOFT_CLIENT_ID,
                expected_nonce=login.nonce,
            )
            tenant_id = claims["tid"].lower()
            object_id = claims["oid"].lower()
            logger.info("oauth_identity_decoded", provider="microsoft")

            link = (
                MicrosoftIdentityLink.objects.select_related("user")
                .filter(tenant_id=tenant_id, object_id=object_id)
                .first()
            )
            if link is not None:
                # A linked account signs in as its user, whatever its email is
                # now.
                user_model = link.user
                if not user_model.is_active:
                    raise Exception("User is no longer active.")
                next_url = default_next_url

                properties = get_mixpanel_properties(
                    user=user_model, mode=MixpanelModes.MICROSOFT.value
                )
                track_mixpanel_event(MixpanelEvents.SSO_LOGIN.value, properties)
            else:
                profile = _MicrosoftProfile(access_token)
                domains = _MicrosoftDirectoryDomains(access_token)
                # Only proven addresses are matched to accounts.
                user_email, user_model = _microsoft_email(claims, profile, domains)
                if not user_email:
                    return _microsoft_refused_redirect("unproven_domain")

                if user_model is not None:
                    if not user_model.is_active:
                        raise Exception("User is no longer active.")
                    link, _ = MicrosoftIdentityLink.objects.get_or_create(
                        tenant_id=tenant_id,
                        object_id=object_id,
                        defaults={"user": user_model},
                    )
                    if link.user_id != user_model.id:
                        raise Exception("Microsoft account is linked to another user.")
                    logger.info(
                        "oauth_identity_linked",
                        provider="microsoft",
                        reason="domain_proven",
                    )
                    next_url = default_next_url

                    properties = get_mixpanel_properties(
                        user=user_model, mode=MixpanelModes.MICROSOFT.value
                    )
                    track_mixpanel_event(MixpanelEvents.SSO_LOGIN.value, properties)
                else:
                    if User.objects.filter(email__iexact=user_email).exists():
                        raise Exception("User is no longer active.")
                    new_org = "true"
                    data = {
                        "full_name": _microsoft_name(claims, profile),
                        "email": user_email,
                    }
                    # The account and its link commit together.
                    with transaction.atomic():
                        # _microsoft_email returns proven addresses only.
                        user_model = first_signup(
                            data,
                            mode=MixpanelModes.MICROSOFT.value,
                            self_serve=True,
                            email_verified=True,
                        )
                        MicrosoftIdentityLink.objects.create(
                            user=user_model,
                            tenant_id=tenant_id,
                            object_id=object_id,
                        )
                    logger.info(
                        "oauth_identity_linked",
                        provider="microsoft",
                        reason="signup",
                    )
                    next_url = get_started_url

            if user_model.has_2fa_enabled:
                login_next_url = request.session.pop("login_next_url", None)
                return _sso_two_factor_redirect(
                    user_model,
                    next_path=login_next_url,
                    auth="microsoft",
                )

            access_token_encrypted = _issue_oauth_access_token(
                user_model, auth_origin=OAUTH_MICROSOFT_ORIGIN
            )

            return _oauth_handoff_redirect(
                request,
                next_url=next_url,
                access_token=str(access_token_encrypted),
                new_org=new_org,
                redeems_code=login.redeems_code,
            )

        except WorkEmailRequired:
            return _work_email_required_redirect("microsoft")
        except EmailDomainBlocked:
            return _email_domain_blocked_redirect("microsoft")
        except OAuthDenied as exc:
            return _oauth_denied_redirect("microsoft", exc)
        except Exception as exc:
            logger.error(
                "oauth_callback_failed",
                provider="microsoft",
                error_class=type(exc).__name__,
            )
            encoded = urlsafe_base64_encode(b"Unable to process OAuth callback")
            redirect_url = f"{default_error_next_url}&reason={encoded}"
            return HttpResponseRedirect(redirect_url)
