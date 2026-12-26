"""Gateway admin call that hands the gateway the authorization server's public
verification keys (``PUT /-/mcp/oauth/keys``, ``mcp-oauth-keys-push-v1``).

Only public keys ever leave Django: a key carrying a private member is
refused here before anything is sent. An error names the path and the
status, never the body.
"""

from collections.abc import Mapping

import httpx
from pydantic import ValidationError

from agentcc.contracts.gateway_admin import MCPOAuthKeysPush
from agentcc.services import gateway_client
from agentcc.services.gateway_client import GatewayClientError

KEYS_PATH = "/-/mcp/oauth/keys"
# A sign-in may trigger the push; it must never hang on a gateway that is down.
PUSH_TIMEOUT_SECONDS = 3.0
_PRIVATE_MEMBERS = ("d", "p", "q", "k")


def push_keys(payload: Mapping[str, object]) -> None:
    """PUT the public JWK set to the gateway; raises ``GatewayClientError`` unless 2xx."""
    try:
        validated = MCPOAuthKeysPush.model_validate(payload)
    except ValidationError:
        raise GatewayClientError(
            f"{KEYS_PATH}: the payload is not mcp-oauth-keys-push-v1"
        ) from None
    for key in validated.keys:
        if any(member in key for member in _PRIVATE_MEMBERS):
            raise GatewayClientError(f"{KEYS_PATH}: refusing to send a private key")
    response = _KeysClient().put_keys(dict(payload))
    if response.status_code >= 300:
        raise GatewayClientError(
            f"{KEYS_PATH} returned {response.status_code}",
            status_code=response.status_code,
        )


class _KeysClient(gateway_client.GatewayClient):
    def __init__(
        self, base_url: str | None = None, admin_token: str | None = None
    ) -> None:
        # Looked up per instance so patched gateway_client settings apply in tests.
        super().__init__(
            base_url=base_url or gateway_client.AGENTCC_GATEWAY_INTERNAL_URL,
            admin_token=(
                gateway_client.AGENTCC_ADMIN_TOKEN
                if admin_token is None
                else admin_token
            ),
            admin_base_url=base_url or gateway_client.AGENTCC_ADMIN_URL or None,
        )

    def put_keys(self, body: Mapping[str, object]) -> httpx.Response:
        target_base = (
            self.admin_base_url if KEYS_PATH.startswith("/-/") else self.base_url
        )
        try:
            with httpx.Client(timeout=PUSH_TIMEOUT_SECONDS) as client:
                return client.request(
                    "PUT",
                    f"{target_base}{KEYS_PATH}",
                    headers=self._headers(),
                    json=body,
                )
        except httpx.TimeoutException:
            raise GatewayClientError(f"{KEYS_PATH} timed out") from None
        except httpx.HTTPError as e:
            raise GatewayClientError(
                f"{KEYS_PATH} transport error ({type(e).__name__})"
            ) from None
