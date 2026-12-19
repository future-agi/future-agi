"""Checkpoint, park, and restore partial hosted environment builds across sandboxes.

When a multi-step build stops mid-pipeline, either because required customer input is
missing (exit 79 / ``.futureagi-input-needed.json``) or because of a failure or cancel
after earlier steps finished, this module snapshots ``/work/authoring`` to object
storage, verifies which steps completed from the archive's actual files, and restores a
clean checkpoint into the next sandbox so the build resumes from the stopped stage
rather than restarting from step 1.

Secret values are never written into checkpoints, metadata, or input requests.
"""

from __future__ import annotations

import hashlib
import io
import json
import secrets
import shlex
import tarfile
from collections.abc import Iterable, Mapping
from typing import Any, Literal

import structlog
from django.db import transaction
from django.utils import timezone
from minio.error import S3Error

from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessEvent,
    HostedHarnessJob,
)
from simulate.services.harness_build_diagnosis import (
    diagnose_build_failure as diagnose_build_failure,
)
from simulate.services.hosted_harness import DELETE_CANCEL_REASON, HostedHarnessError

logger = structlog.get_logger(__name__)

ResumePoint = Literal["start", "world", "scenarios", "validation", "checks"]

BUILD_CHECKPOINT_KEY = "build_checkpoint"
BUILD_RESUME_KEY = "build_resume"
BUILD_USER_INPUTS_KEY = "build_user_inputs"
CHECKPOINT_KEY_ROOT = "harness-build-checkpoints"

AWAITING_USER_INPUT_STAGE = "awaiting_user_input"
INPUT_NEEDED_SCHEMA_VERSION = "futureagi.build-input-request.v1"
INPUT_NEEDED_PATH = "/work/authoring/.futureagi-input-needed.json"
INPUT_NEEDED_ALT_PATH = "/work/.futureagi-input-needed.json"
USER_INPUTS_SANDBOX_PATH = "/run/futureagi/build-user-inputs.json"

EXIT_NEEDS_INPUT = 79
MAX_BUILD_INPUT_ROUNDS = 5
MAX_INPUT_NEEDED_BYTES = 128 * 1024
_MAX_CHECKPOINT_MEMBERS = 50_000
_MAX_CHECKPOINT_READ_BYTES = 8 * 1024 * 1024
_SAFE_VALIDATION_LENGTH_KEYS = ("min_length", "max_length")
_PACK_TIMEOUT_SECONDS = 45
_DOWNLOAD_TIMEOUT_SECONDS = 45
_CANCEL_PACK_TIMEOUT_SECONDS = 30
_CANCEL_DOWNLOAD_TIMEOUT_SECONDS = 30
_TAR_FILE_CHANGED_EXIT = 1
_NOTHING_TO_PACK_EXIT = 3
_WORLD_MANIFEST = "manifest.json"
_CHECKPOINT_EXCLUDES = (
    "./failure.json",
    "./.futureagi-input-needed.json",
    "./outbound-spool",
    "./telemetry",
    "*.pyc",
)

_STAGE_ORDER: dict[ResumePoint, int] = {
    "start": 0,
    "world": 1,
    "scenarios": 2,
    "validation": 3,
    "checks": 4,
}

_STOPPED_STAGE_OF: dict[ResumePoint, str] = {
    "start": "understanding_agent",
    "world": "generating_environment",
    "scenarios": "generating_scenarios",
    "validation": "validating_environment",
    "checks": "validating_environment",
}

_VALID_FIELD_KINDS = frozenset(
    {"secret", "env_var", "file", "agent_config", "choice", "text"}
)

_ALWAYS_STRIP_TOP = frozenset(
    {
        "cost.json",
        "failure.json",
        ".futureagi-input-needed.json",
        "runtime-validation.json",
        "outbound-spool",
        "telemetry",
    }
)

_ALWAYS_STRIP_PREFIXES = (
    "generic-harness/certification.json",
    "generic-harness/runtime-readiness.json",
    "generic-harness/runtime-evidence.json",
    "generic-harness/certified-bundle",
)


def authoring_pack_command(
    destination: str, *, excludes: Iterable[str] = (), allow_changed: bool = False
) -> str:
    """The tar command that packs ``/work/authoring`` into ``destination`` in a sandbox."""
    extra = "".join(f"--exclude={shlex.quote(one)} " for one in excludes)
    changed = "--warning=no-file-changed " if allow_changed else ""
    return (
        "umask 077 && tar --exclude=./cost.json --exclude=__pycache__ "
        f"{extra}{changed}-czf {shlex.quote(destination)} -C /work/authoring ."
    )


def _checkpoint_pack_command(destination: str) -> str:
    return (
        'if [ -d /work/authoring ] && [ -n "$(ls -A /work/authoring 2>/dev/null)" ]; '
        "then "
        + authoring_pack_command(
            destination, excludes=_CHECKPOINT_EXCLUDES, allow_changed=True
        )
        + f"; else exit {_NOTHING_TO_PACK_EXIT}; fi"
    )


def build_checkpoint_of(job: HostedHarnessJob) -> dict[str, Any] | None:
    """Return the stored build checkpoint descriptor from ``job.payload``, or None."""
    metadata = (job.payload or {}).get("metadata")
    if not isinstance(metadata, dict):
        return None
    checkpoint = metadata.get(BUILD_CHECKPOINT_KEY)
    return dict(checkpoint) if isinstance(checkpoint, dict) else None


def build_parked(job: HostedHarnessJob) -> bool:
    """Whether ``job`` is a first-build job parked awaiting user input."""
    if job.environment_id is not None or job.state != HostedHarnessJob.State.PARKED:
        return False
    checkpoint = build_checkpoint_of(job)
    return bool(checkpoint and isinstance(checkpoint.get("input_request"), dict))


def parked_for_attempt(job: HostedHarnessJob, attempt_number: int) -> bool:
    """Whether ``attempt_number`` already parked ``job`` for input, so parking it again
    neither packs nor counts another round."""
    checkpoint = build_checkpoint_of(job) or {}
    return (
        checkpoint.get("reason") == "needs_input"
        and checkpoint.get("attempt_number") == attempt_number
    )


def build_input_request_of(job: HostedHarnessJob) -> dict[str, Any] | None:
    """Return the active missing-input request for a parked build, or None."""
    if not build_parked(job):
        return None
    checkpoint = build_checkpoint_of(job) or {}
    request = checkpoint.get("input_request")
    return dict(request) if isinstance(request, dict) else None


def parked_build_attempt_stopping(job: HostedHarnessJob) -> bool:
    """Whether the sandbox that produced the latest build checkpoint is still cleaning up.

    Resuming before cleanup is verified would let that cleanup overwrite or race with the
    queued build attempt.
    """
    checkpoint = build_checkpoint_of(job) or {}
    attempt_numbers = {
        int(number)
        for number in (checkpoint.get("attempt_number"), job.current_attempt_number)
        if number
    }
    if not attempt_numbers:
        return False
    return bool(
        HostedHarnessAttempt._base_manager.filter(
            job_id=job.id,
            attempt_number__in=attempt_numbers,
            cleanup_verified_at__isnull=True,
        ).exists()
    )


def own_checkpoint_key(job: HostedHarnessJob) -> str:
    """The stored checkpoint's object key when the platform wrote it for this job, else ""."""
    from simulate.services.harness_versioning.archives import own_key

    checkpoint = build_checkpoint_of(job) or {}
    return str(own_key(job, checkpoint.get("object_key"), (CHECKPOINT_KEY_ROOT,)))


def normalize_resume_point(stage: str | None) -> ResumePoint:
    cleaned = str(stage or "").strip().lower()
    mapping: dict[str, ResumePoint] = {
        "": "start",
        "start": "start",
        "understand": "start",
        "reading_agent": "start",
        "world": "world",
        "environment": "world",
        "building_environment": "world",
        "generating_environment": "world",
        "scenarios": "scenarios",
        "generating_scenarios": "scenarios",
        "validation": "validation",
        "validating_environment": "validation",
        "validating_scenarios": "validation",
        "checks": "checks",
        "preflight": "checks",
    }
    return mapping.get(cleaned, "start")


def completed_stages_for_resume(resume_stage: ResumePoint) -> list[str]:
    """Ordered authoring step keys completed before ``resume_stage``."""
    ordered = ["understand", "world", "scenarios", "validation"]
    return ordered[: _STAGE_ORDER.get(resume_stage, 0)]


def _normalize_member_path(name: str) -> str:
    cleaned = name.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _json_member(tar: tarfile.TarFile, member: tarfile.TarInfo) -> Any:
    if not 0 < member.size <= _MAX_CHECKPOINT_READ_BYTES:
        return None
    extracted = tar.extractfile(member)
    if extracted is None:
        return None
    try:
        return json.loads(extracted.read())
    except (ValueError, UnicodeDecodeError):
        return None


def _scenarios_complete(
    index: Any, scenario_files: set[str], expected: int | None
) -> bool:
    """Whether every scenario the index lists has its files, and the planned count is met.

    A stop in the middle of scenario authoring leaves an index and a few scenario folders,
    which must not be taken as a finished step.
    """
    if not isinstance(index, list) or not scenario_files:
        return False
    names: set[str] = set()
    for one in index:
        if not isinstance(one, dict):
            return False
        name = str(one.get("name") or one.get("scenario_key") or "").strip()
        if not name:
            return False
        names.add(name)
    if not names or not names <= scenario_files:
        return False
    return expected is None or expected <= 0 or len(names) >= expected


def inspect_checkpoint_artifacts(
    archive_bytes: bytes, *, expected_scenarios: int | None = None
) -> dict[str, bool]:
    """Inspect a gzipped tar archive of ``/work/authoring`` to see which milestones exist.

    A milestone counts only when its file parses: a stop mid-write leaves a partial one.
    """
    has_contract = False
    has_world = False
    scenarios_index: Any = None
    scenario_files: set[str] = set()
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tar:
            for index, member in enumerate(tar):
                if index >= _MAX_CHECKPOINT_MEMBERS:
                    raise tarfile.TarError("checkpoint has too many members")
                if not member.isfile():
                    continue
                path = _normalize_member_path(member.name)
                if path == "contract.json":
                    contract = _json_member(tar, member)
                    has_contract = isinstance(contract, dict) and bool(contract)
                elif path == _WORLD_MANIFEST:
                    has_world = isinstance(_json_member(tar, member), dict)
                elif path == "scenarios.json":
                    scenarios_index = _json_member(tar, member)
                elif path.startswith("scenarios/") and path.endswith("/scenario.json"):
                    if isinstance(_json_member(tar, member), dict):
                        scenario_files.add(path.split("/")[1])
    except (tarfile.TarError, OSError, EOFError):
        return {
            "has_contract": False,
            "has_world": False,
            "has_scenarios": False,
        }
    return {
        "has_contract": has_contract,
        "has_world": has_world,
        "has_scenarios": _scenarios_complete(
            scenarios_index, scenario_files, expected_scenarios
        ),
    }


def infer_resume_stage(
    archive_bytes: bytes,
    *,
    requested_stage: str | None = None,
    expected_scenarios: int | None = None,
) -> ResumePoint:
    """Determine the safest resume stage verified by the actual checkpoint archive.

    Never claims a later stage than the artifacts on disk actually support, and never
    ``checks``: without a frozen authoring archive the release checks run again after
    validation. If ``requested_stage`` is explicitly earlier (for example, the build
    paused during ``world`` or ``scenarios``), honors the requested stage.
    """
    artifacts = inspect_checkpoint_artifacts(
        archive_bytes, expected_scenarios=expected_scenarios
    )
    if (
        artifacts["has_contract"]
        and artifacts["has_world"]
        and artifacts["has_scenarios"]
    ):
        verified_max: ResumePoint = "validation"
    elif artifacts["has_contract"] and artifacts["has_world"]:
        verified_max = "scenarios"
    elif artifacts["has_contract"]:
        verified_max = "world"
    else:
        verified_max = "start"

    if not requested_stage:
        return verified_max
    wanted = normalize_resume_point(requested_stage)
    if _STAGE_ORDER[wanted] <= _STAGE_ORDER[verified_max]:
        return wanted
    return verified_max


def restorable_build_checkpoint(
    checkpoint_bytes: bytes, resume_stage: ResumePoint
) -> bytes:
    """Strip stale/terminal markers from a checkpoint before restoring it into a sandbox.

    Always removes previous failure/input/cost/validation outputs. When resuming prior to
    validation (``start``, ``world``, ``scenarios``), also removes
    ``.futureagi-build-finished.json`` so authoring does not short-circuit.
    """
    strip_finished = resume_stage in ("start", "world", "scenarios")
    raw = io.BytesIO()
    with (
        tarfile.open(fileobj=io.BytesIO(checkpoint_bytes), mode="r:gz") as source,
        tarfile.open(fileobj=raw, mode="w:gz") as target,
    ):
        for member in source.getmembers():
            rel = _normalize_member_path(member.name)
            if not rel:
                continue
            top = rel.split("/", 1)[0]
            if top in _ALWAYS_STRIP_TOP:
                continue
            if strip_finished and top == ".futureagi-build-finished.json":
                continue
            if any(
                rel == prefix or rel.startswith(prefix + "/")
                for prefix in _ALWAYS_STRIP_PREFIXES
            ):
                continue
            target.addfile(
                member, source.extractfile(member) if member.isfile() else None
            )
    return raw.getvalue()


def pack_sandbox_checkpoint(
    sandbox: Any,
    attempt: HostedHarnessAttempt,
    *,
    pack_timeout: int = _PACK_TIMEOUT_SECONDS,
    download_timeout: int = _DOWNLOAD_TIMEOUT_SECONDS,
) -> bytes | None:
    """Tar and download ``/work/authoring`` from a live sandbox, validated against limits.

    Bounded well inside the cancel and poll activities' timeouts. A file the build is still
    writing does not void the archive: the milestones are parsed before they count.
    """
    from simulate.services.hosted_harness_conversation import (
        WORKSPACE_MAX_BYTES,
        validate_workspace_archive,
    )

    destination = (
        f"/tmp/build-checkpoint-a{attempt.attempt_number}-{secrets.token_hex(4)}.tar.gz"
    )
    try:
        packed = sandbox.process.exec(
            _checkpoint_pack_command(destination), timeout=pack_timeout
        )
    except Exception:  # noqa: BLE001 - best-effort snapshot must not block teardown
        logger.warning(
            "build_checkpoint_pack_failed",
            attempt_id=str(attempt.id),
            exc_info=True,
        )
        return None
    if getattr(packed, "exit_code", None) not in (0, _TAR_FILE_CHANGED_EXIT):
        return None
    try:
        stream_fn = getattr(sandbox.fs, "download_file_stream", None)
        if callable(stream_fn):
            buf = bytearray()
            for chunk in stream_fn(destination, download_timeout):
                buf.extend(chunk)
                if len(buf) > WORKSPACE_MAX_BYTES:
                    logger.warning(
                        "build_checkpoint_size_rejected",
                        attempt_id=str(attempt.id),
                        size=len(buf),
                    )
                    return None
            body = bytes(buf)
        else:
            body = sandbox.fs.download_file(destination, download_timeout)
    except Exception:  # noqa: BLE001 - best-effort snapshot must not block teardown
        logger.warning(
            "build_checkpoint_download_failed",
            attempt_id=str(attempt.id),
            exc_info=True,
        )
        return None
    if not isinstance(body, bytes) or not body or len(body) > WORKSPACE_MAX_BYTES:
        logger.warning(
            "build_checkpoint_size_rejected",
            attempt_id=str(attempt.id),
            size=len(body) if isinstance(body, bytes) else 0,
        )
        return None
    try:
        validate_workspace_archive(body)
    except (HostedHarnessError, tarfile.TarError, OSError, EOFError):
        logger.warning(
            "build_checkpoint_archive_invalid",
            attempt_id=str(attempt.id),
            exc_info=True,
        )
        return None
    return body


def _safe_validation(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    safe: dict[str, Any] = {}
    for name in _SAFE_VALIDATION_LENGTH_KEYS:
        length = value.get(name)
        if (
            isinstance(length, int)
            and not isinstance(length, bool)
            and 0 <= length <= 65536
        ):
            safe[name] = length
    accept = value.get("accept")
    if isinstance(accept, list):
        safe["accept"] = [
            item.strip()[:64]
            for item in accept[:20]
            if isinstance(item, str) and item.strip()
        ]
    return safe


def _sanitize_options(raw_options: Any) -> list[dict[str, str]]:
    options: list[dict[str, str]] = []
    if not isinstance(raw_options, list):
        return options
    for opt in raw_options[:20]:
        if isinstance(opt, Mapping):
            label = str(opt.get("label") or opt.get("value") or "").strip()[:200]
            value = str(opt.get("value") or label).strip()[:200]
            if label:
                options.append(
                    {
                        "label": label,
                        "value": value,
                        "description": str(opt.get("description") or "").strip()[:300],
                    }
                )
        elif isinstance(opt, str) and opt.strip():
            options.append(
                {
                    "label": opt.strip()[:200],
                    "value": opt.strip()[:200],
                    "description": "",
                }
            )
    return options


def sanitize_input_request(raw: Any) -> dict[str, Any] | None:
    """Validate and normalize a raw ``BuildInputRequest`` payload from a sandbox or refusal.

    A secret or file field is always sensitive, whatever the payload says.
    """
    if not isinstance(raw, Mapping):
        return None
    reason_code = str(raw.get("reason_code") or "").strip()[:120]
    summary = str(raw.get("summary") or "").strip()[:1000]
    if not reason_code or not summary:
        return None
    failed_stage = str(raw.get("failed_stage") or "validating_environment").strip()[:64]
    resume_stage = normalize_resume_point(raw.get("resume_stage"))
    raw_fields = raw.get("fields")
    fields: list[dict[str, Any]] = []
    if isinstance(raw_fields, list):
        for item in raw_fields[:32]:
            if not isinstance(item, Mapping):
                continue
            key = str(item.get("key") or "").strip()[:128]
            kind = str(item.get("kind") or "text").strip().lower()
            if not key or kind not in _VALID_FIELD_KINDS:
                continue
            fields.append(
                {
                    "key": key,
                    "kind": kind,
                    "label": str(item.get("label") or key).strip()[:200],
                    "description": str(item.get("description") or "").strip()[:500],
                    "required": bool(item.get("required", True)),
                    "sensitive": kind in ("secret", "file")
                    or bool(item.get("sensitive")),
                    "process": str(item["process"]).strip()[:120]
                    if item.get("process")
                    else None,
                    "source_location": (
                        str(item["source_location"]).strip()[:200]
                        if item.get("source_location")
                        else None
                    ),
                    "options": _sanitize_options(item.get("options")),
                    "validation": _safe_validation(item.get("validation")),
                }
            )
    return {
        "schema_version": INPUT_NEEDED_SCHEMA_VERSION,
        "reason_code": reason_code,
        "failed_stage": failed_stage,
        "resume_stage": resume_stage,
        "summary": summary,
        "fields": fields,
        "allow_start_over": bool(raw.get("allow_start_over", True)),
        "allow_cancel": bool(raw.get("allow_cancel", True)),
    }


def read_input_needed(sandbox: Any) -> dict[str, Any] | None:
    """Read and validate ``.futureagi-input-needed.json`` from a sandbox if present.

    Only a missing file is read as no request; any other read failure propagates, so a
    poll retries it instead of ending a paused build as a plain failure.
    """
    from simulate.services.hosted_sandbox.base import (
        SandboxFileNotFoundError,
        SandboxNotFoundError,
    )
    from simulate.services.hosted_sandbox.guest_files import (
        SandboxFileTooLargeError,
        read_file_head,
    )

    use_bounded = callable(getattr(sandbox.fs, "download_file_stream", None))
    for path in (INPUT_NEEDED_PATH, INPUT_NEEDED_ALT_PATH):
        try:
            if use_bounded:
                raw_bytes = read_file_head(
                    sandbox, path, MAX_INPUT_NEEDED_BYTES, timeout=30
                )
            else:
                raw_bytes = sandbox.fs.download_file(path, 30)
        except SandboxFileTooLargeError:
            logger.warning("build_input_needed_too_large", path=path)
            continue
        except (SandboxFileNotFoundError, SandboxNotFoundError, FileNotFoundError):
            logger.info("build_input_needed_absent", path=path)
            continue
        if not raw_bytes or len(raw_bytes) > MAX_INPUT_NEEDED_BYTES:
            continue
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            logger.warning("build_input_needed_invalid_json", path=path)
            continue
        sanitized = sanitize_input_request(parsed)
        if sanitized is not None:
            return sanitized
    return None


def _build_settled_before_parking(job: HostedHarnessJob) -> bool:
    return bool(
        job.cancel_requested_at
        or job.deleted
        or job.cancel_reason == DELETE_CANCEL_REASON
        or job.state
        in (
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.CANCELED,
        )
    )


def _remove_on_commit(object_key: str | None) -> None:
    from simulate.services.harness_releases import _remove

    if not object_key:
        return

    def remove() -> None:
        _remove(object_key)

    transaction.on_commit(remove)


def _store_checkpoint(job: HostedHarnessJob, body: bytes) -> tuple[str, str] | None:
    """Upload ``body`` under its digest-addressed key: ``(object_key, digest)``, or None
    when storage refused it."""
    from simulate.services.harness_versioning.archives import put_archive

    digest = hashlib.sha256(body).hexdigest()
    object_key = f"{CHECKPOINT_KEY_ROOT}/{job.organization_id}/{job.id}/{digest}.tar.gz"
    try:
        put_archive(object_key, body)
    except Exception:  # noqa: BLE001 - storage failure degrades to start-from-scratch
        logger.warning(
            "build_checkpoint_upload_failed",
            job_id=str(job.id),
            exc_info=True,
        )
        return None
    return object_key, digest


def _with_checkpoint(
    locked: HostedHarnessJob, descriptor: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """``locked``'s payload holding ``descriptor``, and the replaced checkpoint's key."""
    payload = dict(locked.payload or {})
    metadata = dict(payload.get("metadata") or {})
    previous = metadata.get(BUILD_CHECKPOINT_KEY)
    previous_key = previous.get("object_key") if isinstance(previous, dict) else None
    metadata[BUILD_CHECKPOINT_KEY] = descriptor
    metadata.pop(BUILD_RESUME_KEY, None)
    payload["metadata"] = metadata
    replaced = (
        str(previous_key)
        if previous_key and previous_key != descriptor.get("object_key")
        else None
    )
    return payload, replaced


def _fail_locked_for_rounds(
    locked: HostedHarnessJob, sanitized: Mapping[str, Any]
) -> HostedHarnessJob:
    now = timezone.now()
    old_key = own_checkpoint_key(locked)
    locked.state = HostedHarnessJob.State.FAILED
    locked.current_stage = "failed"
    locked.terminal_at = now
    locked.failure = {
        "domain": "environment",
        "stage": sanitized["failed_stage"],
        "code": "build_input_rounds_exceeded",
        "message": (
            f"The build paused for missing inputs more than {MAX_BUILD_INPUT_ROUNDS} times."
        ),
        "retryable": False,
    }
    payload = dict(locked.payload or {})
    metadata = dict(payload.get("metadata") or {})
    metadata.pop(BUILD_CHECKPOINT_KEY, None)
    metadata.pop(BUILD_RESUME_KEY, None)
    payload["metadata"] = metadata
    locked.payload = payload
    locked.save(
        update_fields=[
            "state",
            "current_stage",
            "terminal_at",
            "failure",
            "payload",
            "updated_at",
        ]
    )
    from simulate.services.hosted_harness_key_retirement import (
        schedule_job_sandbox_key_retirement,
    )

    schedule_job_sandbox_key_retirement(locked.id)
    _remove_on_commit(old_key)
    return locked


def _fail_for_rounds(
    job: HostedHarnessJob, sanitized: Mapping[str, Any]
) -> HostedHarnessJob:
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        if _build_settled_before_parking(locked):
            return locked
        return _fail_locked_for_rounds(locked, sanitized)


def park_build_for_input(
    job: HostedHarnessJob,
    checkpoint_bytes: bytes | None,
    input_request: Mapping[str, Any],
    *,
    attempt_number: int,
) -> HostedHarnessJob:
    """Persist the build checkpoint and park ``job`` in ``PARKED`` awaiting user input.

    Idempotent per attempt, enforces ``MAX_BUILD_INPUT_ROUNDS``, handles concurrent
    cancel/delete races, and parks without a checkpoint (resuming from the start) when
    storage refuses it rather than packing the sandbox again on every poll.
    """
    from simulate.services.hosted_harness_conversation import (
        WORKSPACE_MAX_BYTES,
        validate_workspace_archive,
    )

    sanitized = sanitize_input_request(input_request)
    if sanitized is None:
        raise HostedHarnessError(
            "build_input_request_invalid",
            "The build requested input with an invalid schema.",
            status_code=500,
        )

    current = HostedHarnessJob.no_workspace_objects.get(id=job.id)
    if _build_settled_before_parking(current) or parked_for_attempt(
        current, attempt_number
    ):
        return current

    prior_rounds = int((build_checkpoint_of(current) or {}).get("rounds") or 0)
    if prior_rounds >= MAX_BUILD_INPUT_ROUNDS:
        return _fail_for_rounds(current, sanitized)

    metadata = (current.payload or {}).get("metadata") or {}
    resume_stage: ResumePoint = (
        "checks" if metadata.get("authoring_object_key") else "start"
    )
    stored: tuple[str, str] | None = None
    size = 0
    if checkpoint_bytes:
        if len(checkpoint_bytes) > WORKSPACE_MAX_BYTES:
            raise HostedHarnessError(
                "build_checkpoint_too_large",
                "The paused build workspace exceeds 256 MiB.",
                status_code=422,
            )
        validate_workspace_archive(checkpoint_bytes)
        stored = _store_checkpoint(current, checkpoint_bytes)
        if stored is not None:
            size = len(checkpoint_bytes)
            resume_stage = infer_resume_stage(
                checkpoint_bytes,
                requested_stage=sanitized.get("resume_stage"),
                expected_scenarios=current.scenario_count,
            )

    object_key, digest = stored or (None, "")
    sanitized["resume_stage"] = resume_stage
    new_round = prior_rounds + 1
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        if _build_settled_before_parking(locked) or parked_for_attempt(
            locked, attempt_number
        ):
            if object_key and own_checkpoint_key(locked) != object_key:
                _remove_on_commit(object_key)
            return locked
        locked_rounds = int((build_checkpoint_of(locked) or {}).get("rounds") or 0)
        if locked_rounds >= MAX_BUILD_INPUT_ROUNDS:
            if object_key and own_checkpoint_key(locked) != object_key:
                _remove_on_commit(object_key)
            return _fail_locked_for_rounds(locked, sanitized)
        new_round = locked_rounds + 1
        now = timezone.now()
        payload, replaced = _with_checkpoint(
            locked,
            {
                "object_key": object_key,
                "digest": f"sha256:{digest}" if digest else None,
                "size": size,
                "saved_at": now.isoformat(),
                "attempt_number": int(attempt_number),
                "resume_stage": resume_stage,
                "failed_stage": sanitized["failed_stage"],
                "completed_stages": completed_stages_for_resume(resume_stage),
                "rounds": new_round,
                "reason": "needs_input",
                "input_request": sanitized,
            },
        )
        locked.payload = payload
        locked.state = HostedHarnessJob.State.PARKED
        locked.current_stage = AWAITING_USER_INPUT_STAGE
        locked.failure = None
        locked.terminal_at = None
        locked.content_updated_at = now
        locked.save(
            update_fields=[
                "payload",
                "state",
                "current_stage",
                "failure",
                "terminal_at",
                "content_updated_at",
                "updated_at",
            ]
        )
        HostedHarnessConversation.no_workspace_objects.filter(job=locked).update(
            blocking_input=None, updated_at=now
        )
        _remove_on_commit(replaced)
    logger.info(
        "build_parked_for_input",
        job_id=str(locked.id),
        reason_code=sanitized["reason_code"],
        failed_stage=sanitized["failed_stage"],
        resume_stage=resume_stage,
        field_keys=[f["key"] for f in sanitized["fields"]],
        round=new_round,
        checkpoint_saved=object_key is not None,
    )
    return locked


def save_partial_failure_checkpoint(
    job: HostedHarnessJob,
    checkpoint_bytes: bytes | None,
    *,
    failed_stage: str | None,
    attempt_number: int,
    reason: str = "failed",
) -> dict[str, Any] | None:
    """Best-effort snapshot of completed build steps on non-input failure or user cancel.

    Only persists a checkpoint when at least Step 1 (``contract.json``) completed, so
    retrying resumes from the exact stopped stage (``world``, ``scenarios``, or
    ``validation``) instead of restarting from Step 1. Without a ``failed_stage`` (a
    Stop, whose job already reads ``cleaning_up``), the stage the checkpoint stopped in
    is recorded.
    """
    from simulate.services.hosted_harness_conversation import (
        WORKSPACE_MAX_BYTES,
        validate_workspace_archive,
    )

    if not checkpoint_bytes or len(checkpoint_bytes) > WORKSPACE_MAX_BYTES:
        return None
    if job.environment_id is not None:
        return None
    metadata = (job.payload or {}).get("metadata") or {}
    if metadata.get("authoring_object_key"):
        return None
    try:
        validate_workspace_archive(checkpoint_bytes)
    except (HostedHarnessError, tarfile.TarError, OSError, EOFError):
        logger.warning(
            "build_partial_checkpoint_invalid",
            job_id=str(job.id),
            exc_info=True,
        )
        return None
    resume_stage = infer_resume_stage(
        checkpoint_bytes, expected_scenarios=job.scenario_count
    )
    if resume_stage == "start":
        return None

    stored = _store_checkpoint(job, checkpoint_bytes)
    if stored is None:
        return None
    object_key, digest = stored

    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        if (
            locked.deleted
            or locked.state == HostedHarnessJob.State.COMPLETED
            or locked.cancel_reason == DELETE_CANCEL_REASON
        ):
            if own_checkpoint_key(locked) != object_key:
                _remove_on_commit(object_key)
            return None
        prior_rounds = int((build_checkpoint_of(locked) or {}).get("rounds") or 0)
        descriptor = {
            "object_key": object_key,
            "digest": f"sha256:{digest}",
            "size": len(checkpoint_bytes),
            "saved_at": timezone.now().isoformat(),
            "attempt_number": int(attempt_number),
            "resume_stage": resume_stage,
            "failed_stage": str(failed_stage or _STOPPED_STAGE_OF[resume_stage])[:64],
            "completed_stages": completed_stages_for_resume(resume_stage),
            "rounds": prior_rounds,
            "reason": reason,
            "input_request": None,
        }
        payload, replaced = _with_checkpoint(locked, descriptor)
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
        _remove_on_commit(replaced)
    return descriptor


def load_build_checkpoint(
    job: HostedHarnessJob, *, resume_stage: ResumePoint
) -> bytes | None:
    """Download and clean the stored partial build checkpoint for restoration.

    None when there is none to restore: a key the platform did not write for this job,
    an object that is gone, or bytes that no longer match the stored digest.
    """
    from simulate.services.harness_versioning.archives import get_archive

    if resume_stage == "start":
        return None
    checkpoint = build_checkpoint_of(job) or {}
    object_key = own_checkpoint_key(job)
    if not object_key:
        if checkpoint.get("object_key"):
            logger.warning(
                "build_checkpoint_key_not_owned",
                job_id=str(job.id),
            )
        return None
    try:
        raw = get_archive(object_key)
    except S3Error as exc:
        if exc.code not in {"NoSuchKey", "NoSuchBucket", "404"}:
            raise
        logger.warning(
            "build_checkpoint_download_missing",
            job_id=str(job.id),
            object_key=object_key,
        )
        return None
    expected = str(checkpoint.get("digest") or "")
    if expected != f"sha256:{hashlib.sha256(raw).hexdigest()}":
        logger.warning(
            "build_checkpoint_digest_mismatch",
            job_id=str(job.id),
            object_key=object_key,
        )
        return None
    try:
        return restorable_build_checkpoint(raw, resume_stage)
    except (tarfile.TarError, OSError, EOFError):
        logger.warning(
            "build_checkpoint_archive_corrupt",
            job_id=str(job.id),
            object_key=object_key,
            exc_info=True,
        )
        return None


def fall_back_to_start(job: HostedHarnessJob, *, requested_stage: str) -> None:
    """Record that a resume found no checkpoint to restore, so the build, its status
    and its next retry all start over from the start."""
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        metadata[BUILD_RESUME_KEY] = {
            "resume_stage": "start",
            "resumed_at": timezone.now().isoformat(),
            "fell_back_from": requested_stage,
        }
        checkpoint = metadata.get(BUILD_CHECKPOINT_KEY)
        if isinstance(checkpoint, dict):
            metadata[BUILD_CHECKPOINT_KEY] = {
                **checkpoint,
                "object_key": None,
                "digest": None,
                "size": 0,
                "resume_stage": "start",
                "completed_stages": [],
            }
        payload["metadata"] = metadata
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
    job.payload = locked.payload
    logger.warning(
        "build_checkpoint_resume_fell_back",
        job_id=str(job.id),
        requested_stage=requested_stage,
    )


def record_checkpoint_fallback_event(
    attempt: HostedHarnessAttempt, *, requested_stage: str
) -> None:
    """Persist a platform event on ``attempt`` when a missing/invalid checkpoint forced
    a fallback to ``start``, so the timeline reflects the real executed stage."""
    event_payload = {
        "requested_stage": requested_stage,
        "resume_stage": "start",
        "message": (
            f"Saved checkpoint for {requested_stage} was unavailable; restarting from start."
        ),
    }
    digest = (
        "sha256:"
        + hashlib.sha256(
            json.dumps(event_payload, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
    )
    HostedHarnessEvent.no_workspace_objects.get_or_create(
        event_id=f"cp-fallback-{attempt.id}",
        defaults={
            "attempt": attempt,
            "sequence": 0,
            "stage": "queued",
            "event_type": "checkpoint_fallback",
            "payload": event_payload,
            "digest": digest,
            "emitted_at": timezone.now(),
            "accepted": True,
        },
    )


def should_delete_build_checkpoint_on_terminal(job: HostedHarnessJob) -> bool:
    """Whether ``job`` has reached a terminal state where its stored partial build
    checkpoint can no longer be resumed and should be deleted."""
    if job.environment_id is not None or build_checkpoint_of(job) is None:
        return False
    if (
        job.deleted
        or job.cancel_reason == DELETE_CANCEL_REASON
        or job.state == HostedHarnessJob.State.COMPLETED
    ):
        return True
    if job.state == HostedHarnessJob.State.FAILED:
        if (job.failure or {}).get("retryable") is False:
            return True
        from simulate.services.harness_build_retry import retryable

        return not retryable(job)
    if job.state == HostedHarnessJob.State.CANCELED:
        from simulate.services.harness_build_retry import retryable

        return not retryable(job)
    return False


def clear_build_checkpoint_on_commit(job: HostedHarnessJob) -> list[str]:
    """Clear build checkpoint metadata on a locked ``job`` and schedule deletion of its
    stored archive after the enclosing transaction commits.

    Returns ``["payload"]`` when ``job.payload`` changed, for the caller's ``update_fields``.
    """
    if job.environment_id is not None:
        return []
    object_key = own_checkpoint_key(job)
    if object_key:
        _remove_on_commit(object_key)
    payload = dict(job.payload or {})
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        return []
    updated_metadata = dict(metadata)
    removed = False
    for key in (BUILD_CHECKPOINT_KEY, BUILD_RESUME_KEY, BUILD_USER_INPUTS_KEY):
        if key in updated_metadata:
            updated_metadata.pop(key, None)
            removed = True
    if not removed:
        return []
    payload["metadata"] = updated_metadata
    job.payload = payload
    return ["payload"]


def delete_build_checkpoint(
    job: HostedHarnessJob, *, clear_metadata: bool = True
) -> None:
    """Remove any stored partial build checkpoint object best-effort."""
    from simulate.services.harness_releases import _remove

    checkpoint = build_checkpoint_of(job)
    object_key = own_checkpoint_key(job)
    if object_key:
        _remove(object_key)
    if clear_metadata and checkpoint is not None:
        with transaction.atomic():
            locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=job.id
            )
            payload = dict(locked.payload or {})
            metadata = dict(payload.get("metadata") or {})
            removed = False
            for key in (BUILD_CHECKPOINT_KEY, BUILD_RESUME_KEY, BUILD_USER_INPUTS_KEY):
                if key in metadata:
                    metadata.pop(key, None)
                    removed = True
            if removed:
                payload["metadata"] = metadata
                locked.payload = payload
                locked.save(update_fields=["payload", "updated_at"])


def input_request_from_refusal(
    code: str,
    message: str,
    details: Mapping[str, Any] | None = None,
    *,
    failed_stage: str = "queued",
    resume_stage: ResumePoint = "start",
) -> dict[str, Any] | None:
    """Convert known pre-sandbox missing-input refusals into a structured input request."""
    details = details or {}
    if code == "livekit_agent_name_missing":
        return sanitize_input_request(
            {
                "reason_code": code,
                "failed_stage": failed_stage,
                "resume_stage": resume_stage,
                "summary": message
                or "Provide the LiveKit dispatch agent name to continue.",
                "fields": [
                    {
                        "key": "agent_name",
                        "kind": "agent_config",
                        "label": "LiveKit agent name",
                        "description": "The dispatch agent_name registered with your LiveKit server.",
                        "required": True,
                        "sensitive": False,
                    }
                ],
            }
        )
    if code == "phone_number_invalid":
        return sanitize_input_request(
            {
                "reason_code": code,
                "failed_stage": failed_stage,
                "resume_stage": resume_stage,
                "summary": message or "Provide a valid E.164 phone number to continue.",
                "fields": [
                    {
                        "key": "phone_number",
                        "kind": "agent_config",
                        "label": "Phone number",
                        "description": "Destination phone number in E.164 format (e.g. +14155550100).",
                        "required": True,
                        "sensitive": False,
                    }
                ],
            }
        )
    if code == "agent_prompt_missing":
        return sanitize_input_request(
            {
                "reason_code": code,
                "failed_stage": failed_stage,
                "resume_stage": resume_stage,
                "summary": message or "Provide the agent's system prompt to continue.",
                "fields": [
                    {
                        "key": "target_system_prompt",
                        "kind": "agent_config",
                        "label": "Agent system prompt",
                        "description": "Instructions describing what your agent does.",
                        "required": True,
                        "sensitive": False,
                    }
                ],
            }
        )
    if code == "provider_credentials_invalid":
        lower_msg = (message or "").lower()
        if "livekit" in lower_msg:
            fields = [
                {
                    "key": "LIVEKIT_URL",
                    "kind": "env_var",
                    "label": "LIVEKIT_URL",
                    "description": "LiveKit server WebSocket URL (wss://...).",
                    "required": True,
                    "sensitive": False,
                },
                {
                    "key": "LIVEKIT_API_KEY",
                    "kind": "secret",
                    "label": "LIVEKIT_API_KEY",
                    "description": "LiveKit API key accepted by your LiveKit project.",
                    "required": True,
                    "sensitive": True,
                },
                {
                    "key": "LIVEKIT_API_SECRET",
                    "kind": "secret",
                    "label": "LIVEKIT_API_SECRET",
                    "description": "LiveKit API secret matching LIVEKIT_API_KEY.",
                    "required": True,
                    "sensitive": True,
                },
            ]
        elif "vapi" in lower_msg:
            fields = [
                {
                    "key": "VAPI_API_KEY",
                    "kind": "secret",
                    "label": "VAPI_API_KEY",
                    "description": "Valid Vapi API key.",
                    "required": True,
                    "sensitive": True,
                }
            ]
        else:
            fields = [
                {
                    "key": "RETELL_API_KEY",
                    "kind": "secret",
                    "label": "RETELL_API_KEY",
                    "description": "Valid Retell API key.",
                    "required": True,
                    "sensitive": True,
                }
            ]
        return sanitize_input_request(
            {
                "reason_code": code,
                "failed_stage": failed_stage,
                "resume_stage": resume_stage,
                "summary": message
                or "The provider rejected your credentials. Enter valid credentials to resume.",
                "fields": fields,
            }
        )
    return None
