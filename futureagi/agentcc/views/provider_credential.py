import json
import re
from collections.abc import Mapping
from http import HTTPStatus
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

import requests as http_requests
import structlog
from django.db import DataError, transaction
from django.http import Http404
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from requests.exceptions import InvalidHeader
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.viewsets import ModelViewSet
from urllib3.exceptions import ReadTimeoutError

from accounts.permissions import RefusesSupportSession
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.permissions import (
    GatewaySettingsWritePermissionMixin,
    IsOrgGatewayAdmin,
)
from agentcc.serializers.contracts import AgentccEmptyRequestSerializer
from agentcc.serializers.provider_credential import (
    REENTER_KEY_FOR_DESTINATION,
    AgentccProviderCredentialCreateSerializer,
    AgentccProviderCredentialListResponseSerializer,
    AgentccProviderCredentialSerializer,
    AgentccProviderCredentialUpdateSerializer,
    ProviderConnectionTestResponseSerializer,
    applies_api_path_prefix,
    changes_destination,
    holds_saved_credentials,
    new_credentials_error,
    saved_credentials,
    stated_api_path_prefix,
    with_saved_secrets,
)
from agentcc.services.config_push import (
    GATEWAY_SYNC_WARNING,
    enqueue_org_config_sync_retry,
    error_log_fields,
    extra_config_secret_fallback,
    kept_extra_config_secrets,
    lock_org_payload,
    measure_org_payload,
    provider_write_error,
    push_org_config,
    reconcile_pending_org_config_sync,
)
from agentcc.services.credential_manager import (
    SECRET_FIELD_SPELLINGS,
    secret_keys_in,
    without_secret_keys,
)
from agentcc.services.guardrail_sync import push_active_org_config
from agentcc.services.org_config_service import get_or_create_org_config
from agentcc.services.provider_key_hint import (
    carry_key_hint,
    make_key_hint,
    with_key_hint,
)
from agentcc.services.provider_model_safety import (
    InvalidProviderCredentialContext,
    credential_context_strings,
)
from agentcc.services.url_safety import (
    PROVIDER_PRIVATE_URL_ERROR,
    PROVIDER_URL_ERROR,
    build_ssrf_safe_session,
    ensure_provider_base_url_allowed,
    ensure_public_http_url,
    private_provider_urls_allowed,
)
from agentcc.views.gateway import _providers_in_scope
from integrations.services.credentials import CredentialManager
from model_hub.services.gateway_provider_keys import (
    DISCOVERY_EXTRA_CONFIG_KEYS,
    clear_discovery_result,
    record_discovery_result,
)
from model_hub.utils.provider_key_probe import (
    answer_within,
    key_rejected_as_bad_request,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

_GATEWAY_SYNC_WARNING = GATEWAY_SYNC_WARNING

_DEFAULT_API_PATH_PREFIX = "/v1"

# The api_format of a structured-decision provider (TypeSafe, Perplexity
# Decider, a custom System One endpoint), and the gateway's alias for it.
_SYSTEM_ONE_API_FORMATS = ("systemone", "typesafe")

_DEEPGRAM_API_FORMAT = "deepgram"
_DEEPGRAM_BASE_URL = "https://api.deepgram.com"
_OPENROUTER_HOST = "openrouter.ai"
_OPENROUTER_BASE_URL = "https://openrouter.ai/api"
_OPENROUTER_KEY_PATH = "/api/v1/key"
_HUGGING_FACE_ROUTER_HOST = "router.huggingface.co"
_HUGGING_FACE_KEY_URL = "https://huggingface.co/api/whoami-v2"
_VERCEL_AI_GATEWAY_BASE_URL = "https://ai-gateway.vercel.sh"
_VERCEL_AI_GATEWAY_HOST = "ai-gateway.vercel.sh"
_VERCEL_AI_GATEWAY_KEY_PATH = "/v1/credits"
_PERPLEXITY_BASE_URL = "https://api.perplexity.ai"
_PERPLEXITY_HOST = "api.perplexity.ai"
_PERPLEXITY_KEY_PATH = "/orchestrator/v1/models"
_KEY_CHECK_URLS = {
    _PERPLEXITY_HOST: f"https://api.perplexity.ai{_PERPLEXITY_KEY_PATH}",
}
_KEY_CHECK_SECONDS = 3
_PRESET_DEFAULT_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
    "google": "https://generativelanguage.googleapis.com",
    "gemini": "https://generativelanguage.googleapis.com",
    "cohere": "https://api.cohere.com",
    "groq": "https://api.groq.com/openai",
    "mistral": "https://api.mistral.ai",
    "together": "https://api.together.xyz",
    "fireworks": "https://api.fireworks.ai/inference",
    "deepinfra": "https://api.deepinfra.com",
    "perplexity": _PERPLEXITY_BASE_URL,
    "cerebras": "https://api.cerebras.ai",
    "xai": "https://api.x.ai",
    "huggingface": f"https://{_HUGGING_FACE_ROUTER_HOST}",
    "openrouter": _OPENROUTER_BASE_URL,
    "deepseek": "https://api.deepseek.com",
    "vercel": _VERCEL_AI_GATEWAY_BASE_URL,
    "vercel-ai-gateway": _VERCEL_AI_GATEWAY_BASE_URL,
}

_BLOCKED_CONNECTION_ERROR = "Connection to private address blocked"

_RAW_KEY_NEEDS_BASE_URL = "base_url is required to fetch models with an api_key."

_INVALID_CREDENTIAL_FORMAT_ERROR = "Invalid credential format."
_HEADER_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")

# The listing errors whose text is shown: fixed messages that carry no part of
# the URL or credential value.
_LISTING_URL_ERRORS = frozenset(
    {
        PROVIDER_URL_ERROR,
        PROVIDER_PRIVATE_URL_ERROR,
        _BLOCKED_CONNECTION_ERROR,
        _INVALID_CREDENTIAL_FORMAT_ERROR,
    }
)


def _validate_header_api_key(api_key: object) -> None:
    """Reject keys unsafe to send in an HTTP header before any network call."""
    if (
        not isinstance(api_key, str)
        or not api_key
        or api_key != api_key.strip()
        or not api_key.isascii()
        or _HEADER_CONTROL_CHARS_RE.search(api_key) is not None
    ):
        raise ValueError(_INVALID_CREDENTIAL_FORMAT_ERROR)


PROVIDER_REDIRECT_MESSAGE = (
    "Models could not be loaded because the provider returned an HTTP 3xx response, "
    "and redirects are not followed. Check the Base URL and API Path Prefix."
)
_MALFORMED_SAVED_KEY = (
    "The saved provider credential is malformed (it has surrounding whitespace, "
    "a line break or a character that is not plain ASCII); rotate it."
)


class _ProviderRedirectRefused(Exception):
    """Value-free refusal: never attach the upstream response or Location."""


def _refuse_provider_redirect(response):
    code = getattr(response, "status_code", None)
    if isinstance(code, int) and 300 <= code < 400:
        raise _ProviderRedirectRefused


def _malformed_key(api_key):
    """Whether api_key would be refused as (part of) an HTTP header value."""
    return (
        api_key != api_key.strip() or not api_key.isascii() or not api_key.isprintable()
    )


def _provider_url_auth_values(base_url):
    if not isinstance(base_url, str):
        raise InvalidProviderCredentialContext
    try:
        parts = urlsplit(base_url)
        _ = parts.port
        if base_url and (
            parts.scheme.lower() not in ("http", "https")
            or not parts.hostname
            or any(ch.isspace() or not ch.isprintable() for ch in base_url)
        ):
            raise InvalidProviderCredentialContext
    except ValueError:
        raise InvalidProviderCredentialContext from None
    if "@" not in parts.netloc:
        return ()
    userinfo = parts.netloc.rsplit("@", 1)[0]
    values = [userinfo, *userinfo.split(":", 1)]
    try:
        return tuple(values + [unquote(value, errors="strict") for value in values])
    except UnicodeError:
        raise InvalidProviderCredentialContext from None


def _provider_test_error_outcome(exc):
    """Classify a provider probe error into (outcome, message, code) without leaking URLs or secrets."""
    if isinstance(exc, http_requests.exceptions.Timeout) or (
        isinstance(exc, http_requests.exceptions.ConnectionError)
        and isinstance(exc.__context__, ReadTimeoutError)
    ):
        logger.warning("provider_test_timeout")
        return "timeout", "The provider did not answer in time.", "provider_timeout"

    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    logger.warning(
        "provider_test_error",
        error_type=type(exc).__name__,
        status_code=status_code
        if type(status_code) is int and 100 <= status_code <= 599
        else None,
    )

    if (
        isinstance(exc, (ValueError, ConnectionError))
        and str(exc) in _LISTING_URL_ERRORS
    ):
        return "error", str(exc), "invalid"

    if isinstance(exc, http_requests.exceptions.HTTPError):
        if status_code in (401, 403) or key_rejected_as_bad_request(response):
            return (
                "refused",
                "Provider rejected the credential. Check its permissions or rotate it, then retry.",
                "provider_authentication_failed",
            )
        if status_code == 404:
            return (
                "error",
                "Provider model endpoint was not found. Check the base URL and API format.",
                "provider_endpoint_not_found",
            )
        if status_code == 429:
            return (
                "error",
                "Provider rate limit reached. Wait briefly, then retry.",
                "provider_request_rejected",
            )
        if type(status_code) is int and 400 <= status_code < 500:
            return (
                "error",
                "Provider rejected the request. Check the submitted settings and try again.",
                "provider_request_rejected",
            )
        return (
            "error",
            "Provider is temporarily unavailable. Please retry shortly.",
            "provider_unavailable",
        )

    if isinstance(
        exc, (json.JSONDecodeError, http_requests.exceptions.JSONDecodeError)
    ):
        return (
            "error",
            "The service returned an invalid response. Check the endpoint and API format, then retry.",
            "upstream_invalid_response",
        )
    if isinstance(
        exc,
        (
            http_requests.exceptions.InvalidURL,
            http_requests.exceptions.MissingSchema,
            http_requests.exceptions.InvalidSchema,
        ),
    ):
        return (
            "error",
            "Provider URL is invalid. Enter a complete http(s) base URL and check the API format.",
            "invalid_provider_url",
        )
    if isinstance(exc, http_requests.exceptions.SSLError):
        return (
            "error",
            "The secure connection could not be verified. Ask an administrator to check the service certificate and TLS configuration.",
            "upstream_tls_error",
        )
    if isinstance(exc, (http_requests.exceptions.ConnectionError, ConnectionError)):
        return (
            "error",
            "The service connection failed. Check availability and retry shortly.",
            "upstream_connection_failed",
        )
    if isinstance(exc, http_requests.exceptions.TooManyRedirects):
        return (
            "error",
            "The service redirected too many times. Check the configured endpoint URL.",
            "upstream_redirects",
        )
    if isinstance(exc, http_requests.exceptions.RequestException):
        return (
            "error",
            "The service request failed. Check the endpoint and credentials, then retry.",
            "upstream_request_failed",
        )
    return (
        "error",
        "Something went wrong. Reference: agentcc_internal_error",
        "agentcc_internal_error",
    )


class ProviderTestOrgThrottle(SimpleRateThrottle):
    """10 connection tests a minute per org, whoever in the org sends them."""

    scope = "agentcc_provider_test"
    rate = "10/min"

    def get_cache_key(self, request, view):
        org = getattr(request, "organization", None)
        if org is None:
            return None
        return self.cache_format % {"scope": self.scope, "ident": org.pk}


def _url_host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower() if url else ""


def _is_openrouter_host(base_url: str) -> bool:
    host = _url_host(base_url)
    return host == _OPENROUTER_HOST or host.endswith(f".{_OPENROUTER_HOST}")


def _is_vercel_gateway_host(base_url: str) -> bool:
    host = _url_host(base_url)
    return host == _VERCEL_AI_GATEWAY_HOST or host.endswith(
        f".{_VERCEL_AI_GATEWAY_HOST}"
    )


def _is_perplexity_host(base_url: str) -> bool:
    host = _url_host(base_url)
    return host == _PERPLEXITY_HOST or host.endswith(f".{_PERPLEXITY_HOST}")


def _vercel_gateway_key_url(base_url: str) -> str:
    if not base_url:
        return _VERCEL_AI_GATEWAY_BASE_URL + _VERCEL_AI_GATEWAY_KEY_PATH
    parsed = urlsplit(base_url)
    return urlunsplit(
        (parsed.scheme, parsed.netloc, _VERCEL_AI_GATEWAY_KEY_PATH, "", "")
    )


def _is_openrouter_provider(provider_name: str | None, base_url: str) -> bool:
    """Return True when the credential targets OpenRouter."""
    if base_url:
        return _is_openrouter_host(base_url)
    return (provider_name or "").strip().lower() == "openrouter"


def _openrouter_key_url(base_url: str, api_path_prefix: str | None = None) -> str:
    """Build OpenRouter's fixed authenticated /api/v1/key probe URL."""
    _ = api_path_prefix
    if not base_url:
        return f"{_OPENROUTER_BASE_URL}/v1/key"
    parsed = urlsplit(base_url)
    if parsed.scheme and parsed.netloc:
        return urlunsplit((parsed.scheme, parsed.netloc, _OPENROUTER_KEY_PATH, "", ""))
    return f"{_OPENROUTER_BASE_URL}/v1/key"


def _join_api_endpoint(base_url, api_path_prefix, path):
    """Mirror of the gateway's ``config.JoinEndpoint``.

    ``None`` means the provider states no prefix and the default applies; ``""``
    means it states an empty one. A base_url already ending in the prefix keeps
    it rather than repeating it.
    """
    base = (base_url or "").rstrip("/")
    if api_path_prefix is None:
        prefix = _DEFAULT_API_PATH_PREFIX
    else:
        prefix = str(api_path_prefix).strip().rstrip("/")
        if prefix and not prefix.startswith("/"):
            prefix = "/" + prefix
    if not prefix or base.endswith(prefix):
        return base + path
    return base + prefix + path


def _without_pushed_secrets(extra_config):
    """``extra_config`` without the secret spellings the push reads, or ``None``.

    ``None`` when it holds none. New credentials replace every saved secret:
    left in extra_config, one would still be pushed for a field the new
    credentials lack (an old AWS pair beside a new api_key, say).
    """
    if not isinstance(extra_config, dict) or not any(
        key in SECRET_FIELD_SPELLINGS for key in extra_config
    ):
        return None
    return {k: v for k, v in extra_config.items() if k not in SECRET_FIELD_SPELLINGS}


def _resolve_saved_secrets(instance, data, moves):
    """``data`` with what it keeps of the secrets ``instance`` holds in
    extra_config, and the credentials to store for a migration (or ``None``).

    A move keeps none of them: a placeholder sent in extra_config is left
    out, and one not sent is dropped. Otherwise, when extra_config is sent,
    each placeholder a read showed in it, and each secret-named entry it
    leaves out, keeps what is saved; the secret spellings the push reads move
    into the encrypted credentials (update-provider's migration) unless new
    credentials are sent, which replace them. New credentials sent without
    extra_config drop those spellings from the saved one.
    """
    saved_extra = instance.extra_config
    if not isinstance(saved_extra, dict):
        saved_extra = {}
    new_key = "credentials" in data
    if moves:
        if "extra_config" in data:
            sent = with_saved_secrets(data["extra_config"], None)
            return {**data, "extra_config": sent}, None
        if secret_keys_in(saved_extra):
            return {**data, "extra_config": without_secret_keys(saved_extra)}, None
        return data, None
    if "extra_config" not in data:
        if new_key and (kept := _without_pushed_secrets(saved_extra)) is not None:
            return {**data, "extra_config": kept}, None
        return data, None
    sent = with_saved_secrets(data["extra_config"], saved_extra)
    sent = {k: v for k, v in sent.items() if k not in SECRET_FIELD_SPELLINGS}
    decrypted = None if new_key else saved_credentials(instance)
    migrated, kept = kept_extra_config_secrets(saved_extra, decrypted)
    if not new_key and decrypted is None:
        # Unreadable credentials cannot take a migration; what the push reads
        # from extra_config stays there.
        migrated = {}
        kept.update(
            (k, v) for k, v in saved_extra.items() if k in SECRET_FIELD_SPELLINGS
        )
    data = {**data, "extra_config": {**kept, **sent}}
    if new_key or not migrated or decrypted is None:
        # No migration without readable credentials to merge it into: what
        # the push reads from extra_config stays there (see above).
        return data, None
    return data, {**decrypted, **migrated}


def _keep_server_discovery(instance, data, moves):
    """``data`` with the server's model-discovery keys in ``extra_config``:
    what the client sent under those names is dropped, the stored listing is
    kept, and a credential moved to a new destination loses it, since its
    old catalog no longer describes it."""
    if "extra_config" not in data and not moves:
        return data
    stored = instance.extra_config if isinstance(instance.extra_config, dict) else {}
    kept = (
        {}
        if moves
        else {k: v for k, v in stored.items() if k in DISCOVERY_EXTRA_CONFIG_KEYS}
    )
    base = data["extra_config"] if "extra_config" in data else stored
    data = dict(data)
    data["extra_config"] = {**clear_discovery_result(base or {}), **kept}
    return data


# How many pages of one provider model listing are read. A listing with
# more pages than this is shown, but is never stored as the catalog.
_MAX_LISTING_PAGES = 20


class ModelListing(list):
    """Sorted model ids from a provider listing. ``complete`` is False when
    the provider said there were more pages than could be read."""

    complete = True


def _read_listing(
    http, url, headers, timeout, page_ids, next_page, *, refuse_redirects=False
):
    """Every page of a provider model listing. ``page_ids(body)`` gives one
    page's ids; ``next_page(body)`` gives ``(more, query)``: whether the
    provider has more, and the query that asks for the next page. With
    ``refuse_redirects`` a 3xx on any page raises ``_ProviderRedirectRefused``."""
    ids: list = []
    query: dict = {}
    for _ in range(_MAX_LISTING_PAGES):
        kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout}
        if query:
            kwargs["params"] = query
        if refuse_redirects:
            kwargs["allow_redirects"] = False
        resp = http.get(url, **kwargs)
        if refuse_redirects:
            _refuse_provider_redirect(resp)
        resp.raise_for_status()
        body = resp.json()
        ids.extend(page_ids(body))
        more, next_query = next_page(body)
        if not more:
            return ModelListing(sorted(set(ids)))
        if not next_query or next_query == query:
            break
        query = next_query
    listing = ModelListing(sorted(set(ids)))
    listing.complete = False
    return listing


def _cursor_page(body, cursor_field, param):
    # Anthropic and OpenAI-style lists: has_more plus the last id as cursor.
    if not isinstance(body, dict) or body.get("has_more") is not True:
        return False, {}
    cursor = body.get(cursor_field)
    return True, ({param: cursor} if isinstance(cursor, str) and cursor else {})


def _token_page(body, token_field, param):
    # Gemini and Cohere lists: a next-page token, absent on the last page.
    token = body.get(token_field) if isinstance(body, dict) else None
    if isinstance(token, str) and token:
        return True, {param: token}
    return False, {}


def models_complete(models):
    """Whether a listing read every page the provider has."""
    return getattr(models, "complete", True) is True


class AgentccProviderCredentialViewSet(
    GatewaySettingsWritePermissionMixin, BaseModelViewSetMixinWithUserOrg, ModelViewSet
):
    permission_classes = [IsAuthenticated]
    serializer_class = AgentccProviderCredentialSerializer
    queryset = AgentccProviderCredential.no_workspace_objects.all()
    _gm = GeneralMethods()

    # Model discovery (fetch_models) stays with the role
    # GatewaySettingsWritePermissionMixin asks for.
    _ADMIN_WRITE_ACTIONS = frozenset(
        {"create", "update", "partial_update", "destroy", "rotate", "test"}
    )

    def get_throttles(self):
        throttles = super().get_throttles()
        if self.action == "test":
            throttles = [*throttles, ProviderTestOrgThrottle()]
        return throttles

    @staticmethod
    def _request_saved_models_only(request) -> bool:
        if request is None:
            return False
        try:
            data = request.data
        except Exception:  # noqa: BLE001 - malformed body is handled in the action
            return False
        return isinstance(data, Mapping) and data.get("saved_models_only") is True

    def _is_saved_models_only_fetch(self) -> bool:
        if self.action != "fetch_models":
            return False
        return self._request_saved_models_only(getattr(self, "request", None))

    def get_permissions(self):
        # Reading stored models (saved_models_only=True) makes no outbound call
        # and writes nothing; it follows the same read scope as list/retrieve.
        if self._is_saved_models_only_fetch():
            return [IsAuthenticated()]
        # Every change needs the organization role
        # GatewaySettingsWritePermissionMixin asks for, checked first; these
        # writes also need an organization Owner or Admin. Support sessions
        # may not perform writes.
        permissions = list(super().get_permissions())
        if self.action in self._ADMIN_WRITE_ACTIONS:
            permissions.append(IsOrgGatewayAdmin())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def get_queryset(self):
        """The organization's provider credentials this request's workspace reads.

        A credential with no workspace is an organization-level setting that
        every member of the organization reads from any workspace. One tagged
        with a workspace is read only from that workspace. A request with no
        workspace follows the shared no-workspace rule
        (``_no_workspace_read_allowed``): an organization Admin or Owner reads
        every credential of the organization, anyone else reads none.

        Retrieve, update, rotate, destroy and fetch_models look the
        credential up through this queryset, so they reach the same rows.
        """
        if getattr(self.request, "organization", None) is None:
            return AgentccProviderCredential.no_workspace_objects.none()

        # The same scope the Gateway Providers page lists and edits by name
        # (gateway.py ``_providers_in_scope``): organization-level rows plus
        # the request workspace's, or every row for an organization Admin or
        # Owner with no workspace.
        queryset = _providers_in_scope(
            self.request,
            AgentccProviderCredential.no_workspace_objects.filter(
                organization=self.request.organization, deleted=False
            ),
        )
        provider = self.request.query_params.get("provider_name")
        if provider:
            queryset = queryset.filter(provider_name=provider)
        return queryset

    @validated_request(responses={200: AgentccProviderCredentialListResponseSerializer})
    def list(self, request, *args, **kwargs):
        try:
            org = getattr(request, "organization", None)
            if org is not None:
                reconcile_pending_org_config_sync(org.id)
            queryset = self.get_queryset()
            serializer = AgentccProviderCredentialSerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except Exception as e:  # noqa: BLE001 - any error text can carry a key
            # A read decrypts every row's credentials: no error text is kept.
            logger.warning("provider_credential_list_error", **error_log_fields(e))
            return self._gm.bad_request(
                f"Provider credentials could not be listed ({type(e).__name__})."
            )

    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            reconcile_pending_org_config_sync(instance.organization_id)
            return self._gm.success_response(
                AgentccProviderCredentialSerializer(instance).data
            )
        except (Http404, NotFound):
            return self._gm.not_found("Provider credential not found")

    @swagger_auto_schema(
        request_body=AgentccProviderCredentialCreateSerializer,
        runtime_request_validation=True,
    )
    def create(self, request, *args, **kwargs):
        try:
            serializer = AgentccProviderCredentialCreateSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            data = serializer.validated_data
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")

            existing = AgentccProviderCredential.no_workspace_objects.filter(
                organization=org,
                provider_name=data["provider_name"],
                deleted=False,
            ).first()
            if existing:
                name = data["provider_name"]
                # Provider names are unique within the organization. The update
                # hint is only for a credential this request reads; one in
                # another workspace is reported as a name already in use.
                if self.get_queryset().filter(pk=existing.pk).exists():
                    return self._gm.bad_request(
                        f"Provider '{name}' already has a credential. "
                        "Use PATCH to update or rotate."
                    )
                return self._gm.bad_request(
                    f"Provider name '{name}' is already in use in this organization."
                )
            try:
                ensure_provider_base_url_allowed(data.get("base_url", ""))
            except ValueError as e:
                return self._gm.bad_request(str(e))

            encrypted = CredentialManager.encrypt(data["credentials"])
            api_key = data["credentials"].get("api_key")
            extra_config = with_key_hint(
                clear_discovery_result(data.get("extra_config", {})),
                make_key_hint(api_key, request.user, org)
                if isinstance(api_key, str) and api_key.strip()
                else None,
            )

            with transaction.atomic():
                lock_org_payload(org.id)
                before = measure_org_payload(org.id)
                credential = AgentccProviderCredential.no_workspace_objects.create(
                    organization=org,
                    workspace=getattr(request, "workspace", None),
                    provider_name=data["provider_name"],
                    display_name=data.get("display_name", ""),
                    encrypted_credentials=encrypted,
                    base_url=data.get("base_url", ""),
                    api_format=data.get("api_format", "openai"),
                    models_list=data.get("models_list", []),
                    default_timeout_seconds=data.get("default_timeout_seconds", 60),
                    max_concurrent=data.get("max_concurrent", 100),
                    conn_pool_size=data.get("conn_pool_size", 100),
                    # The model-discovery and key-hint keys are written by the server only.
                    extra_config=extra_config,
                )
                # Measured as the gateway would receive it: a row it would
                # leave out, or one that takes the organization over its
                # size limit, is not kept.
                if reason := provider_write_error(org.id, before, credential):
                    transaction.set_rollback(True)
                    return self._gm.bad_request(reason)

            synced = self._push_config_to_gateway(org)

            data = AgentccProviderCredentialSerializer(credential).data
            data["gateway_synced"] = synced
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.create_response(data)
        except Exception as e:  # noqa: BLE001 - any error text can carry a key
            # Any error's text can repeat the credentials it was handed.
            logger.warning("provider_credential_create_error", **error_log_fields(e))
            return self._gm.bad_request(
                f"The provider credential could not be saved ({type(e).__name__})."
            )

    @swagger_auto_schema(
        request_body=AgentccProviderCredentialUpdateSerializer,
        runtime_request_validation=True,
    )
    def update(self, request, *args, **kwargs):
        return self.partial_update(request, *args, **kwargs)

    def _lock_scoped(self, scoped):
        """``scoped`` re-read under a row lock, within this organization.

        Call inside ``transaction.atomic()``. Every rule that decides what a
        write keeps or replaces runs on this copy: a concurrent update-provider
        re-key that landed after the first read is what gets compared.
        """
        try:
            return self.get_queryset().select_for_update(of=("self",)).get(pk=scoped.pk)
        except AgentccProviderCredential.DoesNotExist:
            raise NotFound() from None

    @swagger_auto_schema(
        request_body=AgentccProviderCredentialUpdateSerializer,
        runtime_request_validation=True,
    )
    def partial_update(self, request, *args, **kwargs):
        try:
            # Resolve the object before any write or gateway push. A missing or
            # out-of-organization credential answers 404 below, with no writes.
            scoped = self.get_object()
            serializer = AgentccProviderCredentialUpdateSerializer(
                scoped, data=request.data
            )
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            # The URL check can wait on DNS, so it runs before the row lock.
            # What the row is moved to, and with which key, is decided below.
            new_base_url = serializer.validated_data.get("base_url")
            try:
                ensure_provider_base_url_allowed(
                    new_base_url, saved_base_url=scoped.base_url
                )
            except ValueError as e:
                return self._gm.bad_request(str(e))

            with transaction.atomic():
                lock_org_payload(scoped.organization_id)
                instance = self._lock_scoped(scoped)
                serializer = AgentccProviderCredentialUpdateSerializer(
                    instance, data=request.data
                )
                if not serializer.is_valid():
                    return self._gm.bad_request(serializer.errors)
                data = serializer.validated_data
                # Passed above only as the URL saved then: check it again
                # against the URL saved now.
                if instance.base_url != scoped.base_url:
                    try:
                        ensure_provider_base_url_allowed(
                            data.get("base_url"), saved_base_url=instance.base_url
                        )
                    except ValueError as e:
                        return self._gm.bad_request(str(e))
                # A saved key only goes where it was saved for: moving the
                # provider to another URL, path prefix or API format takes a
                # key sent with the move.
                moves = changes_destination(instance, data)
                if (
                    moves
                    and "credentials" not in data
                    and holds_saved_credentials(instance)
                ):
                    return self._gm.bad_request(REENTER_KEY_FOR_DESTINATION)
                # A secret an older save left in extra_config is pushed only
                # for fields the encrypted credentials lack. None of it goes
                # to a new destination or stays beside a new key; otherwise a
                # read sent back, or a partial extra_config, keeps it.
                data, migrated_credentials = _resolve_saved_secrets(
                    instance, data, moves
                )
                data = _keep_server_discovery(instance, data, moves)
                if "credentials" in data:
                    api_key = data["credentials"].get("api_key")
                    hint = (
                        make_key_hint(api_key, request.user, instance.organization)
                        if isinstance(api_key, str) and api_key.strip()
                        else None
                    )
                    base_extra = (
                        data["extra_config"]
                        if "extra_config" in data
                        else instance.extra_config
                    )
                    data["extra_config"] = with_key_hint(base_extra, hint)
                elif "extra_config" in data:
                    data["extra_config"] = carry_key_hint(
                        data["extra_config"], instance.extra_config
                    )
                before = measure_org_payload(instance.organization_id)

                safe_fields = {
                    "display_name",
                    "base_url",
                    "api_format",
                    "models_list",
                    "default_timeout_seconds",
                    "max_concurrent",
                    "conn_pool_size",
                    "extra_config",
                    "is_active",
                }
                update_fields = ["updated_at"]
                for field, value in data.items():
                    if field in safe_fields:
                        setattr(instance, field, value)
                        update_fields.append(field)
                if "credentials" in data:
                    instance.encrypted_credentials = CredentialManager.encrypt(
                        data["credentials"]
                    )
                    instance.last_rotated_at = timezone.now()
                    update_fields += ["encrypted_credentials", "last_rotated_at"]
                elif migrated_credentials is not None:
                    # The same key, moved from extra_config: not a rotation.
                    instance.encrypted_credentials = CredentialManager.encrypt(
                        migrated_credentials
                    )
                    update_fields.append("encrypted_credentials")
                instance.save(update_fields=update_fields)
                if reason := provider_write_error(
                    instance.organization_id,
                    before,
                    instance,
                    allow_legacy_unsupported="credentials" not in data,
                ):
                    transaction.set_rollback(True)
                    return self._gm.bad_request(reason)

            synced = self._push_config_to_gateway(instance.organization)

            data = AgentccProviderCredentialSerializer(instance).data
            data["gateway_synced"] = synced
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except (Http404, NotFound):
            return self._gm.not_found("Provider credential not found")
        except DataError as e:
            # A value the database refuses. Its error text quotes the JSON
            # around that value, and a saved secret stored beside it with it,
            # so only the class is logged and answered; left to the default
            # handler, the text would reach the server log in a traceback.
            # The atomic block has rolled the save back by now. Any other
            # fault keeps its server-error status.
            logger.warning("provider_credential_update_error", **error_log_fields(e))
            return self._gm.bad_request(
                f"The provider credential could not be saved ({type(e).__name__})."
            )

    def destroy(self, request, *args, **kwargs):
        try:
            scoped = self.get_object()
            with transaction.atomic():
                lock_org_payload(scoped.organization_id)
                instance = self._lock_scoped(scoped)
                instance.deleted = True
                instance.deleted_at = timezone.now()
                instance.save(update_fields=["deleted", "deleted_at", "updated_at"])
            # Never refused: removing a provider only shrinks the config. The
            # push reports it not synced while the organization is still over
            # its size limit, or the last bulk sync left it out.
            synced = self._push_config_to_gateway(instance.organization)
            data = {"deleted": True, "gateway_synced": synced}
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except (Http404, NotFound):
            return self._gm.not_found("Provider credential not found")

    @action(detail=True, methods=["post"])
    def rotate(self, request, pk=None):
        """Rotate credentials — accepts new credentials, encrypts, and updates."""
        try:
            scoped = self.get_object()
            if not isinstance(request.data, dict):
                return self._gm.bad_request("Request body must be a JSON object")
            sent = request.data.get("credentials")
            if not sent or not isinstance(sent, dict):
                return self._gm.bad_request(
                    "credentials must be a JSON object with at least an 'api_key' field"
                )

            with transaction.atomic():
                lock_org_payload(scoped.organization_id)
                # Checked on the row as it is now, not as first read, and on
                # the values as sent: an older mask can end in a space or
                # line break that trimming would take away.
                instance = self._lock_scoped(scoped)
                reason = new_credentials_error(
                    sent,
                    instance.provider_name,
                    instance.api_format,
                    instance.base_url,
                )
                if reason:
                    return self._gm.bad_request(reason)
                # Stored trimmed, as create and PATCH store them: a key pasted
                # with a line break would be sent with it, and refused.
                credentials = {
                    key: value.strip() if isinstance(value, str) else value
                    for key, value in sent.items()
                }
                update_fields = ["encrypted_credentials", "last_rotated_at"]
                before = measure_org_payload(instance.organization_id)
                # The new credentials replace every saved secret, one an
                # older save left in extra_config included.
                kept = _without_pushed_secrets(instance.extra_config)
                base_extra = kept if kept is not None else instance.extra_config
                api_key = credentials.get("api_key")
                hint = (
                    make_key_hint(api_key, request.user, instance.organization)
                    if isinstance(api_key, str) and api_key.strip()
                    else None
                )
                instance.extra_config = with_key_hint(base_extra, hint)
                update_fields.append("extra_config")
                instance.encrypted_credentials = CredentialManager.encrypt(credentials)
                instance.last_rotated_at = timezone.now()
                instance.save(update_fields=[*update_fields, "updated_at"])
                # Only the key changes, so an organization already over its
                # size limit can still replace one; the push then reports it
                # not synced.
                if reason := provider_write_error(
                    instance.organization_id, before, instance, key_only=True
                ):
                    transaction.set_rollback(True)
                    return self._gm.bad_request(reason)

            synced = self._push_config_to_gateway(instance.organization)

            data = AgentccProviderCredentialSerializer(instance).data
            data["gateway_synced"] = synced
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except (Http404, NotFound):
            return self._gm.not_found("Provider credential not found")
        except DataError as e:
            # As for PATCH: the error's text can repeat what is stored.
            logger.warning("provider_credential_rotate_error", **error_log_fields(e))
            return self._gm.bad_request(
                f"The provider credential could not be saved ({type(e).__name__})."
            )

    @action(detail=False, methods=["post"])
    def fetch_models(self, request):
        """Fetch available models from a provider's API.

        Two modes:
        - provider_name: look up stored credential by provider name for this org.
        - api_key + base_url + api_format: use raw values (for create-mode).
        """
        provider_name = request.data.get("provider_name")
        api_key = None
        base_url = None
        api_format = None
        api_path_prefix = None
        cred = None
        saved_models = []
        organization = None

        if provider_name:
            organization = getattr(request, "organization", None)
            if organization is None:
                return self._gm.bad_request("Organization context is required")

            # Looked up through get_queryset: a credential this request does
            # not read (one tagged with another workspace, say) answers as if
            # none were saved.
            cred = self.get_queryset().filter(provider_name=provider_name).first()
            if cred:
                saved_models = list(cred.models_list or [])

        if self._request_saved_models_only(request):
            if cred is None:
                msg = (
                    f"No saved credential found for provider '{provider_name}'."
                    if provider_name
                    else "provider_name is required"
                )
                return self._gm.bad_request(msg)
            return self._gm.success_response({"models": saved_models})

        if cred:
            try:
                decrypted = CredentialManager.decrypt(cred.encrypted_credentials)
            except (TypeError, ValueError) as e:
                # What decrypt raises for a missing or wrong key, a token
                # it cannot read, or text that is not JSON.
                logger.warning(
                    "provider_credential_decrypt_failed",
                    provider_name=provider_name,
                    organization_id=str(organization.id)
                    if organization is not None
                    else "",
                    **error_log_fields(e),
                )
                return self._gm.bad_request(
                    "Saved provider credential could not be decrypted. "
                    "Rotate the credential or check the encryption configuration."
                )
            # A row an older save left its key in extra_config for is
            # listed with the key the config push sends for it.
            fallback = extra_config_secret_fallback(cred.extra_config, decrypted)
            api_key = decrypted.get("api_key") or fallback.get("api_key", "")
            base_url = cred.base_url.rstrip("/") if cred.base_url else ""
            api_format = cred.api_format
            api_path_prefix = stated_api_path_prefix(cred.extra_config)

        requested_base_url = (request.data.get("base_url") or "").rstrip("/")
        requested_format = request.data.get("api_format")
        # The saved key only ever goes where it was saved for: its base URL,
        # API format (the google branch puts the key in the query string) and
        # path prefix. A caller who can use the credential but not read it
        # must send a key of its own to list from anywhere else.
        uses_saved_key = cred is not None and not request.data.get("api_key")
        if uses_saved_key:
            requested = {}
            if requested_base_url:
                requested["base_url"] = requested_base_url
            if requested_format:
                requested["api_format"] = requested_format
            # Presence, not truthiness: "" is an explicit "no version segment".
            if "api_path_prefix" in request.data:
                requested["extra_config"] = {
                    "api_path_prefix": request.data.get("api_path_prefix")
                }
            if changes_destination(cred, requested):
                return self._gm.bad_request(REENTER_KEY_FOR_DESTINATION)
        else:
            # A key of the caller's own may be listed wherever it says.
            base_url = (requested_base_url or base_url or "").rstrip("/")
            api_format = requested_format or api_format
            if "api_path_prefix" in request.data:
                api_path_prefix = request.data.get("api_path_prefix")
            if not base_url:
                base_url = _PRESET_DEFAULT_BASE_URLS.get(
                    (provider_name or "").strip().lower(), ""
                )
        api_key = request.data.get("api_key") or api_key or ""
        base_url = base_url or ""
        api_format = api_format or "openai"

        if not api_key:
            msg = (
                f"No saved credential found for provider '{provider_name}'. "
                "Provide an api_key to fetch models."
                if provider_name
                else "api_key is required"
            )
            return self._gm.bad_request(msg)

        # A decision provider is never probed: a listing call is not free on
        # every decision vendor, and its models come from the preset or the
        # user. What was saved is the list.
        if api_format in _SYSTEM_ONE_API_FORMATS:
            return self._gm.success_response({"models": saved_models})

        # A key of the caller's own is only listed where the request, or the
        # saved row, says. With no base URL the listing would fall back to a
        # vendor's default host (OpenAI's for the openai format), whatever
        # provider the key is for.
        if not uses_saved_key and not base_url:
            return self._gm.bad_request(_RAW_KEY_NEEDS_BASE_URL)

        try:
            if not uses_saved_key:
                self._refuse_key_of_public_listing(
                    base_url, api_key, provider_name=provider_name
                )
            models = self._fetch_models_from_provider(
                provider_name, base_url, api_key, api_format, api_path_prefix
            )
            # A listing made with the saved credential, at its saved
            # destination, is that credential's catalog: store it.
            # A key sent with the request lists for someone else's key or a
            # create in progress, and stores nothing.
            # A partial listing (more pages than were read) is shown but not
            # stored, so the bundled ids it would hide stay choosable.
            if uses_saved_key and cred is not None and models_complete(models):
                try:
                    record_discovery_result(cred, models)
                except DataError as e:
                    logger.warning(
                        "provider_model_discovery_not_saved", **error_log_fields(e)
                    )
            return self._gm.success_response({"models": list(models)})
        except (ValueError, ConnectionError) as e:
            # Only the URL checks' own messages are shown. Any other error's
            # text can carry the key (an invalid header repeats its value, and
            # the Gemini listing sends it in the URL), so its class stands in.
            for message in _LISTING_URL_ERRORS:
                if e.args == (message,):
                    return self._gm.bad_request(message)
            logger.warning(
                "fetch_models_refused",
                provider_name=provider_name,
                api_format=api_format,
                error_type=type(e).__name__,
            )
            return self._gm.bad_request(
                f"Failed to fetch models from provider ({type(e).__name__})."
            )
        except Exception as e:
            # Requests wraps a read timeout during response body consumption
            # in ConnectionError rather than raising its Timeout subclass.
            if isinstance(e, http_requests.Timeout) or (
                isinstance(e, http_requests.ConnectionError)
                and isinstance(e.__context__, ReadTimeoutError)
            ):
                logger.warning("fetch_models_timeout")
                return self._gm.custom_error_response(
                    504,
                    "Model lookup timed out. Check the provider's base URL and try "
                    "again, or enter model IDs manually.",
                    code="provider_timeout",
                )
            # The class and status only: an HTTP error's text carries the
            # request URL, and the Gemini listing sends the key in its query.
            response = getattr(e, "response", None)
            status = getattr(response, "status_code", None)
            logger.warning(
                "fetch_models_error", error_type=type(e).__name__, status_code=status
            )
            # Deepgram answers a key that is not valid with 401 (a 403 on its
            # projects check is a valid usage-only key and lists models). That
            # key gets an empty list with the listing's error, not a 502. The
            # code says that the key was refused, as in a connection test.
            if api_format == _DEEPGRAM_API_FORMAT and status == HTTPStatus.UNAUTHORIZED:
                return self._gm.success_response(
                    {
                        "models": [],
                        "error": "Failed to fetch models from provider",
                        "code": "provider_authentication_failed",
                    }
                )
            if status in (401, 403) or key_rejected_as_bad_request(response):
                return self._gm.custom_error_response(
                    502,
                    "Provider denied model lookup. Check the API key and permissions.",
                    code="provider_auth_rejected",
                )
            message = (
                "Model list not found. Check the provider's base URL and API path."
                if status == 404
                else "Could not load the provider's models. Check the base URL or "
                "enter model IDs manually."
            )
            return self._gm.custom_error_response(502, message)

    @validated_request(
        request_serializer=AgentccEmptyRequestSerializer,
        responses={200: ProviderConnectionTestResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="test")
    def test(self, request, pk=None):
        """Report whether the saved credential reaches its provider.

        Only the saved key goes to the saved base URL; nothing in the body is
        read and no model id or secret is returned.
        """
        try:
            cred = self.get_object()
        except (Http404, NotFound):
            return self._gm.not_found("Provider credential not found")

        def outcome(name, message, code=None):
            return self._gm.success_response(
                {"outcome": name, "message": message, "code": code}
            )

        try:
            decrypted = CredentialManager.decrypt(bytes(cred.encrypted_credentials))
        except (TypeError, ValueError):
            return self._gm.custom_error_response(
                400,
                "Saved provider credential could not be decrypted. "
                "Rotate the credential or check the encryption configuration.",
                code=InvalidProviderCredentialContext.code,
            )
        try:
            if not isinstance(decrypted, dict):
                raise InvalidProviderCredentialContext
            fallback = extra_config_secret_fallback(cred.extra_config, decrypted)
            credential_context_strings(
                [
                    decrypted,
                    fallback,
                    _provider_url_auth_values(cred.base_url),
                ]
            )
        except (InvalidProviderCredentialContext, TypeError, ValueError):
            return self._gm.custom_error_response(
                400,
                str(InvalidProviderCredentialContext()),
                code=InvalidProviderCredentialContext.code,
            )
        api_key = decrypted.get("api_key") or fallback.get("api_key", "")
        base_url = cred.base_url.rstrip("/") if cred.base_url else ""
        api_format = cred.api_format or "openai"
        api_path_prefix = stated_api_path_prefix(cred.extra_config)
        if api_format in _SYSTEM_ONE_API_FORMATS:
            return outcome(
                "not_tested",
                "This provider type is not tested from here.",
                "provider_test_unsupported",
            )
        if not api_key:
            return self._gm.bad_request(_MALFORMED_SAVED_KEY)
        if isinstance(api_key, str) and _malformed_key(api_key):
            return self._gm.bad_request(_MALFORMED_SAVED_KEY)
        try:
            if _is_openrouter_provider(cred.provider_name, base_url):
                self._probe_openrouter_key(
                    base_url,
                    api_key,
                    api_path_prefix,
                    refuse_redirects=True,
                )
            elif _is_perplexity_host(base_url) or (
                not base_url
                and (cred.provider_name or "").strip().lower() == "perplexity"
            ):
                # Its models are not listed under the address of its chat calls,
                # so this check is the whole test and every failure of it counts.
                self._probe_key(
                    _KEY_CHECK_URLS[_PERPLEXITY_HOST],
                    api_key,
                    within=_KEY_CHECK_SECONDS,
                )
            else:
                self._refuse_key_of_public_listing(
                    base_url, api_key, provider_name=cred.provider_name
                )
                self._fetch_models_from_provider(
                    cred.provider_name,
                    base_url,
                    api_key,
                    api_format,
                    api_path_prefix,
                    refuse_redirects=True,
                )
            return outcome("connected", "Connected.")
        except InvalidProviderCredentialContext:
            return self._gm.custom_error_response(
                400,
                str(InvalidProviderCredentialContext()),
                code=InvalidProviderCredentialContext.code,
            )
        except _ProviderRedirectRefused:
            return self._gm.custom_error_response(
                400, PROVIDER_REDIRECT_MESSAGE, code="PROVIDER_REDIRECT_REFUSED"
            )
        except InvalidHeader:
            return self._gm.bad_request(_MALFORMED_SAVED_KEY)
        except (
            http_requests.exceptions.RequestException,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
        ) as e:
            return outcome(*_provider_test_error_outcome(e))

    def _refuse_key_of_public_listing(
        self, base_url: str, api_key: str, *, provider_name: str | None = None
    ) -> None:
        """Raise the refusal of a key whose model listing says nothing about it.

        OpenRouter, Hugging Face and Vercel list their models for any key, and
        Perplexity's list is elsewhere. Only their own hosts are asked: another address under the same
        provider name may answer such a path in any way. Any other failure of
        this check is no verdict on the key: the listing goes on and reports
        its own error.
        """
        refusals: tuple[int, ...] = (401, 403)
        try:
            if _is_openrouter_host(base_url):
                self._probe_openrouter_key(base_url, api_key)
            elif _url_host(base_url) == _HUGGING_FACE_ROUTER_HOST or (
                not base_url and (provider_name or "").lower() == "huggingface"
            ):
                refusals = (401,)
                self._probe_key(
                    _HUGGING_FACE_KEY_URL, api_key, within=_KEY_CHECK_SECONDS
                )
            elif _is_vercel_gateway_host(base_url) or (
                not base_url
                and (provider_name or "").lower() in ("vercel", "vercel-ai-gateway")
            ):
                refusals = (401,)
                self._probe_key(
                    _vercel_gateway_key_url(base_url),
                    api_key,
                    base_url=base_url,
                    within=_KEY_CHECK_SECONDS,
                )
            elif _is_perplexity_host(base_url) or (
                not base_url and (provider_name or "").lower() == "perplexity"
            ):
                refusals = (401,)
                self._probe_key(
                    _KEY_CHECK_URLS[_PERPLEXITY_HOST],
                    api_key,
                    within=_KEY_CHECK_SECONDS,
                )
        except http_requests.HTTPError as e:
            if getattr(e.response, "status_code", None) in refusals:
                raise
        except (http_requests.RequestException, _ProviderRedirectRefused):
            logger.info("provider_key_check_skipped")

    def _probe_openrouter_key(
        self,
        base_url: str,
        api_key: str,
        api_path_prefix: str | None = None,
        *,
        refuse_redirects: bool = True,
    ) -> None:
        """Verify an OpenRouter key against /api/v1/key instead of public /models."""
        self._probe_key(
            _openrouter_key_url(base_url, api_path_prefix),
            api_key,
            base_url=base_url,
            refuse_redirects=refuse_redirects,
        )

    def _probe_key(
        self,
        url: str,
        api_key: str,
        *,
        base_url: str = "",
        refuse_redirects: bool = True,
        within: float | None = None,
    ) -> None:
        """Ask a provider about a key and raise its refusal.

        ``base_url`` is the saved or typed address that ``url`` was built from,
        which has to pass the address checks; empty for a fixed address.
        """
        _validate_header_api_key(api_key)
        timeout = (3.05, 15)
        if base_url:
            allow_private = private_provider_urls_allowed()
            ensure_public_http_url(
                base_url,
                PROVIDER_URL_ERROR,
                allow_private=allow_private,
                private_message=PROVIDER_PRIVATE_URL_ERROR,
            )
            http_get = build_ssrf_safe_session(
                _BLOCKED_CONNECTION_ERROR, allow_private=allow_private
            ).get
        else:
            http_get = http_requests.get

        options: dict[str, Any] = {
            "headers": {"Authorization": f"Bearer {api_key}"},
            "timeout": timeout,
            "allow_redirects": not refuse_redirects,
        }
        if within is None:
            response = http_get(url, **options)
        else:
            response = answer_within(within, http_get, url, **options)
        if refuse_redirects:
            _refuse_provider_redirect(response)
        response.raise_for_status()

    def _fetch_models_from_provider(
        self,
        provider_name,
        base_url,
        api_key,
        api_format,
        api_path_prefix=None,
        *,
        refuse_redirects=False,
    ):
        """Call the provider's list-models endpoint and return a sorted list of model IDs.

        Listing models is an identity lookup, not a translation call — so it uses
        the provider's *native* protocol regardless of ``api_format`` (which
        only describes how the gateway translates at runtime). Branches on
        ``provider_name`` first; falls back to ``api_format`` for custom /
        unknown providers.
        """
        # Azure inference addresses deployment names, not catalogue model IDs.
        # Listing deployments requires management-plane credentials this API
        # does not accept. Require explicit deployment names instead of probing
        # a different protocol or presenting unusable catalogue IDs.
        if api_format == "azure":
            return []

        _validate_header_api_key(api_key)

        timeout = (3.05, 15)  # Connect, then read (seconds).

        # Validate user-supplied base_url and use safe session to prevent SSRF
        # (including DNS rebinding).
        if base_url:
            allow_private = private_provider_urls_allowed()
            ensure_public_http_url(
                base_url,
                PROVIDER_URL_ERROR,
                allow_private=allow_private,
                private_message=PROVIDER_PRIVATE_URL_ERROR,
            )
            http = build_ssrf_safe_session(
                _BLOCKED_CONNECTION_ERROR, allow_private=allow_private
            )
        else:
            http = http_requests

        def _http_get(url, *, headers):
            kwargs = {"headers": headers, "timeout": timeout}
            if refuse_redirects:
                kwargs["allow_redirects"] = False
            res = http.get(url, **kwargs)
            if refuse_redirects:
                _refuse_provider_redirect(res)
            return res

        if api_format == _DEEPGRAM_API_FORMAT:
            # Deepgram's /v1/models is public, so /v1/projects validates the key.
            # 403 proves the key authenticated without project:read scope.
            # Empty prefix mirrors the gateway joining /v1/listen and /v1/speak.
            deepgram_base_url = base_url or _DEEPGRAM_BASE_URL
            headers = {"Authorization": f"Token {api_key}"}
            projects_response = _http_get(
                _join_api_endpoint(deepgram_base_url, "", "/v1/projects"),
                headers=headers,
            )
            if projects_response.status_code != HTTPStatus.FORBIDDEN:
                projects_response.raise_for_status()
            response = _http_get(
                _join_api_endpoint(deepgram_base_url, "", "/v1/models"),
                headers=headers,
            )
            response.raise_for_status()
            catalogue = response.json()
            transcription_models = {
                entry["canonical_name"] for entry in catalogue["stt"] if entry["batch"]
            }
            speech_models = {entry["architecture"] for entry in catalogue["tts"]}
            return sorted(transcription_models | speech_models)

        name = (provider_name or "").lower()

        if name == "anthropic" or api_format == "anthropic":
            # Anthropic's catalogue is always at /v1/models, so state "/v1" as
            # the prefix rather than concatenating it: a base URL that already
            # carries one must not produce "/v1/v1/models", and a trailing
            # slash must not produce "//v1/models". Reachable from a custom
            # provider, which can select the anthropic API format.
            url = _join_api_endpoint(
                base_url or "https://api.anthropic.com",
                _DEFAULT_API_PATH_PREFIX,
                "/models",
            )
            return _read_listing(
                http,
                url,
                {"x-api-key": api_key, "anthropic-version": "2023-06-01"},
                timeout,
                lambda data: [m["id"] for m in data.get("data", [])],
                lambda data: _cursor_page(data, "last_id", "after_id"),
                refuse_redirects=refuse_redirects,
            )

        if name in ("google", "gemini", "google_gemini") or api_format in (
            "gemini",
            "google",
        ):
            # base_url is a Gemini-protocol host only in the google/gemini
            # formats. The Google preset can also be saved in the openai format
            # against Google's OpenAI-compatible base (".../v1beta/openai"); its
            # key is still a Google key, so it is listed at Google's own host.
            gemini_base_url = base_url if api_format in ("gemini", "google") else ""
            # No prefix to de-duplicate: the gateway's Gemini provider always
            # appends "/v1beta" to the base URL (gemini/translate.go buildURL),
            # so a base already ending in it fails there and must fail here.
            url = _join_api_endpoint(
                gemini_base_url or "https://generativelanguage.googleapis.com",
                "",
                "/v1beta/models",
            )

            def gemini_ids(data):
                models = []
                for m in data.get("models", []):
                    mname = m.get("name", "")
                    # Strip "models/" prefix
                    if mname.startswith("models/"):
                        mname = mname[len("models/") :]
                    if mname:
                        models.append(mname)
                return models

            return _read_listing(
                http,
                url,
                {"x-goog-api-key": api_key},
                timeout,
                gemini_ids,
                lambda data: _token_page(data, "nextPageToken", "pageToken"),
                refuse_redirects=refuse_redirects,
            )

        if name == "cohere":
            # Cohere native: /v1/models with Bearer auth. Stating "/v1" as the
            # prefix subsumes the old "/compatibility/v1" special case — that
            # base already ends in the prefix, so it lands on the identical URL
            # — and stops any other base ending in "/v1" from doubling it.
            url = _join_api_endpoint(
                base_url or "https://api.cohere.com",
                _DEFAULT_API_PATH_PREFIX,
                "/models",
            )
            # Cohere returns {"models": [{"name": "..."}]}; compat returns OpenAI shape.
            return _read_listing(
                http,
                url,
                {"Authorization": f"Bearer {api_key}"},
                timeout,
                lambda data: (
                    [m["id"] for m in data["data"]]
                    if "data" in data
                    else [m["name"] for m in data.get("models", []) if m.get("name")]
                ),
                lambda data: _token_page(data, "next_page_token", "page_token"),
                refuse_redirects=refuse_redirects,
            )

        # Default: OpenAI-compatible (OpenAI, Groq, Together, Fireworks, Mistral,
        # custom/self-hosted). For the openai format the version segment is the
        # provider's own, so discovery probes the URL the proxy will really use.
        # Every other format reaching here (a custom cohere row, bedrock with an
        # api_key, cartesia) is called without the stated prefix, so
        # it is listed at the default "/v1" whatever prefix the row states: a
        # change to that prefix needs no new key, and must not move the key.
        prefix = (
            api_path_prefix
            if applies_api_path_prefix(api_format)
            else _DEFAULT_API_PATH_PREFIX
        )
        url = _join_api_endpoint(
            base_url
            or _PRESET_DEFAULT_BASE_URLS.get(name, "https://api.openai.com/v1"),
            prefix,
            "/models",
        )
        return _read_listing(
            http,
            url,
            {"Authorization": f"Bearer {api_key}"},
            timeout,
            lambda data: [m["id"] for m in data.get("data", [])],
            lambda data: _cursor_page(data, "last_id", "after"),
            refuse_redirects=refuse_redirects,
        )

    def _push_config_to_gateway(self, org):
        """Returns True if gateway was updated, False if push failed."""
        failed_unexpectedly = False
        try:
            get_or_create_org_config(org)
            synced, version = push_active_org_config(org, push_org_config)
            if not synced and version is None:
                enqueue_org_config_sync_retry(org.id)
            return synced
        except Exception as e:
            logger.warning(
                "config_push_failed", org_id=str(org.id), **error_log_fields(e)
            )
            failed_unexpectedly = True
        if failed_unexpectedly:
            enqueue_org_config_sync_retry(org.id)
        return False
