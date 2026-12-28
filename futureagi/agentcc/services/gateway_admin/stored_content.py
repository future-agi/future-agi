"""Gateway admin calls about what the gateway stores for an organization.

A gateway without Redis keeps uploaded files and stored responses in its state
folder, where they stay when the organization is erased here.
"""

from typing import Any
from urllib.parse import quote

from agentcc.services.gateway_admin.base import GatewayAdminClient
from agentcc.services.gateway_client import GatewayClientError

# The gateway answers after the last file is off its disk. The caller's
# transaction is open meanwhile, and a database may end one that is idle for 60 s.
REMOVE_TIMEOUT_SECONDS = 50.0


def _path(org_id: str) -> str:
    return f"/-/orgs/{quote(str(org_id), safe='')}/stored-content"


def remove(org_id: str) -> dict[str, Any]:
    """What the gateway removed: ``files``, ``responses`` and ``damaged_left``,
    the damaged records that do not say whose they are.

    Raises ``GatewayClientError`` unless the gateway confirms that none of the
    organization's files, responses and batches is left. Calling it again is safe."""
    try:
        answer = GatewayAdminClient().request(
            "DELETE",
            _path(org_id),
            timeout=REMOVE_TIMEOUT_SECONDS,
            expected_status=200,
        )
    except ValueError:  # not JSON
        answer = None
    if (
        not isinstance(answer, dict)
        or answer.get("org_id") != str(org_id)
        or type(answer.get("files")) is not int
        or type(answer.get("responses")) is not int
    ):
        raise GatewayClientError(
            "The answer does not say that the organization's content is removed",
            status_code=200,
        )
    return answer


def resume(org_id: str) -> None:
    """Let the gateway take files and responses of the organization again: after
    ``remove`` it refuses them for an hour."""
    GatewayAdminClient().request("POST", f"{_path(org_id)}/resume")
