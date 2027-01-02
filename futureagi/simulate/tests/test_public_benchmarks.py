"""Public benchmarks as locked, immutable releases — E2B thin-control-plane tests (T26)."""

from __future__ import annotations

import ast
import gzip
import hashlib
import io
import json
import math
import tarfile
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings as django_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _viewer_client
from simulate.models import (
    BenchmarkImportStatus,
    HarnessBenchmarkImport,
    HarnessLockedVersion,
    HarnessTaskSplit,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    TaskSplit,
)
from simulate.selectors.agent_environments import listed_environment_jobs
from simulate.selectors.runs import user_runs
from simulate.serializers.harness_benchmark import (
    HarnessBenchmarkCatalogEntrySerializer,
    HarnessBenchmarkTrialArtifactsSerializer,
    HarnessBenchmarkVerdictSerializer,
)
from simulate.serializers.harness_job import HarnessJobCreateSerializer
from simulate.serializers.hosted_harness import HarnessResultReceiptSerializer
from simulate.services import alk_simulate_ingestion
from simulate.services import harness_releases as releases
from simulate.services.harness_releases import (
    ENVIRONMENT_RELEASE_SCHEMA,
    SUITE_RELEASE_SCHEMA,
    release_manifest_digest,
)
from simulate.services.harness_scenario_actions import (
    archive_scenario,
    archive_scenarios,
    restore_scenario,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    canonical_json_bytes,
    create_hosted_job,
    create_selected_harness_run,
    record_cleanup,
)
from simulate.services.hosted_harness_ingestion import (
    _apply_receipt_to_call,
    _authoritative_benchmark_status,
)
from simulate.services.public_benchmark_runtime import (
    BENCHMARK_GRADER_PROOF_ENGINE,
    BENCHMARK_JOB_RESULT_SCHEMA,
    BENCHMARK_JOB_SCHEMA,
    BENCHMARK_OUTPUT,
    BENCHMARK_VERDICT_SCHEMA,
    GRADER_KIND_LABELS,
    KNOWN_BENCHMARK_GRADER_KINDS,
    SOURCE_MODE_BUNDLED_SUITE,
    SOURCE_MODE_PINNED_ARCHIVE,
    TRUSTED_VERDICT_REQUIRED_REASON,
    VERIFICATION_MODE_BUNDLED_SUITE,
    VERIFICATION_MODE_LIVE_WORLD_REPLAY,
    WORLD_RUNTIME_CONTAINER_SHELL,
    WORLD_RUNTIME_FUNCTION_CALLING,
    WORLD_RUNTIME_SWE_REPO_PATCH,
    WORLD_RUNTIME_TAU2_BENCH,
    WORLD_RUNTIME_TAU_BENCH,
    WORLD_RUNTIME_VERIFIABLE_REASONING,
    benchmark_job_egress_domains,
    benchmark_job_of,
    benchmark_job_settled,
    benchmark_launch_for,
    complete_benchmark_job,
    record_hosted_benchmark_verdict,
    safe_task_slug,
)
from simulate.services.public_benchmarks import (
    assert_benchmark_rl_allowed,
    assert_import_ready_to_lock,
    benchmark_upstream_update,
    compute_run_official_benchmark_score,
    get_benchmark_spec,
    grade_benchmark_trial,
    lock_benchmark_import,
    register_org_private_benchmark_listing,
    superseded_latest_environment_ids,
)

pytestmark = pytest.mark.django_db

BENCHMARKS_URL = "/simulate/api/harness-benchmarks/"
IMPORTS_URL = "/simulate/api/harness-benchmarks/imports/"
ENVIRONMENTS_URL = "/simulate/api/harness-environments/"
RELEASES_URL = "/simulate/api/harness-releases/"


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.test.futureagi.com"


@pytest.fixture(autouse=True)
def release_archives(monkeypatch):
    """Capture uploaded `.tar.gz` release archives in memory during tests."""
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(releases, "_upload", stored.__setitem__)
    monkeypatch.setattr(releases, "_download", stored.__getitem__)
    return stored


@pytest.fixture
def dispatch_spy(monkeypatch):
    """Capture Temporal gateway workflow launches (mirrors test_harness_customize.py)."""
    from simulate.temporal import client

    started: list[tuple[str, str]] = []

    def _start(job_id, base_url, *_args, **_kwargs):
        started.append((str(job_id), str(base_url)))

    monkeypatch.setattr(client, "start_hosted_harness_gateway_workflow", _start)
    return started


def _build_sealed_tar_gz(
    manifest_name: str,
    manifest_core: dict[str, Any],
    files: dict[str, bytes],
) -> tuple[dict[str, Any], bytes]:
    file_records = [
        {
            "path": rel,
            "sha256": hashlib.sha256(body).hexdigest(),
            "size": len(body),
        }
        for rel, body in sorted(files.items())
    ]
    manifest = {**manifest_core, "files": file_records}
    manifest["digest"] = release_manifest_digest(manifest)
    all_files = {manifest_name: canonical_json_bytes(manifest), **files}

    raw_tar = io.BytesIO()
    with tarfile.open(fileobj=raw_tar, mode="w") as tar:
        for rel in sorted(all_files):
            body = all_files[rel]
            info = tarfile.TarInfo(name=rel)
            info.size = len(body)
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            tar.addfile(info, io.BytesIO(body))

    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        gz.write(raw_tar.getvalue())
    return manifest, buf.getvalue()


def _write_parity_result(
    output_dir: Path,
    *,
    benchmark_import: HarnessBenchmarkImport,
    is_matched: bool = True,
    mismatch: dict[str, Any] | None = None,
    loaded_split_counts: dict[str, int] | None = None,
    loaded_task_ids: list[str] | None = None,
    source_digest: str | None = "sha256:" + "a" * 64,
) -> Path:
    spec = get_benchmark_spec(
        benchmark_import.benchmark_id,
        organization=benchmark_import.organization,
    )
    rows = [
        {
            "task": spec.sample_tasks[0] if spec.sample_tasks else f"{spec.domain}-1",
            "upstream": "pass",
            "hosted": "pass" if is_matched else "fail",
            "match": is_matched,
            "known_failure": False,
        },
        {
            "task": spec.known_failure_task,
            "upstream": "fail",
            "hosted": "fail",
            "match": True,
            "known_failure": True,
        },
    ]
    report = {
        "benchmark_id": spec.id,
        "upstream_revision": benchmark_import.upstream_revision,
        "matched": sum(1 for r in rows if r["match"]),
        "total": len(rows),
        "is_matched": is_matched,
        "known_failures": 1,
        "known_failure_task": spec.known_failure_task,
        "known_failure_matched": True,
        "reference_agent": "pinned-reference-agent",
        "verification_mode": (
            VERIFICATION_MODE_LIVE_WORLD_REPLAY
            if spec.family in ("tau-bench", "tau2-bench")
            else VERIFICATION_MODE_BUNDLED_SUITE
        ),
        "source_mode": (
            SOURCE_MODE_PINNED_ARCHIVE
            if spec.family in ("tau-bench", "tau2-bench")
            else SOURCE_MODE_BUNDLED_SUITE
        ),
        "world_runtime": spec.world_runtime,
        "source_digest": source_digest,
        "fixture_digest": "sha256:" + "1" * 64,
        "rows": rows,
        "mismatch": mismatch,
        **spec.determinism_metadata(repeats=benchmark_import.repeats),
    }
    doc: dict[str, Any] = {
        "schema_version": BENCHMARK_JOB_RESULT_SCHEMA,
        "status": "completed",
        "action": "parity",
        "benchmark_id": spec.id,
        "upstream_revision": benchmark_import.upstream_revision,
        "parity_report": report,
        "source_digest": source_digest,
    }
    if loaded_split_counts is not None:
        doc["loaded_split_counts"] = loaded_split_counts
    if loaded_task_ids is not None:
        doc["loaded_task_ids"] = loaded_task_ids
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "result.json").write_text(json.dumps(doc), encoding="utf-8")
    return output_dir


def _write_seal_result(
    output_dir: Path,
    *,
    benchmark_import: HarnessBenchmarkImport,
    tamper_env_file: bool = False,
    scenario_origins: dict[str, str] | None = None,
) -> Path:
    spec = get_benchmark_spec(
        benchmark_import.benchmark_id,
        organization=benchmark_import.organization,
    )
    selected_tasks = list(benchmark_import.selected_task_ids or [])
    report = benchmark_import.parity_report or {}
    parity_summary = {
        "is_matched": True,
        "matched": int(report.get("matched") or 2),
        "total": int(report.get("total") or 2),
        "known_failures": int(report.get("known_failures") or 1),
        "known_failure_task": str(
            report.get("known_failure_task") or spec.known_failure_task
        ),
        "known_failure_matched": True,
        "verification_mode": str(
            report.get("verification_mode") or VERIFICATION_MODE_LIVE_WORLD_REPLAY
        ),
        "source_mode": report.get("source_mode") or SOURCE_MODE_PINNED_ARCHIVE,
        "world_runtime": report.get("world_runtime"),
        "fixture_digest": str(report.get("fixture_digest") or "sha256:" + "1" * 64),
    }

    tools_doc = [
        {
            "name": "lookup_order",
            "description": "Look up an order",
            "mutates_state": False,
            "parameters": {},
        }
    ]
    policy_doc = {"rules": [{"id": "policy-1", "text": "Follow benchmark rules."}]}
    env_files: dict[str, bytes] = {
        "tools.json": canonical_json_bytes(tools_doc),
        "policy.json": canonical_json_bytes(policy_doc),
    }
    env_manifest, env_archive = _build_sealed_tar_gz(
        "release.json",
        {
            "schema_version": ENVIRONMENT_RELEASE_SCHEMA,
            "name": benchmark_import.release_id,
            "source": "public_benchmark",
            "source_mode": parity_summary["source_mode"],
            "world_runtime": parity_summary["world_runtime"],
            "is_locked": True,
            "benchmark_id": spec.id,
            "benchmark_name": spec.name,
            "release_id": benchmark_import.release_id,
            "upstream": spec.upstream,
            "upstream_url": spec.upstream_url,
            "upstream_revision": benchmark_import.upstream_revision,
            "upstream_total_tasks": benchmark_import.upstream_total_tasks,
            "license": spec.license,
            "grader_kind": spec.grader_kind,
            "grader_label": spec.grader_label,
            "metric_name": spec.metric_name,
            "repeats": benchmark_import.repeats,
            "splits": dict(benchmark_import.splits or {}),
            "test_only": benchmark_import.test_only,
            "rl_allowed": not benchmark_import.test_only,
            "is_subset": benchmark_import.is_subset,
            "subset_label": benchmark_import.subset_label or None,
            **spec.determinism_metadata(repeats=benchmark_import.repeats),
            "parity": parity_summary,
            "metadata": {"public_benchmark": True, "benchmark_id": spec.id},
        },
        env_files,
    )

    if tamper_env_file:
        # Mutate a byte inside tools.json without updating release.json digest
        tampered_files = {**env_files, "tools.json": b'{"tools": ["tampered"]}'}
        raw_tar = io.BytesIO()
        with tarfile.open(fileobj=raw_tar, mode="w") as tar:
            for rel, body in sorted(
                {
                    "release.json": canonical_json_bytes(env_manifest),
                    **tampered_files,
                }.items()
            ):
                info = tarfile.TarInfo(name=rel)
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
        buf = io.BytesIO()
        with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
            gz.write(raw_tar.getvalue())
        env_archive = buf.getvalue()

    personas: list[dict[str, Any]] = []
    scenarios_manifest: list[dict[str, Any]] = []
    suite_files: dict[str, bytes] = {}
    if scenario_origins is None:
        scenario_origins = dict.fromkeys(selected_tasks, "base")
    for task_id in selected_tasks:
        slug = safe_task_slug(task_id)
        folder = f"scenarios/{slug}"
        is_train = (not spec.test_only) and task_id.startswith(f"{spec.domain}-train-")
        split_name = "train" if is_train else "test"
        instruction = f"Solve {task_id} strictly per policy."
        tests_summary = f"Verify {spec.grader_label} for {task_id}"
        personas.append(
            {
                "scenario_key": task_id,
                "scenario_name": f"{spec.name} · {task_id}",
                "name": spec.name,
                "situation": instruction,
                "outcome": tests_summary,
                "split": split_name,
            }
        )
        scenario_rel = f"{folder}/scenario.json"
        suite_files[scenario_rel] = canonical_json_bytes(
            {
                "task_id": task_id,
                "slug": slug,
                "name": task_id,
                "domain": spec.domain,
                "use_case": spec.domain,
                "split": split_name,
                "tests": tests_summary,
            }
        )
        suite_files[f"user_simulator/scenarios/{slug}.json"] = canonical_json_bytes(
            {
                "task_id": task_id,
                "slug": slug,
                "domain": spec.domain,
                "split": split_name,
                "instruction": instruction,
            }
        )
        scenarios_manifest.append(
            {
                "key": task_id,
                "name": task_id,
                "path": folder,
                "folder": folder,
                "use_case": spec.domain,
                "split": split_name,
            }
        )
        if task_id in scenario_origins:
            scenarios_manifest[-1]["origin"] = scenario_origins[task_id]
    suite_files["provision.json"] = canonical_json_bytes({"personas": personas})
    suite_files["proofs.json"] = canonical_json_bytes(
        {
            "parity_proof": {
                "engine": BENCHMARK_GRADER_PROOF_ENGINE,
                "parity_matched": True,
            }
        }
    )
    suite_manifest, suite_archive = _build_sealed_tar_gz(
        "suite.json",
        {
            "schema_version": SUITE_RELEASE_SCHEMA,
            "name": f"{benchmark_import.release_id}-suite",
            "environment": {"digest": env_manifest["digest"]},
            "source": "public_benchmark",
            "source_mode": parity_summary["source_mode"],
            "world_runtime": parity_summary["world_runtime"],
            "benchmark_id": spec.id,
            "release_id": benchmark_import.release_id,
            "upstream_revision": benchmark_import.upstream_revision,
            "is_subset": benchmark_import.is_subset,
            "subset_label": benchmark_import.subset_label or None,
            "scenarios": scenarios_manifest,
            "policy_profile": {},
        },
        suite_files,
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "environment_release.tar.gz").write_bytes(env_archive)
    (output_dir / "suite_release.tar.gz").write_bytes(suite_archive)
    result_doc = {
        "schema_version": BENCHMARK_JOB_RESULT_SCHEMA,
        "status": "completed",
        "action": "seal",
        "benchmark_id": spec.id,
        "upstream_revision": benchmark_import.upstream_revision,
        "environment_archive": "environment_release.tar.gz",
        "suite_archive": "suite_release.tar.gz",
        "environment_manifest": env_manifest,
        "suite_manifest": suite_manifest,
    }
    (output_dir / "result.json").write_text(json.dumps(result_doc), encoding="utf-8")
    return output_dir


def _import_and_lock_via_e2b(
    auth_client,
    tmp_path: Path,
    *,
    benchmark_id: str,
    upstream_revision: str | None = None,
    task_selection_mode: str = "subset",
    subset_size: int | None = None,
    selected_task_ids: list[str] | None = None,
    repeats: int | None = None,
    supersedes_environment_id: str | None = None,
    name: str | None = None,
    scenario_origins: dict[str, str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "benchmark_id": benchmark_id,
        "task_selection_mode": task_selection_mode,
    }
    if upstream_revision is not None:
        payload["upstream_revision"] = upstream_revision
    if subset_size is not None:
        payload["subset_size"] = subset_size
    if selected_task_ids is not None:
        payload["selected_task_ids"] = selected_task_ids
    if repeats is not None:
        payload["repeats"] = repeats
    if supersedes_environment_id is not None:
        payload["supersedes_environment_id"] = supersedes_environment_id
    if name is not None:
        payload["name"] = name

    created = auth_client.post(IMPORTS_URL, payload, format="json")
    assert created.status_code == 201, created.content
    import_id = created.json()["id"]

    parity_resp = auth_client.post(
        f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
    )
    assert parity_resp.status_code == 202, parity_resp.content
    parity_data = parity_resp.json()
    assert parity_data["status"] == BenchmarkImportStatus.CHECKING_PARITY
    parity_job = HostedHarnessJob.no_workspace_objects.get(
        id=parity_data["parity_job_id"]
    )
    imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
    out_parity = _write_parity_result(
        tmp_path / f"parity-{import_id}", benchmark_import=imp, is_matched=True
    )
    complete_benchmark_job(parity_job, out_parity)

    lock_resp = auth_client.post(
        f"{IMPORTS_URL}{import_id}/lock/",
        {"name": name} if name else {},
        format="json",
    )
    assert lock_resp.status_code == 202, lock_resp.content
    lock_data = lock_resp.json()
    assert lock_data["status"] == BenchmarkImportStatus.LOCKING
    lock_job = HostedHarnessJob.no_workspace_objects.get(id=lock_data["lock_job_id"])
    imp.refresh_from_db()
    out_seal = _write_seal_result(
        tmp_path / f"seal-{import_id}",
        benchmark_import=imp,
        scenario_origins=scenario_origins,
    )
    complete_benchmark_job(lock_job, out_seal)

    fetched = auth_client.get(f"{IMPORTS_URL}{import_id}/")
    assert fetched.status_code == 200, fetched.content
    data = fetched.json()
    assert data["status"] == BenchmarkImportStatus.LOCKED
    return data


# =============================================================================================
# 1. Static architecture invariant test (ZERO fi.alk / subprocess / host paths in Platform)
# =============================================================================================


class TestThinControlPlaneArchitectureInvariants:
    def test_zero_fi_alk_or_subprocess_imports_or_host_disk_paths_in_public_benchmarks(
        self,
    ):
        services_dir = Path(__file__).resolve().parent.parent / "services"
        targets = [
            *sorted(services_dir.glob("public_benchmark*.py")),
            *sorted((services_dir / "public_benchmark_runtime").glob("*.py")),
        ]
        assert len(targets) >= 4

        forbidden_tokens = (
            "ALK_RUNNER_PYTHON",
            "HARNESS_TAU_BENCH_PATH",
            "HARNESS_TAU2_BENCH_PATH",
        )
        for path in targets:
            source = path.read_text(encoding="utf-8")
            for token in forbidden_tokens:
                assert token not in source, f"Forbidden token {token} in {path}"

            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith("fi.alk"), (
                            f"Forbidden import {alias.name} in {path}"
                        )
                        assert alias.name != "subprocess", (
                            f"Forbidden subprocess import in {path}"
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    assert not mod.startswith("fi.alk"), (
                        f"Forbidden from-import {mod} in {path}"
                    )
                    assert mod != "subprocess", (
                        f"Forbidden from-subprocess import in {path}"
                    )
                elif isinstance(node, ast.Call):
                    func = node.func
                    if isinstance(func, ast.Attribute) and func.attr == "import_module":
                        for arg in node.args:
                            if isinstance(arg, ast.Constant) and isinstance(
                                arg.value, str
                            ):
                                assert not arg.value.startswith("fi.alk"), (
                                    f"Forbidden dynamic import {arg.value} in {path}"
                                )


# =============================================================================================
# 2. Catalog & org-scoped private benchmark listings
# =============================================================================================


class TestBenchmarkCatalogAndOrgScopedPrivateRepos:
    def test_lists_public_benchmarks_with_unified_contract_and_determinism(
        self, auth_client
    ):
        resp = auth_client.get(BENCHMARKS_URL)
        assert resp.status_code == 200, resp.content
        results = resp.json()["results"]
        by_id = {row["id"]: row for row in results}

        assert {
            "tau-bench-retail",
            "tau-bench-airline",
            "tau2-bench",
            "terminal-bench",
        } <= set(by_id)

        retail = by_id["tau-bench-retail"]
        assert retail["source_mode"] == SOURCE_MODE_PINNED_ARCHIVE
        assert retail["world_runtime"] == WORLD_RUNTIME_TAU_BENCH
        assert retail["test_only"] is False
        assert retail["rl_allowed"] is True
        assert retail["determinism"] == "deterministic"

        tau2 = by_id["tau2-bench"]
        assert tau2["world_runtime"] == WORLD_RUNTIME_TAU2_BENCH
        assert tau2["determinism"] == "pinned_nondeterministic"
        assert tau2["access_status"] == "needs_access"
        assert tau2["non_deterministic_pinning"]["judge_model_id"]
        assert tau2["non_deterministic_pinning"]["judge_prompt_digest"].startswith(
            "sha256:"
        )
        assert by_id["terminal-bench"]["access_status"] == "needs_access"

        # Phase B / dual-control benchmarks marked needs_access cannot be imported yet
        for gated_id in ("tau2-bench", "terminal-bench"):
            denied = auth_client.post(
                IMPORTS_URL, {"benchmark_id": gated_id}, format="json"
            )
            assert denied.status_code == 403
            assert denied.json()["error"] == "benchmark_needs_access"

    def test_private_benchmark_listing_is_org_scoped_and_refuses_import(
        self, auth_client, organization
    ):
        other_org = Organization.objects.create(name="Other Private Benchmark Org")
        register_org_private_benchmark_listing(
            other_org,
            benchmark_id="acme-private-support",
            name="Acme Private Support",
            upstream="github.com/acme/private-bench",
        )
        register_org_private_benchmark_listing(
            organization,
            benchmark_id="caller-private-support",
            name="Caller Private Support",
            upstream="github.com/caller/private-bench",
        )

        listed_ids = {
            row["id"] for row in auth_client.get(BENCHMARKS_URL).json()["results"]
        }
        assert "caller-private-support" in listed_ids
        assert "acme-private-support" not in listed_ids

        refused = auth_client.post(
            IMPORTS_URL, {"benchmark_id": "caller-private-support"}, format="json"
        )
        assert refused.status_code == 403


# =============================================================================================
# 3. Four-step E2B thin-control-plane flow (parity -> fix -> parity -> seal -> locked env)
# =============================================================================================


class TestE2BThinControlPlaneBenchmarkFlow:
    def test_locked_suite_origins_in_environment_detail_and_gallery(
        self, auth_client, dispatch_spy, tmp_path
    ):
        locked = _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="tau-bench-retail",
            selected_task_ids=["retail-1", "retail-2"],
            scenario_origins={"retail-2": "custom"},
        )

        detail = auth_client.get(f"{ENVIRONMENTS_URL}{locked['environment_id']}/")
        assert detail.status_code == 200, detail.content
        scenarios = detail.json()["composition"]["suite"]["scenarios"]
        assert {entry["key"]: entry["origin"] for entry in scenarios} == {
            "retail-1": "base",
            "retail-2": "custom",
        }

        gallery = auth_client.get(RELEASES_URL)
        assert gallery.status_code == 200, gallery.content
        suite = next(
            suite
            for release in gallery.json()["results"]
            for suite in release["suites"]
            if suite["id"] == locked["locked_suite_release_id"]
        )
        assert suite["scenario_count"] == 2
        assert suite["origins"] == {"base": 1, "specialized": 0, "custom": 1}

    def test_full_e2b_parity_fix_seal_and_selector_exclusion(
        self, auth_client, dispatch_spy, release_archives, tmp_path
    ):
        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-retail",
                "task_selection_mode": "all",
                "runtime_config": {"max_turns": 15, "timeout_seconds": 120},
            },
            format="json",
        )
        assert created.status_code == 201, created.content
        imp_data = created.json()
        import_id = imp_data["id"]
        assert imp_data["status"] == BenchmarkImportStatus.CONFIGURED

        # Step 3a: parity-check dispatches E2B job and returns 202
        p1 = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        )
        assert p1.status_code == 202, p1.content
        p1_body = p1.json()
        assert p1_body["status"] == BenchmarkImportStatus.CHECKING_PARITY
        assert p1_body["parity_job_id"] is not None
        assert p1_body["parity_job_status"] == HostedHarnessJob.State.QUEUED
        assert len(dispatch_spy) == 1
        assert dispatch_spy[0][0] == p1_body["parity_job_id"]

        parity_job = HostedHarnessJob.no_workspace_objects.get(
            id=p1_body["parity_job_id"]
        )
        meta = benchmark_job_of(parity_job)
        assert meta is not None
        assert meta["schema_version"] == BENCHMARK_JOB_SCHEMA
        assert meta["action"] == "parity"
        assert meta["benchmark_id"] == "tau-bench-retail"
        assert meta["runtime_config"]["max_turns"] == 15
        assert parity_job.payload["agent"]["connector"] == "hosted_agent"
        assert not parity_job.payload["agent"].get("secret_refs")

        # Launch contract & egress domains
        launch = benchmark_launch_for(parity_job)
        assert launch is not None
        assert launch.uploads == ()
        assert launch.prepare_command == f"mkdir -p {BENCHMARK_OUTPUT}"
        assert (
            launch.command
            == f"python -m fi.alk.bench.hosted_benchmark_entrypoint --job /work/job.json --output {BENCHMARK_OUTPUT}"
        )
        egress = benchmark_job_egress_domains(parity_job)
        assert {
            "github.com",
            "codeload.github.com",
            "objects.githubusercontent.com",
        } <= set(egress)

        # Internal worker job MUST NOT appear in Environments list or Runs list
        assert not listed_environment_jobs().filter(id=parity_job.id).exists()
        assert not HostedHarnessJob.no_workspace_objects.filter(
            user_runs(), id=parity_job.id
        ).exists()

        # Concurrent parity-check refused with 409 while checking_parity
        dup = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        )
        assert dup.status_code == 409

        # E2B parity job reports mismatch
        imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
        mismatch_out = _write_parity_result(
            tmp_path / "parity-fail",
            benchmark_import=imp,
            is_matched=False,
            mismatch={
                "task": "retail-1",
                "why": "Hosted max_turns=15 < upstream max_turns=30.",
                "fix_action": "raise_limit_to_match",
                "fix_label": "Raise limit to match",
                "config_key": "max_turns",
                "current_value": 15,
                "upstream_value": 30,
            },
        )
        settled_p1 = complete_benchmark_job(parity_job, mismatch_out)
        assert settled_p1.state == HostedHarnessJob.State.COMPLETED
        assert benchmark_job_settled(settled_p1) is True

        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.PARITY_FAILED
        assert imp.parity_matched is False

        # Cannot lock while parity_failed
        refused_lock = auth_client.post(
            f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
        )
        assert refused_lock.status_code == 409

        # Step 3b: parity-fix resets runtime_config to upstream and dispatches new E2B parity job
        p2 = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-fix/",
            {"action": "raise_limit_to_match"},
            format="json",
        )
        assert p2.status_code == 202, p2.content
        p2_body = p2.json()
        assert p2_body["status"] == BenchmarkImportStatus.CHECKING_PARITY
        assert p2_body["runtime_config"] == {"max_turns": 30, "timeout_seconds": 120}
        parity_job_2 = HostedHarnessJob.no_workspace_objects.get(
            id=p2_body["parity_job_id"]
        )

        # Complete E2B parity job with matched report + loaded_split_counts for "all" mode
        imp.refresh_from_db()
        pass_out = _write_parity_result(
            tmp_path / "parity-pass",
            benchmark_import=imp,
            is_matched=True,
            loaded_split_counts={"train": 2, "test": 3},
            loaded_task_ids=[
                "retail-train-1",
                "retail-train-2",
                "retail-1",
                "retail-2",
                "retail-3",
            ],
        )
        complete_benchmark_job(parity_job_2, pass_out)
        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.PARITY_PASSED
        assert imp.parity_matched is True
        assert imp.splits == {"train": 2, "test": 3}
        assert imp.selected_task_ids == [
            "retail-train-1",
            "retail-train-2",
            "retail-1",
            "retail-2",
            "retail-3",
        ]

        # Step 4: lock dispatches E2B seal job (202)
        lock_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/lock/",
            {"name": "Retail Locked E2B"},
            format="json",
        )
        assert lock_resp.status_code == 202, lock_resp.content
        lock_body = lock_resp.json()
        assert lock_body["status"] == BenchmarkImportStatus.LOCKING
        assert lock_body["lock_job_id"] is not None
        lock_job = HostedHarnessJob.no_workspace_objects.get(
            id=lock_body["lock_job_id"]
        )
        assert benchmark_job_of(lock_job)["action"] == "seal"
        assert (
            benchmark_job_of(lock_job)["expected_source_digest"] == "sha256:" + "a" * 64
        )
        assert not listed_environment_jobs().filter(id=lock_job.id).exists()

        # Complete E2B seal job with verified archives
        imp.refresh_from_db()
        seal_out = _write_seal_result(tmp_path / "seal-ok", benchmark_import=imp)
        settled_seal = complete_benchmark_job(lock_job, seal_out)
        assert settled_seal.state == HostedHarnessJob.State.COMPLETED

        final = auth_client.get(f"{IMPORTS_URL}{import_id}/").json()
        assert final["status"] == BenchmarkImportStatus.LOCKED
        assert final["name"] == "Retail Locked E2B"
        assert final["job_failure"] is None
        assert final["locked_release"]["environment_id"] is not None
        assert len(release_archives) == 2

        env_job = HostedHarnessJob.no_workspace_objects.get(
            id=final["locked_release"]["environment_id"]
        )
        # Locked benchmark environment IS visible in Environments list
        assert listed_environment_jobs().filter(id=env_job.id).exists()

        # Official test tasks NEVER enter TRAIN split
        splits_by_key = dict(
            HarnessTaskSplit.no_workspace_objects.filter(
                scenario__job=env_job
            ).values_list("scenario__scenario_key", "split")
        )
        assert splits_by_key == {
            "retail-train-1": TaskSplit.TRAIN,
            "retail-train-2": TaskSplit.TRAIN,
            "retail-1": TaskSplit.TEST,
            "retail-2": TaskSplit.TEST,
            "retail-3": TaskSplit.TEST,
        }
        assert HarnessLockedVersion.no_workspace_objects.filter(
            environment=env_job, train_count=2, test_count=3
        ).exists()

        # Locked release is directly runnable via create_selected_harness_run
        run_job, _ = create_selected_harness_run(
            env_job,
            scenario_keys=["retail-1"],
            trials=4,
            idempotency_key=f"bench-run-{uuid.uuid4()}",
        )
        assert run_job.environment_id == env_job.id
        # A locked benchmark run asks for parallel worlds; admission still clamps them.
        assert env_job.payload["runtime"]["parallelism"] == 1
        assert (
            run_job.payload["runtime"]["parallelism"]
            == django_settings.HARNESS_MAX_WORLD_SLOTS
        )

        # Repeats override on locked release refused (400)
        with pytest.raises(HostedHarnessError) as exc_info:
            create_selected_harness_run(
                env_job,
                scenario_keys=["retail-1"],
                trials=1,
                idempotency_key=f"bench-run-bad-{uuid.uuid4()}",
            )
        assert exc_info.value.code == "benchmark_repeats_locked"

    def test_lock_refused_while_parity_job_is_queued_or_running(
        self, auth_client, dispatch_spy
    ):
        created = auth_client.post(
            IMPORTS_URL,
            {"benchmark_id": "tau-bench-retail", "task_selection_mode": "all"},
            format="json",
        )
        assert created.status_code == 201, created.content
        import_id = created.json()["id"]

        parity = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        )
        assert parity.status_code == 202, parity.content
        parity_body = parity.json()
        assert parity_body["status"] == BenchmarkImportStatus.CHECKING_PARITY
        assert parity_body["parity_job_status"] == HostedHarnessJob.State.QUEUED
        parity_job_id = parity_body["parity_job_id"]
        assert len(dispatch_spy) == 1

        def assert_lock_refused_in_progress() -> None:
            # API: POST /lock/ answers 409 parity_check_in_progress.
            refused = auth_client.post(
                f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
            )
            assert refused.status_code == 409, refused.content
            assert refused.json()["error"] == "parity_check_in_progress"

            # Service: a fresh read, so parity_job is not a cached instance.
            imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
            with pytest.raises(HostedHarnessError) as guard_exc:
                assert_import_ready_to_lock(imp)
            assert (guard_exc.value.code, guard_exc.value.status_code) == (
                "parity_check_in_progress",
                409,
            )
            with pytest.raises(HostedHarnessError) as lock_exc:
                lock_benchmark_import(
                    imp, endpoint_base_url="https://platform.test.futureagi.com"
                )
            assert (lock_exc.value.code, lock_exc.value.status_code) == (
                "parity_check_in_progress",
                409,
            )

            # Nothing was dispatched and the import still waits on its parity job.
            after = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
            assert after.status == BenchmarkImportStatus.CHECKING_PARITY
            assert str(after.parity_job_id) == parity_job_id
            assert after.lock_job_id is None
            assert len(dispatch_spy) == 1

        # Parity job freshly queued.
        assert (
            HostedHarnessJob.no_workspace_objects.get(id=parity_job_id).state
            == HostedHarnessJob.State.QUEUED
        )
        assert_lock_refused_in_progress()

        # Parity job picked up by a worker and running.
        HostedHarnessJob.no_workspace_objects.filter(id=parity_job_id).update(
            state=HostedHarnessJob.State.RUNNING, current_attempt_number=1
        )
        assert (
            HostedHarnessJob.no_workspace_objects.get(id=parity_job_id).state
            == HostedHarnessJob.State.RUNNING
        )
        assert_lock_refused_in_progress()


# =============================================================================================
# 4. E2B failure, tampered archive rejection, and infra crash reconciliation
# =============================================================================================


class TestE2BJobFailureAndReconciliation:
    def test_seal_tampered_archive_and_path_traversal_fail_closed_preserving_parity(
        self, auth_client, dispatch_spy, tmp_path
    ):
        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-airline",
                "task_selection_mode": "subset",
                "selected_task_ids": ["airline-1", "airline-2"],
            },
            format="json",
        ).json()
        import_id = created["id"]

        # Pass parity first
        p_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        ).json()
        p_job = HostedHarnessJob.no_workspace_objects.get(id=p_resp["parity_job_id"])
        imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
        complete_benchmark_job(
            p_job, _write_parity_result(tmp_path / "p-ok", benchmark_import=imp)
        )

        # Dispatch lock #1 -> tampered tarball digest
        l1_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
        ).json()
        l1_job = HostedHarnessJob.no_workspace_objects.get(id=l1_resp["lock_job_id"])
        imp.refresh_from_db()
        tampered_dir = _write_seal_result(
            tmp_path / "seal-tampered", benchmark_import=imp, tamper_env_file=True
        )
        settled_l1 = complete_benchmark_job(l1_job, tampered_dir)
        assert settled_l1.state == HostedHarnessJob.State.FAILED
        assert settled_l1.failure["code"] == "benchmark_seal_file_digest_mismatch"

        # Import reverts cleanly to parity_passed with job_failure recorded
        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.PARITY_PASSED
        assert imp.job_failure["code"] == "benchmark_seal_file_digest_mismatch"

        # Dispatch lock #2 -> path traversal in archive name
        l2_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
        ).json()
        l2_job = HostedHarnessJob.no_workspace_objects.get(id=l2_resp["lock_job_id"])
        evil_dir = tmp_path / "seal-traversal"
        evil_dir.mkdir(parents=True, exist_ok=True)
        (evil_dir / "result.json").write_text(
            json.dumps(
                {
                    "schema_version": BENCHMARK_JOB_RESULT_SCHEMA,
                    "status": "completed",
                    "action": "seal",
                    "benchmark_id": imp.benchmark_id,
                    "upstream_revision": imp.upstream_revision,
                    "environment_archive": "../escape.tar.gz",
                    "suite_archive": "suite_release.tar.gz",
                }
            ),
            encoding="utf-8",
        )
        settled_l2 = complete_benchmark_job(l2_job, evil_dir)
        assert settled_l2.state == HostedHarnessJob.State.FAILED
        assert settled_l2.failure["code"] == "benchmark_seal_invalid_archive_name"
        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.PARITY_PASSED

    def test_sandbox_infra_crash_reconciles_benchmark_import_failure(
        self, auth_client, dispatch_spy
    ):
        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-retail",
                "task_selection_mode": "subset",
                "subset_size": 5,
            },
            format="json",
        ).json()
        import_id = created["id"]
        p_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        ).json()
        p_job = HostedHarnessJob.no_workspace_objects.get(id=p_resp["parity_job_id"])

        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=p_job,
            attempt_number=1,
            provider_ref="e2b-crashed-sbx",
            state=HostedHarnessAttempt.State.FAILED,
            expires_at=timezone.now() + timedelta(minutes=10),
            terminal_stage="failed",
            terminal_failure={
                "domain": "infrastructure",
                "stage": "running",
                "code": "sandbox_disappeared",
                "message": "provider sandbox disappeared before terminal delivery",
            },
        )
        p_job.state = HostedHarnessJob.State.RUNNING
        p_job.current_attempt_number = 1
        p_job.save(update_fields=["state", "current_attempt_number"])

        record_cleanup(
            attempt.id,
            provider_ref="e2b-crashed-sbx",
            verified_absent=True,
            retry_pending=False,
        )

        p_job.refresh_from_db()
        assert p_job.state == HostedHarnessJob.State.FAILED
        imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
        assert imp.status == BenchmarkImportStatus.PARITY_FAILED
        assert imp.parity_matched is False
        assert imp.job_failure["code"] == "sandbox_disappeared"

    def test_output_streaming_past_its_limit_fails_parity_and_deletes_the_sandbox(
        self, auth_client, dispatch_spy, monkeypatch
    ):
        from simulate.services.hosted_harness import register_attempt
        from simulate.services.public_benchmark_runtime import e2b_jobs
        from simulate.tests.test_hosted_harness_gateway import _Daytona, _exited_gateway

        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-retail",
                "task_selection_mode": "subset",
                "subset_size": 5,
            },
            format="json",
        ).json()
        import_id = created["id"]
        p_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        ).json()
        p_job = HostedHarnessJob.no_workspace_objects.get(id=p_resp["parity_job_id"])
        attempt = register_attempt(
            p_job.id,
            endpoint_base_url="https://platform.test.futureagi.com",
            provider_ref="e2b-output-over-limit-sbx",
        ).attempt
        monkeypatch.setattr(e2b_jobs, "BENCHMARK_OUTPUT_MAX_BYTES", 1024)
        client = _Daytona()
        streamed = []

        def download_file_stream(path, timeout=None):
            # Larger than the size checked when it was packed.
            streamed.append(path)
            yield b"\0" * 1025

        client.sandbox.fs.download_file_stream = download_file_stream

        settled = _exited_gateway(client, monkeypatch).reconcile_completed(attempt)

        assert streamed == ["/tmp/benchmark-output.tar.gz"]
        assert settled.state == HostedHarnessJob.State.FAILED
        assert settled.failure["code"] == "benchmark_result_missing"
        attempt.refresh_from_db()
        assert attempt.terminal_stage == HostedHarnessJob.State.FAILED
        assert attempt.cleanup_verified_at is not None
        assert client.lifecycle == ["delete"]
        imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
        assert imp.status == BenchmarkImportStatus.PARITY_FAILED
        assert imp.job_failure["code"] == "benchmark_result_missing"

    def test_scheduler_outage_reverts_import_and_returns_503(
        self, auth_client, monkeypatch
    ):
        from simulate.temporal import client

        def _boom(*_args, **_kwargs):
            raise RuntimeError("temporal down")

        monkeypatch.setattr(client, "start_hosted_harness_gateway_workflow", _boom)

        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-airline",
                "task_selection_mode": "subset",
                "subset_size": 5,
            },
            format="json",
        ).json()
        import_id = created["id"]

        resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        )
        assert resp.status_code == 503
        imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
        assert imp.status == BenchmarkImportStatus.CONFIGURED
        assert imp.job_failure["code"] == "benchmark_scheduler_unavailable"

    def test_parity_recheck_clears_old_result_and_orphaned_job_refuses_lock(
        self, auth_client, dispatch_spy, tmp_path
    ):
        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-retail",
                "task_selection_mode": "subset",
                "subset_size": 5,
            },
            format="json",
        ).json()
        import_id = created["id"]

        # Initial parity check passes with upstream runtime_config (max_turns=30).
        p1 = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        )
        assert p1.status_code == 202, p1.content
        p1_job = HostedHarnessJob.no_workspace_objects.get(
            id=p1.json()["parity_job_id"]
        )
        imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
        complete_benchmark_job(
            p1_job, _write_parity_result(tmp_path / "p1-ok", benchmark_import=imp)
        )
        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.PARITY_PASSED
        assert imp.parity_matched is True

        # Re-check with changed runtime_config clears the old parity proof immediately.
        p2 = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/",
            {"runtime_config": {"max_turns": 15}},
            format="json",
        )
        assert p2.status_code == 202, p2.content
        p2_body = p2.json()
        assert p2_body["status"] == BenchmarkImportStatus.CHECKING_PARITY
        assert p2_body["runtime_config"]["max_turns"] == 15
        assert p2_body["parity_matched"] is False
        assert p2_body["parity"] is None
        imp.refresh_from_db()
        assert imp.parity_matched is False
        assert imp.parity_report is None

        # Even if the new parity job stalls in QUEUED past the orphaned grace window,
        # POST /lock/ must fail closed with 409 parity_not_matched.
        HostedHarnessJob.no_workspace_objects.filter(
            id=p2_body["parity_job_id"]
        ).update(
            created_at=timezone.now() - timedelta(minutes=6),
            current_attempt_number=0,
            state=HostedHarnessJob.State.QUEUED,
        )
        lock_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
        )
        assert lock_resp.status_code == 409, lock_resp.content
        assert lock_resp.json()["error"] == "parity_not_matched"

    @pytest.mark.django_db(transaction=True)
    def test_launch_failure_reconciles_benchmark_parity_and_seal_jobs(
        self, auth_client, dispatch_spy, tmp_path
    ):
        import asyncio

        from simulate.temporal.activities import hosted_harness_gateway as activities
        from simulate.temporal.types.hosted_harness_gateway import (
            HostedHarnessLaunchFailureInput,
        )

        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-retail",
                "task_selection_mode": "subset",
                "subset_size": 5,
            },
            format="json",
        ).json()
        import_id = created["id"]

        # Pass initial parity, then start a second check that fails pre-attempt launch.
        p1 = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        ).json()
        p1_job = HostedHarnessJob.no_workspace_objects.get(id=p1["parity_job_id"])
        imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
        complete_benchmark_job(
            p1_job, _write_parity_result(tmp_path / "lf-p1", benchmark_import=imp)
        )

        p2 = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/",
            {"runtime_config": {"max_turns": 15}},
            format="json",
        ).json()
        p2_job = HostedHarnessJob.no_workspace_objects.get(id=p2["parity_job_id"])
        recovery = asyncio.run(
            activities.record_hosted_harness_launch_failure(
                HostedHarnessLaunchFailureInput(
                    job_id=str(p2_job.id),
                    code="hosted_launch_failed",
                    message="retries exhausted",
                )
            )
        )
        assert recovery.state == HostedHarnessJob.State.FAILED
        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.PARITY_FAILED
        assert imp.parity_matched is False
        assert imp.job_failure is not None
        assert imp.job_failure["code"] == "hosted_launch_failed"

        lock_refused = auth_client.post(
            f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
        )
        assert lock_refused.status_code == 409, lock_refused.content
        assert lock_refused.json()["error"] == "parity_not_matched"

        # Pass parity again, then fail pre-attempt launch on the lock (seal) job.
        p3 = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/",
            {"runtime_config": {"max_turns": 30}},
            format="json",
        ).json()
        p3_job = HostedHarnessJob.no_workspace_objects.get(id=p3["parity_job_id"])
        imp.refresh_from_db()
        complete_benchmark_job(
            p3_job, _write_parity_result(tmp_path / "lf-p3", benchmark_import=imp)
        )
        l1 = auth_client.post(
            f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
        ).json()
        l1_job = HostedHarnessJob.no_workspace_objects.get(id=l1["lock_job_id"])
        seal_recovery = asyncio.run(
            activities.record_hosted_harness_launch_failure(
                HostedHarnessLaunchFailureInput(
                    job_id=str(l1_job.id),
                    code="hosted_launch_failed",
                    message="seal launch failed",
                )
            )
        )
        assert seal_recovery.state == HostedHarnessJob.State.FAILED
        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.PARITY_PASSED
        assert imp.parity_matched is True
        assert imp.job_failure is not None
        assert imp.job_failure["code"] == "hosted_launch_failed"

    def test_rolled_back_parity_recheck_restores_previous_parity_result(
        self, auth_client, dispatch_spy, tmp_path, monkeypatch
    ):
        from simulate.temporal import client

        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-retail",
                "task_selection_mode": "subset",
                "subset_size": 5,
            },
            format="json",
        ).json()
        import_id = created["id"]

        p1 = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        ).json()
        p1_job = HostedHarnessJob.no_workspace_objects.get(id=p1["parity_job_id"])
        imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
        complete_benchmark_job(
            p1_job, _write_parity_result(tmp_path / "rb-p1", benchmark_import=imp)
        )
        imp.refresh_from_db()
        original_runtime = dict(imp.runtime_config)
        original_report = dict(imp.parity_report)

        # Scheduler outage during re-check with new settings rolls everything back cleanly.
        orig_start = client.start_hosted_harness_gateway_workflow
        observed_in_flight: dict[str, Any] = {}

        def _boom(*_args, **_kwargs):
            in_flight = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
            observed_in_flight["parity_matched"] = in_flight.parity_matched
            observed_in_flight["parity_report"] = in_flight.parity_report
            raise RuntimeError("temporal down")

        monkeypatch.setattr(client, "start_hosted_harness_gateway_workflow", _boom)
        failed = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/",
            {"runtime_config": {"max_turns": 15}},
            format="json",
        )
        assert failed.status_code == 503
        assert observed_in_flight == {"parity_matched": False, "parity_report": None}

        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.PARITY_PASSED
        assert imp.parity_matched is True
        assert imp.parity_job_id == p1_job.id
        assert imp.runtime_config == original_runtime
        assert imp.parity_report == original_report

        # Previously verified settings remain lockable after the rolled-back re-check.
        monkeypatch.setattr(client, "start_hosted_harness_gateway_workflow", orig_start)
        lock_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
        )
        assert lock_resp.status_code == 202, lock_resp.content

    def test_lock_refuses_parity_not_matched_when_runtime_config_drifts(
        self, auth_client, dispatch_spy, tmp_path
    ):
        from simulate.serializers.harness_benchmark import (
            HarnessBenchmarkImportSerializer,
        )
        from simulate.services.public_benchmarks import serialize_benchmark_import

        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-retail",
                "task_selection_mode": "subset",
                "subset_size": 5,
            },
            format="json",
        ).json()
        import_id = created["id"]

        p1 = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        ).json()
        p1_job = HostedHarnessJob.no_workspace_objects.get(id=p1["parity_job_id"])
        imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
        complete_benchmark_job(
            p1_job, _write_parity_result(tmp_path / "drift-p1", benchmark_import=imp)
        )
        imp.refresh_from_db()

        # Public serialization stays clean and matches the published response contract.
        serialized = serialize_benchmark_import(imp)
        assert "checked_runtime_config" not in (serialized["parity"] or {})
        check = HarnessBenchmarkImportSerializer(data=serialized)
        assert check.is_valid(), check.errors

        # Drift runtime_config while leaving parity_matched=True and the old report intact.
        original_runtime = dict(imp.runtime_config)
        imp.runtime_config = {**original_runtime, "max_turns": 15}
        imp.save(update_fields=["runtime_config"])

        drifted = auth_client.post(f"{IMPORTS_URL}{import_id}/lock/", {}, format="json")
        assert drifted.status_code == 409, drifted.content
        assert drifted.json()["error"] == "parity_not_matched"

        # Legacy report without checked_runtime_config falls back to completed parity_job.
        legacy_report = {
            k: v
            for k, v in (imp.parity_report or {}).items()
            if k != "checked_runtime_config"
        }
        imp.parity_report = legacy_report
        imp.save(update_fields=["parity_report"])
        with pytest.raises(HostedHarnessError) as drift_exc:
            assert_import_ready_to_lock(imp)
        assert (drift_exc.value.code, drift_exc.value.status_code) == (
            "parity_not_matched",
            409,
        )

        # Restoring runtime_config to match the completed parity_job passes.
        imp.runtime_config = original_runtime
        imp.save(update_fields=["runtime_config"])
        assert_import_ready_to_lock(imp)

        # Missing both checked_runtime_config and parity_job fails closed.
        imp.parity_job = None
        imp.save(update_fields=["parity_job"])
        with pytest.raises(HostedHarnessError) as missing_exc:
            assert_import_ready_to_lock(imp)
        assert (missing_exc.value.code, missing_exc.value.status_code) == (
            "parity_not_matched",
            409,
        )


# =============================================================================================
# 5. Immutability, reserved metadata blocking, test-only RL gate, upstream updates
# =============================================================================================


class TestImmutabilitySpoofingAndTestOnlyRL:
    def test_locked_benchmark_refuses_bulk_scenario_archive(
        self, auth_client, user, dispatch_spy, tmp_path
    ):
        locked = _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="tau-bench-airline",
            upstream_revision="14bf0ef",
            task_selection_mode="subset",
            selected_task_ids=["airline-1", "airline-2"],
        )
        env_id = locked["environment_id"]
        env_job = HostedHarnessJob.no_workspace_objects.get(id=env_id)
        rows = list(
            HostedHarnessScenario.no_workspace_objects.filter(job=env_job).order_by(
                "scenario_key"
            )
        )
        keys = [row.scenario_key for row in rows]
        assert len(keys) == 2
        assert all(row.archived_at is None for row in rows)

        with pytest.raises(HostedHarnessError) as exc_bulk:
            archive_scenarios(env_job, keys, reason="bulk archive test", user=user)
        assert exc_bulk.value.status_code == 409
        assert exc_bulk.value.code == "benchmark_release_immutable"

        resp = auth_client.post(
            f"{ENVIRONMENTS_URL}{env_id}/scenarios/archive/",
            {"scenario_keys": keys, "reason": "bulk archive test"},
            format="json",
        )
        assert resp.status_code == 409, resp.content
        assert resp.json().get("error") == "benchmark_release_immutable"

        for row in rows:
            row.refresh_from_db()
            assert row.archived_at is None

    def test_immutability_reserved_metadata_and_test_only_rl_gate(
        self, auth_client, user, dispatch_spy, tmp_path
    ):
        locked = _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="tau-bench-airline",
            upstream_revision="14bf0ef",
            task_selection_mode="subset",
            selected_task_ids=["airline-1", "airline-2"],
        )
        env_id = locked["environment_id"]
        env_job = HostedHarnessJob.no_workspace_objects.get(id=env_id)
        scenario = HostedHarnessScenario.no_workspace_objects.filter(
            job=env_job
        ).first()
        assert scenario is not None

        # Rename & delete refused
        assert (
            auth_client.patch(
                f"{ENVIRONMENTS_URL}{env_id}/", {"name": "Hacked"}, format="json"
            ).status_code
            == 409
        )
        assert auth_client.delete(f"{ENVIRONMENTS_URL}{env_id}/").status_code == 409

        # Scenario archive/restore refused
        with pytest.raises(HostedHarnessError) as exc_arch:
            archive_scenario(env_job, scenario.scenario_key, reason="test", user=user)
        assert exc_arch.value.code == "benchmark_release_immutable"
        with pytest.raises(HostedHarnessError) as exc_rest:
            restore_scenario(env_job, scenario.scenario_key, user=user)
        assert exc_rest.value.code == "benchmark_release_immutable"

        # Test-only RL gate refuses airline
        with pytest.raises(HostedHarnessError) as exc_rl:
            assert_benchmark_rl_allowed(env_job)
        assert exc_rl.value.status_code == 403
        assert exc_rl.value.code == "benchmark_test_only"

        # Reserved metadata keys blocked on public job creation serializer
        for reserved_key in (
            "benchmark_release",
            "benchmark_job",
            "benchmark_job_result",
        ):
            ser = HarnessJobCreateSerializer(
                data={
                    "source": {"kind": "provider", "visibility": "public"},
                    "agent": {
                        "connector": "vapi",
                        "mode": "connect_only",
                        "config": {},
                    },
                    "artifacts": {"level": "full"},
                    "metadata": {reserved_key: {"spoof": True}},
                }
            )
            assert not ser.is_valid()
            assert "metadata" in ser.errors

        # Upstream update notice appears for older revision (14bf0ef -> 59a200c) and deduplicates
        update = benchmark_upstream_update(env_job)
        assert update is not None
        assert update["upstream_revision"] == "59a200c"

        _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="tau-bench-airline",
            upstream_revision="59a200c",
            task_selection_mode="subset",
            selected_task_ids=["airline-1", "airline-2"],
            supersedes_environment_id=env_id,
        )
        assert env_job.id in superseded_latest_environment_ids([env_job])
        assert benchmark_upstream_update(env_job) is None


# =============================================================================================
# 6. Authenticated E2B benchmark_verdict ingestion vs untrusted SDK & official score math
# =============================================================================================


class TestBenchmarkVerdictIngestionAndOfficialScores:
    def _make_receipt_body(
        self,
        *,
        job: HostedHarnessJob,
        attempt: HostedHarnessAttempt,
        scenario_id: uuid.UUID,
        scenario_key: str,
        status_value: str = "completed",
        benchmark_verdict: dict[str, Any] | None = None,
        benchmark_artifacts: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "schema_version": "futureagi.harness-result.v1",
            "job_id": str(job.id),
            "attempt_id": str(attempt.id),
            "attempt_number": 1,
            "scenario_key": scenario_key,
            "scenario_id": str(scenario_id),
            "scenario_attempt": 1,
            "world_index": 0,
            "status": status_value,
            "sub_goals": [],
            "evaluations": [],
            "call": {
                "started_at": timezone.now().isoformat(),
                "ended_at": (timezone.now() + timedelta(seconds=5)).isoformat(),
                "duration_ms": 5000,
                "turns": 3,
            },
            "failure": None,
            "digest": "sha256:" + "0" * 64,
        }
        if benchmark_verdict is not None:
            body["benchmark_verdict"] = benchmark_verdict
        if benchmark_artifacts is not None:
            body["benchmark_artifacts"] = benchmark_artifacts
        return body

    def test_verdict_serializer_strictness_and_authenticated_receipt_ingestion(
        self, auth_client, dispatch_spy, tmp_path
    ):
        # Reject unknown fields in benchmark_verdict
        bad_verdict = HarnessBenchmarkVerdictSerializer(
            data={
                "grader_kind": "tau_bench_db_hash",
                "passed": True,
                "injected_ground_truth": "nope",
            }
        )
        assert not bad_verdict.is_valid()
        assert "injected_ground_truth" in bad_verdict.errors

        # Reject unknown fields in benchmark_artifacts
        bad_artifacts = HarnessBenchmarkTrialArtifactsSerializer(
            data={"expected_db_hash": "deadbeef"}
        )
        assert not bad_artifacts.is_valid()

        locked = _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="tau-bench-retail",
            task_selection_mode="subset",
            selected_task_ids=["retail-1"],
            repeats=4,
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])
        run_job, _ = create_selected_harness_run(
            env_job,
            scenario_keys=["retail-1"],
            trials=4,
            idempotency_key=f"verdict-run-{uuid.uuid4()}",
        )
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=run_job,
            attempt_number=1,
            state=HostedHarnessAttempt.State.RUNNING,
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        allocation = (
            HostedHarnessExecution.no_workspace_objects.filter(job=run_job)
            .select_related("source_scenario", "call_execution")
            .first()
        )
        assert allocation is not None and allocation.call_execution is not None
        scenario_row = allocation.source_scenario
        call = allocation.call_execution

        valid_verdict = {
            "schema_version": BENCHMARK_VERDICT_SCHEMA,
            "grader_kind": "tau_bench_db_hash",
            "benchmark_id": "tau-bench-retail",
            "upstream_revision": locked["upstream_revision"],
            "task_id": "retail-1",
            "passed": False,
            "reward": 0.0,
            "timed_out": False,
            "errored": False,
            "grading_status": "graded",
            "reason": "final DB hash mismatch",
        }
        body = self._make_receipt_body(
            job=run_job,
            attempt=attempt,
            scenario_id=scenario_row.scenario_id,
            scenario_key=allocation.execution_key,
            status_value="pending_grading",
            benchmark_verdict=valid_verdict,
        )
        receipt_ser = HarnessResultReceiptSerializer(data=body)
        assert receipt_ser.is_valid(), receipt_ser.errors

        _apply_receipt_to_call(allocation, body)
        call.refresh_from_db()
        stored = call.call_metadata["benchmark_grader"]
        assert stored["passed"] is False
        assert stored["errored"] is False
        assert stored["grader_kind"] == "tau_bench_db_hash"
        assert call.call_metadata["harness_outcome_status"] == "failed"

        # Receipt stays immutable after ingestion so its digest remains valid;
        # authoritative benchmark grading outcome lives on call_metadata.
        receipt = HostedHarnessReceipt.no_workspace_objects.create(
            job=run_job,
            attempt=attempt,
            execution=allocation,
            scenario=scenario_row,
            attempt_number=1,
            status="pending_grading",
            digest=canonical_digest(body),
            body=body,
        )
        receipt.refresh_from_db()
        assert receipt.status == "pending_grading"
        assert receipt.digest == canonical_digest(receipt.body)

        # Ungraded infrastructure/rubric faults stay "ungraded" (never masked as agent "errored")
        assert (
            _authoritative_benchmark_status(
                {"passed": False, "errored": False, "grading_status": "ungraded"}
            )
            == "ungraded"
        )
        assert (
            _authoritative_benchmark_status(
                {"passed": False, "errored": True, "grading_status": "ungraded"}
            )
            == "errored"
        )

    def test_mismatched_verdict_nl_ungraded_and_missing_verdict_fail_closed(
        self, auth_client, dispatch_spy, tmp_path
    ):
        locked = _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="tau-bench-retail",
            task_selection_mode="subset",
            selected_task_ids=["retail-1"],
            repeats=4,
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])
        # Validate tau2_dual_control verdict handling via locked benchmark metadata
        tau2_spec = get_benchmark_spec("tau2-bench")
        env_job.payload["metadata"]["benchmark_release"] = {
            **env_job.payload["metadata"]["benchmark_release"],
            "benchmark_id": tau2_spec.id,
            "benchmark_name": tau2_spec.name,
            "grader_kind": tau2_spec.grader_kind,
            "grader_label": tau2_spec.grader_label,
            "upstream_revision": tau2_spec.default_revision,
        }
        env_job.save(update_fields=["payload"])

        class _StubCall:
            def __init__(self):
                self.pk = None
                self.call_metadata: dict[str, Any] = {}

        # 1. Wrong grader_kind fails closed
        c1 = _StubCall()
        v1 = record_hosted_benchmark_verdict(
            env_job,
            c1,
            verdict={
                "grader_kind": "tau_bench_db_hash",
                "benchmark_id": "tau2-bench",
                "upstream_revision": tau2_spec.default_revision,
                "passed": True,
            },
            trusted_runner_receipt=True,
            save=False,
        )
        assert v1 is not None
        assert v1["passed"] is False
        assert v1["errored"] is False
        assert v1["grading_status"] == "ungraded"

        # 2. nl_assertions_ungraded=True forces passed=False and grading_status="ungraded"
        c2 = _StubCall()
        v2 = record_hosted_benchmark_verdict(
            env_job,
            c2,
            verdict={
                "grader_kind": "tau2_dual_control",
                "benchmark_id": "tau2-bench",
                "upstream_revision": tau2_spec.default_revision,
                "passed": True,
                "nl_assertions_ungraded": True,
            },
            trusted_runner_receipt=True,
            save=False,
        )
        assert v2 is not None
        assert v2["passed"] is False
        assert v2["grading_status"] == "ungraded"
        assert v2["nl_assertions_ungraded"] is True

        # 3. Missing verdict on tau2_dual_control fails closed as ungraded (NOT fake 0.0)
        c3 = _StubCall()
        v3 = record_hosted_benchmark_verdict(
            env_job,
            c3,
            verdict=None,
            artifacts={"final_db_hash": "a" * 64, "tool_calls": []},
            trusted_runner_receipt=True,
            save=False,
        )
        assert v3 is not None
        assert v3["passed"] is False
        assert v3["errored"] is False
        assert v3["grading_status"] == "ungraded"
        assert v3["reason"] == TRUSTED_VERDICT_REQUIRED_REASON

        # Missing verdict yields score=None, grading_status="ungraded", ungraded_trials=1
        ungraded_score = compute_run_official_benchmark_score(
            env_job,
            None,
            [{"scenario_key": "telecom-1", "benchmark_grader": v3}],
            selected_keys=["telecom-1"],
            repeats=1,
        )
        assert ungraded_score is not None
        assert ungraded_score["score"] is None
        assert ungraded_score["grading_status"] == "ungraded"
        assert ungraded_score["ungraded_trials"] == 1
        assert ungraded_score["errored_trials"] == 0

        # Real ALK errored=True verdict counts as failed (score=0.0, errored_trials=1)
        c_alk_err = _StubCall()
        v_alk_err = record_hosted_benchmark_verdict(
            env_job,
            c_alk_err,
            verdict={
                "grader_kind": "tau2_dual_control",
                "benchmark_id": "tau2-bench",
                "upstream_revision": tau2_spec.default_revision,
                "passed": False,
                "errored": True,
                "reason": "agent crashed mid-trial",
            },
            trusted_runner_receipt=True,
            save=False,
        )
        assert v_alk_err is not None
        assert v_alk_err["errored"] is True
        errored_score = compute_run_official_benchmark_score(
            env_job,
            None,
            [{"scenario_key": "telecom-1", "benchmark_grader": v_alk_err}],
            selected_keys=["telecom-1"],
            repeats=1,
        )
        assert errored_score is not None
        assert errored_score["score"] == 0.0
        assert errored_score["errored_trials"] == 1

        # 4. Untrusted caller verdict is NEVER trusted (ignored -> fails closed as ungraded)
        c4 = _StubCall()
        v4 = grade_benchmark_trial(
            env_job,
            c4,
            verdict={
                "grader_kind": "tau2_dual_control",
                "benchmark_id": "tau2-bench",
                "upstream_revision": tau2_spec.default_revision,
                "passed": True,
            },
            trusted_runner_receipt=False,
            save=False,
        )
        assert v4 is not None
        assert v4["passed"] is False
        assert v4["errored"] is False
        assert v4["grading_status"] == "ungraded"
        assert v4["reason"] == TRUSTED_VERDICT_REQUIRED_REASON

        # 5. Untrusted SDK ingestion strips both benchmark_grader and benchmark_verdict
        assert "benchmark_grader" in alk_simulate_ingestion._RESERVED_CALL_METADATA_KEYS
        assert (
            "benchmark_verdict" in alk_simulate_ingestion._RESERVED_CALL_METADATA_KEYS
        )

    def test_platform_never_grades_terminal_bench_artifacts_in_process(
        self, auth_client, dispatch_spy, tmp_path
    ):
        locked = _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="tau-bench-airline",
            task_selection_mode="subset",
            selected_task_ids=["airline-1"],
            repeats=1,
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])
        tbench_spec = get_benchmark_spec("terminal-bench")
        env_job.payload["metadata"]["benchmark_release"] = {
            **env_job.payload["metadata"]["benchmark_release"],
            "benchmark_id": tbench_spec.id,
            "benchmark_name": tbench_spec.name,
            "grader_kind": tbench_spec.grader_kind,
            "grader_label": tbench_spec.grader_label,
            "upstream_revision": tbench_spec.default_revision,
        }
        env_job.save(update_fields=["payload"])

        class _StubCall:
            def __init__(self):
                self.pk = None
                self.call_metadata: dict[str, Any] = {}

        # Raw artifacts without an authenticated E2B benchmark_verdict fail closed
        c_raw = _StubCall()
        v_raw = record_hosted_benchmark_verdict(
            env_job,
            c_raw,
            artifacts={
                "pytest_exit_code": 0,
                "failed_tests": [],
                "duration_seconds": 12.5,
            },
            trusted_runner_receipt=True,
            save=False,
        )
        assert v_raw is not None
        assert v_raw["passed"] is False
        assert v_raw["errored"] is False
        assert v_raw["grading_status"] == "ungraded"
        assert v_raw["reason"] == TRUSTED_VERDICT_REQUIRED_REASON

        # Authenticated E2B verdict is validated and persisted
        c_verdict = _StubCall()
        v_ok = record_hosted_benchmark_verdict(
            env_job,
            c_verdict,
            verdict={
                "schema_version": BENCHMARK_VERDICT_SCHEMA,
                "grader_kind": tbench_spec.grader_kind,
                "benchmark_id": tbench_spec.id,
                "upstream_revision": tbench_spec.default_revision,
                "passed": True,
                "reward": 1.0,
                "reason": "container verification tests passed",
            },
            trusted_runner_receipt=True,
            save=False,
        )
        assert v_ok is not None
        assert v_ok["passed"] is True
        assert v_ok["grading_status"] == "graded"

    def test_official_pass_k_math_excludes_ungraded_and_counts_errored_as_failed(
        self, auth_client, dispatch_spy, tmp_path
    ):
        locked = _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="tau-bench-retail",
            task_selection_mode="subset",
            selected_task_ids=["retail-1", "retail-2"],
            repeats=2,
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])
        # Errored trial even with grading_status="ungraded" counts as False in denominator
        # (NEVER dropped so crashes cannot inflate pass^k); non-errored NL-ungraded stays ungraded.
        rows = [
            # retail-1: 2 passed -> C(2,2)/C(2,2) = 1.0
            {
                "scenario_key": "retail-1",
                "benchmark_grader": {
                    "grader_kind": "tau_bench_db_hash",
                    "passed": True,
                    "errored": False,
                },
            },
            {
                "scenario_key": "retail-1",
                "benchmark_grader": {
                    "grader_kind": "tau_bench_db_hash",
                    "passed": True,
                    "errored": False,
                },
            },
            # retail-2: 1 passed + 1 errored with grading_status="ungraded" -> C(1,2)/C(2,2) = 0.0
            {
                "scenario_key": "retail-2",
                "benchmark_grader": {
                    "grader_kind": "tau_bench_db_hash",
                    "passed": True,
                    "errored": False,
                },
            },
            {
                "scenario_key": "retail-2",
                "benchmark_grader": {
                    "grader_kind": "tau_bench_db_hash",
                    "passed": False,
                    "errored": True,
                    "grading_status": "ungraded",
                },
            },
            # non-errored ungraded NL rubric trial stays excluded in ungraded_trials
            {
                "scenario_key": "retail-2",
                "benchmark_grader": {
                    "grader_kind": "tau_bench_db_hash",
                    "passed": False,
                    "errored": False,
                    "nl_assertions_ungraded": True,
                    "grading_status": "ungraded",
                },
            },
        ]
        score = compute_run_official_benchmark_score(
            env_job, None, rows, selected_keys=["retail-1", "retail-2"], repeats=2
        )
        assert score is not None
        assert math.isclose(score["score"], 0.5, rel_tol=1e-6)
        assert score["passed"] == 1
        assert score["total"] == 2
        assert score["graded_tasks"] == 2
        assert score["excluded_tasks"] == 0
        assert score["errored_trials"] == 1
        assert score["ungraded_trials"] == 1
        assert score["grading_status"] == "partial"
        assert "—" not in score["note"]
        assert "Not comparable to official leaderboard scores." in score["note"]
        assert "user simulator" not in score["note"]

        # When any task has fewer than k graded trials, withhold score instead of inflating
        partial_rows = rows[:2]  # only retail-1 has 2 graded trials; retail-2 has 0
        withheld = compute_run_official_benchmark_score(
            env_job,
            None,
            partial_rows,
            selected_keys=["retail-1", "retail-2"],
            repeats=2,
        )
        assert withheld is not None
        assert withheld["score"] is None
        assert withheld["grading_status"] == "partial"
        assert withheld["graded_tasks"] == 1
        assert withheld["excluded_tasks"] == 1
        assert withheld["total"] == 2


# =============================================================================================
# 6b. Round-1 Code Review Regression Tests (P1-1..P1-8, P2-1..P2-5, P2-7)
# =============================================================================================


class TestRound1ReviewRegressions:
    def test_alk_failure_result_without_upstream_revision_preserves_real_error_code(
        self, auth_client, dispatch_spy, tmp_path
    ):
        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-retail",
                "task_selection_mode": "subset",
                "selected_task_ids": ["retail-1"],
            },
            format="json",
        ).json()
        import_id = created["id"]
        p_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        ).json()
        p_job = HostedHarnessJob.no_workspace_objects.get(id=p_resp["parity_job_id"])

        # ALK's BenchmarkEntrypointError envelope omits upstream_revision on failure
        out_dir = tmp_path / "alk-err"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "result.json").write_text(
            json.dumps(
                {
                    "schema_version": BENCHMARK_JOB_RESULT_SCHEMA,
                    "status": "failed",
                    "action": "parity",
                    "benchmark_id": "tau-bench-retail",
                    "failure": {
                        "code": "upstream_source_changed",
                        "message": "Upstream checkout digest drifted.",
                    },
                }
            ),
            encoding="utf-8",
        )
        settled = complete_benchmark_job(p_job, out_dir)
        assert settled.state == HostedHarnessJob.State.FAILED
        assert settled.failure["code"] == "upstream_source_changed"
        imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
        assert imp.status == BenchmarkImportStatus.PARITY_FAILED
        assert imp.job_failure["code"] == "upstream_source_changed"

    def test_golden_alk_seal_stores_scenario_tests_as_str_and_normalized_tools(
        self, auth_client, dispatch_spy, tmp_path
    ):
        from simulate.models import HarnessEnvironmentRelease

        locked = _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="tau-bench-retail",
            task_selection_mode="subset",
            selected_task_ids=["retail-1"],
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])
        scenario = HostedHarnessScenario.no_workspace_objects.get(
            job=env_job, scenario_key="retail-1"
        )
        assert isinstance(scenario.tests, str)
        assert scenario.tests == "Verify τ-bench DB-hash grader for retail-1"
        assert scenario.instruction == "Solve retail-1 strictly per policy."

        env_release = HarnessEnvironmentRelease.no_workspace_objects.get(
            id=locked["locked_environment_release_id"]
        )
        assert isinstance(env_release.tools, list)
        assert env_release.tools[0]["name"] == "lookup_order"

    def test_seal_savepoint_rolls_back_partial_db_writes_and_allows_retry(
        self, auth_client, dispatch_spy, tmp_path, monkeypatch
    ):
        from simulate.models import AgentDefinition
        from simulate.services import public_benchmarks

        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-airline",
                "task_selection_mode": "subset",
                "selected_task_ids": ["airline-1"],
            },
            format="json",
        ).json()
        import_id = created["id"]
        p_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        ).json()
        p_job = HostedHarnessJob.no_workspace_objects.get(id=p_resp["parity_job_id"])
        imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
        complete_benchmark_job(
            p_job, _write_parity_result(tmp_path / "sp-parity", benchmark_import=imp)
        )

        l1_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
        ).json()
        l1_job = HostedHarnessJob.no_workspace_objects.get(id=l1_resp["lock_job_id"])
        imp.refresh_from_db()
        seal_dir = _write_seal_result(tmp_path / "sp-seal", benchmark_import=imp)

        agents_before = AgentDefinition.no_workspace_objects.count()
        orig_finalize = public_benchmarks.finalize_locked_benchmark_import

        def _fail_halfway(*args, **kwargs):
            # Simulate failure AFTER creating AgentDefinition inside finalize
            orig_provision = public_benchmarks.provision_alk_sim_run_test
            monkeypatch.setattr(
                public_benchmarks,
                "provision_alk_sim_run_test",
                lambda *_a, **_kw: (_ for _ in ()).throw(
                    alk_simulate_ingestion.ALKSimulateIngestionError("provision boom")
                ),
            )
            try:
                return orig_finalize(*args, **kwargs)
            finally:
                monkeypatch.setattr(
                    public_benchmarks, "provision_alk_sim_run_test", orig_provision
                )

        monkeypatch.setattr(
            public_benchmarks, "finalize_locked_benchmark_import", _fail_halfway
        )
        settled_fail = complete_benchmark_job(l1_job, seal_dir)
        assert settled_fail.state == HostedHarnessJob.State.FAILED
        assert settled_fail.failure["code"] == "benchmark_provision_failed"
        # Savepoint rolled back the orphaned AgentDefinition completely
        assert AgentDefinition.no_workspace_objects.count() == agents_before

        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.PARITY_PASSED
        assert imp.environment_job_id is None

        # Retry succeeds cleanly
        monkeypatch.setattr(
            public_benchmarks, "finalize_locked_benchmark_import", orig_finalize
        )
        l2_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
        ).json()
        l2_job = HostedHarnessJob.no_workspace_objects.get(id=l2_resp["lock_job_id"])
        settled_ok = complete_benchmark_job(l2_job, seal_dir)
        assert settled_ok.state == HostedHarnessJob.State.COMPLETED
        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.LOCKED

    def test_prefix_sha_revision_matching_and_details_ground_truth_redaction(
        self, auth_client, dispatch_spy, tmp_path
    ):
        locked = _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="tau-bench-retail",
            upstream_revision="59a200c",
            task_selection_mode="subset",
            selected_task_ids=["retail-1"],
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])
        tau2_spec = get_benchmark_spec("tau2-bench")
        pinning = tau2_spec.non_deterministic_pinning or {}
        judge_model_id = str(pinning["judge_model_id"])
        judge_prompt_digest = str(pinning["judge_prompt_digest"])
        env_job.payload["metadata"]["benchmark_release"] = {
            **env_job.payload["metadata"]["benchmark_release"],
            "benchmark_id": tau2_spec.id,
            "benchmark_name": tau2_spec.name,
            "grader_kind": tau2_spec.grader_kind,
            "grader_label": tau2_spec.grader_label,
            "upstream_revision": "c339866",
        }
        env_job.save(update_fields=["payload"])

        class _StubCall:
            def __init__(self):
                self.pk = None
                self.call_metadata: dict[str, Any] = {}

        # Full 40-char SHA matching 7-char pinned prefix passes & sensitive keys stripped
        c_full = _StubCall()
        verdict_input = {
            "schema_version": BENCHMARK_VERDICT_SCHEMA,
            "grader_kind": "tau2_dual_control",
            "benchmark_id": "tau2-bench",
            "upstream_revision": "c339866a1b2c3d4e5f678901234567890abcdef1",
            "passed": True,
            "judge_model_id": judge_model_id,
            "judge_prompt_digest": judge_prompt_digest,
            "details": {
                "checked_count": 3,
                "nested_list": [
                    {"ok": True, "gold_actions": ["secret-nested-action"]},
                ],
                "output_checks": ["secret-expected-output"],
                "missing_actions": ["secret-gold-action"],
                "failed_assertions": ["secret-nl-rubric"],
                "env_assertion_checks": [{"secret": True}],
            },
        }
        v_ser = HarnessBenchmarkVerdictSerializer(data=verdict_input)
        assert v_ser.is_valid(), v_ser.errors

        v_full = record_hosted_benchmark_verdict(
            env_job,
            c_full,
            verdict=verdict_input,
            trusted_runner_receipt=True,
            save=False,
        )
        assert v_full is not None
        assert v_full["passed"] is True
        assert v_full["judge_model_id"] == judge_model_id
        assert v_full["judge_prompt_digest"] == judge_prompt_digest
        assert v_full["details"] == {"checked_count": 3, "nested_list": [{"ok": True}]}

        # "local-checkout" and omitted identity fields never match pinned revision
        c_local = _StubCall()
        v_local = record_hosted_benchmark_verdict(
            env_job,
            c_local,
            verdict={
                "grader_kind": "tau2_dual_control",
                "benchmark_id": "tau2-bench",
                "upstream_revision": "local-checkout",
                "passed": True,
            },
            trusted_runner_receipt=True,
            save=False,
        )
        assert v_local is not None
        assert v_local["passed"] is False
        assert v_local["errored"] is False
        assert v_local["grading_status"] == "ungraded"

        c_missing_id = _StubCall()
        v_missing_id = record_hosted_benchmark_verdict(
            env_job,
            c_missing_id,
            verdict={
                "grader_kind": "tau2_dual_control",
                "passed": True,
            },
            trusted_runner_receipt=True,
            save=False,
        )
        assert v_missing_id is not None
        assert v_missing_id["passed"] is False
        assert v_missing_id["errored"] is False
        assert v_missing_id["grading_status"] == "ungraded"

        # env_assertion_checks rejected on HarnessBenchmarkTrialArtifactsSerializer
        bad_art = HarnessBenchmarkTrialArtifactsSerializer(
            data={"env_assertion_checks": [{"fn": "check"}]}
        )
        assert not bad_art.is_valid()
        assert "env_assertion_checks" in bad_art.errors

    def test_untrusted_sdk_refuses_benchmark_pass_and_strips_hosted_receipt(
        self, auth_client, dispatch_spy, tmp_path
    ):
        locked = _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="tau-bench-airline",
            task_selection_mode="subset",
            selected_task_ids=["airline-1"],
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])

        class _StubCall:
            def __init__(self):
                self.pk = None
                self.call_metadata: dict[str, Any] = {}

        c_untrusted = _StubCall()
        v_untrusted = grade_benchmark_trial(
            env_job,
            c_untrusted,
            artifacts={"pytest_exit_code": 0, "failed_tests": []},
            trusted_runner_receipt=False,
            save=False,
        )
        assert v_untrusted is not None
        assert v_untrusted["passed"] is False
        assert v_untrusted["errored"] is False
        assert v_untrusted["grading_status"] == "ungraded"
        assert (
            "hosted_harness_receipt"
            in alk_simulate_ingestion._RESERVED_CALL_METADATA_KEYS
        )

    def test_stale_parity_job_does_not_clobber_newer_import_state(
        self, auth_client, dispatch_spy, tmp_path
    ):
        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-airline",
                "task_selection_mode": "subset",
                "selected_task_ids": ["airline-1"],
            },
            format="json",
        ).json()
        import_id = created["id"]
        p1_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        ).json()
        p1_job = HostedHarnessJob.no_workspace_objects.get(id=p1_resp["parity_job_id"])

        # Simulate p1 being superseded by a newer parity job p2 that already passed
        imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
        p2_job, _ = create_hosted_job(
            imp.organization,
            {**p1_job.payload, "run_id": str(uuid.uuid4())},
            idempotency_key=f"stale-p2-{uuid.uuid4()}",
            workspace=imp.workspace,
        )
        p2_job.state = HostedHarnessJob.State.COMPLETED
        p2_job.save(update_fields=["state"])
        imp.parity_job = p2_job
        imp.status = BenchmarkImportStatus.PARITY_PASSED
        imp.parity_matched = True
        imp.save(update_fields=["parity_job", "status", "parity_matched"])

        # Late completion of stale p1 with is_matched=False must NOT clobber imp
        stale_out = _write_parity_result(
            tmp_path / "stale-p1", benchmark_import=imp, is_matched=False
        )
        complete_benchmark_job(p1_job, stale_out)
        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.PARITY_PASSED
        assert imp.parity_matched is True
        assert imp.parity_job_id == p2_job.id

    def test_orphaned_queued_worker_past_grace_window_allows_retry(
        self, auth_client, dispatch_spy
    ):
        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-airline",
                "task_selection_mode": "subset",
                "selected_task_ids": ["airline-1"],
            },
            format="json",
        ).json()
        import_id = created["id"]
        p1 = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        )
        assert p1.status_code == 202
        p1_job_id = p1.json()["parity_job_id"]

        # Backdate created_at beyond the 5-minute orphaned-queued grace window
        HostedHarnessJob.no_workspace_objects.filter(id=p1_job_id).update(
            created_at=timezone.now() - timedelta(minutes=6),
            current_attempt_number=0,
            state=HostedHarnessJob.State.QUEUED,
        )

        # Retry succeeds with 202 instead of wedging permanently on 409
        p2 = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        )
        assert p2.status_code == 202, p2.content
        assert p2.json()["parity_job_id"] != p1_job_id

    def test_pinned_archives_env_json_and_seal_verification_mode_mismatch_refused(
        self, auth_client, dispatch_spy, tmp_path, monkeypatch, settings
    ):
        pinned_url = (
            "https://codeload.github.com/sierra-research/tau-bench/tar.gz/"
            + "59a200c"
            + "0" * 33
        )
        pinned_sha = "a" * 64
        settings.HARNESS_BENCHMARK_PINNED_ARCHIVES = None
        monkeypatch.setenv(
            "HARNESS_BENCHMARK_PINNED_ARCHIVES",
            json.dumps(
                {
                    "tau-bench-airline@59a200c": {
                        "url": pinned_url,
                        "sha256": pinned_sha,
                    }
                }
            ),
        )

        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-airline",
                "upstream_revision": "59a200c",
                "task_selection_mode": "subset",
                "selected_task_ids": ["airline-1"],
            },
            format="json",
        ).json()
        import_id = created["id"]

        p_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        )
        assert p_resp.status_code == 202, p_resp.content
        p_job = HostedHarnessJob.no_workspace_objects.get(
            id=p_resp.json()["parity_job_id"]
        )
        meta = benchmark_job_of(p_job)
        assert meta is not None
        assert meta["pinned_archive_url"] == pinned_url
        assert meta["expected_sha256"] == pinned_sha

        imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
        complete_benchmark_job(
            p_job, _write_parity_result(tmp_path / "p-live", benchmark_import=imp)
        )
        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.PARITY_PASSED
        assert (
            imp.parity_report["verification_mode"]
            == VERIFICATION_MODE_LIVE_WORLD_REPLAY
        )

        # Dispatch lock, then simulate E2B trying to seal with drifted verification_mode
        l_resp = auth_client.post(f"{IMPORTS_URL}{import_id}/lock/", {}, format="json")
        assert l_resp.status_code == 202, l_resp.content
        l_job = HostedHarnessJob.no_workspace_objects.get(
            id=l_resp.json()["lock_job_id"]
        )
        imp.refresh_from_db()
        # Mutate parity_report copy passed only to _write_seal_result so archive claims non-live mode
        imp.parity_report = {
            **imp.parity_report,
            "verification_mode": "pinned_reference_replay",
        }
        drifted_seal_dir = _write_seal_result(
            tmp_path / "seal-drifted-mode", benchmark_import=imp
        )
        settled = complete_benchmark_job(l_job, drifted_seal_dir)
        assert settled.state == HostedHarnessJob.State.FAILED
        assert settled.failure["code"] == "benchmark_seal_verification_mode_mismatch"
        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.PARITY_PASSED

    def test_missing_verdict_world_boot_fault_stays_ungraded_while_agent_error_counts(
        self, auth_client, dispatch_spy, tmp_path
    ):
        locked = _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="tau-bench-airline",
            task_selection_mode="subset",
            selected_task_ids=["airline-1"],
            repeats=1,
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])

        class _StubCall:
            def __init__(self):
                self.pk = None
                self.call_metadata: dict[str, Any] = {}

        # World-boot/sandbox fault with no trusted benchmark_verdict stays ungraded (errored=False)
        c_world_fault = _StubCall()
        v_fault = record_hosted_benchmark_verdict(
            env_job,
            c_world_fault,
            verdict=None,
            artifacts={"errored": True, "error_reason": "world server failed to boot"},
            trusted_runner_receipt=True,
            save=False,
        )
        assert v_fault is not None
        assert v_fault["passed"] is False
        assert v_fault["errored"] is False
        assert v_fault["grading_status"] == "ungraded"
        assert "world server failed to boot" in v_fault["reason"]

        fault_score = compute_run_official_benchmark_score(
            env_job,
            None,
            [{"scenario_key": "airline-1", "benchmark_grader": v_fault}],
            selected_keys=["airline-1"],
            repeats=1,
        )
        assert fault_score is not None
        assert fault_score["score"] is None
        assert fault_score["grading_status"] == "ungraded"
        assert fault_score["ungraded_trials"] == 1
        assert fault_score["errored_trials"] == 0

        # Explicit ALK benchmark_verdict for target_agent_failed counts as errored=True (0.0)
        c_agent_err = _StubCall()
        v_agent_err = record_hosted_benchmark_verdict(
            env_job,
            c_agent_err,
            verdict={
                "grader_kind": "tau_bench_db_hash",
                "benchmark_id": "tau-bench-airline",
                "upstream_revision": locked["upstream_revision"],
                "passed": False,
                "errored": True,
                "reason": "target_agent_failed",
            },
            trusted_runner_receipt=True,
            save=False,
        )
        assert v_agent_err is not None
        assert v_agent_err["errored"] is True
        agent_err_score = compute_run_official_benchmark_score(
            env_job,
            None,
            [{"scenario_key": "airline-1", "benchmark_grader": v_agent_err}],
            selected_keys=["airline-1"],
            repeats=1,
        )
        assert agent_err_score is not None
        assert agent_err_score["score"] == 0.0
        assert agent_err_score["errored_trials"] == 1

    def test_locked_benchmark_has_canonical_retry_and_scoped_piece_files_fallback(
        self, auth_client, organization, workspace, tmp_path, dispatch_spy
    ):
        """P2-B & P2-C: locked benchmark includes retryable_domains and piece_files only returns {} for benchmarks."""
        from simulate.services.harness_versioning.draft_pieces import piece_files

        locked = _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="tau-bench-airline",
            task_selection_mode="subset",
            subset_size=4,
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])

        # P2-B: canonical retry config includes retryable_domains
        retry_cfg = env_job.payload["retry"]
        assert "retryable_domains" in retry_cfg
        assert "infrastructure" in retry_cfg["retryable_domains"]

        # P2-C: immutable locked public benchmark returns {} when archive_object_key is empty
        class _EmptyVersion:
            archive_object_key = ""

        assert piece_files(env_job, "environment", _EmptyVersion()) == {}

        # Non-benchmark environment with no authoring key & empty version archive fails loudly
        non_bench_job = HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            run_id=uuid.uuid4(),
            name="Non-benchmark prebuilt copy",
            idempotency_key=f"non-bench-{uuid.uuid4().hex[:8]}",
            request_digest="sha256:" + "0" * 64,
            schema_version="2026-04-01",
            payload={"source": {"kind": "provider"}, "metadata": {}},
            state=HostedHarnessJob.State.COMPLETED,
            seed=1,
            scenario_count=1,
            artifact_level="summary",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
        )
        # Non-benchmark environment with no version yet still preserves origin/dev `{}` behavior
        assert piece_files(non_bench_job, "environment", None) == {}
        # Non-benchmark environment with a version whose archive_object_key is empty fails loudly
        with pytest.raises(HostedHarnessError) as exc_info:
            piece_files(non_bench_job, "environment", _EmptyVersion())
        assert exc_info.value.code == "version_archive_missing"


# =============================================================================================
# 7. Tenancy & RBAC
# =============================================================================================


class TestTenancyAndRBAC:
    def test_org_workspace_isolation_and_viewer_denied(
        self, auth_client, organization, workspace, dispatch_spy
    ):
        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-airline",
                "task_selection_mode": "subset",
                "subset_size": 5,
            },
            format="json",
        )
        assert created.status_code == 201
        import_id = created.json()["id"]

        # Different org cannot see or act on import
        other_org = Organization.objects.create(name="Isolated Benchmark Org")
        other_user = User.objects.create_user(
            email="bench-other@example.com",
            password="pw",
            organization=other_org,
        )
        Workspace.objects.create(
            name="Other WS",
            organization=other_org,
            is_default=True,
            created_by=other_user,
        )
        other_client = APIClient()
        other_client.force_authenticate(user=other_user)
        assert other_client.get(f"{IMPORTS_URL}{import_id}/").status_code == 404
        assert (
            other_client.post(
                f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
            ).status_code
            == 404
        )

        # Viewer denied on mutations
        viewer = _viewer_client(organization, workspace)
        assert (
            viewer.post(
                IMPORTS_URL, {"benchmark_id": "tau-bench-airline"}, format="json"
            ).status_code
            == 403
        )
        assert (
            viewer.post(
                f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
            ).status_code
            == 403
        )
        assert (
            viewer.post(
                f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
            ).status_code
            == 403
        )


# =============================================================================================
# 8. Multi-archetype self-contained benchmark suite (all 22 catalog entries & 12 grader kinds)
# =============================================================================================


class TestMultiArchetypeBenchmarkSuite:
    EXPECTED_CATALOG_SPECS: dict[str, tuple[str, str, str | None, str]] = {
        "tau-bench-retail": (
            "customer_service",
            "stateful_tool_world",
            WORLD_RUNTIME_TAU_BENCH,
            "tau_bench_db_hash",
        ),
        "tau-bench-airline": (
            "customer_service",
            "stateful_tool_world",
            WORLD_RUNTIME_TAU_BENCH,
            "tau_bench_db_hash",
        ),
        "tau2-bench": (
            "customer_service",
            "stateful_tool_world",
            WORLD_RUNTIME_TAU2_BENCH,
            "tau2_dual_control",
        ),
        "terminal-bench": (
            "terminal_cli",
            "legacy_fixture",
            None,
            "terminal_bench_container_tests",
        ),
        "tau2-bench-retail": (
            "customer_service",
            "stateful_tool_world",
            WORLD_RUNTIME_TAU2_BENCH,
            "tau2_dual_control",
        ),
        "tau2-bench-airline": (
            "customer_service",
            "stateful_tool_world",
            WORLD_RUNTIME_TAU2_BENCH,
            "tau2_dual_control",
        ),
        "tau2-bench-banking-knowledge": (
            "customer_service",
            "stateful_tool_world",
            WORLD_RUNTIME_TAU2_BENCH,
            "tau2_dual_control",
        ),
        "bfcl-v3-simple": (
            "function_calling",
            "function_calling",
            WORLD_RUNTIME_FUNCTION_CALLING,
            "bfcl_ast",
        ),
        "bfcl-v3-multiple": (
            "function_calling",
            "function_calling",
            WORLD_RUNTIME_FUNCTION_CALLING,
            "bfcl_ast",
        ),
        "bfcl-v3-parallel": (
            "function_calling",
            "function_calling",
            WORLD_RUNTIME_FUNCTION_CALLING,
            "bfcl_ast",
        ),
        "bfcl-v3-multi-turn": (
            "function_calling",
            "function_calling",
            WORLD_RUNTIME_FUNCTION_CALLING,
            "bfcl_multi_turn_state",
        ),
        "toolbench-g1-g3": (
            "function_calling",
            "function_calling",
            WORLD_RUNTIME_FUNCTION_CALLING,
            "toolbench_exec",
        ),
        "reasoning-core-symbolic": (
            "reasoning_math",
            "verifiable_reasoning",
            WORLD_RUNTIME_VERIFIABLE_REASONING,
            "symbolic_verifier",
        ),
        "gsm8k": (
            "reasoning_math",
            "verifiable_reasoning",
            WORLD_RUNTIME_VERIFIABLE_REASONING,
            "numeric_exact",
        ),
        "math-500": (
            "reasoning_math",
            "verifiable_reasoning",
            WORLD_RUNTIME_VERIFIABLE_REASONING,
            "math_symbolic",
        ),
        "humaneval-plus": (
            "coding_swe",
            "verifiable_reasoning",
            WORLD_RUNTIME_VERIFIABLE_REASONING,
            "code_sandbox_tests",
        ),
        "mbpp-plus": (
            "coding_swe",
            "verifiable_reasoning",
            WORLD_RUNTIME_VERIFIABLE_REASONING,
            "code_sandbox_tests",
        ),
        "terminal-bench-2": (
            "terminal_cli",
            "container_shell",
            WORLD_RUNTIME_CONTAINER_SHELL,
            "terminal_bench_container_tests",
        ),
        "endless-terminals": (
            "terminal_cli",
            "container_shell",
            WORLD_RUNTIME_CONTAINER_SHELL,
            "terminal_bench_container_tests",
        ),
        "ctf-security-bench": (
            "terminal_cli",
            "container_shell",
            WORLD_RUNTIME_CONTAINER_SHELL,
            "ctf_flag_verifier",
        ),
        "swe-bench-verified": (
            "coding_swe",
            "repo_patch_swe",
            WORLD_RUNTIME_SWE_REPO_PATCH,
            "swe_repo_patch_tests",
        ),
        "swe-rebench-v2": (
            "coding_swe",
            "repo_patch_swe",
            WORLD_RUNTIME_SWE_REPO_PATCH,
            "swe_repo_patch_tests",
        ),
    }

    def test_catalog_exposes_all_benchmarks_with_valid_schema_and_telecom_alias(
        self, auth_client
    ):
        resp = auth_client.get(BENCHMARKS_URL)
        assert resp.status_code == 200, resp.content
        results = resp.json()["results"]
        by_id = {row["id"]: row for row in results}

        assert len(by_id) >= 22
        assert set(self.EXPECTED_CATALOG_SPECS) <= set(by_id)

        for bench_id, (
            expected_category,
            expected_runner,
            expected_world,
            expected_grader,
        ) in self.EXPECTED_CATALOG_SPECS.items():
            row = by_id[bench_id]
            ser = HarnessBenchmarkCatalogEntrySerializer(data=row)
            assert ser.is_valid(), f"{bench_id}: {ser.errors}"
            assert row["category"] == expected_category
            assert row["runner_kind"] == expected_runner
            assert row["world_runtime"] == expected_world
            assert row["grader_kind"] == expected_grader
            assert row["grader_kind"] in KNOWN_BENCHMARK_GRADER_KINDS
            assert row["grader_kind"] in GRADER_KIND_LABELS
            assert row["grader_label"]
            assert row["license"] in ("MIT", "Apache-2.0")
            assert isinstance(row["default_splits"], dict)
            assert row["default_splits"]["test"] > 0
            assert row["determinism"] in ("deterministic", "pinned_nondeterministic")

        # Banking knowledge uses DB/ACTION criteria only -> fully deterministic
        banking = by_id["tau2-bench-banking-knowledge"]
        assert banking["determinism"] == "deterministic"
        assert banking["non_deterministic_pinning"] is None
        assert banking["test_only"] is True
        assert banking["rl_allowed"] is False

        # Train-split suites expose RL eligibility accurately
        for rl_id in (
            "tau2-bench-retail",
            "tau2-bench-airline",
            "toolbench-g1-g3",
            "reasoning-core-symbolic",
            "gsm8k",
            "endless-terminals",
            "swe-rebench-v2",
        ):
            assert by_id[rl_id]["test_only"] is False
            assert by_id[rl_id]["rl_allowed"] is True
            assert by_id[rl_id]["default_splits"]["train"] > 0

        # Alias tau2-bench-telecom resolves to canonical tau2-bench
        alias_spec = get_benchmark_spec("tau2-bench-telecom")
        assert alias_spec.id == "tau2-bench"
        assert alias_spec.world_runtime == WORLD_RUNTIME_TAU2_BENCH

    def test_bundled_suite_e2b_flow_passes_runner_kind_and_locks_cleanly(
        self, auth_client, dispatch_spy, tmp_path
    ):
        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "swe-bench-verified",
                "task_selection_mode": "subset",
                "selected_task_ids": ["swe-verified-1", "swe-verified-2"],
            },
            format="json",
        )
        assert created.status_code == 201, created.content
        imp_body = created.json()
        assert imp_body["category"] == "coding_swe"
        assert imp_body["runner_kind"] == "repo_patch_swe"
        assert imp_body["world_runtime"] == WORLD_RUNTIME_SWE_REPO_PATCH
        assert imp_body["source_mode"] == SOURCE_MODE_BUNDLED_SUITE
        import_id = imp_body["id"]

        p_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        )
        assert p_resp.status_code == 202, p_resp.content
        parity_job = HostedHarnessJob.no_workspace_objects.get(
            id=p_resp.json()["parity_job_id"]
        )
        job_meta = benchmark_job_of(parity_job)
        assert job_meta is not None
        assert job_meta["runner_kind"] == "repo_patch_swe"

        imp = HarnessBenchmarkImport.no_workspace_objects.get(id=import_id)
        complete_benchmark_job(
            parity_job,
            _write_parity_result(tmp_path / "swe-parity", benchmark_import=imp),
        )
        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.PARITY_PASSED
        assert imp.parity_report["verification_mode"] == VERIFICATION_MODE_BUNDLED_SUITE

        lock_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
        )
        assert lock_resp.status_code == 202, lock_resp.content
        lock_job = HostedHarnessJob.no_workspace_objects.get(
            id=lock_resp.json()["lock_job_id"]
        )
        assert benchmark_job_of(lock_job)["runner_kind"] == "repo_patch_swe"
        complete_benchmark_job(
            lock_job,
            _write_seal_result(tmp_path / "swe-seal", benchmark_import=imp),
        )
        imp.refresh_from_db()
        assert imp.status == BenchmarkImportStatus.LOCKED

    def test_verdict_validation_for_every_new_grader_kind_redacts_secrets_and_fails_closed(
        self, auth_client, dispatch_spy, tmp_path
    ):
        class _StubCall:
            def __init__(self):
                self.pk = None
                self.call_metadata: dict[str, Any] = {}

        grader_benchmark_pairs: list[tuple[str, str, str]] = [
            ("bfcl-v3-simple", "bfcl_ast", "bfcl-simple-1"),
            ("bfcl-v3-multi-turn", "bfcl_multi_turn_state", "bfcl-mt-1"),
            ("toolbench-g1-g3", "toolbench_exec", "toolbench-1"),
            ("reasoning-core-symbolic", "symbolic_verifier", "rc-symbolic-1"),
            ("gsm8k", "numeric_exact", "gsm8k-1"),
            ("math-500", "math_symbolic", "math500-1"),
            ("humaneval-plus", "code_sandbox_tests", "humaneval-1"),
            ("terminal-bench-2", "terminal_bench_container_tests", "tb2-1"),
            ("ctf-security-bench", "ctf_flag_verifier", "ctf-1"),
            ("swe-bench-verified", "swe_repo_patch_tests", "swe-verified-1"),
        ]

        # Lock one lightweight env job once to supply an authentic HostedHarnessJob anchor,
        # and exercise record_hosted_benchmark_verdict across every new grader_kind via meta.
        locked = _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="gsm8k",
            task_selection_mode="subset",
            selected_task_ids=["gsm8k-1"],
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])

        for bench_id, grader_kind, task_id in grader_benchmark_pairs:
            spec = get_benchmark_spec(bench_id)
            meta = {
                "benchmark_id": spec.id,
                "release_id": f"{spec.id}-test-rel",
                "upstream_revision": spec.default_revision,
                "grader_kind": grader_kind,
                "grader_label": spec.grader_label,
                "runtime_config": dict(spec.upstream_runtime_config),
            }

            verdict_payload: dict[str, Any] = {
                "schema_version": BENCHMARK_VERDICT_SCHEMA,
                "grader_kind": grader_kind,
                "benchmark_id": spec.id,
                "upstream_revision": spec.default_revision,
                "task_id": task_id,
                "passed": True,
                "reward": 1.0,
                "timed_out": False,
                "errored": False,
                "grading_status": "graded",
                "world_runtime": spec.world_runtime,
                "verification_mode": VERIFICATION_MODE_BUNDLED_SUITE,
                "reason": "verified in isolated E2B runner",
                "details": {
                    "tests_passed": 4,
                    "tests_total": 4,
                    "gold_patch": "diff --git a/secret.py b/secret.py",
                    "test_patch": "diff --git a/test_secret.py b/test_secret.py",
                    "expected_flag": "FLAG{super_secret}",
                    "expected_flag_sha256": "deadbeef" * 8,
                    "expected_answer": "42",
                    "expected_calls": [{"name": "secret_fn"}],
                    "expected_state": {"balance": 999},
                    "hidden_tests": ["assert secret() == 42"],
                    "verifier_script": "python3 verify.py",
                    "reference_solution": "return 42",
                },
            }
            if grader_kind == "swe_repo_patch_tests":
                verdict_payload["fail_to_pass_matched"] = True
                verdict_payload["pass_to_pass_matched"] = True

            ser = HarnessBenchmarkVerdictSerializer(data=verdict_payload)
            assert ser.is_valid(), f"{grader_kind}: {ser.errors}"

            # 1. Trusted E2B verdict passes and strips all held-out ground-truth keys
            c_ok = _StubCall()
            stored = record_hosted_benchmark_verdict(
                env_job,
                c_ok,
                verdict=verdict_payload,
                scenario_key=task_id,
                trusted_runner_receipt=True,
                meta=meta,
                spec=spec,
                save=False,
            )
            assert stored is not None
            assert stored["passed"] is True
            assert stored["errored"] is False
            assert stored["grading_status"] == "graded"
            assert stored["grader_kind"] == grader_kind
            assert stored["details"] == {"tests_passed": 4, "tests_total": 4}
            if grader_kind == "swe_repo_patch_tests":
                assert stored["fail_to_pass_matched"] is True
                assert stored["pass_to_pass_matched"] is True

            # 2. Mismatched grader_kind fails closed as ungraded (errored=False)
            c_mismatch = _StubCall()
            wrong_kind = (
                "tau_bench_db_hash"
                if grader_kind != "tau_bench_db_hash"
                else "bfcl_ast"
            )
            v_mismatch = record_hosted_benchmark_verdict(
                env_job,
                c_mismatch,
                verdict={**verdict_payload, "grader_kind": wrong_kind},
                scenario_key=task_id,
                trusted_runner_receipt=True,
                meta=meta,
                spec=spec,
                save=False,
            )
            assert v_mismatch is not None
            assert v_mismatch["passed"] is False
            assert v_mismatch["errored"] is False
            assert v_mismatch["grading_status"] == "ungraded"

            # 3. Untrusted receipt is NEVER accepted
            c_untrusted = _StubCall()
            v_untrusted = record_hosted_benchmark_verdict(
                env_job,
                c_untrusted,
                verdict=verdict_payload,
                scenario_key=task_id,
                trusted_runner_receipt=False,
                meta=meta,
                spec=spec,
                save=False,
            )
            assert v_untrusted is not None
            assert v_untrusted["passed"] is False
            assert v_untrusted["errored"] is False
            assert v_untrusted["grading_status"] == "ungraded"
            assert v_untrusted["reason"] == TRUSTED_VERDICT_REQUIRED_REASON

        # 4. Unknown expected grader_kind fails closed even if verdict echoes it
        c_unknown = _StubCall()
        v_unknown = record_hosted_benchmark_verdict(
            env_job,
            c_unknown,
            verdict={
                "schema_version": BENCHMARK_VERDICT_SCHEMA,
                "grader_kind": "unrecognized_custom_grader",
                "benchmark_id": "gsm8k",
                "upstream_revision": "v1.0.0",
                "passed": True,
            },
            trusted_runner_receipt=True,
            meta={
                "benchmark_id": "gsm8k",
                "release_id": "gsm8k-v1-0-0",
                "upstream_revision": "v1.0.0",
                "grader_kind": "unrecognized_custom_grader",
            },
            save=False,
        )
        assert v_unknown is not None
        assert v_unknown["passed"] is False
        assert v_unknown["errored"] is False
        assert v_unknown["grading_status"] == "ungraded"

    def test_verdict_contradictory_non_agent_fault_ungraded_and_redaction(
        self, auth_client, dispatch_spy, tmp_path
    ):
        from simulate.services.hosted_harness_ingestion import (
            _sanitize_receipt_for_storage,
        )

        class _StubCall:
            def __init__(self):
                self.pk = None
                self.call_metadata: dict[str, Any] = {}

        locked = _import_and_lock_via_e2b(
            auth_client,
            tmp_path,
            benchmark_id="gsm8k",
            task_selection_mode="subset",
            selected_task_ids=["gsm8k-1"],
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])
        meta = {
            "benchmark_id": "gsm8k",
            "release_id": "gsm8k-v1-0-0",
            "upstream_revision": "v1.0.0",
            "grader_kind": "numeric_exact",
            "runtime_config": {"max_turns": 4, "timeout_seconds": 60},
        }
        base_verdict = {
            "schema_version": BENCHMARK_VERDICT_SCHEMA,
            "grader_kind": "numeric_exact",
            "benchmark_id": "gsm8k",
            "upstream_revision": "v1.0.0",
            "task_id": "gsm8k-1",
        }

        # 1. Contradictory passed=True + errored=True fails closed as ungraded
        v_contra = record_hosted_benchmark_verdict(
            env_job,
            _StubCall(),
            verdict={**base_verdict, "passed": True, "errored": True},
            trusted_runner_receipt=True,
            meta=meta,
            save=False,
        )
        assert v_contra is not None
        assert v_contra["passed"] is False
        assert v_contra["errored"] is False
        assert v_contra["grading_status"] == "ungraded"

        # 2. Non-agent failure_domain downgrades errored=True -> ungraded (errored=False)
        for domain in ("environment", "grading", "sandbox", "infrastructure"):
            v_infra = record_hosted_benchmark_verdict(
                env_job,
                _StubCall(),
                verdict={
                    **base_verdict,
                    "passed": False,
                    "errored": True,
                    "details": {"failure_domain": domain},
                },
                trusted_runner_receipt=True,
                meta=meta,
                save=False,
            )
            assert v_infra is not None
            assert v_infra["passed"] is False
            assert v_infra["errored"] is False
            assert v_infra["grading_status"] == "ungraded"

        # 3. Agent failure_domain preserves errored=True
        v_agent_err = record_hosted_benchmark_verdict(
            env_job,
            _StubCall(),
            verdict={
                **base_verdict,
                "passed": False,
                "errored": True,
                "details": {"failure_domain": "agent"},
            },
            trusted_runner_receipt=True,
            meta=meta,
            save=False,
        )
        assert v_agent_err is not None
        assert v_agent_err["passed"] is False
        assert v_agent_err["errored"] is True
        assert v_agent_err["grading_status"] == "graded"

        # 4. grading_status="ungraded" forces errored=False AND passed=False
        v_ungraded = record_hosted_benchmark_verdict(
            env_job,
            _StubCall(),
            verdict={
                **base_verdict,
                "passed": False,
                "errored": True,
                "grading_status": "ungraded",
            },
            trusted_runner_receipt=True,
            meta=meta,
            save=False,
        )
        assert v_ungraded is not None
        assert v_ungraded["passed"] is False
        assert v_ungraded["errored"] is False
        assert v_ungraded["grading_status"] == "ungraded"

        # 5. Missing meta["grader_kind"] fails closed cleanly without KeyError
        v_no_kind = record_hosted_benchmark_verdict(
            env_job,
            _StubCall(),
            verdict={**base_verdict, "passed": True, "errored": False},
            trusted_runner_receipt=True,
            meta={
                "benchmark_id": "gsm8k",
                "release_id": "gsm8k-v1-0-0",
                "upstream_revision": "v1.0.0",
            },
            save=False,
        )
        assert v_no_kind is not None
        assert v_no_kind["passed"] is False
        assert v_no_kind["errored"] is False
        assert v_no_kind["grading_status"] == "ungraded"

        # 6. Case-insensitive redaction in BOTH benchmark_grader AND hosted_harness_receipt
        leaky_details = {
            "tests_passed": 3,
            "Ground_Truth": "42",
            "GOLD_PATCH": "diff --git a/x.py b/x.py",
            "Secret_Flag": "FLAG{hidden}",
            "Verifier_Spec": {"answer": 42},
            "Held_Out_Tests": ["assert f() == 42"],
            "Oracle_Command": "pytest secret.py",
            "Gold_Edits": ["edit1"],
            "Solution_Code": "return 42",
            "nested": ({"GOLD_SOLUTION": "secret", "ok": True},),
        }
        v_redacted = record_hosted_benchmark_verdict(
            env_job,
            _StubCall(),
            verdict={
                **base_verdict,
                "passed": True,
                "errored": False,
                "details": leaky_details,
            },
            trusted_runner_receipt=True,
            meta=meta,
            save=False,
        )
        assert v_redacted is not None
        assert v_redacted["details"] == {"tests_passed": 3, "nested": [{"ok": True}]}

        stored_receipt = _sanitize_receipt_for_storage(
            {
                "scenario_key": "gsm8k-1",
                "status": "passed",
                "benchmark_verdict": {
                    **base_verdict,
                    "passed": True,
                    "errored": False,
                    "Gold_Patch": "top-level-secret",
                    "details": leaky_details,
                },
                "benchmark_artifacts": {
                    "task_id": "gsm8k-1",
                    "Ground_Truth": "42",
                    "secret_flag": "FLAG{hidden}",
                    "nested": [{"gold_patch": "secret", "ok": True}],
                },
            }
        )
        stored_bv = stored_receipt["benchmark_verdict"]
        assert "Gold_Patch" not in stored_bv
        assert stored_bv["details"] == {"tests_passed": 3, "nested": [{"ok": True}]}
        assert stored_receipt["benchmark_artifacts"] == {
            "task_id": "gsm8k-1",
            "nested": [{"ok": True}],
        }

        # 7. Non-dict details with errored=True fails closed as malformed/ungraded
        for bad_details in (["not-a-dict"], "raw-string", 123):
            v_bad_det = record_hosted_benchmark_verdict(
                env_job,
                _StubCall(),
                verdict={
                    **base_verdict,
                    "passed": False,
                    "errored": True,
                    "details": bad_details,
                },
                trusted_runner_receipt=True,
                meta=meta,
                save=False,
            )
            assert v_bad_det is not None
            assert v_bad_det["passed"] is False
            assert v_bad_det["errored"] is False
            assert v_bad_det["grading_status"] == "ungraded"

        # 8. List-valued details in receipt benchmark_verdict are sanitized safely
        list_details_receipt = _sanitize_receipt_for_storage(
            {
                "scenario_key": "gsm8k-1",
                "status": "passed",
                "benchmark_verdict": {
                    **base_verdict,
                    "passed": True,
                    "errored": False,
                    "details": [{"GOLD_PATCH": "secret", "tests_passed": 2}],
                },
            }
        )
        assert list_details_receipt["benchmark_verdict"]["details"] == [
            {"tests_passed": 2}
        ]

        # 9. compute_run_official_benchmark_score handles missing meta["grader_kind"] cleanly
        from unittest.mock import patch

        with patch(
            "simulate.services.public_benchmarks.benchmark_release_metadata",
            return_value={
                "benchmark_id": "gsm8k",
                "benchmark_name": "GSM8K",
                "release_id": "gsm8k-v1-0-0",
                "upstream_revision": "v1.0.0",
                "metric_name": "pass@1",
                "repeats": 1,
            },
        ):
            missing_kind_score = compute_run_official_benchmark_score(
                env_job,
                None,
                call_rows=[
                    {
                        "scenario_key": "gsm8k-1",
                        "benchmark_grader": {
                            "grader_kind": "numeric_exact",
                            "passed": True,
                            "errored": False,
                            "grading_status": "graded",
                        },
                    }
                ],
                selected_keys=["gsm8k-1"],
            )
        assert missing_kind_score is not None
        assert missing_kind_score["score"] is None
        assert missing_kind_score["grading_status"] == "ungraded"
        assert missing_kind_score["ungraded_trials"] == 1


@pytest.mark.django_db
def test_serialize_benchmark_import_exposes_adaptation_notices(
    organization, workspace, user
) -> None:
    from simulate.serializers.harness_benchmark import HarnessBenchmarkImportSerializer
    from simulate.services.public_benchmarks import (
        create_benchmark_import,
        serialize_benchmark_import,
    )

    imp = create_benchmark_import(
        organization=organization,
        workspace=workspace,
        user=user,
        benchmark_id="gsm8k",
        name="GSM8K Notice Test",
        task_selection_mode="subset",
        subset_size=5,
    )
    baseline = serialize_benchmark_import(imp)
    assert baseline["unadapted_tasks"] == []
    assert baseline["grader_substitutions"] == []

    imp.parity_report = {
        "benchmark_id": "gsm8k",
        "upstream_revision": imp.upstream_revision,
        "matched": 4,
        "total": 5,
        "is_matched": False,
        "known_failures": 0,
        "known_failure_task": "gsm8k-0",
        "known_failure_matched": True,
        "reference_agent": "oracle",
        "verification_mode": "reference_agent",
        "fixture_digest": "sha256:test",
        "rows": [],
        "mismatch": None,
        "determinism": "deterministic",
        "deterministic_checks": ["numeric_exact"],
        "llm_judged_checks": [],
        "determinism_note": "",
        "non_deterministic_pinning": None,
        "unadapted_tasks": [
            {"task": "gsm8k-3", "reason": "Requires unavailable external tool."}
        ],
        "grader_substitutions": [
            {
                "original": "numeric_exact",
                "used": "regex_exact",
                "reason": "Matched final numeric line using regex.",
            }
        ],
    }
    imp.save(update_fields=["parity_report"])

    serialized = serialize_benchmark_import(imp)
    assert serialized["unadapted_tasks"] == [
        {"task": "gsm8k-3", "reason": "Requires unavailable external tool."}
    ]
    assert serialized["grader_substitutions"] == [
        {
            "original": "numeric_exact",
            "used": "regex_exact",
            "reason": "Matched final numeric line using regex.",
        }
    ]
    check = HarnessBenchmarkImportSerializer(data=serialized)
    assert check.is_valid(), check.errors


@pytest.mark.django_db
def test_validate_parity_result_accepts_tolerant_notice_shapes_and_survives_serialize(
    organization, workspace, user
) -> None:
    from simulate.serializers.harness_benchmark import HarnessBenchmarkImportSerializer
    from simulate.services.public_benchmark_runtime.e2b_jobs import (
        _validate_parity_result,
    )
    from simulate.services.public_benchmarks import (
        create_benchmark_import,
        serialize_benchmark_import,
    )

    imp = create_benchmark_import(
        organization=organization,
        workspace=workspace,
        user=user,
        benchmark_id="gsm8k",
        name="GSM8K Producer Path Notice Test",
        task_selection_mode="subset",
        subset_size=5,
    )
    meta = {
        "benchmark_id": imp.benchmark_id,
        "upstream_revision": imp.upstream_revision,
    }
    worker_result = {
        "parity_report": {
            "benchmark_id": imp.benchmark_id,
            "upstream_revision": imp.upstream_revision,
            "matched": 2,
            "total": 5,
            "is_matched": False,
            "known_failures": 0,
            "known_failure_task": "gsm8k-0",
            "known_failure_matched": True,
            "reference_agent": "oracle",
            "verification_mode": "reference_agent",
            "fixture_digest": "sha256:test-producer",
            "rows": [],
            "mismatch": None,
            "determinism": "deterministic",
            "deterministic_checks": ["numeric_exact"],
            "llm_judged_checks": [],
            "determinism_note": "",
            "non_deterministic_pinning": None,
            "unadapted_tasks": [
                "gsm8k-bare",
                {
                    "task_id": "gsm8k-alias",
                    "message": "E2B sandboxes could not mount e2b_template.",
                },
                {"id": "gsm8k-blank", "reason": ""},
            ],
            "grader_substitutions": [
                {
                    "original_grader": "numeric_exact",
                    "used_grader": "regex_exact",
                    "detail": "Daytona workspace ran regex fallback.",
                }
            ],
        }
    }

    report, _, _ = _validate_parity_result(meta, worker_result)
    imp.parity_report = report
    imp.save(update_fields=["parity_report"])

    serialized = serialize_benchmark_import(imp)
    expected_unadapted = [
        {
            "task": "gsm8k-bare",
            "reason": "Task could not be adapted for this runtime.",
        },
        {
            "task": "gsm8k-alias",
            "reason": "sandboxes could not mount sandbox_template.",
        },
        {
            "task": "gsm8k-blank",
            "reason": "Task could not be adapted for this runtime.",
        },
    ]
    expected_subs = [
        {
            "original": "numeric_exact",
            "used": "regex_exact",
            "reason": "sandbox workspace ran regex fallback.",
        }
    ]
    assert serialized["unadapted_tasks"] == expected_unadapted
    assert serialized["grader_substitutions"] == expected_subs
    assert serialized["parity"]["unadapted_tasks"] == expected_unadapted
    assert serialized["parity"]["grader_substitutions"] == expected_subs
    parity_json = json.dumps(serialized["parity"]).lower()
    assert "e2b" not in parity_json
    assert "daytona" not in parity_json

    check = HarnessBenchmarkImportSerializer(data=serialized)
    assert check.is_valid(), check.errors
