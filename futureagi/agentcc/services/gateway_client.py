import json
import os
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from datetime import datetime
from urllib.parse import quote

import httpx
import structlog

from agentcc.contracts.gateway_admin import (
    CreateKeyRequest,
    ImportKeysRequest,
    UpdateKeyRequest,
)
from agentcc.contracts.gateway_admin import (
    OrgConfig as GatewayOrgConfig,
)
from tfc.ee_loader import is_cloud_env

logger = structlog.get_logger(__name__)

DEFAULT_TIMEOUT = 10.0
# A channel test waits out the gateway's 10 s delivery bound.
ALERT_CHANNEL_TEST_TIMEOUT = 20.0


def resolve_gateway_public_url():
    return os.environ.get("AGENTCC_GATEWAY_URL", "http://localhost:8090")


def resolve_gateway_internal_url():
    # `AGENTCC_INTERNAL_URL` is the older docker-compose/.env key still used by
    # local stacks. Keep it as a compatibility fallback so container-to-container
    # gateway calls do not silently fall back to localhost inside the backend.
    # An explicit `AGENTCC_GATEWAY_URL` still wins for host-side tools; the
    # default is the in-network port (8090 is only the host-published port).
    return (
        os.environ.get("AGENTCC_GATEWAY_INTERNAL_URL")
        or os.environ.get("AGENTCC_INTERNAL_URL")
        or os.environ.get("AGENTCC_GATEWAY_URL")
        or "http://agentcc-gateway:8080"
    )


def resolve_gateway_admin_url():
    # Admin routes (/-/*) are served on a dedicated internal listener when
    # AGENTCC_ADMIN_URL is configured; otherwise fall back to the internal
    # gateway URL for backwards compatibility.
    return os.environ.get("AGENTCC_ADMIN_URL") or resolve_gateway_internal_url()


# Default gateway address — set via env vars in docker-compose / .env
AGENTCC_GATEWAY_URL = resolve_gateway_public_url()
# Internal URL for container-to-container communication (e.g. http://agentcc-gateway:8080)
AGENTCC_GATEWAY_INTERNAL_URL = resolve_gateway_internal_url()
# Optional dedicated internal URL for gateway admin API calls (e.g. http://agentcc-gateway:8081)
AGENTCC_ADMIN_URL = os.environ.get("AGENTCC_ADMIN_URL", "")
AGENTCC_ADMIN_TOKEN = os.environ.get("AGENTCC_ADMIN_TOKEN", "")
AGENTCC_ADMIN_TOKEN_PREVIOUS = os.environ.get("AGENTCC_ADMIN_TOKEN_PREVIOUS", "")


def _note_missing_admin_token(token):
    """Runs on import, so it fires in every process that loads the module,
    one-off commands included. The compose files and the Helm chart always
    set the token; only on Future AGI Cloud (CLOUD_DEPLOYMENT) is its absence
    worth a warning."""
    if token:
        return
    log = logger.warning if is_cloud_env() else logger.debug
    log("AGENTCC_ADMIN_TOKEN not set — gateway admin API calls will be unauthenticated")


_note_missing_admin_token(AGENTCC_ADMIN_TOKEN)


_GATEWAY_PUBLIC_MESSAGES = {
    "decisions_not_supported": (
        "This gateway version doesn't list decision models. "
        "Update the gateway to use them."
    ),
    "gateway_key_id_missing": "This API key is not registered with the gateway.",
}


# How long a test waits for the next piece of a model's answer. The gateway ends
# a request after 5 minutes at the latest and says why. A test waits a little
# longer, so that a person gets this answer and not one about the wait.
TEST_ANSWER_TIMEOUT = httpx.Timeout(connect=10.0, read=310.0, write=10.0, pool=10.0)


class GatewayClientError(Exception):
    def __init__(
        self,
        message,
        status_code=None,
        error_code=None,
        plain_error_code=None,
        gateway_message=None,
        may_have_acted=False,
    ):
        """``gateway_message`` is the gateway's own sentence: for an operator, not
        for the users of the API, who get ``public_message``. ``may_have_acted``:
        the request was sent and got no answer, so what it asks for may be done."""
        super().__init__(message)
        self.may_have_acted = may_have_acted
        self.gateway_message = gateway_message
        self.status_code = status_code
        self.error_code = error_code or "gateway_error"
        self.plain_error_code = plain_error_code

    @property
    def code(self):
        return self.error_code

    @property
    def public_message(self):
        return _GATEWAY_PUBLIC_MESSAGES.get(
            self.error_code, "The gateway service is temporarily unavailable."
        )


def _required_key_id(key_id) -> str:
    """The ID the gateway knows a key by (``AgentccAPIKey.gateway_key_id``, never
    the row's own ID). A blank one is refused as not found before anything is
    sent: a path with no ID in it is not the path of a key."""
    text = str(key_id or "")
    if not text.strip():
        raise GatewayClientError(
            "The key has no gateway key ID",
            status_code=404,
            error_code="gateway_key_id_missing",
        )
    return text


class GatewaySilentError(GatewayClientError):
    """The gateway took a test request and then sent nothing for too long."""


class GatewayClient:
    """HTTP client for communicating with the Agentcc Go gateway admin API."""

    def __init__(self, base_url, admin_token="", admin_base_url=None):
        self.base_url = base_url.rstrip("/")
        self.admin_base_url = (admin_base_url or base_url).rstrip("/")
        self.admin_token = admin_token
        self._shared = None

    @contextmanager
    def shared_connections(self):
        """The requests in this block share their connections, also those that several
        threads send. A connection of its own costs each request some milliseconds."""
        with httpx.Client(timeout=DEFAULT_TIMEOUT) as self._shared:
            try:
                yield self
            finally:
                self._shared = None

    def _connection(self, timeout):
        if self._shared is not None:
            return nullcontext(self._shared)
        return httpx.Client(timeout=timeout)

    def _headers(self):
        headers = {"Content-Type": "application/json"}
        if self.admin_token:
            headers["Authorization"] = f"Bearer {self.admin_token}"
        return headers

    def _request(
        self,
        method,
        path,
        params=None,
        json_body=None,
        extra_headers=None,
        timeout=DEFAULT_TIMEOUT,
        repeatable=True,
        expected_status=None,
    ):
        """``expected_status`` makes every other status an error, also one below
        400. ``repeatable`` is False for a call that does something new each time
        it is sent. When the connection breaks during the answer, the call may
        have made, run or sent something, and a caller may read
        GatewayClientError as "nothing happened" and tell the user so. Such a
        call raises the transport error instead."""
        target_base = self.admin_base_url if path.startswith("/-/") else self.base_url
        url = f"{target_base}{path}"
        try:
            with self._connection(timeout) as client:
                resp = client.request(
                    method,
                    url,
                    headers={**self._headers(), **(extra_headers or {})},
                    params=params,
                    json=json_body,
                )
            if resp.status_code >= 400 or expected_status not in (
                None,
                resp.status_code,
            ):
                error_code = None
                plain_error_code = None
                gateway_message = None
                try:
                    payload = resp.json()
                    if isinstance(payload, dict):
                        err_obj = payload.get("error")
                        if isinstance(err_obj, dict) and isinstance(
                            err_obj.get("code"), str
                        ):
                            error_code = err_obj["code"]
                        elif isinstance(err_obj, str):
                            plain_error_code = err_obj
                        if isinstance(err_obj, dict) and isinstance(
                            err_obj.get("message"), str
                        ):
                            gateway_message = err_obj["message"]
                        if error_code is None and isinstance(payload.get("code"), str):
                            error_code = payload["code"]
                except (ValueError, TypeError):
                    pass
                raise GatewayClientError(
                    f"Gateway returned {resp.status_code}: {resp.text}",
                    status_code=resp.status_code,
                    error_code=error_code,
                    plain_error_code=plain_error_code,
                    gateway_message=gateway_message,
                )
            return resp.json() if resp.content else {}
        except httpx.ConnectError as e:
            raise GatewayClientError(f"Cannot connect to gateway at {url}: {e}") from e
        except httpx.TimeoutException as e:
            raise GatewayClientError(
                f"Gateway request timed out: {e}",
                may_have_acted=not isinstance(e, httpx.ConnectTimeout),
            ) from e
        except (httpx.NetworkError, httpx.RemoteProtocolError) as e:
            if not repeatable:
                raise
            raise GatewayClientError(
                f"Gateway connection failed: {e}", may_have_acted=True
            ) from e

    # --- Health ---

    def health_check(self):
        return self._request("GET", "/healthz")

    def ready_check(self, timeout=DEFAULT_TIMEOUT):
        return self._request("GET", "/readyz", timeout=timeout)

    def provider_health(self):
        return self._request("GET", "/-/health/providers")

    # --- Config ---

    def get_config(self):
        return self._request("GET", "/-/config")

    def reload_config(self):
        return self._request("POST", "/-/reload")

    # --- Keys ---

    def list_keys(self):
        return self._request("GET", "/-/keys")

    def create_key(
        self,
        name,
        owner="",
        models=None,
        providers=None,
        allowed_ips=None,
        metadata=None,
        metadata_enforcement="off",
        expires_at=None,
        key_type=None,
    ):
        """Create a gateway key. ``expires_at`` (a timezone-aware datetime or
        an RFC 3339 string) makes the gateway refuse the key from that time
        on, even if it is never revoked; None creates a key with no expiry.
        ``key_type`` is for the platform's own mints only (``platform_sandbox``):
        never pass a caller's value."""
        body = CreateKeyRequest(
            key_type=key_type,
            name=name,
            owner=owner or None,
            models=models or None,
            providers=providers or None,
            allowed_ips=allowed_ips or None,
            metadata=_stringify_metadata(metadata) if metadata else None,
            metadata_enforcement=metadata_enforcement,
            expires_at=_expires_at_for_gateway(expires_at),
        ).model_dump(exclude_none=True)
        return self._request("POST", "/-/keys", json_body=body, repeatable=False)

    def get_key(self, key_id):
        return self._request("GET", f"/-/keys/{_required_key_id(key_id)}")

    def revoke_key(self, key_id, sync_version=None, timeout=None):
        """Disable a key. ``sync_version`` is the key's version as disabled
        (see _key_notice_options); ``timeout`` is in seconds, DEFAULT_TIMEOUT
        when not given."""
        return self._request(
            "DELETE",
            f"/-/keys/{_required_key_id(key_id)}",
            **_key_notice_options(sync_version, timeout),
        )

    def import_committed_key(self, payload):
        """Import one committed key hash and return True when the gateway accepted it."""
        res = self.import_keys([payload])
        return isinstance(res, dict) and not res.get("error")

    def revoke_key_confirmed(self, key_id):
        """Revoke a gateway key and return True when the gateway accepted or had already removed it."""
        try:
            self.revoke_key(key_id)
            return True
        except GatewayClientError as exc:
            if exc.status_code == 404:
                return True
            return False

    def import_keys(self, keys):
        """Load keys the gateway lacks, by hash; see gateway_key_payload."""
        body = ImportKeysRequest(keys=keys).model_dump(exclude_none=True)
        return self._request("POST", "/-/keys/sync", json_body=body)

    def update_key(self, key_id, sync_version=None, timeout=None, **kwargs):
        """Send the update-contract fields given in ``kwargs``.
        ``sync_version`` is the key's version as updated (see
        _key_notice_options); ``timeout`` is in seconds, DEFAULT_TIMEOUT when
        not given. ``expires_at`` in ``kwargs`` is the key's expiry, None for
        none; it travels as a query parameter, as ``sync_version`` does."""
        key_id = _required_key_id(key_id)
        body = {}
        for field in (
            "name",
            "owner",
            "models",
            "providers",
            "allowed_ips",
            "metadata",
            "metadata_enforcement",
        ):
            if field in kwargs:
                body[field] = (
                    _stringify_metadata(kwargs[field])
                    if field == "metadata"
                    else kwargs[field]
                )
        body = UpdateKeyRequest.model_validate(body).model_dump(exclude_none=True)
        options = _key_notice_options(sync_version, timeout)
        if "expires_at" in kwargs:
            expires_at = kwargs["expires_at"]
            options.setdefault("params", {})["expires_at"] = (
                expires_at.isoformat() if expires_at else ""
            )
        return self._request("PUT", f"/-/keys/{key_id}", json_body=body, **options)

    # --- Config Management ---

    def update_config(self, config_patch):
        """Send a config patch to the gateway and trigger reload."""
        return self._request("PUT", "/-/config", json_body=config_patch)

    # --- Org Configs (multi-tenant) ---

    def set_org_config(self, org_id, config, *, timeout=DEFAULT_TIMEOUT):
        """Push a per-org config to the gateway."""
        body = GatewayOrgConfig.model_validate(config).model_dump(
            by_alias=True,
            exclude_none=True,
        )
        return self._request(
            "PUT", f"/-/orgs/{org_id}/config", json_body=body, timeout=timeout
        )

    def delete_org_config(self, org_id):
        """Remove a per-org config from the gateway."""
        return self._request("DELETE", f"/-/orgs/{org_id}/config")

    def get_org_config(self, org_id):
        """Fetch a per-org config from the gateway."""
        return self._request("GET", f"/-/orgs/{org_id}/config")

    def get_all_org_configs(self):
        """Fetch all per-org configs from the gateway."""
        return self._request("GET", "/-/orgs/configs")

    # --- Bundle Admin Sync (HTTP push; works across isolated Redis DBs) ---

    def set_bundle_freeze(self, frozen: bool, *, reason: str = "", actor: str = ""):
        """Toggle the gateway's bundle promo kill-switch over authenticated HTTP."""
        body = {
            "frozen": bool(frozen),
            "reason": str(reason or ""),
        }
        if actor:
            body["actor"] = str(actor)
        return self._request("POST", "/-/bundle/freeze", json_body=body)

    def set_bundle_revocation(
        self,
        org_id: str,
        *,
        user_id: str = "",
        subject: str = "",
        revoked: bool = True,
        reason: str = "",
    ):
        """Revoke or restore bundle access on the gateway over authenticated HTTP."""
        body = {
            "org_id": str(org_id or ""),
            "revoked": bool(revoked),
            "reason": str(reason or ""),
        }
        if user_id:
            body["user_id"] = str(user_id)
        if subject:
            body["subject"] = str(subject)
        return self._request("POST", "/-/bundle/revoke", json_body=body)

    # --- Chat Completions (for playground testing) ---

    @staticmethod
    def _build_chat_completion_request(
        prompt,
        model,
        api_key,
        *,
        system_prompt=None,
        cache_control=None,
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=None,
        top_p=None,
        reasoning_effort=None,
        stream=False,
    ):
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        body: dict = {"model": model, "messages": messages}
        if stream:
            body["stream"] = True
        if temperature is not None:
            body["temperature"] = temperature
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if top_p is not None:
            body["top_p"] = top_p
        if reasoning_effort is not None:
            body["reasoning_effort"] = reasoning_effort
        if tools:
            body["tools"] = tools
        if tool_choice is not None:
            body["tool_choice"] = tool_choice
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        if cache_control:
            headers["Cache-Control"] = cache_control
        return body, headers

    def send_chat_completion(
        self,
        prompt,
        model,
        api_key,
        system_prompt=None,
        cache_control=None,
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=None,
        top_p=None,
        reasoning_effort=None,
    ):
        """Send a real chat completion request through the gateway.

        Returns (status_code, body_dict, headers_dict) — does NOT raise on
        guardrail blocks (446) or warnings (246) so the caller can inspect them.
        """
        url = f"{self.base_url}/v1/chat/completions"
        body, headers = self._build_chat_completion_request(
            prompt=prompt,
            model=model,
            api_key=api_key,
            system_prompt=system_prompt,
            cache_control=cache_control,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
            top_p=top_p,
            reasoning_effort=reasoning_effort,
            stream=False,
        )
        try:
            with httpx.Client(timeout=TEST_ANSWER_TIMEOUT) as client:
                resp = client.post(url, json=body, headers=headers)
            resp_body = resp.json() if resp.content else {}
            resp_headers = dict(resp.headers)
            return resp.status_code, resp_body, resp_headers
        except httpx.ConnectError as e:
            raise GatewayClientError(f"Cannot connect to gateway at {url}: {e}") from e
        except httpx.ReadTimeout as e:
            raise GatewaySilentError("No answer came in time") from e
        except httpx.TimeoutException as e:
            raise GatewayClientError(f"Gateway request timed out: {e}") from e

    @contextmanager
    def stream_chat_completion(
        self,
        prompt,
        model,
        api_key,
        system_prompt=None,
        cache_control=None,
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=None,
        top_p=None,
        reasoning_effort=None,
    ):
        """Open a streaming chat completion response through the gateway."""
        url = f"{self.base_url}/v1/chat/completions"
        body, headers = self._build_chat_completion_request(
            prompt=prompt,
            model=model,
            api_key=api_key,
            system_prompt=system_prompt,
            cache_control=cache_control,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
            top_p=top_p,
            reasoning_effort=reasoning_effort,
            stream=True,
        )
        try:
            with httpx.Client(timeout=TEST_ANSWER_TIMEOUT) as client:
                with client.stream("POST", url, json=body, headers=headers) as resp:
                    yield resp
        except httpx.ConnectError as e:
            raise GatewayClientError(f"Cannot connect to gateway at {url}: {e}") from e
        except httpx.ReadTimeout as e:
            raise GatewaySilentError("No answer came in time") from e
        except httpx.TimeoutException as e:
            raise GatewayClientError(f"Gateway request timed out: {e}") from e

    # --- Batch API ---

    @staticmethod
    def _batch_owner_headers(owner):
        # Omit the header for direct clients acting as their gateway credential.
        # The multi-tenant views supply the authenticated organization instead.
        if owner is None or owner == "":
            return {}
        return {"X-Agentcc-Batch-Owner": str(owner)}

    def submit_batch(self, requests, max_concurrency=5, owner=None):
        return self._request(
            "POST",
            "/-/batches",
            json_body={"requests": requests, "max_concurrency": max_concurrency},
            extra_headers=self._batch_owner_headers(owner),
            repeatable=False,
        )

    @staticmethod
    def _batch_lookup_params(batch_id, org_id):
        # The admin token reads and cancels a batch as the organization named
        # by org_id; the gateway finds only a batch of exactly that
        # organization. Without one it finds only batches of no organization.
        params = {"batch_id": batch_id}
        if org_id:
            params["org_id"] = str(org_id)
        return params

    def get_batch(self, batch_id, org_id=None):
        return self._request(
            "GET",
            f"/-/batches/{quote(batch_id, safe='')}",
            params=self._batch_lookup_params(batch_id, org_id),
        )

    def list_delegated_batches(self):
        """List batches tracked on the gateway for reconciliation."""
        return self._request("GET", "/-/batches")

    def cancel_batch(self, batch_id, org_id=None):
        return self._request(
            "POST",
            f"/-/batches/{quote(batch_id, safe='')}/cancel",
            params=self._batch_lookup_params(batch_id, org_id),
        )

    # --- MCP ---

    def key_limits(self, key_id, org_id=None):
        """The limits and usage of the key the gateway knows as ``key_id``."""
        key_id = _required_key_id(key_id)
        params = {"key_id": key_id}
        if org_id is not None:
            params["org_id"] = str(org_id)
            try:
                payload = self._request(
                    "GET",
                    f"/-/orgs/{quote(str(org_id), safe='')}/limits/usage",
                    params=params,
                )
            except GatewayClientError as exc:
                if exc.status_code not in (404, 405):
                    raise
                payload = self._request(
                    "GET", f"/-/keys/{quote(key_id, safe='')}/limits"
                )
        else:
            payload = self._request("GET", f"/-/keys/{quote(key_id, safe='')}/limits")
        if not isinstance(payload, dict):
            payload = {}
        result = {**payload, "object": "gateway.limits", "key_id": key_id}
        result.setdefault("rate_limits", {})
        result.setdefault("budgets", [])
        result.setdefault("credits", {})
        result.setdefault("account_pools", [])
        if "reset_at" in result and "resets_at" not in result:
            result["resets_at"] = result.pop("reset_at")
        return result

    def mcp_status(self, org_id: str | None = None):
        """Get org-scoped live MCP runtime status from the gateway."""
        params = {"org_id": str(org_id).strip()} if org_id else None
        return self._request("GET", "/-/mcp/status", params=params)

    def mcp_probe(self, payload):
        """Probe an upstream MCP server through the gateway egress guard."""
        return self._request("POST", "/-/mcp/probe", json_body=payload)

    def mcp_tools(self, org_id=None, vs=None):
        """Get registered MCP tools for an organization and optional virtual server."""
        params = {}
        if org_id is not None:
            params["org_id"] = str(org_id)
        if vs:
            params["vs"] = vs
        return self._request("GET", "/-/mcp/tools", params=params or None)

    def mcp_test_tool(self, name, arguments=None):
        """Execute an MCP tool call in the playground."""
        return self._request(
            "POST",
            "/-/mcp/test",
            json_body={"name": name, "arguments": arguments or {}},
            repeatable=False,
        )

    def mcp_call_tool(
        self,
        *,
        org_id: str,
        name: str,
        arguments: Mapping[str, object] | None = None,
        vs: str | None = None,
        timeout: float = 30.0,
        test_run: bool = False,
    ) -> dict[str, object]:
        """Execute an org-scoped MCP tool call through the gateway.

        ``test_run`` is only for a person who tries a tool: the virtual server's
        tool call limits do not count such a call. Every other caller leaves it off.
        """
        normalized_org_id = str(org_id or "").strip()
        normalized_name = str(name or "").strip()
        if not normalized_org_id:
            raise ValueError("org_id is required")
        if not normalized_name:
            raise ValueError("tool name is required")
        body: dict[str, object] = {
            "org_id": normalized_org_id,
            "name": normalized_name,
            "arguments": dict(arguments) if arguments else {},
        }
        if vs:
            body["vs"] = vs
        if test_run:
            body["test_run"] = True
        result = self._request(
            "POST",
            "/-/mcp/test",
            json_body=body,
            timeout=timeout,
            repeatable=False,
        )
        return result if isinstance(result, dict) else {}

    def mcp_resources(self, org_id: str | None = None):
        """Get registered MCP resources for org_id."""
        params = {"org_id": str(org_id).strip()} if org_id else None
        return self._request("GET", "/-/mcp/resources", params=params)

    def mcp_prompts(self, org_id: str | None = None):
        """Get registered MCP prompts for org_id."""
        params = {"org_id": str(org_id).strip()} if org_id else None
        return self._request("GET", "/-/mcp/prompts", params=params)

    def mcp_read_resource(self, org_id, uri, vs=None):
        """Read an MCP resource via the org-scoped admin endpoint, through the
        virtual server ``vs`` when it is given."""
        body = {"org_id": str(org_id), "uri": uri}
        if vs:
            body["vs"] = vs
        return self._request("POST", "/-/mcp/resources/read", json_body=body)

    def mcp_get_prompt(self, org_id, name, arguments=None, vs=None):
        """Render an MCP prompt via the org-scoped admin endpoint, through the
        virtual server ``vs`` when it is given."""
        body = {"org_id": str(org_id), "name": name, "arguments": arguments or {}}
        if vs:
            body["vs"] = vs
        return self._request("POST", "/-/mcp/prompts/get", json_body=body)

    def get_run_guard(self, org_id: str, run_id: str):
        """Read run-guard state for ``run_id`` under ``org_id``."""
        return self._request(
            "GET",
            f"/-/orgs/{quote(str(org_id), safe='')}/runs/{quote(str(run_id), safe='')}/guard",
        )

    def stop_run(self, org_id: str, run_id: str, *, reason: str | None = None):
        """Stop ``run_id`` under ``org_id`` with an optional operator reason."""
        body = {"reason": reason} if reason is not None else {}
        return self._request(
            "POST",
            f"/-/orgs/{quote(str(org_id), safe='')}/runs/{quote(str(run_id), safe='')}/stop",
            json_body=body,
        )

    def resume_run(self, org_id: str, run_id: str):
        """Resume ``run_id`` under ``org_id`` with a fresh tool-call allowance."""
        return self._request(
            "POST",
            f"/-/orgs/{quote(str(org_id), safe='')}/runs/{quote(str(run_id), safe='')}/resume",
            json_body={},
        )

    # --- Account Pools (Connected Accounts) ---

    def account_pools_request(
        self,
        method,
        path,
        *,
        headers=None,
        params=None,
        json_body=None,
        timeout=20.0,
    ):
        """Forward a Connected Accounts request to the gateway admin route."""
        if not self.admin_token:
            raise GatewayClientError(
                "Gateway admin token is not configured.",
                status_code=503,
                error_code="gateway_unavailable",
            )
        target_base = self.admin_base_url if path.startswith("/-/") else self.base_url
        url = f"{target_base}{path}"
        request_headers = self._headers()
        request_headers["X-Gateway-Admin-Token"] = self.admin_token
        for name, value in (headers or {}).items():
            if name.lower() not in ("authorization", "x-gateway-admin-token"):
                request_headers[name] = value
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.request(
                    method,
                    url,
                    headers=request_headers,
                    params=params,
                    json=json_body,
                )
            try:
                body = resp.json() if resp.content else {}
            except ValueError:
                body = None
            return resp.status_code, body
        except httpx.TimeoutException as e:
            raise GatewayClientError(
                f"Gateway request timed out: {e}",
                status_code=504,
                error_code="timeout",
            ) from e
        except httpx.HTTPError as e:
            raise GatewayClientError(
                f"Gateway request failed: {e}",
                status_code=502,
                error_code="gateway_unavailable",
            ) from e

    # --- Metrics ---

    def get_metrics(self):
        return self._request("GET", "/-/metrics")

    def get_org_models(self, org_id):
        """GET /-/orgs/{org_id}/models -- enriched models visible to the org."""
        encoded_org = quote(str(org_id), safe="")
        return self._request("GET", f"/-/orgs/{encoded_org}/models")

    def get_decision_models(self, org_id):
        """The org's BYOK decision catalog, using the gateway's public projection.

        An internal key cannot list /v1/decisions/models: that route needs a
        customer key. The admin sibling reads the same catalog for this org
        without creating a key or falling back to node-wide providers.
        """
        encoded_org = quote(str(org_id), safe="")
        try:
            listing = self._request("GET", f"/-/orgs/{encoded_org}/decisions/models")
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise GatewayClientError("Invalid gateway response.", 502) from error
        except GatewayClientError as error:
            if error.status_code == 404 and error.error_code == "not_found":
                raise GatewayClientError(
                    "Gateway has no decision-model listing.",
                    501,
                    "decisions_not_supported",
                ) from error
            raise
        if (
            not isinstance(listing, dict)
            or listing.get("object") != "list"
            or not isinstance(listing.get("data"), list)
        ):
            raise GatewayClientError("Invalid gateway response.", 502)
        return listing

    def get_catalog(self):
        return self._request("GET", "/-/catalog")

    def test_alert_channel(self, org_id, channel):
        """POST /-/orgs/{org_id}/alerting/channels/test -- send one sample alert.

        The gateway gives a delivery up to 10 s, so this waits longer.
        """
        encoded_org = quote(str(org_id), safe="")
        return self._request(
            "POST",
            f"/-/orgs/{encoded_org}/alerting/channels/test",
            json_body={"channel": channel},
            timeout=ALERT_CHANNEL_TEST_TIMEOUT,
            repeatable=False,
        )

    def get_org_credits(self, org_id):
        encoded_org = quote(str(org_id), safe="")
        return self._request("GET", f"/-/orgs/{encoded_org}/credits")

    def get_tag_budgets(self, org_id, *, timeout=DEFAULT_TIMEOUT):
        """GET /-/orgs/{org_id}/budgets/tags -- what each tag budget counted."""
        encoded_org = quote(str(org_id), safe="")
        return self._request(
            "GET", f"/-/orgs/{encoded_org}/budgets/tags", timeout=timeout
        )

    def get_cap_daily(self, org_id, day):
        """GET /-/orgs/{org_id}/caps/daily?day=YYYY-MM-DD -- read-only daily cap counters."""
        encoded_org = quote(str(org_id), safe="")
        return self._request(
            "GET", f"/-/orgs/{encoded_org}/caps/daily", params={"day": str(day)}
        )


def get_gateway_client():
    """Factory: create a GatewayClient from environment variables."""
    admin_url = (
        os.environ.get("AGENTCC_ADMIN_URL")
        or AGENTCC_ADMIN_URL
        or AGENTCC_GATEWAY_INTERNAL_URL
    )
    return GatewayClient(
        base_url=AGENTCC_GATEWAY_INTERNAL_URL,
        admin_token=AGENTCC_ADMIN_TOKEN,
        admin_base_url=admin_url,
    )


def _key_notice_options(sync_version, timeout):
    """The extra request options of a key notice: the key's version as the
    ``sync_version`` query parameter, and a timeout. Empty when neither is
    given, so an unversioned notice is sent exactly as before.

    The version travels as a query parameter, not in the body: a gateway that
    predates versions refuses a body field it does not know, but ignores a
    parameter and applies the notice as before.
    """
    options = {}
    if sync_version is not None:
        options["params"] = {"sync_version": str(int(sync_version))}
    if timeout is not None:
        options["timeout"] = timeout
    return options


def _stringify_metadata(metadata):
    """Gateway key metadata is a map[string]string; keep local JSON flexible."""
    if not isinstance(metadata, dict):
        return {}

    normalized = {}
    for key, value in metadata.items():
        if value is None:
            continue
        if isinstance(value, str):
            normalized[str(key)] = value
        elif isinstance(value, bool):
            normalized[str(key)] = "true" if value else "false"
        elif isinstance(value, (dict, list)):
            normalized[str(key)] = json.dumps(
                value, sort_keys=True, separators=(",", ":")
            )
        else:
            normalized[str(key)] = str(value)
    return normalized


def _expires_at_for_gateway(expires_at):
    """``expires_at`` as the gateway's key create takes it: an RFC 3339
    string, or None for a key with no expiry.

    A datetime must carry a timezone: without one its ISO form names no
    instant, and the gateway refuses it. A string is sent as given; the
    gateway refuses one that is not RFC 3339 or is already past.
    """
    if expires_at is None:
        return None
    if isinstance(expires_at, datetime):
        if expires_at.utcoffset() is None:
            raise ValueError("expires_at must be a timezone-aware datetime")
        return expires_at.isoformat()
    if isinstance(expires_at, str):
        return expires_at
    raise TypeError("expires_at must be a datetime or an ISO 8601 string")
