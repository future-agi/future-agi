"""Ingest a local ALK CUA/harness bundle and LocalCertifiedSink run(s) into Platform.

Reuses the exact hosted harness service contracts (``create_hosted_job``,
``store_authoring_archive``, ``authoring_stage_outputs``, ``index_scenarios``,
``provision_job_scenarios``, ``create_selected_harness_run``, ``register_attempt``,
``ingest_artifact``, ``ingest_result_receipt``, ``update_execution_counts``,
``project_terminal_job_onto_run``) with zero synthetic data.

Usage:
    python manage.py ingest_alk_local_run \\
        --bundle <DIR> \\
        --runs <DIR> [--runs <DIR> ...] \\
        --org <org_id_or_slug> \\
        --workspace <workspace_id> \\
        [--name <env_name>] \\
        [--surface browser|desktop|hybrid] \\
        [--reingest]
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import tarfile
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    HostedHarnessStageOutput,
)
from simulate.services.browser_surface import (
    SurfaceValidationError,
    _is_exact_host,
    has_live_sites,
    is_cua_certification_passed,
    validate_surface_metadata,
)
from simulate.services.harness_scenarios import index_scenarios, provision_persona
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    create_hosted_job,
    create_selected_harness_run,
    project_terminal_job_onto_run,
    provision_job_scenarios,
    register_attempt,
    run_idempotency_key,
    update_execution_counts,
)
from simulate.services.hosted_harness_gateway import (
    all_actors,
    authoring_stage_outputs,
    store_authoring_archive,
)
from simulate.services.hosted_harness_ingestion import (
    _ARTIFACT_KINDS,
    ingest_artifact,
    ingest_result_receipt,
)
from simulate.services.scoring_status import (
    REASON_CSAT_NO_EVIDENCE,
    locked_call_metadata_update,
    settle_run,
)

_ARTIFACT_FILENAME_RE = re.compile(r"^(?P<kind>[a-z_]+)-(?P<sha256>[0-9a-f]{64})\.bin$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_RESULT_SCHEMA_VERSION = "futureagi.harness-result.v1"
_LOCAL_ENDPOINT_BASE_URL = "http://localhost"

_SURFACE_CHOICES = ("browser", "desktop", "hybrid")


@dataclass(frozen=True)
class DiskArtifact:
    kind: str
    sha256: str
    path: Path
    size: int


@dataclass(frozen=True)
class LocalScenarioRun:
    scenario_key: str
    result_path: Path
    result_raw: bytes
    result_doc: dict[str, Any]
    artifacts: tuple[DiskArtifact, ...]


@dataclass(frozen=True)
class LocalRunDirectory:
    path: Path
    scenarios: tuple[LocalScenarioRun, ...]
    run_artifacts: tuple[DiskArtifact, ...]
    run_summary: dict[str, Any] | None


@dataclass(frozen=True)
class LoadedBundle:
    bundle_dir: Path
    authoring_dir: Path
    manifest: dict[str, Any]
    scenarios: tuple[dict[str, Any], ...]
    contract: dict[str, Any] | None
    environment: dict[str, Any] | None
    sub_goals: dict[str, Any] | None
    actors: dict[str, Any] | None
    coverage: dict[str, Any] | None
    build_yield: dict[str, Any] | None
    certification: dict[str, Any] | None
    repair_history: dict[str, Any] | None
    action_certification: dict[str, Any] | None
    source_model: dict[str, Any] | None
    tool_certification: dict[str, Any] | None
    build_output: dict[str, Any] | None
    cua_certification: dict[str, Any] | None
    procedural_coverage: dict[str, Any] | None
    archive_bytes: bytes
    bundle_digest: str
    site: dict[str, Any] | None = None


def _parse_uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value).strip())
    except (ValueError, AttributeError):
        return None


def _resolve_organization(org_arg: str) -> Organization:
    token = str(org_arg or "").strip()
    if not token:
        raise CommandError("--org must be a non-empty organization id or slug/name")
    org_uuid = _parse_uuid(token)
    if org_uuid is not None:
        org = Organization.objects.filter(id=org_uuid).first()
        if org is not None:
            return org
    exact = list(Organization.objects.filter(name=token)[:2])
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise CommandError(
            f"Multiple organizations match {token!r}; pass an organization UUID instead"
        )
    ci = list(Organization.objects.filter(name__iexact=token)[:2])
    if len(ci) == 1:
        return ci[0]
    if len(ci) > 1:
        raise CommandError(
            f"Multiple organizations match {token!r}; pass an organization UUID instead"
        )
    display = list(Organization.objects.filter(display_name__iexact=token)[:2])
    if len(display) == 1:
        return display[0]
    if len(display) > 1:
        raise CommandError(
            f"Multiple organizations match {token!r}; pass an organization UUID instead"
        )
    raise CommandError(f"Organization not found: {token!r}")


def _resolve_workspace(workspace_arg: str, organization: Organization) -> Workspace:
    token = str(workspace_arg or "").strip()
    if not token:
        raise CommandError("--workspace must be a non-empty workspace id or name")
    ws_uuid = _parse_uuid(token)
    if ws_uuid is not None:
        ws = Workspace.objects.filter(
            id=ws_uuid, organization=organization, deleted=False
        ).first()
        if ws is not None:
            return ws
        raise CommandError(
            f"Workspace {token!r} not found in organization {organization.id}"
        )
    matches = list(
        Workspace.objects.filter(
            organization=organization, name__iexact=token, deleted=False
        )[:2]
    )
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise CommandError(
            f"Multiple workspaces match {token!r}; pass a workspace UUID instead"
        )
    raise CommandError(
        f"Workspace {token!r} not found in organization {organization.id}"
    )


def _read_json_file(path: Path, *, required: bool = False) -> Any:
    if not path.is_file():
        if required:
            raise CommandError(f"Required JSON file not found: {path}")
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CommandError(f"Invalid JSON in {path}: {exc}") from exc


def _first_json_dict(
    candidates: list[Path],
) -> tuple[dict[str, Any] | None, Path | None]:
    for path in candidates:
        if path.is_file():
            loaded = _read_json_file(path)
            if not isinstance(loaded, dict):
                raise CommandError(f"Expected JSON object in {path}")
            return loaded, path
    return None, None


def _resolve_bundle_paths(raw_bundle: Path) -> tuple[Path, Path]:
    base = raw_bundle.expanduser().resolve()
    if not base.is_dir():
        raise CommandError(f"--bundle directory does not exist: {raw_bundle}")
    if (base / "manifest.json").is_file() or (base / "scenarios").is_dir():
        bundle_dir = base
        if bundle_dir.parent.name == "generic-harness":
            authoring_dir = bundle_dir.parent.parent
        else:
            authoring_dir = bundle_dir
        return bundle_dir, authoring_dir
    nested_generic = base / "generic-harness" / "certified-bundle"
    if nested_generic.is_dir():
        return nested_generic, base
    nested_bundle = base / "certified-bundle"
    if nested_bundle.is_dir():
        return nested_bundle, base
    raise CommandError(
        f"Could not locate certified-bundle (manifest.json or scenarios/) under {base}"
    )


def _normalize_local_scenario_doc(
    loaded: dict[str, Any], default_key: str
) -> dict[str, Any]:
    doc = dict(loaded)
    doc.setdefault("scenario_key", default_key)
    if not str(doc.get("instruction") or "").strip():
        for alias in ("situation", "task", "prompt", "goal"):
            candidate = doc.get(alias)
            if isinstance(candidate, str) and candidate.strip():
                doc["instruction"] = candidate.strip()
                break
    if not str(doc.get("tests") or "").strip():
        for alias in ("expected_outcome", "outcome"):
            candidate = doc.get(alias)
            if isinstance(candidate, str) and candidate.strip():
                doc["tests"] = candidate.strip()
                break
    return doc


def _load_scenario_docs(bundle_dir: Path, authoring_dir: Path) -> list[dict[str, Any]]:
    scenarios_root = bundle_dir / "scenarios"
    if not scenarios_root.is_dir() and (authoring_dir / "scenarios").is_dir():
        scenarios_root = authoring_dir / "scenarios"

    docs: list[dict[str, Any]] = []
    if scenarios_root.is_dir():
        for path in sorted(scenarios_root.glob("*/scenario.json")):
            loaded = _read_json_file(path, required=True)
            if not isinstance(loaded, dict):
                raise CommandError(f"Expected JSON object in {path}")
            docs.append(_normalize_local_scenario_doc(loaded, path.parent.name))

    if not docs:
        for candidate in (
            bundle_dir / "scenarios.json",
            authoring_dir / "scenarios.json",
        ):
            if candidate.is_file():
                loaded = _read_json_file(candidate)
                if isinstance(loaded, list):
                    for idx, item in enumerate(loaded, start=1):
                        if not isinstance(item, dict):
                            continue
                        docs.append(
                            _normalize_local_scenario_doc(item, f"scenario-{idx}")
                        )
                    if docs:
                        break

    if not docs:
        raise CommandError(
            f"No scenarios/*/scenario.json files found under {bundle_dir} or {authoring_dir}"
        )

    def _sort_key(doc: dict[str, Any]) -> tuple[int, int, str]:
        num = doc.get("number")
        key = str(doc.get("scenario_key") or "")
        if isinstance(num, int) and not isinstance(num, bool):
            return (0, num, key)
        return (1, 0, key)

    docs.sort(key=_sort_key)
    return docs


def _build_authoring_archive(
    bundle_dir: Path,
    authoring_dir: Path,
    extra_files: dict[str, Path | None],
) -> bytes:
    """Pack real on-disk bundle and authoring files into a canonical tar.gz archive."""
    entries: dict[str, bytes] = {}

    if bundle_dir.is_dir():
        for file_path in sorted(bundle_dir.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(bundle_dir).as_posix()
            if (
                rel.startswith(".")
                or "/__pycache__/" in f"/{rel}/"
                or rel.startswith("runs/")
                or rel.startswith("generic-harness/certified-bundle/")
            ):
                continue
            data = file_path.read_bytes()
            entries[rel] = data
            entries[f"generic-harness/certified-bundle/{rel}"] = data

    for archive_name, disk_path in sorted(extra_files.items()):
        if disk_path is not None and disk_path.is_file():
            entries[archive_name] = disk_path.read_bytes()

    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for rel_path, data in sorted(entries.items()):
                info = tarfile.TarInfo(name=rel_path)
                info.size = len(data)
                info.mtime = 0
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _load_bundle(raw_bundle: Path) -> LoadedBundle:
    bundle_dir, authoring_dir = _resolve_bundle_paths(raw_bundle)

    manifest_path = bundle_dir / "manifest.json"
    if manifest_path.is_file():
        manifest = _read_json_file(manifest_path, required=True)
        if not isinstance(manifest, dict):
            raise CommandError(f"Expected JSON object in {manifest_path}")
    else:
        manifest = {}

    scenario_docs = _load_scenario_docs(bundle_dir, authoring_dir)

    search_roots = list(dict.fromkeys([bundle_dir, authoring_dir, bundle_dir.parent]))

    def _find_doc(
        filename: str, subdirs: tuple[str, ...] = ("",)
    ) -> tuple[dict[str, Any] | None, Path | None]:
        candidates: list[Path] = []
        for root in search_roots:
            for sub in subdirs:
                candidates.append(root / sub / filename if sub else root / filename)
        return _first_json_dict(candidates)

    contract, contract_path = _find_doc("contract.json")
    site, site_path = _find_doc("site.json")
    environment, environment_path = _find_doc("environment.json")
    sub_goals, sub_goals_path = _find_doc("sub_goals.json")
    actors, actors_path = _find_doc("actors.json")
    coverage, coverage_path = _find_doc("coverage.json")
    build_yield, yield_path = _find_doc("yield.json", ("generic-harness", ""))
    certification, certification_path = _find_doc("certification.json")
    repair_history, repair_history_path = _find_doc("repair-history.json")
    action_certification, action_certification_path = _find_doc(
        "action-certification.json"
    )
    source_model, source_model_path = _find_doc(
        "source-model.json", ("generic-harness", "")
    )
    tool_certification, tool_certification_path = _find_doc(
        "tool-certification.json", ("generic-harness", "")
    )
    build_output, build_output_path = _find_doc("build.json", ("artifacts", ""))
    cua_certification, cua_cert_path = _find_doc(
        "cua-certification.json", ("", "generic-harness")
    )
    procedural_coverage, proc_cov_path = _find_doc(
        "procedural-coverage.json", ("", "generic-harness")
    )

    archive_bytes = _build_authoring_archive(
        bundle_dir,
        authoring_dir,
        {
            "contract.json": contract_path,
            "site.json": site_path,
            "environment.json": environment_path,
            "sub_goals.json": sub_goals_path,
            "actors.json": actors_path,
            "coverage.json": coverage_path,
            "yield.json": yield_path,
            "certification.json": certification_path,
            "repair-history.json": repair_history_path,
            "action-certification.json": action_certification_path,
            "generic-harness/source-model.json": source_model_path,
            "generic-harness/tool-certification.json": tool_certification_path,
            "artifacts/build.json": build_output_path,
            "generic-harness/cua-certification.json": cua_cert_path,
            "generic-harness/procedural-coverage.json": proc_cov_path,
        },
    )

    raw_digest = str(manifest.get("digest") or "").strip()
    if raw_digest and (raw_digest.startswith("sha256:") and len(raw_digest) == 71):
        bundle_digest = raw_digest
    elif raw_digest and _SHA256_HEX_RE.match(raw_digest.lower()):
        bundle_digest = f"sha256:{raw_digest.lower()}"
    else:
        bundle_digest = f"sha256:{hashlib.sha256(archive_bytes).hexdigest()}"

    return LoadedBundle(
        bundle_dir=bundle_dir,
        authoring_dir=authoring_dir,
        manifest=manifest,
        scenarios=tuple(scenario_docs),
        contract=contract,
        environment=environment,
        sub_goals=sub_goals,
        actors=actors,
        coverage=coverage,
        build_yield=build_yield,
        certification=certification,
        repair_history=repair_history,
        action_certification=action_certification,
        source_model=source_model,
        tool_certification=tool_certification,
        build_output=build_output,
        cua_certification=cua_certification,
        procedural_coverage=procedural_coverage,
        archive_bytes=archive_bytes,
        bundle_digest=bundle_digest,
        site=site,
    )


def _scan_artifacts_in_dir(directory: Path) -> list[DiskArtifact]:
    artifacts: list[DiskArtifact] = []
    if not directory.is_dir():
        return artifacts
    for entry in sorted(directory.iterdir()):
        if not entry.is_file():
            continue
        match = _ARTIFACT_FILENAME_RE.match(entry.name)
        if not match:
            continue
        kind = match.group("kind")
        sha256_hex = match.group("sha256").lower()
        if kind not in _ARTIFACT_KINDS:
            continue
        data = entry.read_bytes()
        actual = hashlib.sha256(data).hexdigest()
        if actual != sha256_hex:
            raise CommandError(
                f"Artifact SHA-256 mismatch for {entry}: filename claims {sha256_hex}, "
                f"actual bytes hash to {actual}"
            )
        artifacts.append(
            DiskArtifact(kind=kind, sha256=sha256_hex, path=entry, size=len(data))
        )
    return artifacts


def _has_direct_scenario_results(directory: Path) -> bool:
    return any(
        child.is_dir() and (child / "result.json").is_file()
        for child in directory.iterdir()
    )


def _expand_run_dirs(raw_runs: list[Path]) -> list[Path]:
    expanded: list[Path] = []
    seen: set[Path] = set()
    for raw in raw_runs:
        resolved = raw.expanduser().resolve()
        if not resolved.is_dir():
            raise CommandError(f"--runs directory does not exist: {raw}")
        if _has_direct_scenario_results(resolved):
            if resolved not in seen:
                expanded.append(resolved)
                seen.add(resolved)
            continue
        nested = sorted(
            child
            for child in resolved.iterdir()
            if child.is_dir() and _has_direct_scenario_results(child)
        )
        if nested:
            for child in nested:
                if child not in seen:
                    expanded.append(child)
                    seen.add(child)
            continue
        raise CommandError(
            f"No <scenario_key>/result.json directories found under --runs path {resolved}"
        )
    return expanded


def _load_run_directory(run_dir: Path) -> LocalRunDirectory:
    scenarios: list[LocalScenarioRun] = []
    for child in sorted(run_dir.iterdir()):
        if not child.is_dir():
            continue
        result_path = child / "result.json"
        if not result_path.is_file():
            continue
        result_raw = result_path.read_bytes()
        try:
            result_doc = json.loads(result_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CommandError(f"Invalid JSON in {result_path}: {exc}") from exc
        if not isinstance(result_doc, dict):
            raise CommandError(f"Expected JSON object in {result_path}")
        scenario_key = str(result_doc.get("scenario_key") or child.name).strip()
        if not scenario_key:
            raise CommandError(f"Missing scenario_key in {result_path}")
        artifacts = _scan_artifacts_in_dir(child)
        scenarios.append(
            LocalScenarioRun(
                scenario_key=scenario_key,
                result_path=result_path,
                result_raw=result_raw,
                result_doc=result_doc,
                artifacts=tuple(artifacts),
            )
        )
    if not scenarios:
        raise CommandError(f"No scenario results found in {run_dir}")
    run_artifacts = tuple(_scan_artifacts_in_dir(run_dir / "run"))
    run_summary_path = run_dir / "run.json"
    run_summary = (
        _read_json_file(run_summary_path) if run_summary_path.is_file() else None
    )
    if run_summary is not None and not isinstance(run_summary, dict):
        run_summary = None
    return LocalRunDirectory(
        path=run_dir,
        scenarios=tuple(scenarios),
        run_artifacts=run_artifacts,
        run_summary=run_summary,
    )


def _infer_env_name(bundle: LoadedBundle, explicit_name: str | None) -> str:
    if explicit_name and explicit_name.strip():
        return explicit_name.strip()[:255]
    for candidate in (
        bundle.manifest.get("name"),
        (bundle.contract or {}).get("name"),
        (bundle.environment or {}).get("project"),
        (bundle.environment or {}).get("name"),
    ):
        text = str(candidate or "").strip()
        if text:
            return text[:255]
    fallback = bundle.authoring_dir.name
    if fallback in {"certified-bundle", "generic-harness", ""}:
        fallback = bundle.bundle_dir.parent.name or bundle.bundle_dir.name
    return fallback[:255]


def _infer_surface(bundle: LoadedBundle, explicit_surface: str | None) -> str | None:
    if explicit_surface:
        return explicit_surface.strip().lower()
    needs: set[str] = set()
    if isinstance(bundle.contract, Mapping):
        raw_needs = bundle.contract.get("environment_needs")
        if isinstance(raw_needs, list):
            needs.update(str(n).strip().lower() for n in raw_needs if str(n).strip())
        surface_block = bundle.contract.get("surface")
        if isinstance(surface_block, Mapping):
            kind = str(surface_block.get("kind") or "").strip().lower()
            if kind in _SURFACE_CHOICES:
                return kind
    raw_manifest_meta = bundle.manifest.get("metadata")
    manifest_meta: Mapping[str, Any] = (
        raw_manifest_meta if isinstance(raw_manifest_meta, Mapping) else {}
    )
    raw_surface = str(manifest_meta.get("surface") or "").strip().lower()
    if raw_surface in _SURFACE_CHOICES:
        return raw_surface
    scenario_surfaces = {
        str(doc.get("surface_kind") or "").strip().lower()
        for doc in bundle.scenarios
        if isinstance(doc, Mapping) and doc.get("surface_kind")
    }
    has_desktop = bool(
        {"desktop", "computer"} & needs or "desktop" in scenario_surfaces
    )
    has_browser = bool(
        "browser" in needs
        or "browser" in scenario_surfaces
        or bool(_extract_simulated_sites(bundle))
    )
    if has_desktop and has_browser:
        return "hybrid"
    if has_desktop:
        return "desktop"
    if has_browser:
        return "browser"
    return None


def _extract_simulated_sites(bundle: LoadedBundle) -> list[dict[str, Any]]:
    sites: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(item: Any) -> None:
        if not isinstance(item, Mapping):
            return
        host = str(item.get("host") or "").strip().lower().rstrip(".")
        if not host or host in seen or not _is_exact_host(host):
            return
        if str(item.get("mode") or "simulated").strip().lower() == "live":
            return
        seen.add(host)
        entry: dict[str, Any] = {"host": host}
        if isinstance(item.get("name"), str) and item["name"].strip():
            entry["name"] = item["name"].strip()
        seed = (
            item.get("seed")
            if isinstance(item.get("seed"), str)
            else item.get("seed_label")
        )
        if isinstance(seed, str) and seed.strip():
            entry["seed"] = seed.strip()
        pages = item.get("pages")
        if isinstance(pages, list) and 1 <= len(pages) <= 500:
            entry["pages"] = len(pages)
        elif (
            isinstance(pages, int) and not isinstance(pages, bool) and 1 <= pages <= 500
        ):
            entry["pages"] = pages
        reset_s = item.get("reset_seconds")
        if (
            isinstance(reset_s, (int, float))
            and not isinstance(reset_s, bool)
            and 0.1 <= float(reset_s) <= 300.0
        ):
            entry["reset_seconds"] = float(reset_s)
        sites.append(entry)

    raw_manifest_meta = bundle.manifest.get("metadata")
    manifest_meta: Mapping[str, Any] = (
        raw_manifest_meta if isinstance(raw_manifest_meta, Mapping) else {}
    )
    for raw_list in (
        [bundle.site] if isinstance(bundle.site, Mapping) else None,
        manifest_meta.get("simulated_sites"),
        ((bundle.contract or {}).get("surface") or {}).get("sites")
        if isinstance((bundle.contract or {}).get("surface"), Mapping)
        else None,
    ):
        if isinstance(raw_list, list):
            for entry in raw_list:
                _add(entry)
    return sites


def _build_env_payload(
    bundle: LoadedBundle,
    *,
    env_name: str,
    surface: str | None,
    max_artifact_bytes: int,
) -> dict[str, Any]:
    manifest_meta = (
        dict(bundle.manifest.get("metadata") or {})
        if isinstance(bundle.manifest.get("metadata"), Mapping)
        else {}
    )
    # Never self-assert reserved certification/coverage keys in payload.metadata;
    # those belong strictly in stage_outputs / HostedHarnessStageOutput.
    manifest_meta.pop("cua_certification", None)
    manifest_meta.pop("procedural_coverage", None)

    metadata: dict[str, Any] = {
        "name": env_name,
        "agent_name": env_name,
        "local_alk_ingest": True,
    }
    if surface is not None:
        metadata["surface"] = surface
    if surface == "desktop":
        metadata["surface_works_by"] = "screen"
        metadata["desktop_environment"] = True
    elif surface == "hybrid":
        metadata["surface_works_by"] = "screen"
        metadata["desktop_environment"] = True
        metadata["browser_local_world"] = True
    elif surface == "browser":
        metadata["surface_works_by"] = "page"
        metadata["browser_local_world"] = True

    simulated_sites = _extract_simulated_sites(bundle)
    if simulated_sites:
        metadata["simulated_sites"] = simulated_sites

    # Preserve valid optional surface metadata from manifest when present.
    for key in (
        "browser_viewport",
        "action_limit",
        "max_parallel_browsers",
        "browser_read_only_writes",
    ):
        if key in manifest_meta and manifest_meta[key] is not None:
            metadata[key] = manifest_meta[key]

    allowed_sites = manifest_meta.get("browser_allowed_sites")
    if isinstance(allowed_sites, list) and allowed_sites:
        metadata["browser_allowed_sites"] = allowed_sites

    # Validate surface metadata strictly via Platform's canonical validator when a visual surface applies.
    if surface is not None:
        try:
            validate_surface_metadata(metadata)
        except SurfaceValidationError as exc:
            raise CommandError(f"Invalid surface metadata from bundle: {exc}") from exc

    payload: dict[str, Any] = {
        "scenario_count": len(bundle.scenarios),
        "runtime": {
            "max_duration_seconds": 3600,
            "parallelism": 1,
        },
        "artifacts": {
            "level": "full",
            "max_artifact_bytes": max(
                int(getattr(settings, "HARNESS_MAX_ARTIFACT_BYTES", 512 * 1024 * 1024)),
                max_artifact_bytes,
            ),
        },
        "security": {},
        "source": {
            "kind": "local",
            "path": str(bundle.bundle_dir),
        },
        "agent": {
            "connector": "source",
            "mode": "chat",
            "config": {},
            "secret_refs": {},
        },
        "metadata": metadata,
    }

    live = has_live_sites(payload, bundle.contract, is_payload=True)
    if live:
        metadata["rl_eligible"] = False
        metadata["rl_blocked_reason"] = "live_site"
    elif bundle.cua_certification is not None:
        cert_passed = is_cua_certification_passed(bundle.cua_certification)
        metadata["rl_eligible"] = cert_passed
        if not cert_passed:
            metadata["rl_blocked_reason"] = "cua_certification_failed"
    elif manifest_meta.get("rl_eligible") is False:
        metadata["rl_eligible"] = False
        metadata["rl_blocked_reason"] = str(
            manifest_meta.get("rl_blocked_reason") or "cua_certification_failed"
        )
    elif isinstance(manifest_meta.get("rl_eligible"), bool):
        metadata["rl_eligible"] = manifest_meta["rl_eligible"]

    return payload


def _content_type_for_artifact(kind: str, data: bytes) -> str:
    if kind in ("recording_video", "video"):
        if data.startswith(b"\x1a\x45\xdf\xa3"):
            return "video/webm"
        if len(data) >= 12 and data[4:8] == b"ftyp":
            return "video/mp4"
        return "application/octet-stream"
    if kind == "screenshot":
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        return "application/octet-stream"
    if kind in (
        "visual_timeline",
        "cua_guards",
        "transcript",
        "world_state",
        "result",
        "build",
    ):
        return "application/json"
    if kind == "rlds_trajectory":
        if data.startswith(b"PAR1"):
            return "application/vnd.apache.parquet"
        return "application/x-ndjson"
    if kind == "tool_trace":
        return "application/x-ndjson"
    if kind in (
        "recording_combined",
        "recording_stereo",
        "recording_customer",
        "recording_assistant",
    ):
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
            return "audio/wav"
        if data.startswith(b"\x1a\x45\xdf\xa3"):
            return "audio/webm"
        return "audio/mpeg"
    return "text/plain"


def _extract_artifact_sha256(raw_ref: Any) -> str | None:
    if not isinstance(raw_ref, str):
        return None
    text = raw_ref.strip()
    if not text:
        return None
    if text.startswith("sha256:"):
        candidate = text.removeprefix("sha256:").lower()
        return candidate if _SHA256_HEX_RE.match(candidate) else None
    if _SHA256_HEX_RE.match(text.lower()):
        return text.lower()
    # LocalCertifiedSink returns a local filesystem path ending in <kind>-<sha256>.bin
    filename = Path(text).name
    match = _ARTIFACT_FILENAME_RE.match(filename)
    if match:
        return match.group("sha256").lower()
    return None


def _build_wire_receipt(
    *,
    job: HostedHarnessJob,
    attempt: HostedHarnessAttempt,
    execution: HostedHarnessExecution,
    scenario_run: LocalScenarioRun,
    acknowledged_digests: set[str],
    scenario_artifacts_by_kind: dict[str, list[DiskArtifact]],
) -> dict[str, Any]:
    raw = scenario_run.result_doc

    raw_call = raw.get("call")
    wire_call: dict[str, Any] | None = None
    if isinstance(raw_call, dict) and raw_call.get("started_at"):
        started_at = str(raw_call["started_at"])
        ended_at = str(raw_call.get("ended_at") or started_at)

        transcript_sha = _extract_artifact_sha256(raw_call.get("transcript_artifact"))
        if transcript_sha and transcript_sha in acknowledged_digests:
            transcript_ref: str | None = f"sha256:{transcript_sha}"
        elif "transcript" in scenario_artifacts_by_kind:
            transcript_ref = (
                f"sha256:{scenario_artifacts_by_kind['transcript'][-1].sha256}"
            )
        else:
            transcript_ref = None

        recording_refs: list[str] = []
        seen_rec: set[str] = set()
        for item in raw_call.get("recording_artifacts") or []:
            rec_sha = _extract_artifact_sha256(item)
            if rec_sha and rec_sha in acknowledged_digests and rec_sha not in seen_rec:
                recording_refs.append(f"sha256:{rec_sha}")
                seen_rec.add(rec_sha)

        wire_call = {
            "started_at": started_at,
            "ended_at": ended_at,
            "duration_ms": raw_call.get("duration_ms"),
            "turns": raw_call.get("turns"),
            "transcript_artifact": transcript_ref,
            "recording_artifacts": recording_refs,
        }
        for optional_key in (
            "stop_reason",
            "target_metrics",
            "duplicate_commits",
            "policy_calls",
            "reward_definition",
            "mode",
        ):
            if raw_call.get(optional_key) is not None:
                wire_call[optional_key] = raw_call[optional_key]

    raw_failure = raw.get("failure")
    wire_failure: dict[str, Any] | None = None
    if isinstance(raw_failure, dict):
        wire_failure = {
            "domain": str(raw_failure.get("domain") or "infrastructure"),
            "stage": str(raw_failure.get("stage") or "running"),
            "code": str(raw_failure.get("code") or "scenario_errored"),
            "message": str(raw_failure.get("message") or ""),
            **(
                {"details": raw_failure["details"]}
                if raw_failure.get("details") is not None
                else {}
            ),
        }

    status_val = str(raw.get("status") or "").strip()
    if not status_val:
        raise CommandError(f"Missing verdict status in {scenario_run.result_path}")

    body: dict[str, Any] = {
        "schema_version": _RESULT_SCHEMA_VERSION,
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "scenario_key": execution.execution_key,
        "scenario_id": str(execution.source_scenario.scenario_id),
        "scenario_attempt": int(raw.get("scenario_attempt") or 1),
        "world_index": raw.get("world_index"),
        "status": status_val,
        "sub_goals": list(raw.get("sub_goals") or []),
        "evaluations": list(raw.get("evaluations") or []),
        "call": wire_call,
        "failure": wire_failure,
    }
    for optional_key in (
        "reason",
        "benchmark_artifacts",
        "benchmark_verdict",
        "cua_guards",
    ):
        if raw.get(optional_key) is not None:
            body[optional_key] = raw[optional_key]

    body["digest"] = canonical_digest(body)
    return body


def _sync_normalized_stage_outputs(
    job: HostedHarnessJob,
    stage_outputs: list[dict[str, Any]],
) -> None:
    """Keep ``HostedHarnessStageOutput`` rows aligned with ``job.stage_outputs``."""
    with transaction.atomic():
        HostedHarnessStageOutput._base_manager.filter(job=job).delete()
        rows = [
            HostedHarnessStageOutput(
                job=job,
                title=str(item.get("title") or item.get("kind") or "")[:255],
                summary=str(item.get("summary") or "")[:1024],
                kind=str(item.get("kind") or "")[:64],
                data=item.get("data") if item.get("data") is not None else {},
            )
            for item in stage_outputs
            if isinstance(item, Mapping) and item.get("kind")
        ]
        if rows:
            HostedHarnessStageOutput.no_workspace_objects.bulk_create(rows)


def _close_no_evidence_csat_and_settle(test_execution_id: uuid.UUID | None) -> None:
    """Close CSAT (when no audio/transcript) and unconfigured evals, then settle the run."""
    if test_execution_id is None:
        return
    from simulate.services.harness_evals import (
        _tool_evaluation_on,
        runnable_eval_config_ids,
    )

    now_iso = timezone.now().isoformat()
    calls = list(
        CallExecution.no_workspace_objects.filter(
            test_execution_id=test_execution_id,
            status=CallExecution.CallStatus.COMPLETED,
            deleted=False,
        ).select_related("test_execution")
    )
    run_test_id = (
        calls[0].test_execution.run_test_id
        if calls and calls[0].test_execution is not None
        else None
    )
    has_platform_evals = bool(
        run_test_id
        and (runnable_eval_config_ids(run_test_id) or _tool_evaluation_on(run_test_id))
    )
    for call in calls:
        close_csat = not call.recording_url and not call.transcript_available
        close_eval = not has_platform_evals
        if not close_csat and not close_eval:
            continue

        def _mark_settled(
            metadata: dict[str, Any],
            *,
            _close_csat: bool = close_csat,
            _close_eval: bool = close_eval,
        ) -> bool:
            changed = False
            if _close_csat and metadata.get("csat_status") not in (
                "completed",
                "skipped",
            ):
                metadata["csat_dispatched"] = True
                metadata["csat_status"] = "skipped"
                metadata["csat_reason"] = REASON_CSAT_NO_EVIDENCE
                metadata["csat_stamped_at"] = now_iso
                metadata.pop("csat_error", None)
                changed = True
            if _close_eval and not metadata.get("eval_completed"):
                metadata["eval_started"] = True
                metadata["eval_completed"] = True
                changed = True
            return changed

        locked_call_metadata_update(call.id, _mark_settled)
    settle_run(test_execution_id)


def ingest_local_run(
    *,
    bundle_path: Path,
    run_paths: list[Path],
    organization: Organization,
    workspace: Workspace,
    name: str | None = None,
    surface: str | None = None,
    reingest: bool = False,
) -> dict[str, Any]:
    """Ingest a local ALK certified bundle and run directories using hosted services."""
    bundle = _load_bundle(bundle_path)
    expanded_runs = _expand_run_dirs(run_paths)
    loaded_runs = [_load_run_directory(run_dir) for run_dir in expanded_runs]

    bundle_keys = {str(doc["scenario_key"]) for doc in bundle.scenarios}
    for run in loaded_runs:
        unknown = [
            s.scenario_key for s in run.scenarios if s.scenario_key not in bundle_keys
        ]
        if unknown:
            raise CommandError(
                f"Run {run.path} contains scenario keys absent from bundle {bundle.bundle_dir}: "
                + ", ".join(sorted(set(unknown)))
            )

    env_name = _infer_env_name(bundle, name)
    resolved_surface = _infer_surface(bundle, surface)

    max_run_bytes = max(
        (
            sum(a.size for s in r.scenarios for a in s.artifacts)
            + sum(a.size for a in r.run_artifacts)
            for r in loaded_runs
        ),
        default=0,
    )
    budget_bytes = max(
        int(getattr(settings, "HARNESS_MAX_ARTIFACT_BYTES", 512 * 1024 * 1024)),
        max_run_bytes * 2 + 64 * 1024 * 1024,
    )
    env_payload = _build_env_payload(
        bundle,
        env_name=env_name,
        surface=resolved_surface,
        max_artifact_bytes=budget_bytes,
    )

    env_key_seed = json.dumps(
        {
            "organization_id": str(organization.id),
            "workspace_id": str(workspace.id),
            "name": env_name,
            "bundle_digest": bundle.bundle_digest,
        },
        sort_keys=True,
    )
    env_idempotency_key = (
        f"local-alk-env:{hashlib.sha256(env_key_seed.encode('utf-8')).hexdigest()[:40]}"
    )
    env_request_digest = canonical_digest(
        {"name": env_name, "bundle_digest": bundle.bundle_digest}
    )

    existing_env = HostedHarnessJob.no_workspace_objects.filter(
        organization=organization,
        workspace=workspace,
        idempotency_key=env_idempotency_key,
        deleted=False,
    ).first()

    if existing_env is not None and reingest:
        env_job = existing_env
        env_created = False
    else:
        env_job, env_created = create_hosted_job(
            organization,
            env_payload,
            idempotency_key=env_idempotency_key,
            workspace=workspace,
            request_digest=env_request_digest,
            state=HostedHarnessJob.State.QUEUED,
        )

    needs_env_sync = (
        env_created
        or reingest
        or env_job.state != HostedHarnessJob.State.COMPLETED
        or not env_job.run_test_id
    )
    if needs_env_sync:
        # Refresh payload metadata & name on reingest while keeping job_id/run_id/seed.
        merged_payload = dict(env_job.payload or {})
        merged_metadata = dict(merged_payload.get("metadata") or {})
        for stale_key in (
            "surface",
            "surface_works_by",
            "desktop_environment",
            "browser_local_world",
            "simulated_sites",
            "browser_allowed_sites",
            "rl_eligible",
            "rl_blocked_reason",
        ):
            merged_metadata.pop(stale_key, None)
        merged_metadata.update(env_payload["metadata"])
        merged_payload["metadata"] = merged_metadata
        merged_payload["artifacts"] = {
            **(merged_payload.get("artifacts") or {}),
            **env_payload["artifacts"],
        }
        merged_payload["scenario_count"] = len(bundle.scenarios)
        env_job.payload = merged_payload
        env_job.name = env_name
        env_job.scenario_count = len(bundle.scenarios)
        env_job.max_artifact_bytes = max(
            env_job.max_artifact_bytes, env_payload["artifacts"]["max_artifact_bytes"]
        )
        env_job.artifact_level = "full"
        env_job.bundle_digest = bundle.bundle_digest
        env_job.save(
            update_fields=[
                "payload",
                "name",
                "scenario_count",
                "max_artifact_bytes",
                "artifact_level",
                "bundle_digest",
                "updated_at",
            ]
        )

        store_authoring_archive(env_job, bundle.archive_bytes, advance_lifecycle=False)

        stage_outputs = authoring_stage_outputs(
            bundle.contract,
            bundle.environment,
            list(bundle.scenarios),
            bundle=bundle.manifest or None,
            sub_goals=bundle.sub_goals,
            build_output=bundle.build_output,
            certification=bundle.certification,
            repair_history=bundle.repair_history,
            action_certification=bundle.action_certification,
            coverage=bundle.coverage,
            call_actors=all_actors(bundle.actors),
            build_yield=bundle.build_yield,
            source_model=bundle.source_model,
            tool_certification=bundle.tool_certification,
            cua_certification=bundle.cua_certification,
            procedural_coverage=bundle.procedural_coverage,
        )
        env_job.stage_outputs = stage_outputs
        env_job.bundle_digest = bundle.bundle_digest
        env_job.save(update_fields=["stage_outputs", "bundle_digest", "updated_at"])
        _sync_normalized_stage_outputs(env_job, stage_outputs)

        index_scenarios(
            env_job,
            list(bundle.scenarios),
            prune=reingest,
            strict_keys=True,
        )

        registrations = list(
            HostedHarnessScenario.no_workspace_objects.filter(
                job=env_job, deleted=False
            ).order_by("number", "created_at")
        )
        personas = [
            {
                "scenario_key": reg.scenario_key,
                **provision_persona(reg),
            }
            for reg in registrations
        ]
        provision_job_scenarios(
            env_job,
            {
                "name": env_name,
                "agent_name": env_name,
                "description": str((bundle.contract or {}).get("one_liner") or ""),
                "modality": str((bundle.contract or {}).get("modality") or "text"),
                "personas": personas,
            },
        )
        env_job.refresh_from_db()

        now = timezone.now()
        env_job.state = HostedHarnessJob.State.COMPLETED
        env_job.current_stage = "completed"
        env_job.terminal_at = env_job.terminal_at or now
        env_job.content_updated_at = now
        env_job.save(
            update_fields=[
                "state",
                "current_stage",
                "terminal_at",
                "content_updated_at",
                "updated_at",
            ]
        )

    ingested_runs: list[dict[str, Any]] = []
    for run in loaded_runs:
        run_scenario_keys = [s.scenario_key for s in run.scenarios]
        run_fp = hashlib.sha256()
        run_fp.update(run.path.name.encode("utf-8"))
        for s in run.scenarios:
            run_fp.update(b"\0")
            run_fp.update(s.scenario_key.encode("utf-8"))
            run_fp.update(b":")
            run_fp.update(hashlib.sha256(s.result_raw).hexdigest().encode("ascii"))
        run_idemp_token = f"local-alk-run:{run_fp.hexdigest()[:40]}"

        child_key = run_idempotency_key(env_job, run_idemp_token)
        existing_child = HostedHarnessJob.no_workspace_objects.filter(
            organization=organization,
            idempotency_key=child_key,
            environment=env_job,
            deleted=False,
        ).first()

        if (
            existing_child is not None
            and existing_child.state == HostedHarnessJob.State.COMPLETED
            and not reingest
        ):
            ingested_runs.append(
                {
                    "run_dir": str(run.path),
                    "job_id": str(existing_child.id),
                    "test_execution_id": (
                        str(existing_child.test_execution_id)
                        if existing_child.test_execution_id
                        else None
                    ),
                    "scenarios": len(run.scenarios),
                    "artifacts_ingested": 0,
                    "receipts_ingested": 0,
                    "reused": True,
                }
            )
            continue

        child_job, child_created = create_selected_harness_run(
            env_job,
            scenario_keys=run_scenario_keys,
            trials=1,
            idempotency_key=run_idemp_token,
            extra_metadata={
                "local_alk_run_dir": run.path.name,
            },
        )
        if not child_created and reingest:
            child_job.stage_outputs = list(env_job.stage_outputs or [])
            child_job.bundle_digest = env_job.bundle_digest
            child_job.save(
                update_fields=["stage_outputs", "bundle_digest", "updated_at"]
            )

        capability = register_attempt(
            child_job.id,
            endpoint_base_url=_LOCAL_ENDPOINT_BASE_URL,
            provider_ref=f"local-alk:{run.path.name}",
            resume_launched=False,
        )
        attempt = capability.attempt

        executions_by_scenario_key = {
            ex.source_scenario.scenario_key: ex
            for ex in HostedHarnessExecution.no_workspace_objects.filter(
                job=child_job
            ).select_related("source_scenario", "call_execution")
        }

        artifacts_ingested = 0
        receipts_ingested = 0
        acknowledged_digests: set[str] = set()

        for run_art in run.run_artifacts:
            data = run_art.path.read_bytes()
            _, art_created = ingest_artifact(
                attempt,
                digest=run_art.sha256,
                kind=run_art.kind,
                size=len(data),
                content_type=_content_type_for_artifact(run_art.kind, data),
                scenario_key=None,
                stream=io.BytesIO(data),
            )
            acknowledged_digests.add(run_art.sha256)
            if art_created:
                artifacts_ingested += 1

        for scenario_run in run.scenarios:
            execution = executions_by_scenario_key.get(scenario_run.scenario_key)
            if execution is None:
                raise CommandError(
                    f"No HostedHarnessExecution allocated for scenario {scenario_run.scenario_key!r}"
                )
            by_kind: dict[str, list[DiskArtifact]] = {}
            for disk_art in scenario_run.artifacts:
                data = disk_art.path.read_bytes()
                _, art_created = ingest_artifact(
                    attempt,
                    digest=disk_art.sha256,
                    kind=disk_art.kind,
                    size=len(data),
                    content_type=_content_type_for_artifact(disk_art.kind, data),
                    scenario_key=execution.execution_key,
                    stream=io.BytesIO(data),
                )
                acknowledged_digests.add(disk_art.sha256)
                by_kind.setdefault(disk_art.kind, []).append(disk_art)
                if art_created:
                    artifacts_ingested += 1

            wire_receipt = _build_wire_receipt(
                job=child_job,
                attempt=attempt,
                execution=execution,
                scenario_run=scenario_run,
                acknowledged_digests=acknowledged_digests,
                scenario_artifacts_by_kind=by_kind,
            )
            _, rec_created = ingest_result_receipt(
                attempt,
                wire_receipt,
                replay_usage=False,
            )
            if rec_created:
                receipts_ingested += 1

        aborted = (run.run_summary or {}).get("aborted")
        terminal_stage = "failed" if aborted else "completed"
        now = timezone.now()

        attempt.state = (
            HostedHarnessAttempt.State.FAILED
            if aborted
            else HostedHarnessAttempt.State.COMPLETED
        )
        attempt.terminal_stage = terminal_stage
        attempt.terminal_event_received = True
        attempt.terminal_failure = aborted if isinstance(aborted, dict) else None
        attempt.cleanup_verified_at = now
        attempt.save(
            update_fields=[
                "state",
                "terminal_stage",
                "terminal_event_received",
                "terminal_failure",
                "cleanup_verified_at",
                "updated_at",
            ]
        )

        child_job.refresh_from_db()
        child_job.state = (
            HostedHarnessJob.State.FAILED
            if aborted
            else HostedHarnessJob.State.COMPLETED
        )
        child_job.current_stage = terminal_stage
        child_job.terminal_at = now
        child_job.failure = aborted if isinstance(aborted, dict) else None
        child_job.content_updated_at = now
        child_job.save(
            update_fields=[
                "state",
                "current_stage",
                "terminal_at",
                "failure",
                "content_updated_at",
                "updated_at",
            ]
        )
        update_execution_counts(child_job)
        project_terminal_job_onto_run(child_job, now)
        _close_no_evidence_csat_and_settle(child_job.test_execution_id)

        ingested_runs.append(
            {
                "run_dir": str(run.path),
                "job_id": str(child_job.id),
                "test_execution_id": (
                    str(child_job.test_execution_id)
                    if child_job.test_execution_id
                    else None
                ),
                "scenarios": len(run.scenarios),
                "artifacts_ingested": artifacts_ingested,
                "receipts_ingested": receipts_ingested,
                "reused": False,
            }
        )

    return {
        "environment_job_id": str(env_job.id),
        "environment_name": env_name,
        "run_test_id": str(env_job.run_test_id) if env_job.run_test_id else None,
        "bundle_digest": bundle.bundle_digest,
        "surface": resolved_surface,
        "rl_eligible": env_job.payload.get("metadata", {}).get("rl_eligible"),
        "scenarios_indexed": len(bundle.scenarios),
        "environment_created": env_created,
        "runs": ingested_runs,
    }


class Command(BaseCommand):
    help = (
        "Ingest a local ALK certified bundle and LocalCertifiedSink run directories "
        "into Platform through the hosted harness ingestion services."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--bundle",
            required=True,
            type=Path,
            help=(
                "Path to certified-bundle (or parent ALK out dir containing "
                "generic-harness/certified-bundle, manifest.json, scenarios/*/scenario.json)."
            ),
        )
        parser.add_argument(
            "--runs",
            required=True,
            action="extend",
            nargs="+",
            type=Path,
            help=(
                "One or more LocalCertifiedSink runs/run-* directories (or a parent runs/ "
                "directory containing run-* subdirs)."
            ),
        )
        parser.add_argument(
            "--org",
            required=True,
            type=str,
            help="Target organization UUID or slug/name.",
        )
        parser.add_argument(
            "--workspace",
            required=True,
            type=str,
            help="Target workspace UUID or name within the organization.",
        )
        parser.add_argument(
            "--name",
            default=None,
            type=str,
            help="Optional environment display name override.",
        )
        parser.add_argument(
            "--surface",
            default=None,
            choices=_SURFACE_CHOICES,
            help="Optional surface override: browser, desktop, or hybrid.",
        )
        parser.add_argument(
            "--reingest",
            action="store_true",
            default=False,
            help="Re-sync environment metadata/stage outputs and re-ingest existing runs.",
        )

    def handle(self, *args, **options) -> None:
        organization = _resolve_organization(options["org"])
        workspace = _resolve_workspace(options["workspace"], organization)
        try:
            summary = ingest_local_run(
                bundle_path=options["bundle"],
                run_paths=list(options["runs"]),
                organization=organization,
                workspace=workspace,
                name=options["name"],
                surface=options["surface"],
                reingest=bool(options["reingest"]),
            )
        except HostedHarnessError as exc:
            raise CommandError(f"{exc.code}: {exc.message}") from exc
        self.stdout.write(json.dumps(summary, indent=2))
