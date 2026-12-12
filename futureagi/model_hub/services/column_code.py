"""Run a dataset column's customer Python in the sandboxed code-executor.

Nothing here runs customer code in the API or worker process. Each cell sends
one request to the executor service (``POST /execute``) asking for no network
and a required sandbox, and stores what the executor answers:

* ``status == "success"``: the cell value is ``data["result"]``, a string the
  wrapper below built from ``main``'s return value;
* ``status == "error"``: one ERROR cell with the executor's short reason;
* setup problems (executor unreachable, sandbox unavailable, deployment pause,
  switch off) are not cell errors. They raise ``ColumnCodeSetupError`` so the
  worker ends the column once.

The result and its status come only from the executor's response fields, never
from text the code printed. Logs carry counts and codes, never code or values.
"""

import json
import secrets
import threading

import structlog

from agentic_eval.core_evals.fi_utils import sandbox

try:
    from agentic_eval.core_evals.fi_utils.custom_code_pause import (
        PAUSED_MESSAGE,
        custom_code_paused,
    )
except ImportError:
    from model_hub._compat.custom_code_pause import (
        PAUSED_MESSAGE,
        custom_code_paused,
    )
from model_hub.models.develop_dataset import Cell
from model_hub.views.utils.disabled_code import (
    code_execution_disabled_message,
    custom_code_columns_enabled,
)

logger = structlog.get_logger(__name__)

# --- bounds (design 3.3) ----------------------------------------------------
MAX_CODE_BYTES = 64 * 1024
MAX_INPUT_COLUMNS = 200
MAX_INPUT_VALUE_BYTES = 64 * 1024
MAX_INPUT_TOTAL_BYTES = 256 * 1024
MAX_OUTPUT_BYTES = 64 * 1024
OUTPUT_ENVELOPE_BYTES = 1024
MEMORY_MB = 512
DEFAULT_TIMEOUT_S = 10
MAX_TIMEOUT_S = 30
PREVIEW_ROWS = 5
PREVIEW_TIMEOUT_S = 10
MAX_REASON_CHARS = 500
# Rows run per batch; the worker rechecks authority before each batch's calls
# and again before its writes, so never more than this many rows between checks.
BATCH_ROWS = 25
# Executor calls in flight per worker process, across all columns.
MAX_IN_FLIGHT = 20
_in_flight = threading.BoundedSemaphore(MAX_IN_FLIGHT)

INPUT_TOO_LARGE = "This row's inputs are too large for custom code."
OUTPUT_TOO_LARGE = "The result is larger than 64 KB."
UNUSABLE_ANSWER = "The code runner returned an answer this column cannot use."
STOPPED_REASON = "The column stopped before it finished. Run it again."
NO_MAIN = "Code must define a callable 'main' function."

SANDBOX_REQUIRED = "SANDBOX_REQUIRED"
# Executor answers that mean "this install cannot run column code at all".
_SETUP_ERROR_CODES = frozenset({SANDBOX_REQUIRED, "EGRESS_POLICY_UNAVAILABLE"})
_SETUP_MESSAGES = frozenset(
    {
        sandbox.EXECUTOR_UNAVAILABLE_MESSAGE,
        getattr(
            sandbox,
            "EXECUTOR_SANDBOX_UNAVAILABLE_MESSAGE",
            sandbox.EXECUTOR_UNAVAILABLE_MESSAGE,
        ),
        getattr(
            sandbox,
            "EXECUTOR_SANDBOX_REMAP_MESSAGE",
            sandbox.EXECUTOR_UNAVAILABLE_MESSAGE,
        ),
        getattr(
            sandbox,
            "EXECUTOR_SANDBOX_RESTRICT_MESSAGE",
            sandbox.EXECUTOR_UNAVAILABLE_MESSAGE,
        ),
        PAUSED_MESSAGE,
    }
)
SANDBOX_REQUIRED_MESSAGE = (
    "Custom code columns need the code sandbox, and it is not available on this "
    "install."
)


class ColumnCodeSetupError(Exception):
    """The column cannot run at all. ``retryable`` is True only when trying
    again later may work (the executor could not be reached)."""

    def __init__(self, reason, *, retryable=False, kind="setup"):
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable
        self.kind = kind


class RowInputTooLarge(Exception):
    pass


def clamp_timeout(timeout_s, *, cap=MAX_TIMEOUT_S):
    try:
        value = int(timeout_s)
    except (TypeError, ValueError):
        value = DEFAULT_TIMEOUT_S
    return max(1, min(value, cap))


def clamp_concurrency(value):
    """1 to 5 cells at a time per column."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 5
    return max(1, min(number, 5))


def preflight_column_code():
    """Refuse up front when this deployment cannot run column code.

    Switch off keeps today's non-retryable refusal; a deployment pause is a
    setup error with its own sentence.
    """
    if not custom_code_columns_enabled():
        from model_hub.views.utils.disabled_code import refuse_disabled_code_task

        refuse_disabled_code_task()
    if custom_code_paused():
        raise ColumnCodeSetupError(PAUSED_MESSAGE, retryable=False, kind="paused")


# --- the wrapper -------------------------------------------------------------


def wrap_source(code):
    """Customer source plus a wrapper that returns the raw value as text.

    The wrapper is appended after the customer's code and uses names that
    carry a per-run random suffix, with everything it needs bound in a closure
    when it is built, so a customer definition (or a rewrite of globals while
    ``main`` runs) cannot change what ``evaluate`` returns. ``evaluate`` is the
    entry point the executor calls; it passes the row's values as keyword
    arguments.
    """
    tag = secrets.token_hex(8)
    return (
        f"{code}\n\n"
        f"# --- cell runner {tag} ---\n"
        f"import builtins as _fi_{tag}_b, json as _fi_{tag}_json\n"
        f"def _fi_{tag}_text(value, _dumps=_fi_{tag}_json.dumps, _str=_fi_{tag}_b.str,\n"
        f"                   _kinds=(_fi_{tag}_b.dict, _fi_{tag}_b.list)):\n"
        f"    if isinstance(value, _kinds):\n"
        f"        return _dumps(value, default=_str)\n"
        f"    return _str(value)\n"
        f"def _fi_{tag}_build(fn, text, _callable=_fi_{tag}_b.callable,\n"
        f"                     _error=_fi_{tag}_b.ValueError):\n"
        f"    def evaluate(**kwargs):\n"
        f"        if not _callable(fn):\n"
        f"            raise _error({NO_MAIN!r})\n"
        f"        return {{'result': text(fn(**kwargs))}}\n"
        f"    return evaluate\n"
        f"evaluate = _fi_{tag}_build(globals().get('main'), _fi_{tag}_text)\n"
    )


# --- inputs ------------------------------------------------------------------


def row_inputs(row, target_column_id):
    """``{column name: cell value}`` for one row, within the input bounds.

    All non-deleted cells of the row's non-deleted columns except the target's
    own. Each value is cut to 64 KB; more than 200 columns or more than 256 KB
    in total raises ``RowInputTooLarge``. No file contents are fetched: file and
    image cells pass the stored string only.
    """
    cells = (
        Cell.objects.filter(row=row, deleted=False, column__deleted=False)
        .exclude(column_id=target_column_id)
        .select_related("column")
        .order_by("column__created_at", "column_id")
    )
    values = {}
    for cell in cells:
        values[cell.column.name] = cell.value
    if len(values) > MAX_INPUT_COLUMNS:
        raise RowInputTooLarge()
    total = 0
    for name, value in list(values.items()):
        if isinstance(value, str):
            raw = value.encode("utf-8")
            if len(raw) > MAX_INPUT_VALUE_BYTES:
                value = raw[:MAX_INPUT_VALUE_BYTES].decode("utf-8", "ignore")
                values[name] = value
            total += min(len(raw), MAX_INPUT_VALUE_BYTES)
        elif value is not None:
            total += len(str(value))
        total += len(name.encode("utf-8"))
    if total > MAX_INPUT_TOTAL_BYTES:
        raise RowInputTooLarge()
    return values


# --- one row -----------------------------------------------------------------


def _request_options():
    return {
        "network": "none",
        "require_sandbox": True,
        "max_output_bytes": MAX_OUTPUT_BYTES + OUTPUT_ENVELOPE_BYTES,
        "memory_mb": MEMORY_MB,
    }


def _short(reason):
    text = reason if isinstance(reason, str) else UNUSABLE_ANSWER
    return text[:MAX_REASON_CHARS]


def _is_setup_error(answer):
    if answer.get("setup_error") is True:
        return True
    code = answer.get("error_code")
    if isinstance(code, str) and code in _SETUP_ERROR_CODES:
        return True
    data = answer.get("data")
    return isinstance(data, str) and data in _SETUP_MESSAGES


def _setup_reason(answer):
    data = answer.get("data")
    if answer.get("error_code") == SANDBOX_REQUIRED and not (
        isinstance(data, str) and data in _SETUP_MESSAGES
    ):
        return SANDBOX_REQUIRED_MESSAGE
    return _short(data)


def call_executor(code, inputs, timeout_s):
    """One executor request for already-built inputs. Returns (value, infos)."""
    timeout = clamp_timeout(timeout_s)
    with _in_flight:
        answer = sandbox._call_executor_service(
            wrap_source(code),
            inputs,
            "python",
            timeout,
            request_options=_request_options(),
        )
    if answer is None:
        raise ColumnCodeSetupError(
            sandbox.EXECUTOR_UNAVAILABLE_MESSAGE, retryable=True, kind="unreachable"
        )
    state = answer.get("status")
    if state == "success":
        data = answer.get("data")
        result = data.get("result") if isinstance(data, dict) else None
        if not isinstance(result, str):
            return None, {"reason": UNUSABLE_ANSWER}
        if len(result.encode("utf-8")) > MAX_OUTPUT_BYTES:
            return None, {"reason": OUTPUT_TOO_LARGE}
        return result, None
    if state == "error" and _is_setup_error(answer):
        raise ColumnCodeSetupError(_setup_reason(answer), retryable=False)
    if state == "error":
        return None, {"reason": _short(answer.get("data"))}
    # "skip" or anything else cannot come from the wrapper.
    return None, {"reason": UNUSABLE_ANSWER}


def run_row(row, code, *, target_column_id, timeout_s=DEFAULT_TIMEOUT_S):
    """Run the column's code for one row.

    Returns ``(text, None)`` for a value, or ``(None, {"reason": ...})`` for an
    error cell. Raises ``ColumnCodeSetupError`` when the column cannot run.
    """
    if not custom_code_columns_enabled():
        raise ColumnCodeSetupError(
            code_execution_disabled_message(), retryable=False, kind="disabled"
        )
    if custom_code_paused():
        raise ColumnCodeSetupError(PAUSED_MESSAGE, retryable=False, kind="paused")
    if not isinstance(code, str) or not code.strip():
        return None, {"reason": NO_MAIN}
    if len(code.encode("utf-8")) > MAX_CODE_BYTES:
        return None, {"reason": "The code is larger than 64 KB."}
    try:
        inputs = row_inputs(row, target_column_id)
    except RowInputTooLarge:
        return None, {"reason": INPUT_TOO_LARGE}
    return call_executor(code, inputs, timeout_s)


def summarize(ok, errors, total_ms=None):
    """Counts for the one audit line per column run."""
    return {"ok": ok, "errors": errors, "ms": total_ms}


def audit_line(**fields):
    """One structured line per column run. Never carries code or values."""
    safe = {
        k: v
        for k, v in fields.items()
        if k
        in {
            "org",
            "workspace",
            "user",
            "dataset",
            "column",
            "rows",
            "ok",
            "errors",
            "stopped",
            "ms",
        }
    }
    logger.info("code_column_run", **safe)
    return json.dumps(safe, default=str)
