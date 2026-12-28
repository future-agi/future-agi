"""Error answers for the gateway settings and org config views.

A refusal worded from the request's own sections, entries or field paths is
returned as it is. Any other error's text can repeat a stored value: a
database error quotes the row it refused, and a gateway error its response.
Such an error gets a fixed answer, and only its class is logged.
"""

from agentcc.services.config_push import OrgConfigRejected
from agentcc.services.org_config_secrets import (
    OrgConfigSecretMissing,
    OrgConfigTextRefused,
)
from tfc.ee_gating import FeatureUnavailable

SAVE_FAILED = "Could not save the gateway settings."
READ_FAILED = "Could not read the gateway settings."
GATEWAY_FAILED = "The gateway could not complete the request."
GATEWAY_SILENT = "The model sent nothing for 5 minutes, so the test stopped."


class SettingsRefused(ValueError):
    """A save refused for a reason worded from field paths, never a value."""


# Errors whose messages name sections, entries or field paths, and never a
# value.
WORDED_ERRORS = (
    SettingsRefused,
    OrgConfigSecretMissing,
    OrgConfigTextRefused,
    OrgConfigRejected,
)


def log_failure(logger, event, error, **fields):
    """Log ``error`` under ``event`` by its class only."""
    logger.warning(event, error_class=type(error).__name__, **fields)


def failure_response(gm, logger, event, error, message, worded=WORDED_ERRORS):
    """The 400 answer to an action, logged as ``event``, that raised ``error``.

    A ``worded`` error's own message is the answer. Any other error is
    answered with ``message``, and only its class is logged. A missing plan or
    licence is raised again: the API answers it with 402 and how to upgrade.
    """
    if isinstance(error, FeatureUnavailable):
        raise error
    if isinstance(error, worded):
        return gm.bad_request(str(error))
    logger.error(event, error_class=type(error).__name__)
    return gm.bad_request(message)
