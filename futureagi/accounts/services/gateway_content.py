"""The part of an organization's erasure that happens in the LLM gateway."""

from typing import Any

import httpx
import structlog
from django.db import IntegrityError, connection

from accounts.services.hard_erase import HardEraseRefused

logger = structlog.get_logger(__name__)

# Why the gateway refuses, by its error code. It removed nothing yet.
_NOT_BEGUN = {
    "state_folder_not_in_use": (
        "it could not use its state folder when it started, and files can still "
        "be there: its log says why. Start it again when it can use the folder, "
        "or follow the gateway's README (State without Redis)"
    ),
    "state_folder_left_behind": (
        "the state folder that it no longer uses still holds some: remove them "
        "with the command in the gateway's README (State without Redis)"
    ),
}


def _why(error: Exception) -> tuple[str, bool]:
    """Why the gateway did not confirm, and whether it can have removed files."""
    status = getattr(error, "status_code", None)
    not_begun = _NOT_BEGUN.get(getattr(error, "error_code", ""))
    if not_begun:
        return not_begun, False
    if status in (401, 403):
        return (
            "it does not accept the admin token of this command: set "
            "AGENTCC_ADMIN_TOKEN for both and restart"
        ), False
    if status in (404, 405):
        return "it is too old for this: update it", False
    if isinstance(error.__cause__, httpx.ConnectError):
        return "it cannot be reached", False
    return f"it answered {status}" if status else "its answer did not come", True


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

    try:
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    except IntegrityError as error:
        raise HardEraseRefused(
            "Hard erase refused: other rows still point at the organization. "
            f"Nothing was changed. {error}"
        ) from error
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
        text += (
            ", but its files and responses in the gateway may already be gone. "
            "Run this again to finish"
        )
        if not resume_gateway_content(org_id):
            text += ". Until then the gateway can refuse its new files for an hour"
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
