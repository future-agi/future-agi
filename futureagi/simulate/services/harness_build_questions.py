"""Typed build questions: forgery defense, warm wait, park/resume, and secret-safe relaunch (PLAT-3 §6).

Implements C5 (``blocking_input`` v2), C6 (``input-request.json`` / ``input-answer.json``),
D6 (server-side free-text gate during build turns), and the secret-safe park-and-relaunch flow.
"""

from __future__ import annotations

import io
import json
import re
import tarfile
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import structlog
from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone

from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
    HostedHarnessSecret,
)
from simulate.services.harness_build_overrides import (
    MAX_PYTHON_EXTRAS,
    NATIVE_PYTHONS,
    NODE_LOCKFILE,
    declared_pyproject_scripts_from_archive,
    declared_python_extras_from_archive,
)
from simulate.services.harness_failure_attribution import (
    COPY,
    MAX_LINE_NUMBER,
    MAX_PATH_LENGTH,
    REASON_ATTRIBUTION,
    Attribution,
)
from simulate.services.hosted_harness import HostedHarnessError

logger = structlog.get_logger(__name__)

REQUEST_PATH = "/run/futureagi/input-request.json"
ANSWER_PATH = "/run/futureagi/input-answer.json"
# Exit code 76 is dedicated to PLAT-3 typed input_requests (exit 79 is reserved for
# #8481 harness_build_checkpoint.EXIT_NEEDS_INPUT so both mechanisms coexist cleanly).
EXIT_AWAITING_INPUT = 76
MAX_REQUEST_BYTES = 16384
MAX_QUESTIONS_PER_BUILD = 2

ENV_DENYLIST = re.compile(
    r"^(PATH|HOME|PORT|HOST|PYTHONPATH|PYTHONSTARTUP|PYTHONHOME|PYTHONINSPECT|PYTHONUSERBASE|"
    r"NODE_OPTIONS|NODE_PATH|NODE_EXTRA_CA_CERTS|"
    r"LD_.*|DYLD_.*|BASH_ENV|ENV|SHELLOPTS|BASHOPTS|IFS|CDPATH|ZDOTDIR|"
    r"PERL5OPT|PERL5LIB|RUBYOPT|JAVA_TOOL_OPTIONS|GCONV_PATH|"
    r"SSL_CERT_FILE|SSL_CERT_DIR|REQUESTS_CA_BUNDLE|CURL_CA_BUNDLE|"
    r"TMPDIR|TMP|TEMP|LANG|LC_.*|TZ|"
    r".*_PROXY|NO_PROXY|FUTUREAGI_.*|ALK_.*|E2B_.*|FI_.*|LIVEKIT_AGENT_NAME)$"
)
SECRET_NAME = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|_PASS$|PRIVATE|CREDENTIAL|"
    r"_DSN$|_URI$|^DATABASE_URL$|^POSTGRES.*URL$|^REDIS.*URL$|"
    r"^MONGO.*URL$|^AMQP.*URL$|^MYSQL.*URL$|^DB_URL$|_BROKER_URL$)"
)
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
QUESTION_ID_RE = re.compile(r"^q_[0-9a-f]{16}$")
NON_SECRET_ENV_VALUE_RE = re.compile(r"^[^\x00-\x1f]{1,512}$")
CALLBACK_ENTRYPOINT_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*$"
)

ALLOWED_TYPES: frozenset[str] = frozenset(
    {
        "supply_missing_env_var",
        "choose_entrypoint",
        "choose_build_override",
    }
)
ALLOWED_OVERRIDE_SUBJECTS: frozenset[str] = frozenset(
    {"python_version", "node_lockfile", "python_extras"}
)
ENTRYPOINT_EXTENSIONS: tuple[str, ...] = (".py", ".js", ".mjs", ".ts")

_ALLOWED_REQUEST_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "question_id",
        "type",
        "subject",
        "secret",
        "options",
        "evidence",
        "reason_code",
        "asked_at",
    }
)
_ALLOWED_EVIDENCE_KEYS: frozenset[str] = frozenset({"path", "line"})
_MAX_EVIDENCE_ITEMS = 8
_MIN_ENTRYPOINT_OPTIONS = 2
_MAX_ENTRYPOINT_OPTIONS = 8
_MAX_OPTIONS = 12
_MAX_OPTION_LEN = 200
_MAX_ARCHIVE_FILE_BYTES = 512 * 1024
_MAX_ARCHIVE_SCAN_ENTRIES = 100_000
_ARCHIVE_SKIP_DIRS = ("/.git/", "/node_modules/", "/__pycache__/", "/.venv/", "/venv/")
_READ_REQUEST_TIMEOUT_SECONDS = 15

# Platform-owned copy (§6.7) — guest strings are never rendered.
NODE_LOCKFILE_OPTION_LABELS: Mapping[str, str] = {
    "use_committed": "Keep the committed lockfile",
    "ignore_and_resolve": "Install from package.json and ignore the lockfile",
}
WARM_BANNER_TEMPLATE = "The build resumes the moment you answer ({mm:ss} left)."
PARKED_BANNER_COPY = "Build paused. Answer any time in the next 7 days; it picks up from where it stopped."
FREE_TEXT_BLOCK_MESSAGE = "You can chat again once the build finishes. Answer the question above or stop the build."
SECRET_HELPER_TEXT = "Stored encrypted. Never shown to the build agent or in logs."

_BUILDING_JOB_STATES: frozenset[str] = frozenset(
    {
        HostedHarnessJob.State.RECEIVED,
        HostedHarnessJob.State.QUEUED,
        HostedHarnessJob.State.ADMITTED,
        HostedHarnessJob.State.PROVISIONING,
        HostedHarnessJob.State.RUNNING,
        HostedHarnessJob.State.FINALIZING,
        HostedHarnessJob.State.CLEANING_UP,
        HostedHarnessJob.State.RETRY_WAIT,
    }
)


def warm_seconds() -> int:
    raw = int(getattr(settings, "HARNESS_BUILD_QUESTION_WARM_SECONDS", 600))
    return max(60, min(900, raw))


def park_ttl_days() -> int:
    raw = int(getattr(settings, "HARNESS_BUILD_PARK_TTL_DAYS", 7))
    return max(1, raw)


def enabled(job: HostedHarnessJob) -> bool:
    """Whether typed build questions are enabled for this job."""
    if not getattr(settings, "HARNESS_TYPED_QUESTIONS_ENABLED", False):
        return False
    if job.environment_id is not None:
        return False
    metadata = (job.payload or {}).get("metadata") or {}
    if (
        metadata.get("simulation_only")
        or metadata.get("adaptation")
        or metadata.get("customization")
        or metadata.get("benchmark_job")
        or metadata.get("env_hub_job")
        or metadata.get("release_run")
    ):
        return False
    from simulate.services.harness_designs import is_design

    if is_design(metadata):
        return False
    return True


def capability(job: HostedHarnessJob) -> dict[str, int]:
    """The C6 job.json capability block advertised to ALK when ``enabled(job)`` is true."""
    return {"version": 1, "warm_seconds": warm_seconds()}


def job_has_capability(job: HostedHarnessJob) -> bool:
    """Whether the job carries the C6 ``metadata.input_requests`` capability."""
    if not enabled(job):
        return False
    cap = ((job.payload or {}).get("metadata") or {}).get("input_requests")
    return isinstance(cap, Mapping) and cap.get("version") == 1


def free_text_blocked_enabled() -> bool:
    return bool(getattr(settings, "HARNESS_BUILD_FREE_TEXT_BLOCKED", False))


def is_build_turn(job: HostedHarnessJob) -> bool:
    """True when ``job`` is an active or build-parked environment build (designs/customizations exempt)."""
    if job.environment_id is not None:
        return False
    metadata = (job.payload or {}).get("metadata") or {}
    from simulate.services.harness_designs import is_design

    if is_design(metadata) or metadata.get("customization"):
        return False
    if (
        metadata.get("simulation_only")
        or metadata.get("release_run")
        or metadata.get("benchmark_job")
        or metadata.get("env_hub_job")
    ):
        return False
    if job.state == HostedHarnessJob.State.PARKED:
        return bool(metadata.get("build_parked"))
    return job.state in _BUILDING_JOB_STATES


def enforce_build_free_text_gate(
    job: HostedHarnessJob,
    *,
    kind: str | None = None,
    is_adjust: bool = False,
) -> None:
    """D6 server-side free-text gate: reject ``user_message`` and ``adjust`` during a build turn."""
    if not free_text_blocked_enabled() or not is_build_turn(job):
        return
    if is_adjust or kind == "user_message":
        raise HostedHarnessError(
            "build_in_progress",
            FREE_TEXT_BLOCK_MESSAGE,
            status_code=409,
        )


_INPUT_REQUEST_ABSENT_EXIT = 44


def read_input_request_status(
    sandbox: Any,
) -> tuple[Literal["present", "absent", "error"], bytes | None]:
    """Read up to ``MAX_REQUEST_BYTES + 1`` bytes from ``REQUEST_PATH`` in the sandbox,
    distinguishing definitely absent from transient exec errors so failed polls never
    clear an open ``blocking_input``."""
    try:
        read = sandbox.process.exec(
            f"sh -c 'if [ -e {REQUEST_PATH} ]; then head -c {MAX_REQUEST_BYTES + 1} {REQUEST_PATH}; "
            f"else exit {_INPUT_REQUEST_ABSENT_EXIT}; fi'",
            timeout=_READ_REQUEST_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - poll must tolerate transient exec failures
        logger.warning("input_request_read_failed", exc_info=True)
        return "error", None
    if read.exit_code == _INPUT_REQUEST_ABSENT_EXIT:
        return "absent", None
    if read.exit_code:
        logger.warning("input_request_read_nonzero_exit", exit_code=read.exit_code)
        return "error", None
    raw = read.result
    if not raw:
        return "absent", None
    raw_bytes = (
        bytes(raw) if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8")
    )
    if not raw_bytes:
        return "absent", None
    return "present", raw_bytes


def read_input_request(sandbox: Any) -> bytes | None:
    """Read up to ``MAX_REQUEST_BYTES + 1`` bytes from ``REQUEST_PATH`` in the sandbox."""
    status, data = read_input_request_status(sandbox)
    return data if status == "present" else None


def _reject(
    job: HostedHarnessJob,
    reason: str,
    *,
    question_id: str | None = None,
    question_type: str | None = None,
) -> None:
    """Record a staff-only ``input_request_rejected`` incident; never touches customer UI."""
    from tfc.logging.sentry import capture_message

    logger.warning(
        "input_request_rejected",
        job_id=str(job.id),
        reason=reason,
        question_id=question_id,
        question_type=question_type,
    )
    try:
        capture_message(
            f"input_request_rejected:{reason}",
            level="warning",
            fingerprint=["harness-input-request-rejected", reason],
            tags={
                "event": "input_request_rejected",
                "reason": reason,
            },
            context={
                "job_id": str(job.id),
                "question_id": question_id,
                "question_type": question_type,
            },
        )
    except Exception:  # noqa: BLE001 - telemetry must never block rejection
        logger.debug("input_request_rejected_sentry_failed", exc_info=True)


def _valid_relative_path(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    path = raw.strip()
    if not path or len(path) > MAX_PATH_LENGTH:
        return None
    if path.startswith("/") or path.startswith("\\") or "\\" in path:
        return None
    if path.startswith(("work/", "run/")):
        return None
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return path


def _archive_files(
    source_archive: bytes,
    *,
    subfolder: str | None = None,
    target_paths: frozenset[str] | set[str] | None = None,
) -> dict[str, bytes]:
    """Return a map of normalized relative path -> file bytes from the platform's own source archive.

    When ``target_paths`` is provided, only members matching those normalized paths are
    extracted (with a generous DoS entry-count ceiling) so large repos with >2,000 files
    never drop legitimate evidence/entrypoint files while avoiding reading unrelated files.
    """
    if not source_archive:
        return {}
    if target_paths is not None and not target_paths:
        return {}
    files: dict[str, bytes] = {}
    folder = (subfolder or "").strip("/")
    scanned = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(source_archive), mode="r:gz") as tar:
            for member in tar:
                scanned += 1
                if scanned > _MAX_ARCHIVE_SCAN_ENTRIES:
                    break
                if not member.isfile() or member.size > _MAX_ARCHIVE_FILE_BYTES:
                    continue
                norm = member.name.strip()
                while norm.startswith("./"):
                    norm = norm[2:]
                if norm.startswith("source/"):
                    norm = norm[len("source/") :]
                if not norm or norm.startswith("/") or ".." in norm.split("/"):
                    continue
                lowered = "/" + norm.lower()
                if any(skip in lowered for skip in _ARCHIVE_SKIP_DIRS):
                    continue
                sub_rel = (
                    norm[len(folder) + 1 :]
                    if folder and norm.startswith(f"{folder}/")
                    else ""
                )
                matched_keys: list[str] = []
                if target_paths is None:
                    matched_keys.append(norm)
                    if sub_rel:
                        matched_keys.append(sub_rel)
                else:
                    if norm in target_paths:
                        matched_keys.append(norm)
                    if sub_rel and sub_rel in target_paths:
                        matched_keys.append(sub_rel)
                    if not matched_keys:
                        continue
                handle = tar.extractfile(member)
                if handle is None:
                    continue
                body = handle.read(_MAX_ARCHIVE_FILE_BYTES + 1)
                if len(body) > _MAX_ARCHIVE_FILE_BYTES:
                    continue
                for key in matched_keys:
                    files[key] = body
                if target_paths is not None and len(files) >= len(target_paths):
                    break
    except (tarfile.TarError, OSError, EOFError):
        return {}
    return files


def _requested_archive_paths(
    qtype: str,
    raw_options: list[str],
    parsed_evidence: list[dict[str, Any]],
) -> set[str]:
    """Collect the exact bounded set of relative paths needed to verify this request."""
    paths: set[str] = {ev["path"] for ev in parsed_evidence}
    if qtype == "choose_entrypoint":
        for opt in raw_options:
            if not isinstance(opt, str) or not opt or len(opt) > _MAX_OPTION_LEN:
                continue
            valid_path = _valid_relative_path(opt)
            if valid_path is not None and valid_path.endswith(ENTRYPOINT_EXTENSIONS):
                paths.add(valid_path)
            if CALLBACK_ENTRYPOINT_RE.fullmatch(opt):
                module_name, _fn_name = opt.split(":", 1)
                rel_mod = module_name.replace(".", "/")
                for candidate in (f"{rel_mod}.py", f"{rel_mod}/__init__.py"):
                    valid_cb = _valid_relative_path(candidate)
                    if valid_cb is not None:
                        paths.add(valid_cb)
    return paths


def _strip_js_comments_preserving_lines(text: str) -> str:
    """Strip JS/TS comments while preserving every newline so 1-indexed line numbers stay exact."""
    out: list[str] = []
    quote = ""
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote or (ch == "\n" and quote != "`"):
                quote = ""
            i += 1
            continue
        if text.startswith("//", i):
            nl = text.find("\n", i)
            if nl == -1:
                break
            out.append("\n")
            i = nl + 1
            continue
        if text.startswith("/*", i):
            close = text.find("*/", i + 2)
            end = n if close == -1 else close + 2
            # Preserve newline count inside the block comment.
            out.append("\n" * text[i:end].count("\n"))
            i = end
            continue
        if ch in "'\"`":
            quote = ch
        out.append(ch)
        i += 1
    return "".join(out)


def _code_preserving_lines(path: str, text: str) -> str:
    from simulate.services.hosted_harness_gateway import _python_code_only

    lower = path.lower()
    if lower.endswith(".py"):
        return _python_code_only(text)
    if lower.endswith((".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx")):
        return _strip_js_comments_preserving_lines(text)
    return re.sub(r"(?m)(?:^|(?<=[ \t]))#.*$", "", text)


def _env_read_patterns_for(name: str) -> tuple[re.Pattern[str], ...]:
    """Env-read patterns matching PLAT-2 ``env_reads`` for a specific variable ``name``,
    reusing the gateway's ``_hard_env_reads`` and ``_nullable_js_env_reads``."""
    from simulate.services.hosted_harness_gateway import (
        _hard_env_reads,
        _nullable_js_env_reads,
    )

    esc = re.escape(name)
    return (
        *_hard_env_reads(esc),
        *_nullable_js_env_reads(esc),
        re.compile(r"""\benviron\.get\s*\(\s*["']""" + esc + r"""["']"""),
        re.compile(r"""\bgetenv\s*\(\s*["']""" + esc + r"""["']"""),
        re.compile(r"""\bDeno\.env\.get\s*\(\s*["'`]""" + esc + r"""["'`]"""),
    )


def _line_window_has_env_read(
    path: str, file_bytes: bytes, line: int, env_name: str
) -> bool:
    text = file_bytes.decode("utf-8", "ignore")
    cleaned = _code_preserving_lines(path, text)
    lines = cleaned.splitlines()
    if line < 1 or line > len(lines):
        return False
    start = max(0, line - 3)  # 1-indexed line - 2
    end = min(len(lines), line + 2)  # inclusive line + 2
    window = "\n".join(lines[start:end])
    return any(pat.search(window) for pat in _env_read_patterns_for(env_name))


class _CredentialLookupError(Exception):
    """Raised when checking existing agent credentials fails unexpectedly (fail closed)."""


def _existing_agent_credential_names(job: HostedHarnessJob) -> set[str]:
    names: set[str] = set()
    payload = job.payload or {}
    for key in (payload.get("agent") or {}).get("secret_refs") or {}:
        names.add(str(key).upper())
    for key in (payload.get("source") or {}).get("environment_values") or {}:
        names.add(str(key).upper())
    for key in (payload.get("metadata") or {}).get("environment_value_names") or []:
        names.add(str(key).upper())
    if job.agent_version_id:
        try:
            from simulate.services.harness_agent_versions import (
                pinned_credential_values,
            )

            pinned = pinned_credential_values(job) or {}
            names.update(str(k).upper() for k in pinned)
        except (
            HostedHarnessError,
            DatabaseError,
            ValueError,
            TypeError,
            RuntimeError,
            OSError,
        ) as exc:  # noqa: BLE001 - fail closed on credential lookup error
            logger.warning(
                "build_question_credential_lookup_failed",
                job_id=str(job.id),
                error_type=type(exc).__name__,
            )
            raise _CredentialLookupError("credential_lookup_failed") from exc
    return names


def _callback_entrypoint_exists_in_archive(
    archive_files: Mapping[str, bytes], option: str
) -> bool:
    """Validate Python ``module:fn`` against a real ``.py`` file defining top-level ``fn``."""
    if not CALLBACK_ENTRYPOINT_RE.fullmatch(option):
        return False
    from simulate.services.hosted_harness_gateway import _python_code_only

    module_name, fn_name = option.split(":", 1)
    rel_mod = module_name.replace(".", "/")
    def_re = re.compile(rf"(?m)^(?:async\s+)?def\s+{re.escape(fn_name)}\s*\(")
    for rel_path in (f"{rel_mod}.py", f"{rel_mod}/__init__.py"):
        valid = _valid_relative_path(rel_path)
        if valid is None:
            continue
        file_bytes = archive_files.get(valid)
        if file_bytes is None:
            continue
        text = file_bytes.decode("utf-8", "ignore")
        if def_re.search(_python_code_only(text)):
            return True
    return False


def build_question_copy(
    question_type: str,
    subject: str,
    *,
    secret: bool,
    evidence: list[dict[str, Any]],
) -> dict[str, Any]:
    """Render platform-owned question copy (§6.7). Guest text is never used."""
    if question_type == "supply_missing_env_var":
        first = evidence[0] if evidence else {}
        path = first.get("path", "")
        line = first.get("line", "")
        body = (
            f"Your code reads {subject} at {path}:{line}, but it isn't set. "
            "Add it and the build continues from where it stopped."
            if path and line != ""
            else f"Your code reads {subject}, but it isn't set. "
            "Add it and the build continues from where it stopped."
        )
        copy: dict[str, Any] = {
            "title": f"{subject} is needed to run your agent",
            "body": body,
            "primary_label": "Add and continue" if secret else "Continue",
        }
        if secret:
            copy["helper_text"] = SECRET_HELPER_TEXT
        return copy

    if question_type == "choose_entrypoint":
        return {
            "title": "Which file starts your agent?",
            "body": "We found more than one way to start it.",
            "primary_label": "Continue",
        }

    if subject == "python_version":
        return {
            "title": "Pick a Python version",
            "body": "Your project doesn't build on the default version.",
            "primary_label": "Continue",
        }

    if subject == "node_lockfile":
        return {
            "title": "package-lock.json is out of date",
            "body": "Choose how to install your Node.js dependencies.",
            "primary_label": "Continue",
        }

    # python_extras
    return {
        "title": "Include optional dependencies?",
        "body": "Select the optional dependencies your agent needs.",
        "primary_label": "Continue",
    }


def admit_input_request(
    job: HostedHarnessJob,
    raw: bytes,
    source_archive: bytes,
) -> dict[str, Any] | None:
    """Validate and admit a guest ``input-request.json`` (C6 -> C5).

    This is the primary forgery defense. Every rejection records a staff-only
    ``input_request_rejected`` incident and returns ``None`` so nothing ever reaches
    the customer UI.
    """
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        _reject(job, "empty_request")
        return None
    if len(raw) > MAX_REQUEST_BYTES:
        _reject(job, "payload_too_large")
        return None
    if not job_has_capability(job):
        _reject(job, "capability_absent")
        return None

    try:
        data = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        _reject(job, "invalid_json")
        return None
    if not isinstance(data, dict):
        _reject(job, "not_an_object")
        return None

    extra_keys = set(data.keys()) - _ALLOWED_REQUEST_KEYS
    if extra_keys:
        _reject(job, "unknown_keys")
        return None

    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        _reject(job, "invalid_schema_version")
        return None

    qid = data.get("question_id")
    if not isinstance(qid, str) or not QUESTION_ID_RE.fullmatch(qid):
        _reject(job, "invalid_question_id")
        return None

    qtype = data.get("type")
    if not isinstance(qtype, str) or qtype not in ALLOWED_TYPES:
        _reject(job, "invalid_type", question_id=qid)
        return None

    subject = data.get("subject")
    if not isinstance(subject, str) or not subject:
        _reject(job, "invalid_subject", question_id=qid, question_type=qtype)
        return None

    guest_secret = data.get("secret")
    if type(guest_secret) is not bool:
        _reject(job, "invalid_secret_flag", question_id=qid, question_type=qtype)
        return None

    raw_options = data.get("options")
    if not isinstance(raw_options, list) or not all(
        isinstance(opt, str) for opt in raw_options
    ):
        _reject(job, "invalid_options", question_id=qid, question_type=qtype)
        return None

    raw_evidence = data.get("evidence")
    if not isinstance(raw_evidence, list) or len(raw_evidence) > _MAX_EVIDENCE_ITEMS:
        _reject(job, "invalid_evidence", question_id=qid, question_type=qtype)
        return None

    reason_code = data.get("reason_code")
    if reason_code is not None and (
        not isinstance(reason_code, str) or reason_code not in REASON_ATTRIBUTION
    ):
        _reject(job, "invalid_reason_code", question_id=qid, question_type=qtype)
        return None

    asked_at = data.get("asked_at")
    if asked_at is not None and (
        isinstance(asked_at, bool) or not isinstance(asked_at, (int, float))
    ):
        _reject(job, "invalid_asked_at", question_id=qid, question_type=qtype)
        return None

    # Enforce per-job caps: max 2 questions per build, max 1 per subject.
    metadata = (job.payload or {}).get("metadata") or {}
    admitted_map = metadata.get("build_questions") or {}
    if not isinstance(admitted_map, Mapping):
        admitted_map = {}
    if qid in admitted_map:
        _reject(job, "duplicate_question_id", question_id=qid, question_type=qtype)
        return None
    if len(admitted_map) >= MAX_QUESTIONS_PER_BUILD:
        _reject(job, "question_limit_exceeded", question_id=qid, question_type=qtype)
        return None
    existing_subjects = {
        str(entry.get("subject") or "")
        for entry in admitted_map.values()
        if isinstance(entry, Mapping)
    }
    if subject in existing_subjects:
        _reject(job, "duplicate_subject", question_id=qid, question_type=qtype)
        return None

    # Parse and validate evidence entries.
    parsed_evidence: list[dict[str, Any]] = []
    for item in raw_evidence:
        if not isinstance(item, dict) or set(item.keys()) != _ALLOWED_EVIDENCE_KEYS:
            _reject(job, "invalid_evidence_entry", question_id=qid, question_type=qtype)
            return None
        path = _valid_relative_path(item.get("path"))
        line = item.get("line")
        if path is None or type(line) is not int or line < 1 or line > MAX_LINE_NUMBER:
            _reject(job, "invalid_evidence_entry", question_id=qid, question_type=qtype)
            return None
        parsed_evidence.append({"path": path, "line": line})

    subfolder = ((job.payload or {}).get("source") or {}).get("subfolder")
    target_paths = _requested_archive_paths(qtype, raw_options, parsed_evidence)
    archive_files = _archive_files(
        source_archive, subfolder=subfolder, target_paths=target_paths
    )

    is_secret = False
    multi = False
    options_only = False
    c5_options: list[Any] = []
    verified_evidence: list[dict[str, Any]] = []

    if qtype == "supply_missing_env_var":
        if not ENV_NAME_RE.fullmatch(subject):
            _reject(job, "invalid_env_var_name", question_id=qid, question_type=qtype)
            return None
        from simulate.credential_validation import is_reserved_environment_name

        if ENV_DENYLIST.fullmatch(subject) or is_reserved_environment_name(subject):
            _reject(job, "denylisted_env_var", question_id=qid, question_type=qtype)
            return None
        try:
            existing_credentials = _existing_agent_credential_names(job)
        except _CredentialLookupError:
            _reject(
                job, "credential_lookup_failed", question_id=qid, question_type=qtype
            )
            return None
        if subject in existing_credentials:
            _reject(
                job, "credential_already_present", question_id=qid, question_type=qtype
            )
            return None
        if raw_options:
            _reject(job, "unexpected_options", question_id=qid, question_type=qtype)
            return None
        if not parsed_evidence:
            _reject(job, "missing_evidence", question_id=qid, question_type=qtype)
            return None
        for ev in parsed_evidence:
            file_bytes = archive_files.get(ev["path"])
            if file_bytes is not None and _line_window_has_env_read(
                ev["path"], file_bytes, ev["line"], subject
            ):
                verified_evidence.append(ev)
        if not verified_evidence:
            _reject(
                job,
                "evidence_not_verified_in_source",
                question_id=qid,
                question_type=qtype,
            )
            return None
        # Platform decides secrecy: guest_secret OR SECRET_NAME pattern match.
        is_secret = bool(guest_secret) or bool(SECRET_NAME.search(subject))
        options_only = False
        multi = False
        c5_options = []

    elif qtype == "choose_entrypoint":
        if subject != "entrypoint":
            _reject(
                job, "invalid_entrypoint_subject", question_id=qid, question_type=qtype
            )
            return None
        if (
            len(raw_options) < _MIN_ENTRYPOINT_OPTIONS
            or len(raw_options) > _MAX_ENTRYPOINT_OPTIONS
            or len(set(raw_options)) != len(raw_options)
        ):
            _reject(
                job,
                "invalid_entrypoint_options_count",
                question_id=qid,
                question_type=qtype,
            )
            return None
        declared_scripts = set(
            declared_pyproject_scripts_from_archive(source_archive, subfolder=subfolder)
        )
        for opt in raw_options:
            if not opt or len(opt) > _MAX_OPTION_LEN:
                _reject(
                    job,
                    "invalid_entrypoint_option",
                    question_id=qid,
                    question_type=qtype,
                )
                return None
            is_script = opt in declared_scripts
            valid_path = _valid_relative_path(opt)
            is_source_file = (
                valid_path is not None
                and valid_path.endswith(ENTRYPOINT_EXTENSIONS)
                and valid_path in archive_files
            )
            is_callback = _callback_entrypoint_exists_in_archive(archive_files, opt)
            if not (is_script or is_source_file or is_callback):
                _reject(
                    job,
                    "entrypoint_not_in_archive",
                    question_id=qid,
                    question_type=qtype,
                )
                return None
        c5_options = list(raw_options)
        options_only = True
        multi = False
        is_secret = False
        verified_evidence = [
            ev for ev in parsed_evidence if ev["path"] in archive_files
        ]

    elif qtype == "choose_build_override":
        if subject not in ALLOWED_OVERRIDE_SUBJECTS:
            _reject(
                job, "invalid_override_subject", question_id=qid, question_type=qtype
            )
            return None
        if (
            not raw_options
            or len(raw_options) > _MAX_OPTIONS
            or len(set(raw_options)) != len(raw_options)
        ):
            _reject(
                job, "invalid_override_options", question_id=qid, question_type=qtype
            )
            return None
        if subject == "python_version":
            if not all(opt in NATIVE_PYTHONS for opt in raw_options):
                _reject(
                    job,
                    "python_version_not_allowlisted",
                    question_id=qid,
                    question_type=qtype,
                )
                return None
            c5_options = list(raw_options)
            multi = False
        elif subject == "node_lockfile":
            if not all(opt in NODE_LOCKFILE for opt in raw_options):
                _reject(
                    job,
                    "node_lockfile_not_allowlisted",
                    question_id=qid,
                    question_type=qtype,
                )
                return None
            c5_options = [
                {"value": opt, "label": NODE_LOCKFILE_OPTION_LABELS[opt]}
                for opt in raw_options
            ]
            multi = False
        else:  # python_extras
            declared_extras = set(
                declared_python_extras_from_archive(source_archive, subfolder=subfolder)
            )
            if not declared_extras or not all(
                opt in declared_extras for opt in raw_options
            ):
                _reject(
                    job, "python_extra_undeclared", question_id=qid, question_type=qtype
                )
                return None
            if len(raw_options) > MAX_PYTHON_EXTRAS:
                raw_options = raw_options[:MAX_PYTHON_EXTRAS]
            c5_options = list(raw_options)
            multi = True
        options_only = True
        is_secret = False
        verified_evidence = [
            ev for ev in parsed_evidence if ev["path"] in archive_files
        ]

    copy = build_question_copy(
        qtype,
        subject,
        secret=is_secret,
        evidence=verified_evidence,
    )
    c5: dict[str, Any] = {
        **copy,
        "question_id": qid,
        "type": qtype,
        "subject": subject,
        "secret": is_secret,
        "multi": multi,
        "options": c5_options,
        "options_only": options_only,
        "evidence": verified_evidence,
        "warm_until": None,
        "parked": False,
        "expires_at": None,
        # Platform-controlled envelope keys always last.
        "schema_version": 2,
        "source": "build",
        "kind": "build_question",
        "message_id": None,
    }
    encoded = json.dumps(c5, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_REQUEST_BYTES:
        _reject(
            job, "projected_payload_too_large", question_id=qid, question_type=qtype
        )
        return None
    return c5


def _renew_sandbox_and_attempt_ttl(
    attempt: HostedHarnessAttempt,
    sandbox: Any,
    *,
    warm: int,
    sandbox_provider: Any = None,
) -> None:
    """Extend the warm sandbox lease without ever shortening an existing longer deadline."""
    now = timezone.now()
    min_needed = warm + 180
    remaining = (
        int((attempt.expires_at - now).total_seconds())
        if attempt.expires_at is not None
        else 0
    )
    ttl = max(min_needed, remaining)
    if sandbox_provider is not None:
        sandbox_provider.renew_ttl(sandbox, ttl)
    elif hasattr(sandbox, "renew_ttl") and callable(sandbox.renew_ttl):
        sandbox.renew_ttl(ttl)
    target_expires = now + timedelta(seconds=ttl)
    if attempt.expires_at is None or target_expires > attempt.expires_at:
        attempt.expires_at = target_expires
        attempt.save(update_fields=["expires_at", "updated_at"])


def renew_warm_question_ttl(
    attempt: HostedHarnessAttempt,
    sandbox: Any,
    *,
    sandbox_provider: Any = None,
) -> None:
    """Renew the warm sandbox lease and extend ``attempt.expires_at`` on every poll while waiting."""
    _renew_sandbox_and_attempt_ttl(
        attempt,
        sandbox,
        warm=warm_seconds(),
        sandbox_provider=sandbox_provider,
    )


def open_warm_question(
    job: HostedHarnessJob,
    attempt: HostedHarnessAttempt,
    question: dict[str, Any],
    sandbox: Any,
    *,
    sandbox_provider: Any = None,
) -> None:
    """Post an admitted C5 build question, open ``blocking_input`` in warm mode, and renew TTL."""
    from simulate.services.hosted_harness_conversation import ensure_conversation

    warm = warm_seconds()
    now = timezone.now()
    warm_until = (now + timedelta(seconds=warm)).isoformat()
    qid = str(question["question_id"])

    with transaction.atomic():
        locked_job = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        conversation = ensure_conversation(locked_job)
        conversation = HostedHarnessConversation._base_manager.select_for_update().get(
            id=conversation.id
        )
        prev_state = conversation.state
        msg = HostedHarnessConversationMessage.no_workspace_objects.create(
            conversation=conversation,
            sequence=conversation.next_message_sequence,
            role=HostedHarnessConversationMessage.Role.ASSISTANT,
            kind=HostedHarnessConversationMessage.Kind.QUESTION,
            state=HostedHarnessConversationMessage.State.COMPLETED,
            stage=conversation.current_stage,
            content=str(question.get("title") or ""),
            payload={
                **question,
                "warm_until": warm_until,
                "parked": False,
                "expires_at": None,
                "schema_version": 2,
                "source": "build",
                "kind": "build_question",
            },
        )
        blocking: dict[str, Any] = {
            **question,
            "warm_until": warm_until,
            "parked": False,
            "expires_at": None,
            # Platform envelope keys always come after spread.
            "schema_version": 2,
            "source": "build",
            "kind": "build_question",
            "message_id": str(msg.id),
        }
        msg.payload = blocking
        msg.save(update_fields=["payload", "updated_at"])

        conversation.next_message_sequence += 1
        conversation.state = HostedHarnessConversation.State.WAITING_FOR_USER
        conversation.blocking_input = blocking
        conversation.last_activity_at = now
        conversation.save(
            update_fields=[
                "next_message_sequence",
                "state",
                "blocking_input",
                "last_activity_at",
                "updated_at",
            ]
        )

        payload = dict(locked_job.payload or {})
        metadata = dict(payload.get("metadata") or {})
        build_questions = dict(metadata.get("build_questions") or {})
        build_questions[qid] = {
            **blocking,
            "previous_conversation_state": prev_state,
            "opened_at": now.isoformat(),
            "attempt_number": attempt.attempt_number,
        }
        metadata["build_questions"] = build_questions
        payload["metadata"] = metadata
        locked_job.payload = payload
        locked_job.save(update_fields=["payload", "updated_at"])

    job.payload = locked_job.payload
    _renew_sandbox_and_attempt_ttl(
        attempt,
        sandbox,
        warm=warm,
        sandbox_provider=sandbox_provider,
    )


def _answer_document_for_entry(
    question_id: str, entry: Mapping[str, Any]
) -> dict[str, Any]:
    """Build C6 ``input-answer.json``. Secret entries NEVER carry a ``value``."""
    if entry.get("secret_ref_alias") or entry.get("value") is None:
        return {
            "schema_version": 1,
            "question_id": question_id,
            "action": "park_now",
        }
    return {
        "schema_version": 1,
        "question_id": question_id,
        "action": "answer",
        "value": entry["value"],
    }


def deliver_answer(job: HostedHarnessJob, sandbox: Any) -> bool:
    """Idempotently upload C6 ``input-answer.json`` while ``input-request.json`` still exists."""
    raw = read_input_request(sandbox)
    if raw is None or len(raw) > MAX_REQUEST_BYTES:
        return False
    try:
        req = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    if not isinstance(req, dict):
        return False
    qid = req.get("question_id")
    if not isinstance(qid, str):
        return False
    build_inputs = ((job.payload or {}).get("metadata") or {}).get("build_inputs") or {}
    entry = build_inputs.get(qid)
    if not isinstance(entry, Mapping):
        return False
    doc = _answer_document_for_entry(qid, entry)
    body = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sandbox.fs.upload_file(body, ANSWER_PATH)
    return True


def _option_value_map(options: list[Any]) -> dict[str, str]:
    """Map both option value and option label -> canonical option value."""
    mapping: dict[str, str] = {}
    for opt in options:
        if isinstance(opt, str):
            mapping[opt] = opt
        elif isinstance(opt, Mapping):
            val = opt.get("value")
            label = opt.get("label")
            canonical = str(val if val is not None else label or "")
            if canonical:
                mapping[canonical] = canonical
            if label is not None and str(label):
                mapping[str(label)] = canonical
    return mapping


def _validate_build_answer_value(
    admitted: Mapping[str, Any], raw_value: Any
) -> tuple[Any, str]:
    """Re-validate a non-secret answer against the admitted question.

    Returns ``(canonical_value, display_text)``.
    """
    qtype = str(admitted.get("type") or "")
    subject = str(admitted.get("subject") or "")
    multi = bool(admitted.get("multi"))
    options = list(admitted.get("options") or [])
    opt_map = _option_value_map(options)

    if qtype == "supply_missing_env_var":
        if not isinstance(raw_value, str) or not NON_SECRET_ENV_VALUE_RE.fullmatch(
            raw_value
        ):
            raise HostedHarnessError(
                "invalid_build_answer",
                "Answer must be a non-empty single-line value of at most 512 characters.",
                status_code=400,
            )
        return raw_value, f"Provided {subject}"

    if multi:
        if isinstance(raw_value, str):
            stripped = raw_value.strip()
            if stripped in opt_map:
                items = [stripped]
            else:
                try:
                    parsed = json.loads(stripped)
                except ValueError:
                    parsed = [
                        part.strip() for part in stripped.splitlines() if part.strip()
                    ]
                items = parsed if isinstance(parsed, list) else []
        elif isinstance(raw_value, (list, tuple)):
            items = list(raw_value)
        else:
            items = []
        if not items or len(items) > MAX_PYTHON_EXTRAS:
            raise HostedHarnessError(
                "answer_not_an_option",
                "Choose one or more of the offered options.",
                status_code=400,
            )
        resolved: list[str] = []
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, str) or item.strip() not in opt_map:
                raise HostedHarnessError(
                    "answer_not_an_option",
                    "Choose only from the offered options.",
                    status_code=400,
                )
            canonical = opt_map[item.strip()]
            if canonical not in seen:
                seen.add(canonical)
                resolved.append(canonical)
        return resolved, f"Chose {', '.join(resolved)}"

    # Single-select options_only (choose_entrypoint, python_version, node_lockfile)
    if not isinstance(raw_value, str) or raw_value.strip() not in opt_map:
        raise HostedHarnessError(
            "answer_not_an_option",
            "Choose one of the offered options.",
            status_code=400,
        )
    canonical = opt_map[raw_value.strip()]
    display = NODE_LOCKFILE_OPTION_LABELS.get(canonical, canonical)
    return canonical, f"Chose {display}"


def _live_sandbox_for_job(job: HostedHarnessJob) -> Any | None:
    attempt = (
        HostedHarnessAttempt.no_workspace_objects.filter(
            job=job,
            attempt_number=job.current_attempt_number,
        )
        .exclude(provider_ref__isnull=True)
        .first()
    )
    if attempt is None or not attempt.provider_ref:
        return None
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway

    try:
        return HostedHarnessGateway().client.get(
            str(attempt.provider_ref), request_timeout=15
        )
    except Exception:  # noqa: BLE001 - inspect() will still deliver or exit-76 will resume
        logger.warning(
            "build_question_sandbox_lookup_failed",
            job_id=str(job.id),
            attempt_id=str(attempt.id),
        )
        return None


def _store_env_answer(
    locked_job: HostedHarnessJob,
    payload: dict[str, Any],
    metadata: dict[str, Any],
    env_name: str,
    value: str,
    user: Any,
    *,
    question_id: str,
    secret: bool = True,
) -> tuple[Any | None, list[str]]:
    """Mint a secret ref and (when versioned) create a chained non-activated child version.

    Mutates ``payload["agent"]["secret_refs"]`` and ``metadata["pending_agent_version_id"]``.
    Returns ``(child_version, created_keys)``.
    """
    from simulate.credential_validation import is_reserved_environment_name
    from simulate.services.harness_agent_versions import change_credentials
    from simulate.services.harness_credentials import mint_secret_refs
    from simulate.services.harness_versioning.versions import versioning_enabled

    if ENV_DENYLIST.fullmatch(env_name) or is_reserved_environment_name(env_name):
        raise HostedHarnessError(
            "denylisted_env_var",
            f"Environment variable {env_name!r} is reserved and cannot be supplied.",
            status_code=422,
        )

    created_keys: list[str] = []
    child_version = None
    try:
        refs = mint_secret_refs(
            locked_job.organization, {env_name: value}, created=created_keys
        )
        if locked_job.agent_version_id and versioning_enabled():
            child_version = change_credentials(
                locked_job,
                secret_values={env_name: value},
                user=user,
                activate=False,
                parent=verified_pending_agent_version(locked_job),
            )
    except (
        HostedHarnessError,
        DatabaseError,
        ValueError,
        TypeError,
        RuntimeError,
        OSError,
    ) as exc:
        if created_keys:
            HostedHarnessSecret.no_workspace_objects.filter(
                organization=locked_job.organization,
                name__in=created_keys,
            ).delete()
        logger.warning(
            "build_secret_store_failed" if secret else "build_env_store_failed",
            job_id=str(locked_job.id),
            question_id=question_id,
            error_type=type(exc).__name__,
        )
        if not secret:
            if isinstance(exc, HostedHarnessError):
                raise
            raise HostedHarnessError(
                "build_env_store_failed",
                "Could not save this environment variable. Try again.",
                status_code=400,
            ) from None
        raise HostedHarnessError(
            "build_secret_store_failed",
            "Could not store this secret securely. Try again.",
            status_code=400,
        ) from None

    agent = dict(payload.get("agent") or {})
    secret_refs = dict(agent.get("secret_refs") or {})
    secret_refs[env_name] = refs[env_name]
    agent["secret_refs"] = secret_refs
    payload["agent"] = agent
    if child_version is not None:
        metadata["pending_agent_version_id"] = str(child_version.id)
    return child_version, created_keys


def answer_build_question(
    conversation: HostedHarnessConversation,
    *,
    question_id: str,
    value: Any,
    user: Any,
    client_request_id: str | None = None,
    reply_to: uuid.UUID | None = None,
    sandbox: Any = None,
    base_url: str | None = None,
) -> HostedHarnessConversationMessage:
    """Answer an open **non-secret** typed build question (warm upload or parked resume)."""
    from simulate.services.harness_build_retry import (
        _parked_attempt_stopping,
        _refuse_while_workflow_exits,
        resume_parked_build,
    )

    with transaction.atomic():
        locked_job = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=conversation.job_id
        )
        locked_conv = HostedHarnessConversation._base_manager.select_for_update().get(
            id=conversation.id
        )
        blocking = locked_conv.blocking_input or {}
        if (
            blocking.get("source") != "build"
            or blocking.get("question_id") != question_id
        ):
            raise HostedHarnessError(
                "build_question_not_found",
                "No open build question matches this ID.",
                status_code=409,
            )
        if blocking.get("secret"):
            raise HostedHarnessError(
                "secret_answer_requires_secure_field",
                "Use the secure input field to submit this secret.",
                status_code=400,
            )
        is_parked = locked_job.state == HostedHarnessJob.State.PARKED
        if is_parked and _parked_attempt_stopping(locked_job):
            raise HostedHarnessError(
                "build_still_stopping",
                "This build is still pausing. Try again in a moment.",
                status_code=409,
                retryable=True,
            )
        payload = dict(locked_job.payload or {})
        previous_payload = dict(payload)
        metadata = dict(payload.get("metadata") or {})
        admitted = (metadata.get("build_questions") or {}).get(question_id)
        if not isinstance(admitted, Mapping) or admitted.get("secret"):
            raise HostedHarnessError(
                "secret_answer_requires_secure_field"
                if isinstance(admitted, Mapping) and admitted.get("secret")
                else "build_question_not_found",
                "Use the secure input field to submit this secret."
                if isinstance(admitted, Mapping) and admitted.get("secret")
                else "No admitted build question matches this ID.",
                status_code=400 if isinstance(admitted, Mapping) else 409,
            )

        build_inputs = dict(metadata.get("build_inputs") or {})
        if question_id in build_inputs:
            raise HostedHarnessError(
                "build_question_already_answered",
                "This build question has already been answered.",
                status_code=409,
            )

        canonical_value, message_text = _validate_build_answer_value(admitted, value)
        if is_parked:
            # Asked before the answer is stored: while the previous gateway workflow
            # is still returning, the question stays open and nothing is written.
            _refuse_while_workflow_exits(locked_job)

        created_keys: list[str] = []
        child_version = None
        if admitted["type"] == "supply_missing_env_var":
            child_version, created_keys = _store_env_answer(
                locked_job,
                payload,
                metadata,
                str(admitted["subject"]),
                str(canonical_value),
                user,
                question_id=question_id,
                secret=False,
            )

        entry: dict[str, Any] = {
            "type": str(admitted["type"]),
            "subject": str(admitted["subject"]),
            "value": canonical_value,
            "secret_ref_alias": None,
        }
        if child_version is not None:
            entry["agent_version_id"] = str(child_version.id)
        build_inputs[question_id] = entry
        metadata["build_inputs"] = build_inputs
        # Also mirror build overrides into build_overrides so resumed runs see them.
        if admitted["type"] == "choose_build_override":
            overrides = dict(metadata.get("build_overrides") or {})
            overrides[str(admitted["subject"])] = canonical_value
            metadata["build_overrides"] = overrides
        payload["metadata"] = metadata
        locked_job.payload = payload
        locked_job.save(update_fields=["payload", "updated_at"])

        resolved_reply_to = reply_to
        if resolved_reply_to is None and blocking.get("message_id"):
            try:
                resolved_reply_to = uuid.UUID(str(blocking["message_id"]))
            except ValueError:
                resolved_reply_to = None

        now = timezone.now()
        msg = HostedHarnessConversationMessage.no_workspace_objects.create(
            conversation=locked_conv,
            client_request_id=client_request_id
            or f"build-answer-{question_id}-{uuid.uuid4().hex[:8]}",
            sequence=locked_conv.next_message_sequence,
            role=HostedHarnessConversationMessage.Role.USER,
            kind=HostedHarnessConversationMessage.Kind.MESSAGE,
            state=HostedHarnessConversationMessage.State.COMPLETED,
            stage=locked_conv.current_stage,
            content=message_text,
            payload={
                "command_kind": "user_response",
                "question_id": question_id,
                "subject": str(admitted["subject"]),
                "_author_id": str(getattr(user, "id", "") or ""),
            },
            reply_to=resolved_reply_to,
        )
        locked_conv.next_message_sequence += 1
        locked_conv.last_activity_at = now
        if not is_parked:
            locked_conv.state = HostedHarnessConversation.State.RESPONDING
        locked_conv.save(
            update_fields=[
                "next_message_sequence",
                "last_activity_at",
                "state",
                "updated_at",
            ]
        )

    conversation.refresh_from_db()
    if is_parked:
        try:
            resume_parked_build(locked_job, base_url=base_url)
        except Exception:
            # Roll back the committed answer so the user can retry cleanly instead of
            # stranding the parked build with an un-retryable 409 already-answered.
            with transaction.atomic():
                reverted_job = (
                    HostedHarnessJob.no_workspace_objects.select_for_update().get(
                        id=locked_job.id
                    )
                )
                if reverted_job.state == HostedHarnessJob.State.PARKED:
                    reverted_job.payload = previous_payload
                    reverted_job.save(update_fields=["payload", "updated_at"])
                    HostedHarnessConversationMessage.no_workspace_objects.filter(
                        id=msg.id
                    ).delete()
                    if created_keys:
                        HostedHarnessSecret.no_workspace_objects.filter(
                            organization=reverted_job.organization,
                            name__in=created_keys,
                        ).delete()
            raise
    else:
        target_sandbox = (
            sandbox if sandbox is not None else _live_sandbox_for_job(locked_job)
        )
        if target_sandbox is not None:
            deliver_answer(locked_job, target_sandbox)
    return msg


def answer_build_secret(
    job: HostedHarnessJob,
    *,
    question_id: str,
    value: str,
    user: Any,
    sandbox: Any = None,
    base_url: str | None = None,
) -> dict[str, str]:
    """Answer an open ``secret=true`` build question via park-and-relaunch.

    - Mints an encrypted secret ref (rolling back created rows on failure).
    - Creates a non-activated child ``AgentVersion`` via ``change_credentials(..., activate=False)``
      when versioning is active and the job is pinned to an agent version.
    - Stores ``build_inputs[qid] = {type, subject, value: None, secret_ref_alias: NAME}`` and
      ``pending_agent_version_id``.
    - Uploads ``{"action": "park_now"}`` if warm, or calls ``resume_parked_build`` if parked.
    - NEVER stores, logs, or echoes secret bytes in messages, payloads, logs, or live sandboxes.
    """
    from simulate.services.harness_build_retry import (
        _parked_attempt_stopping,
        _refuse_while_workflow_exits,
        resume_parked_build,
    )

    if not isinstance(value, str) or not value or len(value) > 4096:
        raise HostedHarnessError(
            "invalid_secret_value",
            "Provide a valid secret value.",
            status_code=400,
        )
    if not isinstance(question_id, str) or not QUESTION_ID_RE.fullmatch(question_id):
        raise HostedHarnessError(
            "build_question_not_found",
            "No open secret build question matches this ID.",
            status_code=404,
        )

    user_org_id = getattr(user, "organization_id", None)
    if user_org_id is not None and str(user_org_id) != str(job.organization_id):
        raise HostedHarnessError(
            "build_question_not_found",
            "No open secret build question matches this ID.",
            status_code=404,
        )

    with transaction.atomic():
        locked_job = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        locked_conv = (
            HostedHarnessConversation._base_manager.select_for_update()
            .filter(job=locked_job)
            .first()
        )
        blocking = (locked_conv.blocking_input or {}) if locked_conv else {}
        if (
            blocking.get("source") != "build"
            or blocking.get("question_id") != question_id
        ):
            raise HostedHarnessError(
                "build_question_not_found",
                "No open secret build question matches this ID.",
                status_code=404,
            )
        payload = dict(locked_job.payload or {})
        metadata = dict(payload.get("metadata") or {})
        admitted = (metadata.get("build_questions") or {}).get(question_id)
        if not isinstance(admitted, Mapping):
            raise HostedHarnessError(
                "build_question_not_found",
                "No open secret build question matches this ID.",
                status_code=404,
            )
        if not blocking.get("secret") or not admitted.get("secret"):
            raise HostedHarnessError(
                "build_question_not_secret",
                "This question does not expect a secret value.",
                status_code=400,
            )

        is_parked = locked_job.state == HostedHarnessJob.State.PARKED
        if is_parked and _parked_attempt_stopping(locked_job):
            raise HostedHarnessError(
                "build_still_stopping",
                "This build is still pausing. Try again in a moment.",
                status_code=409,
                retryable=True,
            )

        previous_payload = dict(payload)
        build_inputs = dict(metadata.get("build_inputs") or {})
        if question_id in build_inputs:
            raise HostedHarnessError(
                "build_question_already_answered",
                "This build question has already been answered.",
                status_code=409,
            )
        if is_parked:
            # Asked before any secret or agent version is made: while the previous
            # gateway workflow is still returning, nothing of the answer is kept.
            _refuse_while_workflow_exits(locked_job)

        env_name = str(admitted["subject"])
        child_version, created_keys = _store_env_answer(
            locked_job,
            payload,
            metadata,
            env_name,
            value,
            user,
            question_id=question_id,
        )

        entry: dict[str, Any] = {
            "type": str(admitted["type"]),
            "subject": env_name,
            "value": None,
            "secret_ref_alias": env_name,
        }
        if child_version is not None:
            entry["agent_version_id"] = str(child_version.id)
        build_inputs[question_id] = entry
        metadata["build_inputs"] = build_inputs
        payload["metadata"] = metadata
        locked_job.payload = payload
        locked_job.save(update_fields=["payload", "updated_at"])

        created_msg_id = None
        if locked_conv is not None:
            reply_id = None
            if blocking.get("message_id"):
                try:
                    reply_id = uuid.UUID(str(blocking["message_id"]))
                except ValueError:
                    reply_id = None
            now = timezone.now()
            created_msg = HostedHarnessConversationMessage.no_workspace_objects.create(
                conversation=locked_conv,
                client_request_id=f"build-secret-{question_id}-{uuid.uuid4().hex[:8]}",
                sequence=locked_conv.next_message_sequence,
                role=HostedHarnessConversationMessage.Role.USER,
                kind=HostedHarnessConversationMessage.Kind.MESSAGE,
                state=HostedHarnessConversationMessage.State.COMPLETED,
                stage=locked_conv.current_stage,
                content=f"Provided {env_name}",
                payload={
                    "command_kind": "build_secret_provided",
                    "question_id": question_id,
                    "subject": env_name,
                    "_author_id": str(getattr(user, "id", "") or ""),
                },
                reply_to=reply_id,
            )
            created_msg_id = created_msg.id
            locked_conv.next_message_sequence += 1
            locked_conv.last_activity_at = now
            if locked_job.state != HostedHarnessJob.State.PARKED:
                locked_conv.state = HostedHarnessConversation.State.RESPONDING
            locked_conv.save(
                update_fields=[
                    "next_message_sequence",
                    "last_activity_at",
                    "state",
                    "updated_at",
                ]
            )

    job.payload = locked_job.payload
    if is_parked:
        try:
            resume_parked_build(locked_job, base_url=base_url)
        except Exception:
            with transaction.atomic():
                reverted_job = (
                    HostedHarnessJob.no_workspace_objects.select_for_update().get(
                        id=locked_job.id
                    )
                )
                if reverted_job.state == HostedHarnessJob.State.PARKED:
                    reverted_job.payload = previous_payload
                    reverted_job.save(update_fields=["payload", "updated_at"])
                    if created_msg_id is not None:
                        HostedHarnessConversationMessage.no_workspace_objects.filter(
                            id=created_msg_id
                        ).delete()
                    if created_keys:
                        HostedHarnessSecret.no_workspace_objects.filter(
                            organization=reverted_job.organization,
                            name__in=created_keys,
                        ).delete()
            raise
    else:
        target_sandbox = (
            sandbox if sandbox is not None else _live_sandbox_for_job(locked_job)
        )
        if target_sandbox is not None:
            deliver_answer(locked_job, target_sandbox)
    return {"status": "accepted"}


def _unanswered_admitted_question_id(job: HostedHarnessJob) -> str | None:
    """Return the most recently admitted build question not yet recorded in ``build_inputs``."""
    metadata = (job.payload or {}).get("metadata") or {}
    admitted = metadata.get("build_questions") or {}
    if not isinstance(admitted, Mapping) or not admitted:
        return None
    answered = metadata.get("build_inputs") or {}
    if not isinstance(answered, Mapping):
        answered = {}
    unanswered = [
        str(qid) for qid in admitted if isinstance(qid, str) and qid not in answered
    ]
    return unanswered[-1] if unanswered else None


def open_build_question_id(job: HostedHarnessJob) -> str | None:
    """Return the question_id of the currently open admitted build question, if any.

    Checks ``conversation.blocking_input`` first (which remains open during a secret
    ``park_now`` even after ``build_inputs[qid]`` is recorded), and falls back to
    unanswered entries in authoritative ``metadata.build_questions`` so stray chat
    activity can never turn a legitimate exit-76 park into ``unexpected_exit_76``.
    """
    admitted = ((job.payload or {}).get("metadata") or {}).get("build_questions") or {}
    if not isinstance(admitted, Mapping) or not admitted:
        return None
    conv = (
        HostedHarnessConversation.no_workspace_objects.filter(job=job)
        .only("blocking_input")
        .first()
    )
    blocking = (conv.blocking_input or {}) if conv else {}
    if blocking.get("source") == "build":
        qid = blocking.get("question_id")
        if isinstance(qid, str) and qid in admitted:
            return qid
    return _unanswered_admitted_question_id(job)


def has_admitted_open_question(job: HostedHarnessJob) -> bool:
    return open_build_question_id(job) is not None


def has_pending_answer_for_question(job: HostedHarnessJob, question_id: str) -> bool:
    build_inputs = ((job.payload or {}).get("metadata") or {}).get("build_inputs") or {}
    return isinstance(build_inputs, Mapping) and question_id in build_inputs


def build_parked_settled(job: HostedHarnessJob) -> bool:
    """True when ``job`` is PARKED for a build question so ``record_cleanup`` preserves PARKED."""
    return job.state == HostedHarnessJob.State.PARKED and bool(
        ((job.payload or {}).get("metadata") or {}).get("build_parked")
    )


def park_build_for_input(
    job: HostedHarnessJob,
    attempt: HostedHarnessAttempt,
    sandbox: Any = None,
) -> HostedHarnessJob:
    """Transition a build job to PARKED after exit 76, keeping ``blocking_input`` open for 7 days."""
    now = timezone.now()
    expires_at = now + timedelta(days=park_ttl_days())

    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        if locked.cancel_requested_at is not None or locked.deleted:
            return locked
        conv = (
            HostedHarnessConversation._base_manager.select_for_update()
            .filter(job=locked)
            .first()
        )
        blocking = (conv.blocking_input or {}) if conv else {}
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        admitted_map = metadata.get("build_questions") or {}
        if (
            blocking.get("source") == "build"
            and blocking.get("question_id") in admitted_map
        ):
            qid = str(blocking.get("question_id") or "")
        else:
            qid = _unanswered_admitted_question_id(locked) or ""
            admitted_entry = admitted_map.get(qid) if qid else None
            if isinstance(admitted_entry, Mapping):
                blocking = dict(admitted_entry)
        metadata["build_parked"] = {
            "question_id": qid,
            "parked_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
            "attempt_number": attempt.attempt_number,
        }
        payload["metadata"] = metadata
        locked.payload = payload
        locked.state = HostedHarnessJob.State.PARKED
        locked.current_stage = HostedHarnessJob.State.PARKED
        locked.failure = None
        locked.content_updated_at = now
        locked.save(
            update_fields=[
                "payload",
                "state",
                "current_stage",
                "failure",
                "content_updated_at",
                "updated_at",
            ]
        )
        # Mark the paused attempt completed atomically under the job lock so a concurrent
        # request_cancellation can never race between parking and setting terminal_stage.
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
            terminal_stage="completed",
            terminal_failure=None,
            updated_at=now,
        )
        if conv is not None and blocking.get("source") == "build":
            updated_blocking = {
                **blocking,
                "parked": True,
                "warm_until": None,
                "expires_at": expires_at.isoformat(),
                "schema_version": 2,
                "source": "build",
                "kind": "build_question",
            }
            conv.blocking_input = updated_blocking
            conv.state = HostedHarnessConversation.State.WAITING_FOR_USER
            conv.last_activity_at = now
            conv.save(
                update_fields=[
                    "blocking_input",
                    "state",
                    "last_activity_at",
                    "updated_at",
                ]
            )

    for attr in ("payload", "state", "current_stage", "failure", "content_updated_at"):
        setattr(job, attr, getattr(locked, attr))
    if locked.state == HostedHarnessJob.State.PARKED:
        attempt.terminal_stage = "completed"
        attempt.terminal_failure = None
    return locked


def verified_pending_agent_version(job: HostedHarnessJob) -> Any | None:
    """Return the pending child ``AgentVersion`` ONLY when verified against server state.

    Enforces P0-2 isolation:
    1. ``metadata.pending_agent_version_id`` must match a server-recorded
       ``agent_version_id`` on a secret or env-var entry inside ``metadata.build_inputs``.
    2. ``job.agent_version_id`` must resolve to a version in ``job.organization_id``.
    3. The pending ``AgentVersion`` must belong to BOTH ``job.organization_id`` AND
       the exact same ``agent_definition_id`` as ``job.agent_version`` — never another
       agent's version in the same organization.
    """
    metadata = (job.payload or {}).get("metadata") or {}
    pending_id = metadata.get("pending_agent_version_id")
    if job.environment_id is not None or not pending_id or not job.agent_version_id:
        return None
    pending_str = str(pending_id)
    build_inputs = metadata.get("build_inputs") or {}
    if not isinstance(build_inputs, Mapping):
        return None
    backed = any(
        isinstance(entry, Mapping)
        and (
            bool(entry.get("secret_ref_alias"))
            or entry.get("type") == "supply_missing_env_var"
        )
        and str(entry.get("agent_version_id") or "") == pending_str
        for entry in build_inputs.values()
    )
    if not backed:
        logger.warning(
            "pending_agent_version_unbacked_rejected",
            job_id=str(job.id),
            pending_agent_version_id=pending_str,
        )
        return None

    from simulate.models import AgentVersion

    base_version = (
        AgentVersion.no_workspace_objects.filter(
            id=job.agent_version_id, organization_id=job.organization_id
        )
        .only("id", "agent_definition_id", "organization_id")
        .first()
    )
    if base_version is None:
        return None
    candidate = (
        AgentVersion.no_workspace_objects.select_related("agent_definition")
        .filter(
            id=pending_str,
            organization_id=job.organization_id,
            agent_definition_id=base_version.agent_definition_id,
        )
        .first()
    )
    if candidate is None:
        logger.warning(
            "pending_agent_version_scope_mismatch_rejected",
            job_id=str(job.id),
            pending_agent_version_id=pending_str,
            agent_definition_id=str(base_version.agent_definition_id),
        )
        return None
    return candidate


def clear_unanswered_build_questions(metadata: dict[str, Any]) -> bool:
    """Drop unanswered ``build_questions`` entries (and rejected digests) on expiry/retry.

    Ensures a retried build after expiry or user Stop can re-ask the same deterministic
    ``question_id`` instead of rejecting it as ``duplicate_question_id`` / limit exceeded.
    """
    changed = False
    admitted = metadata.get("build_questions")
    if isinstance(admitted, Mapping):
        answered = metadata.get("build_inputs") or {}
        if not isinstance(answered, Mapping):
            answered = {}
        kept = {qid: entry for qid, entry in admitted.items() if qid in answered}
        if len(kept) != len(admitted):
            if kept:
                metadata["build_questions"] = kept
            else:
                metadata.pop("build_questions", None)
            changed = True
    if "rejected_input_requests" in metadata:
        metadata.pop("rejected_input_requests", None)
        changed = True
    return changed


def activate_pending_agent_version(job: HostedHarnessJob) -> bool:
    """Preflight and activate a child agent version created during a secret build question.

    Delegates to ``preflight_agent_version(version, activate=True)`` (which runs
    ``activate_agent_version`` on pass so defaults, production state, and rebuild offers
    follow the standard versioning path).
    """
    version = verified_pending_agent_version(job)
    if version is None:
        return False

    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.harness_agent_versions import preflight_agent_version

    with transaction.atomic():
        runtime = (
            HarnessAgentVersionRuntime.no_workspace_objects.select_for_update()
            .filter(agent_version_id=version.id)
            .first()
        )
        if runtime is not None:
            agent_payload = dict(runtime.agent_payload or {})
            requested = list(agent_payload.get("requested_by_environments") or [])
            if str(job.id) not in requested:
                requested.append(str(job.id))
                agent_payload["requested_by_environments"] = requested
                runtime.agent_payload = agent_payload
                runtime.save(update_fields=["agent_payload", "updated_at"])

    result = preflight_agent_version(version, activate=True)
    if result.status != HarnessAgentVersionRuntime.PreflightStatus.PASSED:
        logger.warning(
            "pending_agent_version_preflight_not_passed",
            job_id=str(job.id),
            version_id=str(version.id),
            status=result.status,
        )
        return False

    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        locked_meta = dict((locked.payload or {}).get("metadata") or {})
        locked_meta.pop("pending_agent_version_id", None)
        update_fields = ["payload", "updated_at"]
        locked.payload = {**(locked.payload or {}), "metadata": locked_meta}
        if locked.agent_version_id != version.id:
            locked.agent_version = version
            update_fields.append("agent_version")
        locked.save(update_fields=update_fields)

    job.agent_version_id = locked.agent_version_id
    job.payload = locked.payload
    return True


def _parse_iso_datetime(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, UTC)
    return dt


def expire_parked_builds(now: datetime | None = None) -> int:
    """Fail parked builds past ``build_parked.expires_at`` with ``question_unanswered``."""
    current = now or timezone.now()
    candidates = list(
        HostedHarnessJob.no_workspace_objects.filter(
            state=HostedHarnessJob.State.PARKED,
        ).only("id", "payload")
    )
    expired_count = 0
    for candidate in candidates:
        parked = ((candidate.payload or {}).get("metadata") or {}).get("build_parked")
        if not isinstance(parked, Mapping):
            continue
        expires_at = _parse_iso_datetime(parked.get("expires_at"))
        if expires_at is None or expires_at > current:
            continue
        with transaction.atomic():
            locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=candidate.id
            )
            if locked.state != HostedHarnessJob.State.PARKED:
                continue
            locked_meta = dict((locked.payload or {}).get("metadata") or {})
            locked_parked = locked_meta.get("build_parked")
            if not isinstance(locked_parked, Mapping):
                continue
            locked_expires = _parse_iso_datetime(locked_parked.get("expires_at"))
            if locked_expires is None or locked_expires > current:
                continue

            locked_meta.pop("build_parked", None)
            clear_unanswered_build_questions(locked_meta)
            locked.payload = {**(locked.payload or {}), "metadata": locked_meta}
            locked.state = HostedHarnessJob.State.FAILED
            locked.current_stage = HostedHarnessJob.State.FAILED
            locked.terminal_at = current
            locked.content_updated_at = current
            locked.failure = {
                "domain": "environment",
                "stage": "validating_environment",
                "code": "question_unanswered",
                "message": COPY["question_unanswered"],
                "retryable": True,
                "evidence_source": "platform",
                "public_code": "question_unanswered",
                "attribution": str(Attribution.USER_ACTIONABLE),
            }
            locked.save(
                update_fields=[
                    "payload",
                    "state",
                    "current_stage",
                    "terminal_at",
                    "content_updated_at",
                    "failure",
                    "updated_at",
                ]
            )
            from simulate.services.hosted_harness_key_retirement import (
                schedule_job_sandbox_key_retirement,
            )

            schedule_job_sandbox_key_retirement(locked.id)
            HostedHarnessConversation.no_workspace_objects.filter(job=locked).update(
                blocking_input=None,
                state=HostedHarnessConversation.State.COLD,
                updated_at=current,
            )
            expired_count += 1
    return expired_count


def resume_parked_build(
    job: HostedHarnessJob, *, base_url: str | None = None
) -> HostedHarnessJob:
    """Re-export of ``harness_build_retry.resume_parked_build``."""
    from simulate.services.harness_build_retry import (
        resume_parked_build as _resume_parked_build,
    )

    return _resume_parked_build(job, base_url=base_url)
