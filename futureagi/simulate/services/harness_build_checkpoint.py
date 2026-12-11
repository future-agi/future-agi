"""Checkpoint, park, and restore partial hosted environment builds across sandboxes.

When a multi-step build stops mid-pipeline — either because required customer input is
missing (exit 79 / ``.futureagi-input-needed.json``) or because of a failure or cancel
after earlier steps finished — this module snapshots ``/work/authoring`` to object
storage, verifies which steps completed from the archive's actual files, and restores a
clean checkpoint into the next sandbox so the build resumes from the stopped stage
rather than restarting from step 1.

Secret values are never written into checkpoints, metadata, or input requests.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
from collections.abc import Mapping
from typing import Any, Literal

import structlog
from django.db import transaction
from django.utils import timezone

from simulate.models import HostedHarnessAttempt, HostedHarnessConversation, HostedHarnessJob
from simulate.services.hosted_harness import HostedHarnessError

logger = structlog.get_logger(__name__)

ResumePoint = Literal["start", "world", "scenarios", "validation", "checks"]

BUILD_CHECKPOINT_KEY = "build_checkpoint"
BUILD_RESUME_KEY = "build_resume"
BUILD_USER_INPUTS_KEY = "build_user_inputs"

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

_STAGE_ORDER: dict[ResumePoint, int] = {
    "start": 0,
    "world": 1,
    "scenarios": 2,
    "validation": 3,
    "checks": 4,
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

_TAR_PACK_COMMAND = (
    "if [ -d /work/authoring ] && [ -n \"$(ls -A /work/authoring 2>/dev/null)\" ]; then "
    "umask 077 && tar "
    "--exclude=./cost.json "
    "--exclude=./failure.json "
    "--exclude=./.futureagi-input-needed.json "
    "--exclude=./outbound-spool "
    "--exclude=./telemetry "
    "--exclude=./__pycache__ "
    "--exclude='*.pyc' "
    "-czf /tmp/build-checkpoint.tar.gz -C /work/authoring . ; "
    "else exit 2; fi"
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
    attempt_number = checkpoint.get("attempt_number", job.current_attempt_number)
    if not attempt_number:
        return False
    return HostedHarnessAttempt._base_manager.filter(
        job_id=job.id,
        attempt_number=attempt_number,
        cleanup_verified_at__isnull=True,
    ).exists()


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


def _scenarios_complete(
    index_bytes: bytes | None, scenario_files: set[str], expected: int | None
) -> bool:
    """Whether every scenario the index lists has its files, and the planned count is met.

    A stop in the middle of scenario authoring leaves an index and a few scenario folders,
    which must not be taken as a finished step.
    """
    if not index_bytes or not scenario_files:
        return False
    try:
        index = json.loads(index_bytes)
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(index, list):
        return False
    names = {str(one.get("name")) for one in index if isinstance(one, dict)}
    if not names or not names <= scenario_files:
        return False
    return expected is None or expected <= 0 or len(names) >= expected


def inspect_checkpoint_artifacts(
    archive_bytes: bytes, *, expected_scenarios: int | None = None
) -> dict[str, bool]:
    """Inspect a gzipped tar archive of ``/work/authoring`` to see which milestones exist."""
    has_contract = False
    has_world = False
    scenarios_index_bytes: bytes | None = None
    scenario_files: set[str] = set()
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tar:
            for index, member in enumerate(tar):
                if index >= _MAX_CHECKPOINT_MEMBERS:
                    raise tarfile.TarError("checkpoint has too many members")
                if not member.isfile():
                    continue
                path = _normalize_member_path(member.name)
                if path == "contract.json" and member.size > 0:
                    has_contract = True
                elif (
                    path in ("world.sqlite", "simulator_prompt.md", "actors.json", "sub_goals.json")
                    or path.startswith("world/")
                ) and member.size > 0:
                    has_world = True
                elif (
                    path == "scenarios.json"
                    and 0 < member.size <= _MAX_CHECKPOINT_READ_BYTES
                ):
                    extracted = tar.extractfile(member)
                    scenarios_index_bytes = extracted.read() if extracted else None
                elif (
                    path.startswith("scenarios/")
                    and path.endswith("/scenario.json")
                    and member.size > 0
                ):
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
            scenarios_index_bytes, scenario_files, expected_scenarios
        ),
    }


def infer_resume_stage(
    archive_bytes: bytes,
    *,
    requested_stage: str | None = None,
    expected_scenarios: int | None = None,
) -> ResumePoint:
    """Determine the safest resume stage verified by the actual checkpoint archive.

    Never claims a later stage than the artifacts on disk actually support. If
    ``requested_stage`` is explicitly earlier (for example, the build paused during
    ``world`` or ``scenarios``), honors the requested stage.
    """
    artifacts = inspect_checkpoint_artifacts(
        archive_bytes, expected_scenarios=expected_scenarios
    )
    if artifacts["has_contract"] and artifacts["has_world"] and artifacts["has_scenarios"]:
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
    # "checks" is valid whenever the full authoring set (contract + world + scenarios) is present.
    if wanted == "checks" and verified_max == "validation":
        return "checks"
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


def pack_sandbox_checkpoint(sandbox: Any, attempt: HostedHarnessAttempt) -> bytes | None:
    """Tar and download ``/work/authoring`` from a live sandbox, validated against limits."""
    from simulate.services.hosted_harness_conversation import (
        WORKSPACE_MAX_BYTES,
        validate_workspace_archive,
    )

    try:
        packed = sandbox.process.exec(_TAR_PACK_COMMAND, timeout=180)
    except Exception:
        logger.warning(
            "build_checkpoint_pack_failed",
            attempt_id=str(attempt.id),
            exc_info=True,
        )
        return None
    if getattr(packed, "exit_code", 1) != 0:
        return None
    try:
        body = sandbox.fs.download_file("/tmp/build-checkpoint.tar.gz", 300)
    except Exception:
        logger.warning(
            "build_checkpoint_download_failed",
            attempt_id=str(attempt.id),
            exc_info=True,
        )
        return None
    if not body or len(body) > WORKSPACE_MAX_BYTES:
        logger.warning(
            "build_checkpoint_size_rejected",
            attempt_id=str(attempt.id),
            size=len(body) if body else 0,
        )
        return None
    try:
        validate_workspace_archive(body)
    except Exception:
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


def sanitize_input_request(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """Validate and normalize a raw ``BuildInputRequest`` payload from a sandbox or refusal."""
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
            options: list[dict[str, str]] = []
            if isinstance(item.get("options"), list):
                for opt in item["options"][:20]:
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
                        options.append({"label": opt.strip()[:200], "value": opt.strip()[:200], "description": ""})
            validation = item.get("validation")
            fields.append(
                {
                    "key": key,
                    "kind": kind,
                    "label": str(item.get("label") or key).strip()[:200],
                    "description": str(item.get("description") or "").strip()[:500],
                    "required": bool(item.get("required", True)),
                    "sensitive": bool(item.get("sensitive", kind in ("secret", "file"))),
                    "process": str(item["process"]).strip()[:120] if item.get("process") else None,
                    "source_location": (
                        str(item["source_location"]).strip()[:200]
                        if item.get("source_location")
                        else None
                    ),
                    "options": options,
                    "validation": _safe_validation(validation),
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
    """Read and validate ``.futureagi-input-needed.json`` from a sandbox if present."""
    for path in (INPUT_NEEDED_PATH, INPUT_NEEDED_ALT_PATH):
        try:
            raw_bytes = sandbox.fs.download_file(path, 30)
        except Exception:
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
        or job.state
        in (
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.CANCELED,
        )
    )


def park_build_for_input(
    job: HostedHarnessJob,
    checkpoint_bytes: bytes | None,
    input_request: Mapping[str, Any],
    *,
    attempt_number: int,
) -> HostedHarnessJob:
    """Persist the build checkpoint and park ``job`` in ``PARKED`` awaiting user input.

    Enforces ``MAX_BUILD_INPUT_ROUNDS``, handles concurrent cancel/delete races cleanly,
    and clears any stale conversation blocking_input from the terminated sandbox.
    """
    from simulate.services.harness_releases import _remove, _upload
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

    existing_checkpoint = build_checkpoint_of(job) or {}
    prior_rounds = int(existing_checkpoint.get("rounds") or 0)
    if prior_rounds >= MAX_BUILD_INPUT_ROUNDS:
        now = timezone.now()
        with transaction.atomic():
            locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=job.id
            )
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
            locked.save(
                update_fields=[
                    "state",
                    "current_stage",
                    "terminal_at",
                    "failure",
                    "updated_at",
                ]
            )
        return locked

    object_key: str | None = None
    digest = ""
    size = 0
    resume_stage: ResumePoint = normalize_resume_point(sanitized.get("resume_stage"))
    if checkpoint_bytes:
        if len(checkpoint_bytes) > WORKSPACE_MAX_BYTES:
            raise HostedHarnessError(
                "build_checkpoint_too_large",
                "The paused build workspace exceeds 256 MiB.",
                status_code=422,
            )
        validate_workspace_archive(checkpoint_bytes)
        resume_stage = infer_resume_stage(
            checkpoint_bytes,
            requested_stage=sanitized.get("resume_stage"),
            expected_scenarios=job.scenario_count,
        )
        with transaction.atomic():
            locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=job.id
            )
            if _build_settled_before_parking(locked):
                return locked
        digest = hashlib.sha256(checkpoint_bytes).hexdigest()
        size = len(checkpoint_bytes)
        object_key = f"harness-build-checkpoints/{job.organization_id}/{job.id}/{digest}.tar.gz"
        _upload(object_key, checkpoint_bytes)
    else:
        # No partial authoring directory yet; only step 1 ("start") or frozen "checks" is valid.
        metadata = (job.payload or {}).get("metadata") or {}
        resume_stage = "checks" if metadata.get("authoring_object_key") else "start"

    sanitized["resume_stage"] = resume_stage
    completed = completed_stages_for_resume(resume_stage)
    old_object_key: str | None = None
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        if _build_settled_before_parking(locked):
            if object_key and (build_checkpoint_of(locked) or {}).get("object_key") != object_key:
                _remove(object_key)
            return locked
        prev_cp = build_checkpoint_of(locked) or {}
        prev_key = prev_cp.get("object_key")
        if prev_key and prev_key != object_key:
            old_object_key = str(prev_key)
        now = timezone.now()
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        metadata[BUILD_CHECKPOINT_KEY] = {
            "object_key": object_key,
            "digest": f"sha256:{digest}" if digest else None,
            "size": size,
            "saved_at": now.isoformat(),
            "attempt_number": int(attempt_number),
            "resume_stage": resume_stage,
            "failed_stage": sanitized["failed_stage"],
            "completed_stages": completed,
            "rounds": prior_rounds + 1,
            "reason": "needs_input",
            "input_request": sanitized,
        }
        payload["metadata"] = metadata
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
        if old_object_key:
            transaction.on_commit(lambda key=old_object_key: _remove(key))
    logger.info(
        "build_parked_for_input",
        job_id=str(locked.id),
        reason_code=sanitized["reason_code"],
        failed_stage=sanitized["failed_stage"],
        resume_stage=resume_stage,
        field_keys=[f["key"] for f in sanitized["fields"]],
        round=prior_rounds + 1,
    )
    return locked


def save_partial_failure_checkpoint(
    job: HostedHarnessJob,
    checkpoint_bytes: bytes | None,
    *,
    failed_stage: str,
    attempt_number: int,
    reason: str = "failed",
) -> dict[str, Any] | None:
    """Best-effort snapshot of completed build steps on non-input failure or user cancel.

    Only persists a checkpoint when at least Step 1 (``contract.json``) completed, so
    retrying resumes from the exact stopped stage (``world``, ``scenarios``, or
    ``validation``) instead of restarting from Step 1.
    """
    from simulate.services.harness_releases import _remove, _upload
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
        # Full authoring is already frozen; checks resume already works without a partial copy.
        return None
    try:
        validate_workspace_archive(checkpoint_bytes)
    except Exception:
        return None
    resume_stage = infer_resume_stage(
        checkpoint_bytes, expected_scenarios=job.scenario_count
    )
    if resume_stage == "start":
        return None

    digest = hashlib.sha256(checkpoint_bytes).hexdigest()
    object_key = f"harness-build-checkpoints/{job.organization_id}/{job.id}/{digest}.tar.gz"
    try:
        _upload(object_key, checkpoint_bytes)
    except Exception:
        logger.warning(
            "build_partial_checkpoint_upload_failed",
            job_id=str(job.id),
            exc_info=True,
        )
        return None

    old_object_key: str | None = None
    descriptor: dict[str, Any]
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(id=job.id)
        if locked.deleted or locked.state == HostedHarnessJob.State.COMPLETED:
            _remove(object_key)
            return None
        prev_cp = build_checkpoint_of(locked) or {}
        prev_key = prev_cp.get("object_key")
        if prev_key and prev_key != object_key:
            old_object_key = str(prev_key)
        now = timezone.now()
        descriptor = {
            "object_key": object_key,
            "digest": f"sha256:{digest}",
            "size": len(checkpoint_bytes),
            "saved_at": now.isoformat(),
            "attempt_number": int(attempt_number),
            "resume_stage": resume_stage,
            "failed_stage": str(failed_stage or "")[:64],
            "completed_stages": completed_stages_for_resume(resume_stage),
            "rounds": int(prev_cp.get("rounds") or 0),
            "reason": reason,
            "input_request": None,
        }
        payload = dict(locked.payload or {})
        payload["metadata"] = {
            **(payload.get("metadata") or {}),
            BUILD_CHECKPOINT_KEY: descriptor,
        }
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
        if old_object_key:
            transaction.on_commit(lambda key=old_object_key: _remove(key))
    return descriptor


def load_build_checkpoint(
    job: HostedHarnessJob, *, resume_stage: ResumePoint
) -> bytes | None:
    """Download and clean the stored partial build checkpoint for restoration."""
    from simulate.services.harness_releases import _download

    checkpoint = build_checkpoint_of(job)
    if not checkpoint or not checkpoint.get("object_key"):
        return None
    if resume_stage == "start":
        return None
    try:
        raw = _download(str(checkpoint["object_key"]))
    except Exception:
        logger.warning(
            "build_checkpoint_download_missing",
            job_id=str(job.id),
            object_key=checkpoint.get("object_key"),
            exc_info=True,
        )
        return None
    return restorable_build_checkpoint(raw, resume_stage)


def delete_build_checkpoint(
    job: HostedHarnessJob, *, clear_metadata: bool = True
) -> None:
    """Remove any stored partial build checkpoint object best-effort."""
    from simulate.services.harness_releases import _remove

    checkpoint = build_checkpoint_of(job)
    object_key = checkpoint.get("object_key") if checkpoint else None
    if object_key:
        _remove(str(object_key))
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
                "summary": message or "Provide the LiveKit dispatch agent name to continue.",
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
                "summary": message or "The provider rejected your credentials. Enter valid credentials to resume.",
                "fields": fields,
            }
        )
    return None


_INTERNAL_PATH_RE = re.compile(
    r"(?:/opt/alk-venv|/work/alk-src|/work/alk-chat-src|/home/svc-control|/usr/local/bin/e2b-)[^\s'\"`)\]]*"
)
_SOURCE_PREFIX_RE = re.compile(r"/work/source/")
_SECRET_VALUE_LIKE_RE = re.compile(
    r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----[A-Za-z0-9+/=\s]{0,8192}"
    r"(?:-----END [A-Z ]{0,40}PRIVATE KEY-----)?"
    r"|sk-[A-Za-z0-9_\-]{12,}"
    r"|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{8,}"
    r"|AIza[0-9A-Za-z_\-]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    r"|xox[abposr]-[A-Za-z0-9\-]{10,}"
    r"|eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]*"
    r"|Bearer\s+[A-Za-z0-9._\-]{16,}"
)
_URL_CREDENTIALS_RE = re.compile(
    r"\b([A-Za-z][A-Za-z0-9+.\-]{0,20}://[^\s/:@'\"]{1,256}):[^\s/@'\"]{1,256}@"
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"\b([A-Za-z0-9_]*(?i:KEY|SECRET|TOKEN|PASSWORD|PASSWD|PASSPHRASE)S?\s*=\s*)"
    r"[\"']?[^\s\"'=,;&][^\s\"',;&]*"
)

_SECRET_MATERIAL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"generated_runtime_secret_material_detected:.*"),
        "A hardcoded secret or key-like string was detected in your agent repository.",
    ),
)

_AGENT_CODE_ERROR_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    *_SECRET_MATERIAL_PATTERNS,
    (
        re.compile(
            r"(?:runtime_node_package_manager_missing|runtime_node_lock_required).*"
        ),
        "Your Node.js agent repository is missing a valid package.json or lockfile.",
    ),
    (
        re.compile(r"(?:generated_runtime_entrypoint_ambiguous|component_ambiguous):.*"),
        "Could not uniquely determine your agent's entrypoint in the repository.",
    ),
    (
        re.compile(r"(?:runtime_dockerfile_unsupported|managed_name_unsupported):.*"),
        "Your repository's Docker or Compose configuration uses an unsupported setup.",
    ),
    (
        re.compile(r"psql:.*ERROR:\s+.*"),
        "Your repository's database schema or seed SQL failed to execute in PostgreSQL.",
    ),
    (
        re.compile(r"(?:anthropic|openai|google\.genai)\.\w*Error:.*"),
        "Your agent code made a model API call that the provider rejected.",
    ),
    (
        re.compile(r"\b(SyntaxError|IndentationError|TabError)\b.*"),
        "Your agent code has a syntax error and could not be loaded.",
    ),
    (
        re.compile(r"\b(ModuleNotFoundError|ImportError)\b.*"),
        "Your agent code is missing a Python dependency or has a broken import.",
    ),
    (
        re.compile(r"(?:Cannot find module|ERR_MODULE_NOT_FOUND).*"),
        "Your agent code is missing a Node.js module or dependency.",
    ),
    (
        re.compile(r"\b(NameError|TypeError|AttributeError|ValueError|ZeroDivisionError|ReferenceError)\b.*"),
        "Your agent raised an unhandled error while starting or handling requests.",
    ),
    (
        re.compile(r"(?:TimeoutExpired:.*timed out|submitted command (?:exited|produced no stdout)|Failed to spawn:|depends_on/spawn_failed|exited before started_check passed).*"),
        "Your agent command crashed, timed out, or exited before becoming ready during validation.",
    ),
    (
        re.compile(r"(?:build/build_failed|ERROR:\s*Could not find a version|No matching distribution found|npm ERR!|ERR_PNPM_|uv sync.*failed).*", re.IGNORECASE),
        "Installing your agent's dependencies failed.",
    ),
    (
        re.compile(r"(?:depends_on_timeout|readiness probe did not pass|started_check did not pass).*"),
        "Your agent started, but its server or readiness probe did not pass in time (check bound port and health endpoint).",
    ),
    (
        re.compile(r"(?:Address already in use|EADDRINUSE|failed to bind|could not start server).*", re.IGNORECASE),
        "Your agent server failed to bind and start cleanly.",
    ),
)

_HARNESS_INTERNAL_ERROR_RE = re.compile(
    r"(?:StoreError:\s*no_world_role|Source data invariant review|Completed tool evidence collection failed|Tool contract certification rejected|platform ingress request was rejected)",
    re.IGNORECASE,
)

_CAUSE_DIAGNOSES: dict[str, tuple[str, str, str, str]] = {
    "agent_exited_before_ready": (
        "agent_code",
        "Your agent crashed during startup",
        "Your agent process exited before passing its health/readiness check.",
        "Check your agent's startup code, dependencies, and entrypoint, push a fix (or upload an updated archive), then rebuild.",
    ),
    "agent_not_ready_in_time": (
        "agent_code",
        "Your agent did not become ready in time",
        "Your agent started, but its server or readiness endpoint did not respond before the startup timeout.",
        "Check that your agent listens on the expected port/host and finishes initialization promptly, then update your code and try again.",
    ),
    "chat_ingress_unsupported": (
        "agent_code",
        "Unsupported agent interface",
        "Your agent does not expose a supported HTTP/chat server interface (for example, it only runs as an interactive CLI/REPL).",
        "Expose an HTTP or supported framework endpoint in your agent code, update your repository or archive, and rebuild.",
    ),
    "voice_transport_unsupported": (
        "agent_code",
        "Unsupported voice transport in your agent",
        "Your agent's voice transport could not be wired into the hosted test harness.",
        "Update your agent to use a supported voice transport configuration, then rebuild.",
    ),
    "chat_target_refused": (
        "agent_code",
        "Your agent refused incoming requests",
        "The test harness could not connect to your agent's endpoint (connection refused).",
        "Verify your agent binds to the configured host/port and stays running, then push a fix and try again.",
    ),
    "chat_target_timeout": (
        "agent_code",
        "Your agent timed out responding to test messages",
        "Your agent started, but did not respond to validation messages before timing out.",
        "Check your agent's request handler for hangs or unhandled errors, update your code, and try again.",
    ),
    "dependency_not_ready_in_time": (
        "agent_code",
        "A service your agent depends on failed to start",
        "A dependency service declared by your repository (for example, in Docker Compose) did not become ready in time.",
        "Check your service definitions, migrations, and startup scripts in your repository, fix the issue, and rebuild.",
    ),
}

_CODE_OWNER_CODES = frozenset(
    {
        "source_subfolder_not_found",
        "unsupported_chat_ingress",
        "generated_runtime_plan_invalid",
        "agent_exited_before_ready",
        "agent_not_ready_in_time",
        "chat_ingress_unsupported",
        "voice_transport_unsupported",
        "dependency_install_failed",
        "source_build_failed",
        "build_failed",
        "seed_failed",
        "depends_on_timeout",
        "bundle_secret_material_detected",
        "generated_runtime_secret_material_detected",
        "runtime_node_package_manager_missing",
        "runtime_node_lock_required",
        "runtime_dockerfile_unsupported",
        "managed_name_unsupported",
        "component_ambiguous",
        "runtime_environment_reserved_name",
        "agent_type_unsupported",
    }
)

_CONFIG_OWNER_CODES = frozenset(
    {
        "credential_unavailable",
        "provider_credentials_invalid",
        "livekit_agent_name_missing",
        "phone_number_invalid",
        "agent_prompt_missing",
        "agent_prompt_too_long",
        "provider_import_public_capability_invalid",
        "provider_import_public_capability_ambiguous",
        "build_input_rounds_exceeded",
    }
)


def _sanitize_excerpt(text: str) -> str:
    cleaned = _INTERNAL_PATH_RE.sub("[harness]", text)
    cleaned = _SOURCE_PREFIX_RE.sub("", cleaned)
    cleaned = _SECRET_VALUE_LIKE_RE.sub("[redacted]", cleaned)
    cleaned = _URL_CREDENTIALS_RE.sub(r"\1:[redacted]@", cleaned)
    cleaned = _SECRET_ASSIGNMENT_RE.sub(r"\1[redacted]", cleaned)
    return cleaned.strip()


def _extract_code_evidence(
    raw_texts: list[str],
    patterns: tuple[tuple[re.Pattern[str], str], ...] = _AGENT_CODE_ERROR_PATTERNS,
) -> tuple[str | None, str | None]:
    """Return ``(friendly_message, sanitized_excerpt)`` for recognizable user-code errors."""
    for text in raw_texts:
        if not text:
            continue
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        for pattern, friendly in patterns:
            for idx, line in enumerate(lines):
                if not pattern.search(line):
                    continue
                snippet_lines: list[str] = []
                if idx > 0 and (
                    "File " in lines[idx - 1]
                    or "/work/source/" in lines[idx - 1]
                    or lines[idx - 1].startswith("at ")
                ):
                    snippet_lines.append(lines[idx - 1])
                snippet_lines.append(line)
                excerpt = _sanitize_excerpt("\n".join(snippet_lines))[:400]
                return friendly, excerpt
    return None, None


def diagnose_build_failure(
    failure: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Classify a non-input build failure into an actionable, secret-safe user summary.

    Clearly distinguishes issues in the user's own agent code (``owner="agent_code"``)
    from configuration issues, environment authoring issues, and transient platform
    failures so the UI shows a concrete explanation instead of a generic error.
    """
    if not isinstance(failure, Mapping) or not failure:
        return None

    code = str(failure.get("code") or "").strip()
    cause = str(failure.get("cause") or "").strip()
    domain = str(failure.get("domain") or "").strip().lower()
    raw_message = str(failure.get("message") or "").strip()
    details = failure.get("details") if isinstance(failure.get("details"), Mapping) else {}
    harness_failure = (
        details.get("harness_failure")
        if isinstance(details.get("harness_failure"), Mapping)
        else {}
    )
    raw_sources = [
        str(details.get("process_logs") or ""),
        str(harness_failure.get("message") or ""),
        str(harness_failure.get("detail") or ""),
        raw_message,
        str(details.get("guest_log_tail") or ""),
    ]

    # Do not blame user agent code when the primary failure is a known harness/platform error.
    primary_failure_text = "\n".join(
        p for p in (str(harness_failure.get("message") or ""), raw_message) if p
    )
    harness_internal = bool(_HARNESS_INTERNAL_ERROR_RE.search(primary_failure_text))

    friendly_code_msg, excerpt = (
        (None, None) if harness_internal else _extract_code_evidence(raw_sources)
    )
    secret_msg, secret_excerpt = (
        (None, None)
        if harness_internal
        else _extract_code_evidence(raw_sources, _SECRET_MATERIAL_PATTERNS)
    )
    if secret_msg is not None:
        return {
            "owner": "agent_code",
            "title": "Hardcoded secret in your agent code",
            "message": secret_msg,
            "action_hint": (
                "Remove the hardcoded key or key-like string from the listed file, "
                "load it from an environment variable instead, then rebuild."
            ),
            "evidence_excerpt": secret_excerpt,
            "cause": cause or None,
            "code": "generated_runtime_secret_material_detected",
        }

    if code == "agent_type_unsupported":
        return {
            "owner": "agent_code",
            "title": "Unsupported agent type",
            "message": _sanitize_excerpt(
                raw_message or "This agent type is not supported yet."
            )[:500],
            "action_hint": "Use a supported chat, tool-calling, or voice agent repository/archive.",
            "evidence_excerpt": None,
            "cause": cause or None,
            "code": code,
        }

    if cause in _CAUSE_DIAGNOSES:
        owner, title, default_msg, action_hint = _CAUSE_DIAGNOSES[cause]
        message = friendly_code_msg or default_msg
        return {
            "owner": owner,
            "title": title,
            "message": _sanitize_excerpt(message)[:500],
            "action_hint": action_hint,
            "evidence_excerpt": excerpt,
            "cause": cause,
            "code": code or cause,
        }

    if friendly_code_msg is not None or code in _CODE_OWNER_CODES:
        return {
            "owner": "agent_code",
            "title": "Issue in your agent code",
            "message": _sanitize_excerpt(
                friendly_code_msg
                or raw_message
                or "Your agent failed to build or start cleanly."
            )[:500],
            "action_hint": (
                "Fix this issue in your agent's code (push a fix to your repository or "
                "upload an updated archive), then rebuild or resume."
            ),
            "evidence_excerpt": excerpt,
            "cause": cause or None,
            "code": code or "agent_code_error",
        }

    if code in _CONFIG_OWNER_CODES:
        return {
            "owner": "agent_config",
            "title": "Agent configuration issue",
            "message": _sanitize_excerpt(
                raw_message or "The agent configuration needs to be updated before the build can continue."
            )[:500],
            "action_hint": "Update the agent settings or credentials and try again.",
            "evidence_excerpt": None,
            "cause": cause or None,
            "code": code,
        }

    combined_raw = "\n".join(raw_sources)
    if (
        "the harness did not finish the build in time" in combined_raw.lower()
        or "capabilities_expired" in combined_raw.lower()
    ):
        return {
            "owner": "infrastructure",
            "title": "Build timed out before finishing",
            "message": "The build ran out of time in the sandbox before completing all steps.",
            "action_hint": "Resume from the last saved step — earlier completed steps are kept.",
            "evidence_excerpt": None,
            "cause": cause or None,
            "code": code or "build_timed_out",
        }

    if domain == "infrastructure":
        return {
            "owner": "infrastructure",
            "title": "Temporary build infrastructure issue",
            "message": _sanitize_excerpt(
                raw_message or "The build sandbox encountered a temporary infrastructure error."
            )[:500],
            "action_hint": "Try again to resume from the last completed step.",
            "evidence_excerpt": None,
            "cause": cause or None,
            "code": code or "infrastructure_error",
        }

    return {
        "owner": "environment",
        "title": "Environment build could not complete",
        "message": _sanitize_excerpt(
            raw_message or "The build stopped before finishing validation."
        )[:500],
        "action_hint": (
            "Review the error details below. If this comes from your agent code or setup, "
            "update your agent and rebuild; otherwise try resuming from the last completed step."
        ),
        "evidence_excerpt": excerpt,
        "cause": cause or None,
        "code": code or "build_failed",
    }

