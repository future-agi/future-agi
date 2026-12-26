"""Fixed 500 responses for unexpected failures in agent definition and version routes.

The response body is a fixed message for the operation and never carries the
exception text. The log entry keeps only the exception class and the code locations it passed
through. It is matched to the request by the request ID that the request
middleware binds to every log line and returns in the X-Request-ID header.
"""

from enum import StrEnum

import structlog
from rest_framework import status
from rest_framework.response import Response

from tfc.utils.api_errors import ApiErrorCode, build_error_envelope
from tfc.utils.safe_traceback import sanitized_exception_traceback

logger = structlog.get_logger(__name__)

MAX_ERROR_TYPE_LENGTH = 128


class AgentOperation(StrEnum):
    LIST_AGENTS = "list_agents"
    GET_AGENT = "get_agent"
    LIST_VERSIONS = "list_agent_versions"
    CREATE_VERSION = "create_agent_version"
    GET_VERSION = "get_agent_version"
    ACTIVATE_VERSION = "activate_agent_version"
    RESTORE_VERSION = "restore_agent_version"


FAILURE_MESSAGES: dict[AgentOperation, str] = {
    AgentOperation.LIST_AGENTS: "Failed to retrieve agent definitions",
    AgentOperation.GET_AGENT: "Failed to retrieve agent definition",
    AgentOperation.LIST_VERSIONS: "Failed to retrieve agent versions",
    AgentOperation.CREATE_VERSION: "Failed to create agent version",
    AgentOperation.GET_VERSION: "Failed to retrieve agent version",
    AgentOperation.ACTIVATE_VERSION: "Failed to activate agent version",
    AgentOperation.RESTORE_VERSION: "Failed to restore agent version",
}

GENERIC_FAILURE_MESSAGE = "The request could not be completed"


def server_error_response(operation: AgentOperation) -> Response:
    """The standard 500 envelope with the operation's fixed message."""
    message = FAILURE_MESSAGES.get(operation, GENERIC_FAILURE_MESSAGE)
    return Response(
        build_error_envelope(
            message,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code=ApiErrorCode.SERVER_ERROR.value,
        ),
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )


def log_unexpected_error(operation: AgentOperation, exc: BaseException) -> None:
    """Log the exception class and code locations only.

    No message, exc_info, stack_info or local values are passed, so nothing the
    exception quotes reaches the log or the error tracker.
    """
    logger.error(
        "agent_route_unexpected_error",
        operation=str(operation) if operation in FAILURE_MESSAGES else "unknown",
        error_type=type(exc).__name__[:MAX_ERROR_TYPE_LENGTH],
        exception_traceback=sanitized_exception_traceback(exc),
    )


def unexpected_error_response(
    operation: AgentOperation, exc: BaseException
) -> Response:
    """Log an unexpected failure safely and return the fixed 500 envelope."""
    log_unexpected_error(operation, exc)
    return server_error_response(operation)
