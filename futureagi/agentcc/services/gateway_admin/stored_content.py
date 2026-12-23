"""Gateway admin call that removes what the gateway stores for an organization.

A gateway without Redis keeps uploaded files and stored responses in its state
folder, where they stay when the organization is erased here.
"""

from typing import Any, cast
from urllib.parse import quote

from agentcc.services.gateway_admin.base import GatewayAdminClient

# The gateway answers after the last file is off its disk.
REMOVE_TIMEOUT_SECONDS = 120.0


def remove(org_id: str) -> dict[str, Any]:
    """What the gateway removed: ``files``, ``responses`` and ``damaged_left``,
    the damaged records that do not say whose they are.

    Raises ``GatewayClientError`` unless the gateway confirms that none of the
    organization's files and responses is left. Calling it again is safe."""
    path = f"/-/orgs/{quote(str(org_id), safe='')}/stored-content"
    answer = GatewayAdminClient().request(
        "DELETE", path, timeout=REMOVE_TIMEOUT_SECONDS
    )
    return cast(dict[str, Any], answer)
