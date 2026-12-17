import json
import os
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
# The gateway gives a probe up to 15 seconds; this leaves it room to answer.
MCP_PROBE_TIMEOUT = 20.0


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


class GatewayClientError(Exception):
    def __init__(self, message, status_code=None, error_code=None):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code or "gateway_error"


def gateway_error_code(body):
    """The error code of a gateway error reply, or "".

    The admin API sends either ``{"error": "<code>"}`` or
    ``{"error": {"code": "<code>", ...}}``.
    """
    if not isinstance(body, dict):
        return ""
    error = body.get("error")
    if isinstance(error, dict):
        error = error.get("code")
    return error if isinstance(error, str) else ""


class GatewayClient:
    """HTTP client for communicating with the Agentcc Go gateway admin API."""

    def __init__(self, base_url, admin_token="", admin_base_url=None):
        self.base_url = base_url.rstrip("/")
        self.admin_base_url = (admin_base_url or base_url).rstrip("/")
        self.admin_token = admin_token

    def _headers(self):
        headers = {"Content-Type": "application/json"}
        if self.admin_token:
            headers["Authorization"] = f"Bearer {self.admin_token}"
        return headers

    def _request(self, method, path, params=None, json_body=None, extra_headers=None):
        target_base = self.admin_base_url if path.startswith("/-/") else self.base_url
        url = f"{target_base}{path}"
        try:
            with httpx.Client(timeout=DEFAULT_TIMEOUT) as client:
                resp = client.request(
                    method,
                    url,
                    headers={**self._headers(), **(extra_headers or {})},
                    params=params,
                    json=json_body,
                )
            if resp.status_code >= 400:
                error_code = None
                try:
                    payload = resp.json()
                    if isinstance(payload, dict):
                        err_obj = payload.get("error")
                        if isinstance(err_obj, dict) and isinstance(
                            err_obj.get("code"), str
                        ):
                            error_code = err_obj["code"]
                        elif isinstance(payload.get("code"), str):
                            error_code = payload["code"]
                except (ValueError, TypeError):
                    pass
                raise GatewayClientError(
                    f"Gateway returned {resp.status_code}: {resp.text}",
                    status_code=resp.status_code,
                    error_code=error_code,
                )
            return resp.json() if resp.content else {}
        except httpx.ConnectError as e:
            raise GatewayClientError(f"Cannot connect to gateway at {url}: {e}") from e
        except httpx.TimeoutException as e:
            raise GatewayClientError(f"Gateway request timed out: {e}") from e

    # --- Health ---

    def health_check(self):
        return self._request("GET", "/healthz")

    def ready_check(self):
        return self._request("GET", "/readyz")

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
        metadata=None,
        metadata_enforcement="off",
        expires_at=None,
    ):
        """Create a gateway key. ``expires_at`` (a timezone-aware datetime or
        an RFC 3339 string) makes the gateway refuse the key from that time
        on, even if it is never revoked; None creates a key with no expiry."""
        body = CreateKeyRequest(
            name=name,
            owner=owner or None,
            models=models or None,
            providers=providers or None,
            metadata=_stringify_metadata(metadata) if metadata else None,
            metadata_enforcement=metadata_enforcement,
            expires_at=_expires_at_for_gateway(expires_at),
        ).model_dump(exclude_none=True)
        return self._request("POST", "/-/keys", json_body=body)

    def get_key(self, key_id):
        return self._request("GET", f"/-/keys/{key_id}")

    def revoke_key(self, key_id):
        return self._request("DELETE", f"/-/keys/{key_id}")

    def import_keys(self, keys):
        """Load keys the gateway lacks, by hash; see gateway_key_payload."""
        body = ImportKeysRequest(keys=keys).model_dump(exclude_none=True)
        return self._request("POST", "/-/keys/sync", json_body=body)

    def update_key(self, key_id, **kwargs):
        body = {}
        for field in (
            "name",
            "owner",
            "models",
            "providers",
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
        return self._request("PUT", f"/-/keys/{key_id}", json_body=body)

    # --- Config Management ---

    def update_config(self, config_patch):
        """Send a config patch to the gateway and trigger reload."""
        return self._request("PUT", "/-/config", json_body=config_patch)

    # --- Org Configs (multi-tenant) ---

    def set_org_config(self, org_id, config):
        """Push a per-org config to the gateway."""
        body = GatewayOrgConfig.model_validate(config).model_dump(
            by_alias=True,
            exclude_none=True,
        )
        return self._request("PUT", f"/-/orgs/{org_id}/config", json_body=body)

    def delete_org_config(self, org_id):
        """Remove a per-org config from the gateway."""
        return self._request("DELETE", f"/-/orgs/{org_id}/config")

    def get_org_config(self, org_id):
        """Fetch a per-org config from the gateway."""
        return self._request("GET", f"/-/orgs/{org_id}/config")

    def get_all_org_configs(self):
        """Fetch all per-org configs from the gateway."""
        return self._request("GET", "/-/orgs/configs")

    # --- Chat Completions (for playground testing) ---

    def send_chat_completion(
        self,
        prompt,
        model,
        api_key,
        system_prompt=None,
        cache_control=None,
        tools=None,
        tool_choice=None,
    ):
        """Send a real chat completion request through the gateway.

        Returns (status_code, body_dict, headers_dict) — does NOT raise on
        guardrail blocks (446) or warnings (246) so the caller can inspect them.
        """
        url = f"{self.base_url}/v1/chat/completions"
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        body: dict = {"model": model, "messages": messages}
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
        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.post(url, json=body, headers=headers)
            resp_body = resp.json() if resp.content else {}
            resp_headers = dict(resp.headers)
            return resp.status_code, resp_body, resp_headers
        except httpx.ConnectError as e:
            raise GatewayClientError(f"Cannot connect to gateway at {url}: {e}") from e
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
        )

    def get_batch(self, batch_id, owner=None):
        return self._request(
            "GET",
            f"/-/batches/{batch_id}",
            params={"batch_id": batch_id},
            extra_headers=self._batch_owner_headers(owner),
        )

    def cancel_batch(self, batch_id, owner=None):
        return self._request(
            "POST",
            f"/-/batches/{batch_id}/cancel",
            params={"batch_id": batch_id},
            extra_headers=self._batch_owner_headers(owner),
        )

    # --- MCP ---

    def mcp_status(self):
        """Get MCP gateway status: enabled, sessions, tools, servers."""
        return self._request("GET", "/-/mcp/status")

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
        )

    def mcp_resources(self):
        """Get all registered MCP resources."""
        return self._request("GET", "/-/mcp/resources")

    def mcp_prompts(self):
        """Get all registered MCP prompts."""
        return self._request("GET", "/-/mcp/prompts")

    # --- MCP admin, scoped to one organization ---

    def _mcp_admin_request(
        self, method, path, *, params=None, json_body=None, timeout=DEFAULT_TIMEOUT
    ):
        """Send one org-scoped MCP admin call and return ``(status, body)``.

        ``body`` is the decoded JSON reply, or None when there is none. Any
        status is returned as it is, so the caller can tell the gateway's
        error codes apart (see ``gateway_error_code``). A call that gets no
        reply raises ``GatewayClientError``: 504 on a timeout, else 502.
        """
        url = f"{self.base_url}{path}"
        try:
            with httpx.Client(timeout=timeout) as client:
                resp = client.request(
                    method,
                    url,
                    headers=self._headers(),
                    params=params,
                    json=json_body,
                )
        except httpx.TimeoutException as e:
            raise GatewayClientError(
                "Gateway request timed out",
                status_code=504,
                error_code="timeout",
            ) from e
        except httpx.HTTPError as e:
            raise GatewayClientError(
                f"Gateway request failed: {type(e).__name__}",
                status_code=502,
                error_code="gateway_unavailable",
            ) from e
        try:
            body = resp.json() if resp.content else None
        except ValueError:
            body = None
        return resp.status_code, body

    def mcp_served_tools(self, org_id, vs="", key_id="", server_id=""):
        """The tools the gateway serves ``org_id``, optionally narrowed to one
        virtual server, key or upstream server: ``(status, body)``."""
        params = {"org_id": org_id}
        for name, value in (("vs", vs), ("key_id", key_id), ("server_id", server_id)):
            if value:
                params[name] = value
        return self._mcp_admin_request("GET", "/-/mcp/served-tools", params=params)

    def mcp_approvals(self, org_id, status="", cursor="", limit=None):
        """``org_id``'s MCP approvals: ``(status, body)``."""
        params = {"org_id": org_id}
        if status:
            params["status"] = status
        if cursor:
            params["cursor"] = cursor
        if limit is not None:
            params["limit"] = str(limit)
        return self._mcp_admin_request("GET", "/-/mcp/approvals", params=params)

    def mcp_approval_decision(self, org_id, approval_id, decision, actor, args_hash=""):
        """Approve or deny one of ``org_id``'s pending approvals:
        ``(status, body)``. The gateway answers 404 for an approval of
        another organization."""
        body = {"org_id": org_id, "decision": decision, "actor": actor}
        if args_hash:
            body["args_hash"] = args_hash
        return self._mcp_admin_request(
            "POST",
            f"/-/mcp/approvals/{quote(approval_id, safe='')}/decision",
            json_body=body,
        )

    def mcp_probe(self, org_id, probe):
        """Test an upstream MCP URL for ``org_id``: ``(status, body)``.

        ``probe`` holds the url, transport, auth, catalog_ref and
        part_values to send. Nothing is stored by the gateway.
        """
        return self._mcp_admin_request(
            "POST",
            "/-/mcp/probe",
            json_body={**probe, "org_id": org_id},
            timeout=MCP_PROBE_TIMEOUT,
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
        url = f"{self.base_url}{path}"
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
