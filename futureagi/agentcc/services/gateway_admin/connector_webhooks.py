"""Gateway admin calls for the webhooks of a connected app.

The gateway owns the address and the signing secret of every webhook event of a
connection: it derives the one, and derives the other or keeps the vendor's own
sealed. Nothing of them is stored here. A generated secret passes through once,
when a person asks to see it, and a vendor's own only on its way in.
"""

import base64
import hashlib
import hmac
import json
import time

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from agentcc.services.gateway_admin.base import GatewayAdminClient

ACTOR_HEADER = "X-Agentcc-Trigger-Actor-Token"
ACTOR_TTL_SECONDS = 60
_ACTOR_HKDF_SALT = b"agentcc-connector-trigger-actor-scope"
_ACTOR_HKDF_INFO = b"agentcc-connector-trigger-actor-scope/v1"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def actor_token(secret: str, org_id: str, actor: str) -> str:
    """Name the person a personal connection belongs to, for one org and a
    minute. ``secret`` is the channel secret the gateway shares with us."""
    key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_ACTOR_HKDF_SALT,
        info=_ACTOR_HKDF_INFO,
    ).derive(secret.strip().encode())
    payload = {
        "org": org_id,
        "actor": actor,
        "exp": int(time.time()) + ACTOR_TTL_SECONDS,
    }
    signed = "v1." + _b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{signed}.{_b64(hmac.new(key, signed.encode(), hashlib.sha256).digest())}"


def call(
    method: str,
    org_id: str,
    server_id: str,
    path: str = "",
    body: dict | None = None,
    *,
    actor: str | None = None,
) -> dict:
    """Raises ``GatewayClientError``, whose code is the gateway's."""
    answer = GatewayAdminClient().request(
        method,
        f"/-/orgs/{org_id}/connectors/{server_id}/webhook-setup{path}",
        json=body,
        headers={ACTOR_HEADER: actor} if actor else None,
    )
    return answer if isinstance(answer, dict) else {}
