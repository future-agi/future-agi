"""The part of an organization's erasure that happens in the LLM gateway."""

from typing import Any

import httpx

from accounts.services.hard_erase import HardEraseRefused


def remove_gateway_content(organization_id: object) -> dict[str, Any]:
    """Remove the organization's uploaded files and stored responses from the
    gateway, and return its answer.

    Call it as the last step inside the transaction that erases the rows: when
    the gateway does not confirm, the refusal rolls them back, so the erasure
    can be repeated."""
    from agentcc.services.gateway_admin import stored_content
    from agentcc.services.gateway_client import GatewayClientError

    try:
        return stored_content.remove(str(organization_id))
    except (GatewayClientError, httpx.HTTPError, ValueError) as error:
        status = getattr(error, "status_code", None)
        reason = f"it answered {status}" if status else "it did not answer"
        raise HardEraseRefused(
            "Hard erase refused: the gateway did not confirm that the "
            f"organization's files and responses are removed ({reason}). "
            "The organization is still there; try again when the gateway runs"
        ) from error
