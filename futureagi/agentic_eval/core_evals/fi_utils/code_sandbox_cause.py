"""Why a code evaluation could not run because of the code sandbox.

The code sandbox (the code-executor service) is required: sandbox.py never runs
eval code in the worker. When it is unreachable, has no API token, refuses this
app's token or cannot start a run on the host, the eval fails with one of the
sandbox module's own sentences. These helpers name that cause with a short code
so a stored eval result, and the screens that read it, can say what happened.

The reason is always one of those fixed sentences, never text an eval script
returned and never a token value.
"""

from agentic_eval.core_evals.fi_utils import sandbox
from agentic_eval.core_evals.fi_utils.exceptions import (
    CodeEvalInternalServiceError,
    CustomCodeEvalPausedError,
)

EXECUTOR_UNREACHABLE = "EXECUTOR_UNREACHABLE"
API_TOKEN_UNSET = sandbox.EXECUTOR_TOKEN_UNSET_CODE
API_TOKEN_SHORT = "API_TOKEN_SHORT"
API_TOKEN_REFUSED = "API_TOKEN_REFUSED"
SANDBOX_UNAVAILABLE = "SANDBOX_UNAVAILABLE"
NODE_UNAVAILABLE = "NODE_UNAVAILABLE"

# Each sandbox sentence and its code. Read in order: the first sentence found
# in a text names it.
_CAUSES = (
    (sandbox.EXECUTOR_TOKEN_UNCONFIGURED_MESSAGE, API_TOKEN_UNSET),
    (sandbox.EXECUTOR_TOKEN_UNSET_MESSAGE, API_TOKEN_UNSET),
    (sandbox.EXECUTOR_TOKEN_SHORT_MESSAGE, API_TOKEN_SHORT),
    (sandbox.EXECUTOR_TOKEN_INVALID_MESSAGE, API_TOKEN_REFUSED),
    (sandbox.EXECUTOR_TOKEN_REFUSED, API_TOKEN_REFUSED),
    (sandbox.EXECUTOR_SANDBOX_REMAP_MESSAGE, SANDBOX_UNAVAILABLE),
    (sandbox.EXECUTOR_SANDBOX_RESTRICT_MESSAGE, SANDBOX_UNAVAILABLE),
    (sandbox.EXECUTOR_SANDBOX_UNAVAILABLE_MESSAGE, SANDBOX_UNAVAILABLE),
    (sandbox.EXECUTOR_NO_NODE_MESSAGE, NODE_UNAVAILABLE),
    (sandbox.LOCAL_NO_NODE_MESSAGE, NODE_UNAVAILABLE),
    (sandbox.EXECUTOR_UNAVAILABLE_MESSAGE, EXECUTOR_UNREACHABLE),
)

CODE_SANDBOX_ERROR_CODES = frozenset(code for _, code in _CAUSES)


# The executor returns an eval's own error after one of these prefixes; a
# sandbox sentence after one is the eval code's text, not the sandbox's.
_EVAL_CODE_ERROR_PREFIXES = ("Runtime error: ", "Compilation error: ")


def _sandbox_cause_in(text: object) -> tuple[str, str] | None:
    if not isinstance(text, str) or not text:
        return None
    for sentence, code in _CAUSES:
        at = text.find(sentence)
        if at < 0:
            continue
        if any(prefix in text[:at] for prefix in _EVAL_CODE_ERROR_PREFIXES):
            return None
        return code, sentence
    return None


def code_sandbox_error_code(text: object) -> str | None:
    """The code of the sandbox sentence a stored error text carries, or None."""
    found = _sandbox_cause_in(text)
    return found[0] if found else None


def _wrapped_errors(exc: BaseException):
    """``exc`` and the errors behind it, each once: an error passed as its first
    argument and its explicit cause."""
    seen = set()
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if current.args and isinstance(current.args[0], BaseException):
            pending.append(current.args[0])
        if current.__cause__ is not None:
            pending.append(current.__cause__)


def code_sandbox_cause(exc: BaseException) -> dict | None:
    """``{"code", "reason"}`` when ``exc`` (or an error behind it) says the code
    sandbox could not run the eval, else None.

    Custom code paused by the deployment, and code that calls an internal
    service, are not the sandbox's: they give None.
    """
    errors = list(_wrapped_errors(exc))
    if any(
        isinstance(error, (CustomCodeEvalPausedError, CodeEvalInternalServiceError))
        for error in errors
    ):
        return None
    for error in errors:
        found = _sandbox_cause_in(str(error))
        if found:
            code, sentence = found
            return {"code": code, "reason": sentence}
    return None
