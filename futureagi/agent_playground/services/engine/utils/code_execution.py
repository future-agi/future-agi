"""Code node: config rules, input marshalling and the executor call.

Code runs only on the code-executor service, never in this process: the
local fallback behind execute_sandboxed_python/javascript is not used.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Final

import structlog

from agent_playground.services.engine.utils.json_path import (
    extract_json_path,
    parse_variable,
)
from agent_playground.templates.code_execution import (
    CODE_LANGUAGES,
    CODE_NODE_DISABLED_MESSAGE,
    MAX_CODE_CHARS,
    code_node_enabled,
)
from agentic_eval.core_evals.fi_utils.sandbox import (
    EXECUTOR_UNAVAILABLE_MESSAGE,
    SETUP_ERROR_MESSAGES,
    _call_executor_service,
)

logger = structlog.get_logger(__name__)

CONFIG_KEYS: Final = frozenset({"language", "code", "timeout_seconds"})
DEFAULT_TIMEOUT_SECONDS: Final = 30
MAX_TIMEOUT_SECONDS: Final = 60  # code-executor/server.py MAX_TIMEOUT
MAX_INPUT_BYTES: Final = 1024 * 1024
MAX_RESULT_BYTES: Final = 512 * 1024
MAX_LOG_CHARS: Final = 10_000
LOG_TRUNCATED_MARKER: Final = "\n[output truncated]"
MAX_ERROR_CHARS: Final = 2_000
EXECUTOR_ERROR_PREFIX: Final = "Code executor error:"  # sandbox._executor_error


class CodeNodeDisabledError(ValueError):
    """Code nodes are switched off on this deployment."""


@dataclass(frozen=True)
class CodeRunResult:
    ok: bool
    value: Any = None
    error: str | None = None
    stdout: str = ""
    stderr: str = ""
    execution_time: float | None = None
    executor_failed: bool = False


def code_config_errors(config: Any, *, partial: bool) -> list[str]:
    """Problems with a code node config; partial=True allows missing keys."""
    if not isinstance(config, dict):
        return ["Code node config must be an object"]
    errors = [
        f"Unknown code node config key '{key}'"
        for key in sorted(set(config) - CONFIG_KEYS, key=str)
    ]
    language = config.get("language")
    if "language" in config and language not in CODE_LANGUAGES:
        errors.append(f"language must be one of {list(CODE_LANGUAGES)}")
    code = config.get("code")
    if "code" in config and not isinstance(code, str):
        errors.append("code must be a string")
    elif isinstance(code, str) and len(code) > MAX_CODE_CHARS:
        errors.append(f"code is longer than {MAX_CODE_CHARS} characters")
    timeout = config.get("timeout_seconds")
    if "timeout_seconds" in config and not (
        type(timeout) is int and 1 <= timeout <= MAX_TIMEOUT_SECONDS
    ):
        errors.append(
            f"timeout_seconds must be an integer from 1 to {MAX_TIMEOUT_SECONDS}"
        )
    if not partial:
        if "language" not in config:
            errors.append("language is required")
        if not isinstance(code, str) or not code.strip():
            errors.append("code is required")
    return errors


def resolve_code_inputs(inputs: dict[str, Any]) -> dict[str, Any]:
    """Input values keyed by port name, with any `.path` after Node.port applied."""
    resolved: dict[str, Any] = {}
    for name, value in inputs.items():
        path = parse_variable(name).extraction_path
        if path is None:
            resolved[name] = value
            continue
        try:
            resolved[name] = extract_json_path(value, path)
        except ValueError as e:
            raise ValueError(f"Input '{name}': {e}") from e
    return resolved


# Logs keep room for the marker, so they stay within MAX_LOG_CHARS.
_LOG_ROOM: Final = MAX_LOG_CHARS - len(LOG_TRUNCATED_MARKER)

# Runs inside the code executor. The executor calls evaluate(**input_data).
_PYTHON_PROGRAM = """
import contextlib as _fi_contextlib
import json as _fi_json
import traceback as _fi_traceback


class _FiLog:
    def __init__(self):
        self.parts = []
        self.size = 0
        self.truncated = False

    def write(self, text):
        text = str(text)
        room = _FI_MAX_LOG_CHARS - self.size
        if len(text) > room:
            self.truncated = True
            text = text[: max(room, 0)]
        self.parts.append(text)
        self.size += len(text)
        return len(text)

    def flush(self):
        pass

    def value(self):
        joined = "".join(self.parts)
        return joined + _FI_TRUNCATED if self.truncated else joined


def _fi_user_line(exc):
    if isinstance(exc, SyntaxError) and exc.filename == "<code>":
        return exc.lineno
    frames = [f for f in _fi_traceback.extract_tb(exc.__traceback__) if f.filename == "<code>"]
    return frames[-1].lineno if frames else None


def evaluate(**kwargs):
    out, err = _FiLog(), _FiLog()
    envelope = {"ok": False, "value": None, "error": None, "line": None}
    namespace = {"__name__": "__code__", "__builtins__": __builtins__}
    try:
        with _fi_contextlib.redirect_stdout(out), _fi_contextlib.redirect_stderr(err):
            exec(compile(_FI_SOURCE, "<code>", "exec"), namespace)
            main = namespace.get("main")
            if not callable(main):
                raise NameError("Code must define a function named main")
            value = main(**kwargs)
        if hasattr(value, "__await__"):
            getattr(value, "close", lambda: None)()
            raise TypeError("main must be a regular function; async functions are not supported")
        try:
            serialized = _fi_json.dumps(value, allow_nan=False)
        except (TypeError, ValueError) as exc:
            envelope["error"] = f"main() must return a JSON-serializable value: {exc}"
        else:
            if len(serialized.encode("utf-8")) > _FI_MAX_RESULT_BYTES:
                envelope["error"] = f"Result too large (max {_FI_MAX_RESULT_BYTES} bytes)"
            else:
                envelope["ok"] = True
                envelope["value"] = _fi_json.loads(serialized)
    except SystemExit:
        envelope["error"] = "Code called exit(); return a value from main() instead"
    except Exception as exc:
        envelope["error"] = f"{type(exc).__name__}: {exc}"
        envelope["line"] = _fi_user_line(exc)
    envelope["stdout"] = out.value()
    envelope["stderr"] = err.value()
    return envelope
"""

# Runs inside the code executor. The executor calls evaluate(inputData).
_JAVASCRIPT_PROGRAM = r"""
function evaluate(inputs) {
  const logs = { stdout: "", stderr: "", truncated: { stdout: false, stderr: false } };
  const write = (stream, args) => {
    const text = args.map((a) => (typeof a === "string" ? a : String(a))).join(" ") + "\n";
    const room = __fiMaxLogChars - logs[stream].length;
    if (text.length > room) logs.truncated[stream] = true;
    logs[stream] += text.slice(0, Math.max(room, 0));
  };
  const saved = {};
  const streams = { log: "stdout", info: "stdout", debug: "stdout", warn: "stderr", error: "stderr" };
  for (const name of Object.keys(streams)) {
    saved[name] = console[name];
    console[name] = (...args) => write(streams[name], args);
  }
  const envelope = { ok: false, value: null, error: null, line: null };
  try {
    const main = new Function(__fiSource + "\n;return typeof main === 'function' ? main : undefined;")();
    if (typeof main !== "function") throw new ReferenceError("Code must define a function named main");
    const value = main(inputs);
    if (value !== null && typeof value === "object" && typeof value.then === "function") {
      throw new TypeError("main must return a value, not a Promise; async functions are not supported");
    }
    let serialized;
    try {
      serialized = JSON.stringify(value === undefined ? null : value, (key, item) => {
        if (typeof item === "number" && !Number.isFinite(item)) throw new TypeError("NaN and Infinity are not valid JSON");
        if (typeof item === "bigint") throw new TypeError("BigInt is not valid JSON");
        return item;
      });
    } catch (e) {
      envelope.error = "main() must return a JSON-serializable value: " + e.message;
    }
    if (serialized !== undefined) {
      if (serialized.length > __fiMaxResultBytes) {
        envelope.error = "Result too large (max " + __fiMaxResultBytes + " bytes)";
      } else {
        envelope.ok = true;
        envelope.value = JSON.parse(serialized);
      }
    }
  } catch (e) {
    envelope.error = (e && e.name ? e.name : "Error") + ": " + (e && e.message !== undefined ? e.message : String(e));
  } finally {
    for (const name of Object.keys(saved)) console[name] = saved[name];
  }
  envelope.stdout = logs.stdout + (logs.truncated.stdout ? __fiTruncated : "");
  envelope.stderr = logs.stderr + (logs.truncated.stderr ? __fiTruncated : "");
  return envelope;
}
"""


def build_python_program(source: str) -> str:
    """The program sent to the executor for a Python code node."""
    return (
        f"_FI_SOURCE = {source!r}\n"
        f"_FI_MAX_LOG_CHARS = {_LOG_ROOM}\n"
        f"_FI_TRUNCATED = {LOG_TRUNCATED_MARKER!r}\n"
        f"_FI_MAX_RESULT_BYTES = {MAX_RESULT_BYTES}\n"
    ) + _PYTHON_PROGRAM


def build_javascript_program(source: str) -> str:
    """The program sent to the executor for a JavaScript code node."""
    return (
        f"const __fiSource = {json.dumps(source)};\n"
        f"const __fiMaxLogChars = {_LOG_ROOM};\n"
        f"const __fiTruncated = {json.dumps(LOG_TRUNCATED_MARKER)};\n"
        f"const __fiMaxResultBytes = {MAX_RESULT_BYTES};\n"
    ) + _JAVASCRIPT_PROGRAM


_PROGRAM_BUILDERS: Final = {
    "python": build_python_program,
    "javascript": build_javascript_program,
}


def _text(value: Any, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _result_from_executor(
    raw: dict[str, Any] | None, timeout: int, elapsed: float
) -> CodeRunResult:
    """Turn the executor's answer into a CodeRunResult. The answer is untrusted."""
    if raw is None:
        return CodeRunResult(
            ok=False, error=EXECUTOR_UNAVAILABLE_MESSAGE, executor_failed=True
        )
    raw_time = raw.get("execution_time")
    execution_time: int | float = (
        raw_time
        if isinstance(raw_time, (int, float)) and not isinstance(raw_time, bool)
        else round(elapsed, 3)
    )
    data = raw.get("data")
    if raw.get("status") != "success":
        message = str(data)[:MAX_ERROR_CHARS]
        if message in SETUP_ERROR_MESSAGES or message.startswith(EXECUTOR_ERROR_PREFIX):
            return CodeRunResult(
                ok=False,
                error=message,
                execution_time=execution_time,
                executor_failed=True,
            )
        if execution_time >= timeout:
            message = f"Code timed out after {timeout}s"
        else:
            message = f"Code execution failed: {message}"
        return CodeRunResult(ok=False, error=message, execution_time=execution_time)
    if not isinstance(data, dict) or not isinstance(data.get("ok"), bool):
        return CodeRunResult(
            ok=False,
            error="Code produced no result: return a value from main() "
            "instead of writing to the process output",
            execution_time=execution_time,
        )
    stdout = _text(data.get("stdout"), MAX_LOG_CHARS)
    stderr = _text(data.get("stderr"), MAX_LOG_CHARS)
    if not data["ok"]:
        error = _text(data.get("error"), MAX_ERROR_CHARS) or "Code failed"
        line = data.get("line")
        if type(line) is int and f"line {line}" not in error:
            error = f"{error} (line {line})"
        return CodeRunResult(
            ok=False,
            error=error,
            stdout=stdout,
            stderr=stderr,
            execution_time=execution_time,
        )
    value = data.get("value")
    try:
        size = len(json.dumps(value, allow_nan=False).encode("utf-8"))
    except ValueError:
        return CodeRunResult(
            ok=False,
            error="Result is not valid JSON",
            stdout=stdout,
            stderr=stderr,
            execution_time=execution_time,
        )
    if size > MAX_RESULT_BYTES:
        return CodeRunResult(
            ok=False,
            error=f"Result too large ({size} bytes, max {MAX_RESULT_BYTES})",
            stdout=stdout,
            stderr=stderr,
            execution_time=execution_time,
        )
    return CodeRunResult(
        ok=True,
        value=value,
        stdout=stdout,
        stderr=stderr,
        execution_time=execution_time,
    )


def run_code(
    config: dict[str, Any],
    inputs: dict[str, Any],
    *,
    organization_id: str | None,
    workspace_id: str | None,
    node_id: str | None,
) -> CodeRunResult:
    """Run a code node's main() on the code executor.

    Raises CodeNodeDisabledError when code nodes are off, and ValueError for
    a bad config or bad inputs. The outcome of the run itself is the result.
    """
    if not code_node_enabled():
        raise CodeNodeDisabledError(CODE_NODE_DISABLED_MESSAGE)
    errors = code_config_errors(config, partial=False)
    if errors:
        raise ValueError("Invalid code node config: " + "; ".join(errors))
    language = config["language"]
    timeout = config.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    resolved = resolve_code_inputs(inputs)
    size = len(json.dumps(resolved, default=str).encode("utf-8"))
    if size > MAX_INPUT_BYTES:
        raise ValueError(f"Inputs too large ({size} bytes, max {MAX_INPUT_BYTES})")
    program = _PROGRAM_BUILDERS[language](config["code"])
    started = time.monotonic()
    raw = _call_executor_service(program, resolved, language, timeout)
    result = _result_from_executor(raw, timeout, time.monotonic() - started)
    logger.info(
        "code_node_run",
        organization_id=organization_id,
        workspace_id=workspace_id,
        node_id=node_id,
        language=language,
        ok=result.ok,
        executor_failed=result.executor_failed,
        execution_time=result.execution_time,
    )
    return result
