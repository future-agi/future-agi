"""E2B control-plane job helpers for public benchmark parity and release sealing.

Platform NEVER imports ``fi.alk`` or executes benchmark worlds in-process.
Instead, parity verification and release archive sealing run inside isolated E2B
sandboxes via ``python -m fi.alk.bench.hosted_benchmark_entrypoint`` using the
exact same ``AdaptationLaunch`` / ``HostedHarnessJob`` lifecycle as
``harness_releases.customization_launch_for`` and ``complete_customization``.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import urllib.parse
import zlib
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from simulate.models import (
    BenchmarkImportStatus,
    BenchmarkTaskSelectionMode,
    HarnessBenchmarkImport,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedHarnessAttempt,
    HostedHarnessJob,
)
from simulate.services.harness_releases import (
    ENVIRONMENT_RELEASE_SCHEMA,
    SUITE_RELEASE_SCHEMA,
    AdaptationLaunch,
    designer_agent,
    release_manifest_digest,
    upload_release_archive,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_json_bytes,
    publication_refused,
)
from simulate.services.hosted_harness_validation import validate_jsonb_strings

logger = structlog.get_logger(__name__)

BENCHMARK_JOB_SCHEMA = "futureagi.benchmark-job.v1"
BENCHMARK_JOB_RESULT_SCHEMA = "futureagi.benchmark-job-result.v1"
BENCHMARK_OUTPUT = "/work/benchmark-output"
BENCHMARK_OUTPUT_MAX_BYTES = 128 * 1024 * 1024
_MAX_ARCHIVE_MEMBERS = 20_000

_DEFAULT_ARCHIVE_EGRESS_DOMAINS: tuple[str, ...] = (
    "github.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
)

_TERMINAL_STATES = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)


def benchmark_job_of(job: HostedHarnessJob) -> dict[str, Any] | None:
    """Return ``metadata.benchmark_job`` when ``job`` is an internal benchmark worker job."""
    value = ((job.payload or {}).get("metadata") or {}).get("benchmark_job")
    return value if isinstance(value, dict) else None


def benchmark_job_settled(job: HostedHarnessJob) -> bool:
    """True once a benchmark worker job reached a terminal state."""
    return benchmark_job_of(job) is not None and job.state in _TERMINAL_STATES


def benchmark_launch_for(job: HostedHarnessJob) -> AdaptationLaunch | None:
    """Return the E2B launch contract for a public benchmark parity/seal worker job."""
    if benchmark_job_of(job) is None:
        return None
    return AdaptationLaunch(
        uploads=(),
        prepare_command=f"mkdir -p {BENCHMARK_OUTPUT}",
        command=(
            "python -m fi.alk.bench.hosted_benchmark_entrypoint "
            f"--job /work/job.json --output {BENCHMARK_OUTPUT}"
        ),
    )


def benchmark_job_egress_domains(job: HostedHarnessJob) -> list[str]:
    """Pinned upstream archive domains the E2B benchmark worker may fetch from."""
    domains: list[str] = list(_DEFAULT_ARCHIVE_EGRESS_DOMAINS)
    meta = benchmark_job_of(job) or {}
    pinned_url = meta.get("pinned_archive_url")
    if isinstance(pinned_url, str) and pinned_url.strip():
        parsed = urllib.parse.urlparse(pinned_url.strip())
        host = (parsed.hostname or "").strip().lower()
        if host and host not in domains:
            domains.append(host)
    return domains


def _load_pinned_archives_config() -> Mapping[Any, Any]:
    """Read ``HARNESS_BENCHMARK_PINNED_ARCHIVES`` from Django settings or env JSON."""
    raw: Any = getattr(settings, "HARNESS_BENCHMARK_PINNED_ARCHIVES", None)
    if raw is None or raw == "":
        raw = os.environ.get("HARNESS_BENCHMARK_PINNED_ARCHIVES")
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            logger.warning("invalid_harness_benchmark_pinned_archives_json")
            return {}
        if isinstance(parsed, Mapping):
            return parsed
        logger.warning("invalid_harness_benchmark_pinned_archives_type")
    return {}


def _pinned_archive_for(
    spec: Any, upstream_revision: str
) -> tuple[str | None, str | None]:
    """Resolve optional pinned archive URL & SHA-256 from settings/env or BenchmarkRevision."""
    configured = _load_pinned_archives_config()
    if configured:
        nested = configured.get(spec.id)
        entry = (
            configured.get(f"{spec.id}@{upstream_revision}")
            or configured.get((spec.id, upstream_revision))
            or (nested.get(upstream_revision) if isinstance(nested, Mapping) else None)
        )
        if isinstance(entry, Mapping):
            url = str(entry.get("url") or entry.get("pinned_archive_url") or "").strip()
            sha = str(entry.get("sha256") or entry.get("expected_sha256") or "").strip()
            if url:
                return url, sha or None
    rev_info = spec.revision_info(upstream_revision)
    if rev_info is not None:
        rev_url = getattr(rev_info, "pinned_archive_url", None)
        rev_sha = getattr(rev_info, "expected_sha256", None)
        if rev_url:
            return str(rev_url), str(rev_sha) if rev_sha else None
    return None, None


def _parity_summary_from_report(
    report: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(report, Mapping) or not report:
        return None
    summary: dict[str, Any] = {
        "is_matched": bool(report.get("is_matched")),
        "matched": int(report.get("matched") or 0),
        "total": int(report.get("total") or 0),
        "known_failures": int(report.get("known_failures") or 0),
        "known_failure_task": str(report.get("known_failure_task") or ""),
        "known_failure_matched": bool(report.get("known_failure_matched")),
        "verification_mode": str(report.get("verification_mode") or ""),
        "source_mode": report.get("source_mode"),
        "world_runtime": report.get("world_runtime"),
        "fixture_digest": str(report.get("fixture_digest") or ""),
    }
    if report.get("source_digest"):
        summary["source_digest"] = str(report["source_digest"])
    return summary


def benchmark_job_payload(
    organization: Any,
    *,
    benchmark_import: HarnessBenchmarkImport,
    spec: Any,
    action: Literal["parity", "seal"],
    name: str | None = None,
) -> dict[str, Any]:
    """Build a validated ``HostedHarnessJob`` payload for an E2B parity or seal job."""
    from simulate.serializers.harness_job import HarnessJobCreateSerializer

    if action not in ("parity", "seal"):
        raise HostedHarnessError(
            "benchmark_job_action_invalid",
            f"Unsupported benchmark job action {action!r}.",
            status_code=400,
        )

    final_name = (
        str(name).strip()[:255] if name and str(name).strip() else benchmark_import.name
    )
    serializer = HarnessJobCreateSerializer(
        data={
            "agent": designer_agent(),
            "artifacts": {"level": "full"},
            # Worker runs hosted_benchmark_entrypoint rather than per-scenario calls.
            "scenario_count": 1,
            "metadata": {"name": final_name},
        },
        context={"composition": True},
    )
    if not serializer.is_valid():
        raise HostedHarnessError(
            "benchmark_job_payload_invalid",
            json.dumps(serializer.errors, default=str),
            status_code=400,
        )

    payload = serializer.validated_data
    parity_report = benchmark_import.parity_report or {}
    expected_source_digest = (
        str(parity_report.get("source_digest"))
        if isinstance(parity_report, Mapping) and parity_report.get("source_digest")
        else None
    )
    pinned_archive_url, expected_sha256 = _pinned_archive_for(
        spec, benchmark_import.upstream_revision
    )

    payload["metadata"]["benchmark_job"] = {
        "schema_version": BENCHMARK_JOB_SCHEMA,
        "action": action,
        "import_id": str(benchmark_import.id),
        "benchmark_id": benchmark_import.benchmark_id,
        "runner_kind": str(getattr(spec, "runner_kind", "") or "stateful_tool_world"),
        "upstream_revision": benchmark_import.upstream_revision,
        "release_id": benchmark_import.release_id,
        "name": final_name,
        "runtime_config": dict(benchmark_import.runtime_config or {}),
        "upstream_runtime_config": dict(spec.upstream_runtime_config),
        "task_selection_mode": benchmark_import.task_selection_mode,
        "selected_task_ids": list(benchmark_import.selected_task_ids or []),
        "subset_size": (
            len(benchmark_import.selected_task_ids or [])
            if benchmark_import.task_selection_mode == "subset"
            else None
        ),
        "repeats": int(benchmark_import.repeats),
        "is_subset": bool(benchmark_import.is_subset),
        "subset_label": benchmark_import.subset_label or "",
        "splits": dict(benchmark_import.splits or {}),
        "test_only": bool(benchmark_import.test_only),
        "expected_source_digest": expected_source_digest,
        "parity_summary": (
            _parity_summary_from_report(parity_report) if action == "seal" else None
        ),
        "pinned_archive_url": pinned_archive_url,
        "expected_sha256": expected_sha256,
    }
    document: dict[str, Any] = json.loads(json.dumps(payload, default=str))
    return document


def _failure_envelope(
    code: str,
    message: str,
    *,
    stage: str = "running",
    domain: str = "environment",
) -> dict[str, Any]:
    return {
        "domain": domain,
        "stage": stage,
        "code": str(code or "benchmark_job_failed")[:128],
        "message": str(message or "Benchmark worker job failed.")[:2000],
    }


def _import_failure_summary(failure: Mapping[str, Any]) -> dict[str, str]:
    return {
        "code": str(failure.get("code") or "benchmark_job_failed")[:128],
        "message": str(failure.get("message") or "Benchmark worker job failed.")[:2000],
        "stage": str(failure.get("stage") or "running")[:128],
    }


def _safe_archive_path(output: Path, filename: Any, default_name: str) -> Path:
    raw = str(filename or default_name).strip()
    if (
        not raw
        or "/" in raw
        or "\\" in raw
        or raw in (".", "..")
        or Path(raw).name != raw
    ):
        raise HostedHarnessError(
            "benchmark_seal_invalid_archive_name",
            f"Unsafe benchmark archive filename {raw!r}.",
            status_code=422,
        )
    root = output.resolve()
    candidate = (root / raw).resolve()
    if candidate.parent != root or not candidate.is_file():
        raise HostedHarnessError(
            "benchmark_seal_archive_missing",
            f"Sealed benchmark archive {raw!r} is missing from E2B output.",
            status_code=422,
        )
    if candidate.stat().st_size > BENCHMARK_OUTPUT_MAX_BYTES:
        raise HostedHarnessError(
            "benchmark_seal_archive_too_large",
            f"Sealed benchmark archive {raw!r} exceeds size cap.",
            status_code=422,
        )
    return candidate


def _normalize_tar_relpath(name: str) -> str:
    cleaned = name.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned in (".", "..") or cleaned.startswith("/"):
        raise HostedHarnessError(
            "benchmark_seal_invalid_member",
            f"Unsafe tar member path {name!r}.",
            status_code=422,
        )
    posix = PurePosixPath(cleaned)
    if ".." in posix.parts:
        raise HostedHarnessError(
            "benchmark_seal_invalid_member",
            f"Path traversal in tar member {name!r}.",
            status_code=422,
        )
    return posix.as_posix()


def _verify_sealed_tarball(
    archive_bytes: bytes,
    *,
    manifest_filename: str,
    expected_schema: str,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Verify every member SHA-256 and manifest digest of a sealed `.tar.gz` archive."""
    files: dict[str, bytes] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tar:
            total_bytes = 0
            member_count = 0
            for member in tar.getmembers():
                member_count += 1
                if member_count > _MAX_ARCHIVE_MEMBERS:
                    raise HostedHarnessError(
                        "benchmark_seal_too_many_members",
                        f"Sealed benchmark archive exceeds {_MAX_ARCHIVE_MEMBERS} members.",
                        status_code=422,
                    )
                if member.isdir():
                    continue
                if not member.isfile():
                    raise HostedHarnessError(
                        "benchmark_seal_invalid_member",
                        f"Non-regular file member {member.name!r} in sealed archive.",
                        status_code=422,
                    )
                rel = _normalize_tar_relpath(member.name)
                total_bytes += member.size
                if total_bytes > BENCHMARK_OUTPUT_MAX_BYTES:
                    raise HostedHarnessError(
                        "benchmark_seal_archive_too_large",
                        "Uncompressed sealed benchmark archive exceeds size cap.",
                        status_code=422,
                    )
                extracted = tar.extractfile(member)
                if extracted is None:
                    continue
                files[rel] = extracted.read()
    except HostedHarnessError:
        raise
    except (tarfile.TarError, OSError, EOFError, zlib.error) as exc:
        raise HostedHarnessError(
            "benchmark_seal_archive_corrupt",
            f"Could not read sealed benchmark archive: {exc}",
            status_code=422,
        ) from exc

    raw_manifest = files.get(manifest_filename)
    if raw_manifest is None:
        raise HostedHarnessError(
            "benchmark_seal_manifest_missing",
            f"Sealed archive is missing {manifest_filename!r}.",
            status_code=422,
        )
    try:
        manifest = json.loads(raw_manifest.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise HostedHarnessError(
            "benchmark_seal_manifest_invalid",
            f"Sealed {manifest_filename!r} is not valid JSON: {exc}",
            status_code=422,
        ) from exc
    if not isinstance(manifest, dict):
        raise HostedHarnessError(
            "benchmark_seal_manifest_invalid",
            f"Sealed {manifest_filename!r} must be a JSON object.",
            status_code=422,
        )
    validate_jsonb_strings(manifest, field=manifest_filename)
    if manifest.get("schema_version") != expected_schema:
        raise HostedHarnessError(
            "benchmark_seal_schema_mismatch",
            f"Unexpected {manifest_filename} schema_version {manifest.get('schema_version')!r}.",
            status_code=422,
        )

    declared_files = manifest.get("files")
    if not isinstance(declared_files, list) or not declared_files:
        raise HostedHarnessError(
            "benchmark_seal_manifest_invalid",
            f"Sealed {manifest_filename!r} must declare its files list.",
            status_code=422,
        )
    listed: dict[str, tuple[str, int]] = {}
    for entry in declared_files:
        if (
            not isinstance(entry, Mapping)
            or not isinstance(entry.get("path"), str)
            or not isinstance(entry.get("sha256"), str)
            or not isinstance(entry.get("size"), int)
            or isinstance(entry.get("size"), bool)
        ):
            raise HostedHarnessError(
                "benchmark_seal_manifest_invalid",
                f"Sealed {manifest_filename!r} contains an invalid file record.",
                status_code=422,
            )
        rel = _normalize_tar_relpath(entry["path"])
        if rel in listed:
            raise HostedHarnessError(
                "benchmark_seal_manifest_invalid",
                f"Sealed {manifest_filename!r} lists duplicate file {rel!r}.",
                status_code=422,
            )
        expected_hex = entry["sha256"].strip().lower().removeprefix("sha256:")
        listed[rel] = (expected_hex, int(entry["size"]))
    actual_non_manifest = {k for k in files if k != manifest_filename}
    if set(listed.keys()) != actual_non_manifest:
        raise HostedHarnessError(
            "benchmark_seal_file_set_mismatch",
            f"Sealed archive contents do not match {manifest_filename} file list.",
            status_code=422,
        )
    for rel, (expected_hex, expected_size) in listed.items():
        raw_content = files[rel]
        actual_hex = hashlib.sha256(raw_content).hexdigest()
        if actual_hex != expected_hex or len(raw_content) != expected_size:
            raise HostedHarnessError(
                "benchmark_seal_file_digest_mismatch",
                f"Sealed archive file {rel!r} digest or size does not match manifest.",
                status_code=422,
            )

    declared_digest = str(manifest.get("digest") or "")
    computed_digest = release_manifest_digest(manifest)
    if not declared_digest or declared_digest != computed_digest:
        raise HostedHarnessError(
            "benchmark_seal_digest_mismatch",
            f"Sealed {manifest_filename} digest does not match canonical manifest hash.",
            status_code=422,
        )
    return manifest, files


def _parse_json_member(
    files: Mapping[str, bytes], relpath: str, *, default: Any = None
) -> Any:
    raw = files.get(relpath)
    if raw is None:
        return default
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise HostedHarnessError(
            "benchmark_seal_member_invalid",
            f"Sealed archive file {relpath!r} is not valid JSON: {exc}",
            status_code=422,
        ) from exc
    validate_jsonb_strings(parsed, field=relpath)
    return parsed


def _prepare_seal_output(
    job: HostedHarnessJob,
    meta: Mapping[str, Any],
    result: Mapping[str, Any],
    output: Path,
) -> dict[str, Any]:
    """Validate E2B seal output & upload archives to object storage OUTSIDE any DB transaction."""
    env_path = _safe_archive_path(
        output, result.get("environment_archive"), "environment_release.tar.gz"
    )
    suite_path = _safe_archive_path(
        output, result.get("suite_archive"), "suite_release.tar.gz"
    )
    env_bytes = env_path.read_bytes()
    suite_bytes = suite_path.read_bytes()

    env_manifest, env_files = _verify_sealed_tarball(
        env_bytes,
        manifest_filename="release.json",
        expected_schema=ENVIRONMENT_RELEASE_SCHEMA,
    )
    suite_manifest, suite_files = _verify_sealed_tarball(
        suite_bytes,
        manifest_filename="suite.json",
        expected_schema=SUITE_RELEASE_SCHEMA,
    )

    reported_env_manifest = result.get("environment_manifest")
    if isinstance(reported_env_manifest, Mapping):
        if str(reported_env_manifest.get("digest") or "") != env_manifest["digest"]:
            raise HostedHarnessError(
                "benchmark_seal_manifest_mismatch",
                "result.json environment_manifest digest does not match environment_release.tar.gz.",
                status_code=422,
            )
    reported_suite_manifest = result.get("suite_manifest")
    if isinstance(reported_suite_manifest, Mapping):
        if str(reported_suite_manifest.get("digest") or "") != suite_manifest["digest"]:
            raise HostedHarnessError(
                "benchmark_seal_manifest_mismatch",
                "result.json suite_manifest digest does not match suite_release.tar.gz.",
                status_code=422,
            )

    suite_env_ref = (suite_manifest.get("environment") or {}).get("digest")
    if suite_env_ref != env_manifest["digest"]:
        raise HostedHarnessError(
            "benchmark_seal_lineage_mismatch",
            "Sealed suite manifest does not reference the sealed environment digest.",
            status_code=422,
        )

    expected_benchmark_id = str(meta["benchmark_id"])
    expected_revision = str(meta["upstream_revision"])
    manifest_benchmark_id = str(env_manifest.get("benchmark_id") or "").strip()
    if manifest_benchmark_id != expected_benchmark_id:
        raise HostedHarnessError(
            "benchmark_seal_identity_mismatch",
            "Sealed environment benchmark_id is missing or does not match import.",
            status_code=422,
        )
    manifest_revision = str(env_manifest.get("upstream_revision") or "").strip()
    if manifest_revision != expected_revision:
        raise HostedHarnessError(
            "benchmark_seal_identity_mismatch",
            "Sealed environment upstream_revision is missing or does not match import.",
            status_code=422,
        )

    from simulate.services.public_benchmark_runtime.grading import (
        VALID_VERIFICATION_MODES,
    )

    raw_expected_parity = meta.get("parity_summary")
    expected_parity_summary: Mapping[str, Any] = (
        raw_expected_parity if isinstance(raw_expected_parity, Mapping) else {}
    )
    expected_verification_mode = str(
        expected_parity_summary.get("verification_mode") or ""
    ).strip()
    raw_manifest_parity = env_manifest.get("parity")
    manifest_parity: Mapping[str, Any] = (
        raw_manifest_parity if isinstance(raw_manifest_parity, Mapping) else {}
    )
    actual_manifest_mode = str(manifest_parity.get("verification_mode") or "").strip()
    actual_result_mode = str(result.get("verification_mode") or "").strip()
    if actual_manifest_mode not in VALID_VERIFICATION_MODES:
        raise HostedHarnessError(
            "benchmark_seal_verification_mode_mismatch",
            (
                f"Sealed environment verification_mode {actual_manifest_mode!r} "
                "is missing or invalid."
            ),
            status_code=422,
        )
    if expected_verification_mode and (
        actual_manifest_mode != expected_verification_mode
        or (actual_result_mode and actual_result_mode != expected_verification_mode)
    ):
        raise HostedHarnessError(
            "benchmark_seal_verification_mode_mismatch",
            (
                f"Sealed verification_mode {actual_manifest_mode!r} does not match "
                f"parity verification_mode {expected_verification_mode!r}."
            ),
            status_code=422,
        )

    raw_tools = _parse_json_member(env_files, "tools.json", default=[])
    if isinstance(raw_tools, Mapping) and isinstance(raw_tools.get("tools"), list):
        raw_tool_items = raw_tools["tools"]
    elif isinstance(raw_tools, list):
        raw_tool_items = raw_tools
    else:
        raw_tool_items = []
    tools_doc: list[dict[str, Any]] = []
    for item in raw_tool_items:
        if not isinstance(item, Mapping):
            continue
        raw_fn = item.get("function")
        fn: Mapping[str, Any] = raw_fn if isinstance(raw_fn, Mapping) else {}
        tool_name = str(item.get("name") or fn.get("name") or "").strip()
        if not tool_name:
            continue
        description = str(item.get("description") or fn.get("description") or "")
        parameters = item.get("parameters") or fn.get("parameters") or {}
        normalized_tool: dict[str, Any] = {
            **dict(item),
            "name": tool_name,
            "description": description,
            "mutates_state": bool(item.get("mutates_state", False)),
            "parameters": dict(parameters) if isinstance(parameters, Mapping) else {},
        }
        tools_doc.append(normalized_tool)
    policy_doc = _parse_json_member(env_files, "policy.json", default={})
    if not isinstance(policy_doc, dict):
        policy_doc = {}

    provision_doc = _parse_json_member(suite_files, "provision.json", default={})
    raw_personas = (
        provision_doc.get("personas") if isinstance(provision_doc, Mapping) else None
    )
    if not isinstance(raw_personas, list) or not raw_personas:
        raise HostedHarnessError(
            "benchmark_seal_personas_missing",
            "Sealed suite archive is missing provision.json personas.",
            status_code=422,
        )
    personas: list[dict[str, Any]] = [
        dict(item) for item in raw_personas if isinstance(item, Mapping)
    ]
    if len(personas) != len(raw_personas):
        raise HostedHarnessError(
            "benchmark_seal_personas_invalid",
            "Sealed suite provision.json personas must be JSON objects.",
            status_code=422,
        )

    selected_tasks: list[str] = []
    for idx, persona in enumerate(personas):
        key = str(persona.get("scenario_key") or persona.get("name") or "").strip()
        if not key:
            raise HostedHarnessError(
                "benchmark_seal_personas_invalid",
                f"Sealed persona at index {idx} is missing scenario_key.",
                status_code=422,
            )
        selected_tasks.append(key)

    from simulate.services.public_benchmark_runtime.grading import safe_task_slug

    # Extract per-task instructions & tests strictly from verified suite_files
    # (NEVER from unsealed result.json).
    personas_by_key: dict[str, Mapping[str, Any]] = {
        task_id: persona
        for persona, task_id in zip(personas, selected_tasks, strict=True)
    }
    task_docs: dict[str, tuple[str, str]] = {}
    for scenario_entry in suite_manifest.get("scenarios") or ():
        if not isinstance(scenario_entry, Mapping):
            continue
        task_id = str(
            scenario_entry.get("key") or scenario_entry.get("task_id") or ""
        ).strip()
        if not task_id:
            continue
        slug = safe_task_slug(task_id)
        rel_path = str(scenario_entry.get("path") or "").strip().strip("/")
        candidate_paths = [
            rel_path,
            f"{rel_path}/scenario.json" if rel_path else "",
            f"scenarios/{slug}/scenario.json",
        ]
        sc_doc: Mapping[str, Any] = {}
        for candidate in candidate_paths:
            if candidate and candidate in suite_files:
                parsed_sc = _parse_json_member(suite_files, candidate, default={})
                if isinstance(parsed_sc, Mapping):
                    sc_doc = parsed_sc
                break

        user_sim_rel = f"user_simulator/scenarios/{slug}.json"
        user_sim_doc: Mapping[str, Any] = {}
        if user_sim_rel in suite_files:
            parsed_us = _parse_json_member(suite_files, user_sim_rel, default={})
            if isinstance(parsed_us, Mapping):
                user_sim_doc = parsed_us

        matched_persona: Mapping[str, Any] = personas_by_key.get(task_id) or {}
        instruction = str(
            sc_doc.get("instruction")
            or sc_doc.get("prompt")
            or user_sim_doc.get("instruction")
            or matched_persona.get("situation")
            or matched_persona.get("goal")
            or matched_persona.get("persona")
            or ""
        )
        raw_tests = sc_doc.get("tests")
        if raw_tests is None:
            raw_tests = sc_doc.get("checks")
        if raw_tests is None:
            raw_tests = matched_persona.get("outcome")
        if isinstance(raw_tests, str):
            tests_str = raw_tests
        elif isinstance(raw_tests, list):
            tests_str = "\n".join(str(t) for t in raw_tests)
        else:
            tests_str = ""
        task_docs[task_id] = (instruction, tests_str)

    for persona, task_id in zip(personas, selected_tasks, strict=True):
        if task_id not in task_docs:
            fallback_instruction = str(
                persona.get("situation")
                or persona.get("goal")
                or persona.get("persona")
                or f"Complete benchmark task {task_id}."
            )
            raw_outcome = persona.get("outcome")
            fallback_tests = raw_outcome if isinstance(raw_outcome, str) else ""
            task_docs[task_id] = (fallback_instruction, fallback_tests)

    env_digest = str(env_manifest["digest"])
    suite_digest = str(suite_manifest["digest"])
    env_object_key = (
        f"harness-releases/{job.organization_id}/environment/"
        f"{env_digest.removeprefix('sha256:')}.tar.gz"
    )
    suite_object_key = (
        f"harness-releases/{job.organization_id}/suite/"
        f"{suite_digest.removeprefix('sha256:')}.tar.gz"
    )

    # Upload sealed archives OUTSIDE any DB transaction (idempotent by digest).
    if not HarnessEnvironmentRelease.no_workspace_objects.filter(
        organization_id=job.organization_id, digest=env_digest
    ).exists():
        upload_release_archive(env_object_key, env_bytes)
    if not HarnessSuiteRelease.no_workspace_objects.filter(
        organization_id=job.organization_id, digest=suite_digest
    ).exists():
        upload_release_archive(suite_object_key, suite_bytes)

    parity_summary = (
        dict(env_manifest["parity"])
        if isinstance(env_manifest.get("parity"), Mapping)
        else dict(meta.get("parity_summary") or {})
    )

    return {
        "env_digest": env_digest,
        "env_object_key": env_object_key,
        "env_manifest": env_manifest,
        "tools_doc": tools_doc,
        "policy_doc": policy_doc,
        "suite_digest": suite_digest,
        "suite_object_key": suite_object_key,
        "suite_manifest": suite_manifest,
        "personas": personas,
        "task_docs": task_docs,
        "selected_tasks": selected_tasks,
        "parity_summary": parity_summary,
    }


def _read_and_validate_result(
    job: HostedHarnessJob,
    meta: Mapping[str, Any],
    output: Path | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Read `<output>/result.json` and validate envelope schema and identity."""
    action = str(meta.get("action") or "parity")
    stage = "checking_parity" if action == "parity" else "locking"
    if output is None:
        return None, _failure_envelope(
            "benchmark_result_missing",
            "E2B benchmark worker left no readable output directory.",
            stage=stage,
        )
    result_path = Path(output) / "result.json"
    if not result_path.is_file():
        return None, _failure_envelope(
            "benchmark_result_missing",
            "E2B benchmark worker left no readable result.json.",
            stage=stage,
        )
    try:
        raw = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return None, _failure_envelope(
            "benchmark_result_invalid",
            f"Could not parse E2B benchmark result.json: {exc}",
            stage=stage,
        )
    if not isinstance(raw, dict):
        return None, _failure_envelope(
            "benchmark_result_invalid",
            "E2B benchmark result.json must be a JSON object.",
            stage=stage,
        )
    try:
        validate_jsonb_strings(raw, field="benchmark_job_result")
    except Exception as exc:  # noqa: BLE001
        return None, _failure_envelope(
            "benchmark_result_invalid",
            f"E2B benchmark result.json contains invalid strings: {exc}",
            stage=stage,
        )

    if raw.get("schema_version") != BENCHMARK_JOB_RESULT_SCHEMA:
        return None, _failure_envelope(
            "benchmark_result_schema_invalid",
            (
                f"Unexpected benchmark result schema_version "
                f"{raw.get('schema_version')!r}."
            ),
            stage=stage,
        )

    if str(raw.get("action") or "") != action:
        return None, _failure_envelope(
            "benchmark_result_action_mismatch",
            f"Benchmark result action {raw.get('action')!r} does not match {action!r}.",
            stage=stage,
        )

    # Check failed status BEFORE identity checks so real ALK failure codes
    # (e.g. upstream_source_changed, upstream_revision_mismatch, parity_not_verified)
    # are never masked when the failure envelope omits upstream_revision.
    if raw.get("status") != "completed":
        reported = raw.get("failure")
        if isinstance(reported, Mapping):
            return None, _failure_envelope(
                str(reported.get("code") or f"benchmark_{action}_failed"),
                str(
                    reported.get("message") or f"E2B benchmark {action} worker failed."
                ),
                stage=str(reported.get("stage") or stage),
            )
        return None, _failure_envelope(
            f"benchmark_{action}_failed",
            f"E2B benchmark {action} worker did not complete.",
            stage=stage,
        )

    expected_benchmark_id = str(meta.get("benchmark_id") or "")
    expected_revision = str(meta.get("upstream_revision") or "")
    if str(raw.get("benchmark_id") or "") != expected_benchmark_id:
        return None, _failure_envelope(
            "benchmark_result_identity_mismatch",
            "Benchmark result benchmark_id does not match import.",
            stage=stage,
        )
    if str(raw.get("upstream_revision") or "") != expected_revision:
        return None, _failure_envelope(
            "benchmark_result_identity_mismatch",
            "Benchmark result upstream_revision does not match import.",
            stage=stage,
        )

    return raw, None


def _validate_parity_result(
    meta: Mapping[str, Any], result: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, int] | None, list[str] | None]:
    from simulate.serializers.harness_benchmark import (
        HarnessBenchmarkParityReportSerializer,
    )

    raw_report = result.get("parity_report")
    if not isinstance(raw_report, Mapping):
        raise HostedHarnessError(
            "benchmark_parity_report_missing",
            "E2B parity worker completed without a parity_report object.",
            status_code=422,
        )
    serializer = HarnessBenchmarkParityReportSerializer(data=dict(raw_report))
    if not serializer.is_valid():
        raise HostedHarnessError(
            "benchmark_parity_report_invalid",
            f"Invalid parity_report from E2B worker: {json.dumps(serializer.errors, default=str)}",
            status_code=422,
        )
    report: dict[str, Any] = json.loads(
        json.dumps(serializer.validated_data, default=str)
    )
    if report["benchmark_id"] != str(meta["benchmark_id"]) or report[
        "upstream_revision"
    ] != str(meta["upstream_revision"]):
        raise HostedHarnessError(
            "benchmark_parity_identity_mismatch",
            "parity_report identity does not match benchmark import.",
            status_code=422,
        )
    from simulate.services.public_benchmark_runtime.grading import (
        SOURCE_MODE_BUNDLED_SUITE,
        SOURCE_MODE_PINNED_ARCHIVE,
        SOURCE_MODE_UPSTREAM_CHECKOUT,
        VALID_VERIFICATION_MODES,
    )

    verification_mode = str(report.get("verification_mode") or "").strip()
    source_mode = str(report.get("source_mode") or "").strip()
    if bool(report.get("is_matched")) and (
        verification_mode not in VALID_VERIFICATION_MODES
        or (
            source_mode
            and source_mode
            not in {
                SOURCE_MODE_UPSTREAM_CHECKOUT,
                SOURCE_MODE_PINNED_ARCHIVE,
                SOURCE_MODE_BUNDLED_SUITE,
            }
        )
    ):
        raise HostedHarnessError(
            "benchmark_parity_verification_mode_invalid",
            (
                f"Parity report cannot be accepted as matched with verification_mode "
                f"{verification_mode!r} / source_mode {source_mode!r}; real upstream "
                "live world replay or self-contained bundled suite verification is required."
            ),
            status_code=422,
        )
    source_digest = result.get("source_digest") or raw_report.get("source_digest")
    if isinstance(source_digest, str) and source_digest.strip():
        report["source_digest"] = source_digest.strip()
    checked_runtime = meta.get("runtime_config")
    if isinstance(checked_runtime, Mapping):
        report["checked_runtime_config"] = dict(checked_runtime)

    loaded_split_counts: dict[str, int] | None = None
    raw_splits = result.get("loaded_split_counts")
    if isinstance(raw_splits, Mapping):
        parsed_splits: dict[str, int] = {}
        for split_name in ("train", "validation", "test"):
            if split_name in raw_splits and raw_splits[split_name] is not None:
                val = raw_splits[split_name]
                if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                    continue
                parsed_splits[split_name] = val
        if parsed_splits:
            parsed_splits.setdefault("train", 0)
            parsed_splits.setdefault("test", 0)
            loaded_split_counts = parsed_splits

    loaded_task_ids: list[str] | None = None
    raw_task_ids = result.get("loaded_task_ids")
    if isinstance(raw_task_ids, list):
        cleaned_ids = [
            str(item).strip()
            for item in raw_task_ids
            if isinstance(item, str) and item.strip()
        ]
        if cleaned_ids:
            loaded_task_ids = list(dict.fromkeys(cleaned_ids))

    return report, loaded_split_counts, loaded_task_ids


def _apply_import_failure(
    locked_import: HarnessBenchmarkImport,
    *,
    action: str,
    job_id: Any,
    failure: Mapping[str, Any],
) -> None:
    if locked_import.status == BenchmarkImportStatus.LOCKED:
        return
    summary = _import_failure_summary(failure)
    if action == "parity":
        if locked_import.parity_job_id and locked_import.parity_job_id != job_id:
            return
        locked_import.status = BenchmarkImportStatus.PARITY_FAILED
        locked_import.parity_matched = False
        locked_import.job_failure = summary
        locked_import.save(
            update_fields=["status", "parity_matched", "job_failure", "updated_at"]
        )
    elif action == "seal":
        if locked_import.lock_job_id and locked_import.lock_job_id != job_id:
            return
        locked_import.status = BenchmarkImportStatus.PARITY_PASSED
        locked_import.job_failure = summary
        locked_import.save(update_fields=["status", "job_failure", "updated_at"])


def record_benchmark_job(
    job: HostedHarnessJob,
    output: Path | None,
    *,
    attempt: HostedHarnessAttempt | None = None,
) -> HostedHarnessJob:
    """Settle an E2B public benchmark parity or seal worker job from its output directory.

    Validates archives and uploads them to object storage BEFORE acquiring DB row
    locks so object-storage I/O never holds a Postgres transaction open. ``attempt`` is
    the one that left the output: a job queued again since then, and its import, are
    left as they are.
    """
    job.refresh_from_db()
    if benchmark_job_settled(job) or (
        attempt is not None and publication_refused(attempt, job)
    ):
        return job

    meta = benchmark_job_of(job)
    if meta is None:
        return job

    action = str(meta.get("action") or "parity")
    stage = "checking_parity" if action == "parity" else "locking"
    canceled = bool(job.cancel_requested_at or job.deleted)

    parity_payload: (
        tuple[dict[str, Any], dict[str, int] | None, list[str] | None] | None
    ) = None
    seal_payload: dict[str, Any] | None = None
    failure: dict[str, Any] | None = None

    if not canceled:
        result, failure = _read_and_validate_result(job, meta, output)
        if failure is None and result is not None:
            try:
                if action == "parity":
                    parity_payload = _validate_parity_result(meta, result)
                elif action == "seal":
                    assert output is not None
                    seal_payload = _prepare_seal_output(job, meta, result, Path(output))
                else:
                    failure = _failure_envelope(
                        "benchmark_job_action_invalid",
                        f"Unsupported benchmark job action {action!r}.",
                        stage=stage,
                    )
            except HostedHarnessError as exc:
                failure = _failure_envelope(exc.code, exc.message, stage=stage)

    with transaction.atomic():
        locked_job = HostedHarnessJob._base_manager.select_for_update().get(id=job.id)
        if benchmark_job_settled(locked_job) or (
            attempt is not None and publication_refused(attempt, locked_job)
        ):
            return locked_job

        canceled = bool(locked_job.cancel_requested_at or locked_job.deleted)
        import_id = meta.get("import_id")
        locked_import = (
            HarnessBenchmarkImport.no_workspace_objects.select_for_update(of=("self",))
            .select_related(
                "organization", "workspace", "supersedes_environment", "parity_job"
            )
            .filter(
                id=import_id,
                organization_id=locked_job.organization_id,
                deleted=False,
            )
            .first()
            if import_id
            else None
        )

        job_result: dict[str, Any] | None = None

        if canceled:
            failure = None
            if locked_import is not None:
                _apply_import_failure(
                    locked_import,
                    action=action,
                    job_id=locked_job.id,
                    failure=_failure_envelope(
                        "benchmark_job_canceled",
                        f"Benchmark {action} job was canceled.",
                        stage=stage,
                    ),
                )
        elif locked_import is None:
            failure = failure or _failure_envelope(
                "benchmark_import_not_found",
                "Linked benchmark import no longer exists.",
                stage=stage,
            )
        elif failure is not None:
            _apply_import_failure(
                locked_import,
                action=action,
                job_id=locked_job.id,
                failure=failure,
            )
        elif action == "parity" and parity_payload is not None:
            report, loaded_split_counts, loaded_task_ids = parity_payload
            if (
                locked_import.parity_job_id
                and locked_import.parity_job_id != locked_job.id
            ) or locked_import.status in {
                BenchmarkImportStatus.LOCKING,
                BenchmarkImportStatus.LOCKED,
            }:
                # Stale parity job superseded by a newer parity check or lock job:
                # do not overwrite the import's current state.
                job_result = {
                    "action": "parity",
                    "import_id": str(locked_import.id),
                    "superseded": True,
                }
            else:
                from simulate.services.public_benchmarks import get_benchmark_spec

                spec = get_benchmark_spec(
                    locked_import.benchmark_id,
                    organization=locked_import.organization,
                )
                matched = bool(report["is_matched"])
                locked_import.parity_report = report
                locked_import.parity_matched = matched
                locked_import.status = (
                    BenchmarkImportStatus.PARITY_PASSED
                    if matched
                    else BenchmarkImportStatus.PARITY_FAILED
                )
                locked_import.job_failure = None
                update_fields = [
                    "parity_report",
                    "parity_matched",
                    "status",
                    "job_failure",
                    "updated_at",
                ]
                if (
                    locked_import.task_selection_mode == BenchmarkTaskSelectionMode.ALL
                    and not locked_import.is_subset
                ):
                    if loaded_split_counts is not None:
                        locked_import.splits = loaded_split_counts
                        locked_import.test_only = (
                            spec.test_only
                            or int(loaded_split_counts.get("train", 0)) == 0
                        )
                        update_fields.extend(["splits", "test_only"])
                        if int(loaded_split_counts.get("test", 0)) > 0:
                            locked_import.upstream_total_tasks = int(
                                loaded_split_counts["test"]
                            )
                            update_fields.append("upstream_total_tasks")
                    if loaded_task_ids is not None:
                        locked_import.selected_task_ids = loaded_task_ids
                        update_fields.append("selected_task_ids")
                locked_import.save(update_fields=update_fields)
                job_result = {
                    "action": "parity",
                    "import_id": str(locked_import.id),
                    "is_matched": matched,
                    "status": locked_import.status,
                }
        elif action == "seal" and seal_payload is not None:
            from simulate.services.public_benchmarks import (
                assert_import_ready_to_lock,
                finalize_locked_benchmark_import,
            )

            try:
                assert_import_ready_to_lock(locked_import, allow_locking_status=True)
                if (
                    locked_import.lock_job_id
                    and locked_import.lock_job_id != locked_job.id
                ):
                    raise HostedHarnessError(
                        "benchmark_lock_superseded",
                        "Benchmark import lock job was superseded.",
                        status_code=409,
                    )
                if (
                    locked_import.upstream_revision != str(meta["upstream_revision"])
                    or int(locked_import.repeats) != int(meta["repeats"])
                    or canonical_json_bytes(dict(locked_import.runtime_config or {}))
                    != canonical_json_bytes(dict(meta.get("runtime_config") or {}))
                ):
                    raise HostedHarnessError(
                        "benchmark_import_modified",
                        "Benchmark import changed while locking; please retry.",
                        status_code=409,
                    )
                with transaction.atomic():
                    finalized = finalize_locked_benchmark_import(
                        locked_import,
                        env_digest=seal_payload["env_digest"],
                        env_object_key=seal_payload["env_object_key"],
                        env_manifest=seal_payload["env_manifest"],
                        tools_doc=seal_payload["tools_doc"],
                        policy_doc=seal_payload["policy_doc"],
                        suite_digest=seal_payload["suite_digest"],
                        suite_object_key=seal_payload["suite_object_key"],
                        suite_manifest=seal_payload["suite_manifest"],
                        personas=seal_payload["personas"],
                        task_docs=seal_payload["task_docs"],
                        selected_tasks=seal_payload["selected_tasks"],
                        parity_summary=seal_payload["parity_summary"],
                        final_name=str(meta.get("name") or locked_import.name),
                        user=locked_import.created_by,
                    )
                job_result = {
                    "action": "seal",
                    "import_id": str(finalized.id),
                    "release_id": finalized.release_id,
                    "environment_release_id": str(
                        finalized.locked_environment_release_id
                    ),
                    "suite_release_id": str(finalized.locked_suite_release_id),
                    "environment_id": (
                        str(finalized.environment_job_id)
                        if finalized.environment_job_id
                        else None
                    ),
                }
            except HostedHarnessError as exc:
                failure = _failure_envelope(exc.code, exc.message, stage=stage)
                _apply_import_failure(
                    locked_import,
                    action=action,
                    job_id=locked_job.id,
                    failure=failure,
                )

        now = timezone.now()
        payload = dict(locked_job.payload or {})
        payload["metadata"] = {
            **(payload.get("metadata") or {}),
            "benchmark_job_result": job_result,
        }
        locked_job.payload = payload
        locked_job.state = (
            HostedHarnessJob.State.CANCELED
            if canceled
            else HostedHarnessJob.State.FAILED
            if failure
            else HostedHarnessJob.State.COMPLETED
        )
        locked_job.current_stage = locked_job.state
        locked_job.failure = failure
        locked_job.terminal_at = now
        locked_job.content_updated_at = now
        locked_job.save(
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
        from simulate.services.hosted_harness_key_retirement import (
            schedule_job_sandbox_key_retirement,
        )

        schedule_job_sandbox_key_retirement(locked_job.id)
        return locked_job


def complete_benchmark_job(
    job: HostedHarnessJob,
    output: Path | None,
    *,
    attempt: HostedHarnessAttempt | None = None,
) -> HostedHarnessJob:
    """Finish an E2B benchmark parity/seal job from `/work/benchmark-output`."""
    return record_benchmark_job(job, output, attempt=attempt)


def reconcile_benchmark_job_failure(job: HostedHarnessJob) -> None:
    """Update the linked ``HarnessBenchmarkImport`` when a worker job dies from infra failure.

    Caller holds the transaction / row lock on ``job`` (invoked from
    ``hosted_harness._settle_job``).
    """
    meta = benchmark_job_of(job)
    if meta is None:
        return
    import_id = meta.get("import_id")
    if not import_id:
        return
    action = str(meta.get("action") or "parity")
    stage = "checking_parity" if action == "parity" else "locking"
    locked_import = (
        HarnessBenchmarkImport.no_workspace_objects.select_for_update(of=("self",))
        .filter(
            id=import_id,
            organization_id=job.organization_id,
            deleted=False,
        )
        .first()
    )
    if locked_import is None:
        return
    raw_failure = job.failure if isinstance(job.failure, Mapping) else {}
    failure = _failure_envelope(
        str(
            raw_failure.get("code")
            or (
                "benchmark_job_canceled"
                if job.state == HostedHarnessJob.State.CANCELED
                else "benchmark_job_failed"
            )
        ),
        str(
            raw_failure.get("message")
            or (
                f"Benchmark {action} job was canceled."
                if job.state == HostedHarnessJob.State.CANCELED
                else f"E2B benchmark {action} worker failed."
            )
        ),
        stage=str(raw_failure.get("stage") or stage),
        domain=str(raw_failure.get("domain") or "infrastructure"),
    )
    _apply_import_failure(
        locked_import,
        action=action,
        job_id=job.id,
        failure=failure,
    )
