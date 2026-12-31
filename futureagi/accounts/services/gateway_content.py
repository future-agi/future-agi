"""The part of an organization's erasure that happens in the LLM gateway."""

from typing import Any

import httpx
import structlog
from django.db import IntegrityError, connection

from accounts.services.hard_erase import HardEraseRefused

logger = structlog.get_logger(__name__)

_MESSAGE_LIMIT = 600

# With these error codes the gateway has not begun to remove anything.
_NOT_BEGUN = {"state_folder_not_in_use", "state_folder_left_behind"}
# With this one it could not remove everything, or could not begin.
_INCOMPLETE = "stored_content_left"


def _why(error: Exception) -> tuple[str, bool]:
    """Why the gateway did not confirm, and whether it can have removed files."""
    status = getattr(error, "status_code", None)
    code = getattr(error, "error_code", "")
    if status in (401, 403):
        return (
            "it does not accept the admin token of this command: set "
            "AGENTCC_ADMIN_TOKEN for both and restart"
        ), False
    if status in (404, 405):
        return "it is too old for this: update it", False
    if isinstance(error.__cause__, httpx.ConnectError):
        return "it cannot be reached", False
    reason = f"it answered {status}" if status else "its answer did not come"
    message = getattr(error, "gateway_message", None)
    if message:
        reason += f": {' '.join(message.split())[:_MESSAGE_LIMIT]}"
    return reason, code not in _NOT_BEGUN


def still_refused(organization_id: object) -> str:
    """What an operator needs when the gateway may go on refusing the
    organization's files after an erasure that did not happen."""
    return (
        "The gateway can refuse new files and responses of the organization for up "
        "to an hour. To end that, send it POST "
        f"/-/orgs/{organization_id}/stored-content/resume with its admin token"
    )


def require_commit_possible() -> None:
    """Refuse now what the database would refuse only at the commit. Call it
    inside the erase's transaction before a step that cannot be undone."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    except IntegrityError as error:
        raise HardEraseRefused(
            "Hard erase refused: other rows still point at the organization. "
            f"Nothing was changed. {error}"
        ) from error


def remove_gateway_content(organization_id: object) -> dict[str, Any]:
    """Remove the organization's uploaded files and stored responses from the
    gateway, and return its answer.

    Call it as the last step inside the transaction that erases the rows: when
    the gateway does not confirm, the refusal rolls them back, so the erasure can
    be repeated. The files do not come back, so the database checks before the
    call what it would check at the commit. When the commit fails all the same,
    call ``resume_gateway_content``."""
    from agentcc.services.gateway_admin import stored_content
    from agentcc.services.gateway_client import GatewayClientError

    require_commit_possible()
    org_id = str(organization_id)
    try:
        return stored_content.remove(org_id)
    except (GatewayClientError, httpx.HTTPError) as error:
        reason, removed_some = _why(error)
        text = (
            "Hard erase refused: the gateway did not confirm that the "
            f"organization's files and responses are removed ({reason}). "
            "The organization is still there"
        )
        if not removed_some:
            raise HardEraseRefused(f"{text}, with its files") from error
        text += ", but its files and responses in the gateway may already be gone. "
        if getattr(error, "error_code", "") == _INCOMPLETE:
            # Another try alone does not help.
            text += "Put right what the gateway names, then run this again to finish"
        else:
            text += "Run this again to finish"
        if not resume_gateway_content(org_id):
            text += f". {still_refused(org_id)}"
        raise HardEraseRefused(text) from error
    except BaseException:
        resume_gateway_content(org_id)
        raise


def resume_gateway_content(organization_id: object) -> bool:
    """Let the gateway take the organization's files again, after an erasure that
    was rolled back. False when the gateway did not answer that it does."""
    from agentcc.services.gateway_admin import stored_content
    from agentcc.services.gateway_client import GatewayClientError

    try:
        stored_content.resume(str(organization_id))
    except (GatewayClientError, httpx.HTTPError, ValueError) as error:
        logger.warning("gateway_content_resume_failed", error=str(error))
        return False
    return True
