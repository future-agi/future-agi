import base64
import binascii
import functools
import hashlib
import hmac
import re
import secrets
import traceback
from urllib.parse import urlencode

import jwt
import requests
import structlog
from accounts.services.auth_cache import cache_access_token
from accounts.authentication import generate_encrypted_message
from accounts.gcp_marketplace_utils import process_signup as marketplace_signup
from accounts.models.auth_token import (
    AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES,
    AuthToken,
    AuthTokenType,
)
from accounts.models.user import User
from accounts.utils import WorkEmailRequired, first_signup, get_request_organization
from analytics.utils import (
    MixpanelEvents,
    MixpanelModes,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.http import HttpResponse, HttpResponseRedirect
from django.utils import timezone
from django.utils.http import urlsafe_base64_encode
from drf_yasg import openapi
from drf_yasg.utils import no_body, swagger_auto_schema
from rest_framework import viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.views import APIView
from saml2_auth.forms import IDPUploadForm
from saml2_auth.models import (
    MicrosoftIdentityLink,
    SamlLoginAttempt,
    SAMLMetadataModel,
    SamlResponseCandidate,
)
from saml2_auth.oauth_state import begin_oauth_login, consume_oauth_login
from saml2_auth.permissions import SAMLConfigPermission
from saml2_auth.serializers import (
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
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

from accounts.services.handoff_exchange import KIND_SAML, KIND_SSO, new_binder
from accounts.services.handoff_exchange import issue as issue_handoff_code
from accounts.views.handoff_exchange import set_binder_cookie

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


def _saml_denial_redirect(reason):
    security_logger.warning("saml_completion_denied", reason=reason)
    encoded = urlsafe_base64_encode(
        b"SAML is not enabled for your organization. Please contact your Administrator"
    )
    return HttpResponseRedirect(f"{default_error_next_url}&reason={encoded}")


OAUTH_DENIED_WORK_EMAIL = "work_email_required"


def _work_email_required_redirect(provider, exc):
    logger.info(
        "oauth_signup_rejected_personal_email",
        provider=provider,
        reason_code=OAUTH_DENIED_WORK_EMAIL,
        email_class="personal",
    )
    encoded = urlsafe_base64_encode(str(exc).encode())
    return HttpResponseRedirect(
        f"{default_error_next_url}&reason={encoded}"
        f"&reason_code={OAUTH_DENIED_WORK_EMAIL}"
    )


OAUTH_FAILED_MESSAGE = "Unable to process OAuth callback"
OAUTH_CANCELLED_MESSAGE = "Sign-in was cancelled. Please try again."
OAUTH_CODE_REJECTED_MESSAGE = (
    "This sign-in has expired or was already used. Please sign in again."
)
OAUTH_ACCOUNT_INACTIVE_MESSAGE = (
    "Your account is inactive. Please contact your administrator."
)
OAUTH_ACCOUNT_EXISTS_MESSAGE = "An account with this email already exists"


class OAuthDenied(Exception):
    """A sign-in refused because of the user's own action or account state.

    Logged at warning, not error: it is not a server fault. ``reason`` is a
    code-owned constant and ``message`` the text the login page shows; neither
    carries provider data, the email address or a token.
    """

    def __init__(self, reason, message=OAUTH_FAILED_MESSAGE):
        super().__init__(reason)
        self.reason = reason
        self.message = message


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


def _oauth_error_redirect(message, reason_code=None):
    encoded = urlsafe_base64_encode(message.encode())
    url = f"{default_error_next_url}&reason={encoded}"
    if reason_code:
        url += f"&reason_code={reason_code}"
    return HttpResponseRedirect(url)


def _oauth_denied_redirect(provider, exc):
    logger.warning("oauth_callback_denied", provider=provider, reason=exc.reason)
    return _oauth_error_redirect(exc.message, reason_code=exc.reason)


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
            if not settings.SAML_LOGIN_ENABLED:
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
            if not settings.SAML_LOGIN_ENABLED:
                raise SamlDenied("idp_unavailable")
            candidate = SamlResponseCandidate.objects.only("attempt_id").get(
                candidate_key=candidate_key
            )
            attempt_ref = SamlLoginAttempt.objects.only("id").get(
                id=candidate.attempt_id
            )
            cookie_name = f"fai_saml_b_{attempt_ref.id.hex[:16]}"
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
            token = issue_token(
                attempt_id=attempt.id,
                user=user,
                not_on_or_after=facts.not_on_or_after,
            )
            security_logger.info(
                "saml_login_succeeded",
                org_id=str(idp.organization_id),
                user_id=str(user.id),
            )
            # CR-07c: the redirect carries a one-time code, never the session.
            # This browser passed the SAML binder check above, so the code is
            # bound to it: a copy of the link cannot sign another browser in.
            handoff_binder = new_binder()
            code = issue_handoff_code(
                KIND_SAML, {"access": token, "refresh": None}, binder=handoff_binder
            )
            response = HttpResponseRedirect(
                f"{default_next_url}?{urlencode({'code': code, 'kind': KIND_SAML, 'next': attempt.next_path})}"
            )
            set_binder_cookie(response, code, handoff_binder)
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
            response.delete_cookie(cookie_name, path="/saml2_auth/")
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
            if not settings.SAML_LOGIN_ENABLED:
                raise SamlDenied("idp_unavailable")
            stale_cookie_names = stale_binder_cookies(request.COOKIES)
            work_email = request.validated_query_data.get("email", "")
            user = resolve_login_user(work_email)
            if user is None:
                raise SamlDenied("identity_missing")
            idp = resolve_login_idp(user)
            if idp is None:
                raise SamlDenied("idp_unavailable")
            cookie_names = [
                name
                for name in request.COOKIES
                if name.startswith("fai_saml_b_") and name not in stale_cookie_names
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
                f"fai_saml_b_{attempt.id.hex[:16]}",
                binder,
                max_age=settings.SAML_ATTEMPT_TTL_SECONDS,
                httponly=True,
                samesite="Lax",
                secure=settings.ENV_TYPE not in {"local", "test", "development"},
                path="/saml2_auth/",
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
            response.delete_cookie(name, path="/saml2_auth/")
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


class IDPUploadViews(viewsets.ModelViewSet):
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
            data["identity_type"] = int(data["identity_type"])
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
        """Revoke every live SAML credential issued through this IdP."""

        AuthToken.no_workspace_objects.filter(origin_idp=idp, is_active=True).update(
            is_active=False
        )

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
        data, error = self._request_data(request)
        organization = get_request_organization(request)
        if data is None or organization is None:
            return self._gm.bad_request(error or "Please select a XML file.")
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

from jwt.exceptions import MissingRequiredClaimError  # noqa: E402

from accounts.services.step_up import complete_sso as complete_sso_step_up  # noqa: E402
from accounts.services.step_up import SSO_BINDING_COOKIE as SSO_STEP_UP_BINDING_COOKIE  # noqa: E402
from accounts.services.step_up import is_sso_state as is_sso_step_up_state  # noqa: E402
from saml2_auth.google_oauth import (  # noqa: E402
    UnverifiedEmailError,
    verify_google_id_token,
)
from saml2_auth.microsoft_oauth import (  # noqa: E402
    PERSONAL_ACCOUNTS_TENANT_ID,
    email_domain_owner_verified,
    verify_microsoft_id_token,
)


def _verified_google_id_token(id_token, access_token=None):
    """Claims of an ID token Google signed for our client, or raise.

    saml2_auth.google_oauth checks the RS256 signature against Google's keys,
    the audience, both issuer spellings Google documents, the access-token hash
    and the required claims. Two rules are added here: the token must carry
    ``iat``, and ``email_verified`` must be the boolean true, since the account
    is looked up by email.
    """
    claims = verify_google_id_token(id_token, AUTH0_CLIENT_ID, access_token)
    if "iat" not in claims:
        raise MissingRequiredClaimError("iat")
    if claims.get("email_verified") is not True:
        raise PermissionDenied("Google has not verified this email address.")
    return claims


# Every OAuth sign-in is bound to the browser that started it. The start sets a
# random nonce in a short-lived HttpOnly cookie and sends the same nonce as the
# provider's `state`; the callback issues the one-time code only when the state
# it is handed carries the nonce this browser holds. A Marketplace sign-up
# carries its onboarding state after the nonce: "<nonce>.gcp_onboarding:<token>".
#
# Over HTTPS the cookie is named with the __Host- prefix, so the browser keeps
# it only when it is Secure, host-only (no Domain) and Path=/: a sibling
# subdomain cannot plant or overwrite the nonce. Local http development sends
# the cookie without Secure, and browsers drop a __Host- cookie that is not
# Secure, so there it keeps the plain name.
#
# The callback reads the binding from the raw Cookie header by its exact name.
# request.COOKIES strips Unicode whitespace from cookie names (str.strip), so a
# sibling subdomain could plant "\u2000__Host-..." for the parent domain, which
# the browser does not treat as __Host-, and have it read as this cookie.
OAUTH_STATE_COOKIE_PREFIX = "fai_oauth_state_"
OAUTH_STATE_HOST_PREFIX = "__Host-"
OAUTH_STATE_COOKIE_PATH = "/"
OAUTH_STATE_TTL_SECONDS = 600
_OAUTH_STATE_NONCE = re.compile(r"[A-Za-z0-9_-]{32,64}")
_INSECURE_COOKIE_ENVS = frozenset({"local", "test", "development"})


def _oauth_state_cookie_secure():
    return getattr(settings, "ENV_TYPE", "") not in _INSECURE_COOKIE_ENVS


def _oauth_state_cookie(provider):
    name = f"{OAUTH_STATE_COOKIE_PREFIX}{provider}"
    if _oauth_state_cookie_secure():
        return f"{OAUTH_STATE_HOST_PREFIX}{name}"
    return name


def _oauth_state_bindings(request, provider):
    """The values the Cookie header carries under the binding's exact name.

    Only the space and tab a browser puts around a name are ignored.
    """
    name = _oauth_state_cookie(provider)
    values = []
    for pair in request.META.get("HTTP_COOKIE", "").split(";"):
        key, sep, value = pair.partition("=")
        if sep and key.strip(" \t") == name:
            values.append(value.strip(" \t"))
    return values


def _new_oauth_state(onboarding_token=""):
    """A fresh (nonce, state) pair for one sign-in start."""
    nonce = secrets.token_urlsafe(32)
    if onboarding_token:
        return nonce, f"{nonce}.gcp_onboarding:{onboarding_token}"
    return nonce, nonce


def _oauth_state_payload(state):
    """What a bound state carries after its nonce (the Marketplace part), or ""."""
    if not isinstance(state, str):
        return ""
    return state.partition(".")[2]


def _oauth_state_refusal(request, provider):
    """Why the callback's state does not bind it to this browser, or None."""
    state = request.validated_query_data.get("state")
    nonce = state.partition(".")[0] if isinstance(state, str) else ""
    bindings = [
        binding
        for binding in _oauth_state_bindings(request, provider)
        if _OAUTH_STATE_NONCE.fullmatch(binding)
    ]
    if not _OAUTH_STATE_NONCE.fullmatch(nonce):
        return "state_missing"
    if not bindings:
        return "binding_missing"
    if not any(
        hmac.compare_digest(nonce.encode(), binding.encode()) for binding in bindings
    ):
        return "state_mismatch"
    return None


def _oauth_callback_error():
    encoded = urlsafe_base64_encode(b"Unable to process OAuth callback")
    return HttpResponseRedirect(f"{default_error_next_url}&reason={encoded}")


def _bound_to_starting_browser(provider):
    """Refuse a callback whose state the starting browser's cookie does not match.

    The check runs before the authorization code is exchanged, so a refused
    callback contacts no provider and issues nothing. The cookie is spent by
    the first callback that reaches the view, whatever the outcome.
    """

    def decorate(get):
        @functools.wraps(get)
        def wrapper(self, request, *args, **kwargs):
            state = request.validated_query_data.get("state")
            if provider == "google" and is_sso_step_up_state(state):
                # A step-up carries its own browser binding and issues no session.
                return get(self, request, *args, **kwargs)
            reason = _oauth_state_refusal(request, provider)
            if reason is None:
                response = get(self, request, *args, **kwargs)
            else:
                security_logger.warning(
                    "oauth_state_refused", provider=provider, reason=reason
                )
                response = _oauth_callback_error()
            response.delete_cookie(
                _oauth_state_cookie(provider),
                path=OAUTH_STATE_COOKIE_PATH,
                samesite="Lax",
            )
            return response

        return wrapper

    return decorate


class Auth0LoginView(APIView):
    _gm = GeneralMethods()
    permission_classes = (AllowAny,)
    authentication_classes = []

    def _bound_start(self, provider, auth_url, nonce):
        response = self._gm.success_response({"url": auth_url})
        response["Cache-Control"] = "no-store"
        response.set_cookie(
            _oauth_state_cookie(provider),
            nonce,
            max_age=OAUTH_STATE_TTL_SECONDS,
            path=OAUTH_STATE_COOKIE_PATH,
            secure=_oauth_state_cookie_secure(),
            httponly=True,
            samesite="Lax",
        )
        return response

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
        response["Cache-Control"] = "no-store"
        login.set_cookie(response)
        return response


def resolve_sso_user(user_email, name, onboarding_token, mode):
    """Find or create the user behind a verified SSO identity.

    Shared by the OAuth callbacks so the Marketplace rules hold whichever
    provider the customer picks: an onboarding token makes them the owner of the
    organization their procurement account already created, and an account that
    exists already can never absorb a subscription, because it belongs to an
    organization with its own billing.

    Returns (user, next_url, new_org).
    """
    try:
        user_model = User.objects.get(email=user_email)
        if not user_model.is_active:
            raise OAuthDenied("account_inactive", OAUTH_ACCOUNT_INACTIVE_MESSAGE)

        if onboarding_token:
            raise OAuthDenied("account_exists", OAUTH_ACCOUNT_EXISTS_MESSAGE)

        properties = get_mixpanel_properties(user=user_model, mode=mode)
        track_mixpanel_event(MixpanelEvents.SSO_LOGIN.value, properties)
        return user_model, default_next_url, "false"

    except User.DoesNotExist:
        if onboarding_token:
            user_model = marketplace_signup(onboarding_token, user_email, name)
            properties = get_mixpanel_properties(user=user_model, mode=mode)
            track_mixpanel_event(MixpanelEvents.SSO_SIGNUP.value, properties)
        else:
            # first_signup emits its own product-analytics event.
            data = {"full_name": name, "email": user_email}
            user_model = first_signup(data, mode=mode)
        return user_model, get_started_url, "true"


def _sso_handoff_query(access_token_encrypted, new_org):
    """CR-07b: the redirect carries a one-time code, never the session itself.

    The app redeems the code by POST for the access token minted here. The
    callback already matched the starting browser's state cookie, so the code
    is bound to that browser too: returns the query to append and a function
    that sets the code's binder cookie on the redirect.
    """
    binder = new_binder()
    code = issue_handoff_code(
        KIND_SSO,
        {"access": str(access_token_encrypted), "refresh": None},
        binder=binder,
    )

    def bind_to_browser(response):
        return set_binder_cookie(response, code, binder)

    return f"?code={code}&kind={KIND_SSO}&is_new_user={new_org}", bind_to_browser


class Auth0CallbackView(APIView):
    permission_classes = (AllowAny,)
    authentication_classes = []
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=SAMLOAuthCallbackQuerySerializer,
        responses=SAML_REDIRECT_RESPONSES,
    )
    def get(self, request, *args, **kwargs):
        try:
            new_org = "false"
            code = request.validated_query_data.get("code")
            if not code:
                # A user who cancels Google's consent screen comes back with
                # error=access_denied and no code (RFC 6749 section 4.1.2.1).
                # Only that literal is compared; the value is never logged.
                error = request.query_params.get("error")
                if error == "access_denied":
                    raise OAuthDenied(
                        "authorization_cancelled", OAUTH_CANCELLED_MESSAGE
                    )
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
                raise OAuthDenied("code_missing")
            logger.info("oauth_callback_received", provider="auth0")

            state = request.validated_query_data.get("state")
            is_step_up = is_sso_step_up_state(state)
            # Only a sign-in this browser started may exchange its code (step-up
            # carries its own browser binding and issues no session).
            login = (
                None
                if is_step_up
                else consume_oauth_login(request, "google", state)
            )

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

            # Verify the ID token before trusting the identity it names
            if id_token:
                access_token = tokens.get("access_token")
                try:
                    decoded = _verified_google_id_token(id_token, access_token)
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

                state = request.validated_query_data.get("state")
                if is_sso_step_up_state(state):
                    # A step-up re-checks the signed-in person; it issues no session.
                    ok = complete_sso_step_up(
                        state,
                        decoded,
                        binding=request.COOKIES.get(SSO_STEP_UP_BINDING_COOKIE),
                    )
                    redirect = HttpResponseRedirect(
                        f"{default_next_url}?step_up={'ok' if ok else 'failed'}"
                    )
                    # The binding is spent with the state, whatever the outcome.
                    redirect.delete_cookie(
                        SSO_STEP_UP_BINDING_COOKIE,
                        path=request.path,
                        samesite="Lax",
                    )
                    return redirect

                user_email = decoded.get("email")
                onboarding_token = login.onboarding_token if login is not None else ""

                name = decoded.get("name")
                if not name:
                    # Keep credentials out of URLs, including HTTP debug logs.
                    user_info_response = requests.get(
                        GOOGLE_USERINFO_API,
                        params={"alt": "json"},
                        headers={"Authorization": f"Bearer {access_token}"},
                        timeout=10,
                    )
                    logger.info(
                        "oauth_profile_exchange_completed",
                        provider="google",
                        status_code=user_info_response.status_code,
                    )
                    if user_info_response.status_code == 200:
                        name = user_info_response.json().get("name")
                    else:
                        raise OAuthStageFailed(
                            "oauth_profile_exchange_failed",
                            status_code=user_info_response.status_code,
                        )

                # if not is_work_email(user_email):
                #     # return self._gm.bad_request("Email must be a work email")
                #     raise Exception("Email must be a work email")

                user_model, next_url, new_org = resolve_sso_user(
                    user_email,
                    name,
                    onboarding_token,
                    MixpanelModes.GOOGLE.value,
                )

                access_token = AuthToken.objects.create(
                    user=user_model,
                    auth_type=AuthTokenType.ACCESS.value,
                    last_used_at=timezone.now(),
                    is_active=True,
                )

                access_token_encrypted = generate_encrypted_message(
                    {"user_id": str(user_model.id), "id": str(access_token.id)}
                )
                cache_access_token(
                    str(access_token.id),
                    access_token_encrypted,
                    user_model,
                    timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
                    cache_backend=cache,
                )

                handoff_query, bind_handoff = _sso_handoff_query(
                    access_token_encrypted, new_org
                )
                next_url += handoff_query
                login_next_url = request.session.get("login_next_url", None)
                if login_next_url:
                    next_url += f"&next={login_next_url}"
                    del request.session["login_next_url"]
                response = HttpResponse(status=302)
                response["Location"] = next_url
                response["new_org"] = new_org
                bind_handoff(response)
                return response

            # A 200 from the token endpoint without an ID token used to end
            # here with no log line at all.
            logger.error("oauth_id_token_missing", provider="auth0")
            return _oauth_error_redirect(
                OAUTH_FAILED_MESSAGE, reason_code="oauth_callback_failed"
            )
        except WorkEmailRequired as exc:
            return _work_email_required_redirect("auth0", exc)
        except OAuthDenied as exc:
            return _oauth_denied_redirect("auth0", exc)
        except OAuthStageFailed as exc:
            logger.error(exc.event, provider="auth0", **exc.fields)
            return _oauth_error_redirect(
                OAUTH_FAILED_MESSAGE, reason_code="oauth_callback_failed"
            )
        except Exception as exc:
            logger.error(
                "oauth_callback_failed",
                provider="auth0",
                error_class=type(exc).__name__,
            )
            return _oauth_error_redirect(
                OAUTH_FAILED_MESSAGE, reason_code="oauth_callback_failed"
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
        try:
            new_org = "false"
            code = request.validated_query_data.get("code")
            if not code:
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

            # Optionally get the user's email (in some cases the primary email is not in the main user object)
            if not github_user.get("email"):
                emails_api_url = f"{GITHUB_API_ENDPOINT}/user/emails"
                emails_response = requests.get(
                    emails_api_url, headers=user_headers, timeout=10
                )
                if emails_response.status_code == 200:
                    emails = emails_response.json()
                    primary_emails = [
                        e for e in emails if e.get("primary") and e.get("verified")
                    ]
                    if primary_emails:
                        github_user["email"] = primary_emails[0]["email"]

            # Process the user data: create or update a local user
            user_email = github_user.get("email")
            if not user_email:
                logger.error("GitHub did not provide an email address.")
                # return self._gm.bad_request("Email address not available.", status=400)
                raise Exception("Email address not available.")

            name = github_user.get("name")
            if not name:
                name = github_user.get("login")

            # if not is_work_email(user_email):
            #     # return self._gm.bad_request("Email must be a work email")
            #     raise Exception("Email must be a work email")

            user_model, next_url, new_org = resolve_sso_user(
                user_email,
                name,
                login.onboarding_token,
                MixpanelModes.GITHUB.value,
            )

            access_token = AuthToken.objects.create(
                user=user_model,
                auth_type=AuthTokenType.ACCESS.value,
                last_used_at=timezone.now(),
                is_active=True,
            )

            access_token_encrypted = generate_encrypted_message(
                {"user_id": str(user_model.id), "id": str(access_token.id)}
            )
            cache_access_token(
                str(access_token.id),
                access_token_encrypted,
                user_model,
                timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
                cache_backend=cache,
            )

            handoff_query, bind_handoff = _sso_handoff_query(
                access_token_encrypted, new_org
            )
            next_url += handoff_query
            login_next_url = request.session.get("login_next_url", None)
            if login_next_url:
                next_url += f"&next={login_next_url}"
                del request.session["login_next_url"]
            response = HttpResponse(status=302)
            response["Location"] = next_url
            response["new_org"] = new_org
            bind_handoff(response)
            return response

        except WorkEmailRequired as exc:
            return _work_email_required_redirect("github", exc)
        except OAuthDenied as exc:
            # Raised by resolve_sso_user, which GitHub shares with Google.
            return _oauth_denied_redirect("github", exc)
        except Exception as exc:
            logger.error(
                "oauth_callback_failed",
                provider="github",
                error_class=type(exc).__name__,
            )
            encoded = urlsafe_base64_encode(b"Unable to process OAuth callback")
            redirect_url = f"{default_error_next_url}&reason={encoded}"
            return HttpResponseRedirect(redirect_url)


MICROSOFT_SIGN_IN_REFUSED_MESSAGE = (
    "We couldn't sign you in with Microsoft. Sign in with your email, "
    "or contact support."
)


class MicrosoftIdentityRefused(Exception):
    """A Microsoft identity that must not be mapped to an account.

    reason is a short code for the security log; the user sees one generic
    message whatever the reason.
    """

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _normalised_address(value):
    # User.email is looked up exactly, and first_signup stores it lowercased,
    # so stripping and lowercasing keeps lookup and creation on one key.
    return value.strip().lower() if isinstance(value, str) else ""


def microsoft_account_email(graph_user):
    """The account address a Graph /me profile resolves to, or raise.

    Only the userPrincipalName names the account. Its suffix has to be one of
    the tenant's verified domains, whereas `mail` is a directory attribute any
    tenant admin can set to any address, so trusting `mail` let a foreign
    tenant sign in as a victim. Guest UPNs (#EXT#) carry the home address
    only in an unverified, rewritten local part, so they are refused too.
    """
    upn = _normalised_address(graph_user.get("userPrincipalName"))
    if not upn:
        raise MicrosoftIdentityRefused("upn_missing")
    if "#ext#" in upn:
        raise MicrosoftIdentityRefused("upn_guest")
    local, _, domain = upn.partition("@")
    if not local or not domain or "@" in domain:
        raise MicrosoftIdentityRefused("upn_malformed")
    return upn


def refuse_if_microsoft_signup_would_duplicate(upn, mail):
    """Refuse rather than create a second account for someone who has one.

    Reached only when no account has the UPN. An account under the profile's
    `mail`, or under a case variant of the UPN, most likely belongs to this
    person, but `mail` is unverified, so neither signing them in nor creating
    a parallel account is safe. They are sent to sign in with their email.
    """
    if User.objects.filter(email__iexact=upn).exists():
        raise MicrosoftIdentityRefused("upn_matches_other_case")
    mail = _normalised_address(mail)
    if mail and User.objects.filter(email__iexact=mail).exists():
        raise MicrosoftIdentityRefused("mail_matches_other_account")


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
    first = (None, None)
    inactive = False
    seen = set()
    for email, source in _microsoft_addresses(claims, profile):
        if email.lower() in seen:
            continue
        seen.add(email.lower())
        if not _microsoft_domain_proven(claims, email, source, domains):
            continue
        user = User.objects.filter(email__iexact=email).order_by("-is_active").first()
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
    def __init__(self, access_token):
        self._access_token = access_token
        self._names = None

    def get(self):
        if self._names is None:
            self._names = _microsoft_verified_domains(self._access_token)
        return self._names


def _microsoft_domain_proven(claims, email, source, domains):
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
            code = request.validated_query_data.get("code")
            if not code:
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

            # The account is the (tid, oid) pair from a verified ID token.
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
                    with transaction.atomic():
                        user_model = first_signup(
                            data, mode=MixpanelModes.MICROSOFT.value
                        )
                        MicrosoftIdentityLink.objects.get_or_create(
                            tenant_id=tenant_id,
                            object_id=object_id,
                            defaults={"user": user_model},
                        )
                    logger.info(
                        "oauth_identity_linked",
                        provider="microsoft",
                        reason="signup",
                    )
                    next_url = get_started_url

            access_token = AuthToken.objects.create(
                user=user_model,
                auth_type=AuthTokenType.ACCESS.value,
                last_used_at=timezone.now(),
                is_active=True,
            )

            access_token_encrypted = generate_encrypted_message(
                {"user_id": str(user_model.id), "id": str(access_token.id)}
            )
            cache_access_token(
                str(access_token.id),
                access_token_encrypted,
                user_model,
                timeout=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES * 60,
                cache_backend=cache,
            )

            handoff_query, bind_handoff = _sso_handoff_query(
                access_token_encrypted, new_org
            )
            next_url += handoff_query
            login_next_url = request.session.get("login_next_url", None)
            if login_next_url:
                next_url += f"&next={login_next_url}"
                del request.session["login_next_url"]
            response = HttpResponse(status=302)
            response["Location"] = next_url
            response["new_org"] = new_org
            bind_handoff(response)
            return response

        except MicrosoftIdentityRefused as exc:
            security_logger.warning(
                "oauth_identity_refused", provider="microsoft", reason=exc.reason
            )
            encoded = urlsafe_base64_encode(MICROSOFT_SIGN_IN_REFUSED_MESSAGE.encode())
            return HttpResponseRedirect(f"{default_error_next_url}&reason={encoded}")
        except Exception as exc:
            logger.error(
                "oauth_callback_failed",
                provider="microsoft",
                error_class=type(exc).__name__,
            )
            encoded = urlsafe_base64_encode(b"Unable to process OAuth callback")
            redirect_url = f"{default_error_next_url}&reason={encoded}"
            return HttpResponseRedirect(redirect_url)
