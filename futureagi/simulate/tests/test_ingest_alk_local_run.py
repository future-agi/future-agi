"""Unit and integration tests for ``manage.py ingest_alk_local_run``."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from minio.error import S3Error

from simulate.models import (
    CallExecution,
    HostedHarnessArtifact,
    HostedHarnessAttempt,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    HostedHarnessStageOutput,
    TestExecution,
)
from simulate.selectors.agent_environments import listed_environment_jobs
from simulate.selectors.harness_history import environment_history
from simulate.selectors.runs import user_environment_runs
from simulate.services.agent_fix_agents import with_epoch_pickable
from simulate.services.harness_environment import (
    annotate_for_list,
    environment_detail,
    environment_rows,
    with_version_contract,
)
from simulate.services.rl_built import cua_rl_refusal
from simulate.views.run_results_v3 import build_call_execution_detail

# Minimal real EBML/WebM header bytes and minimal valid 1x1 PNG bytes.
_MINIMAL_WEBM_BYTES = (
    b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\xf7\x81\x01"
    b"\x42\xf2\x81\x04\x42\xf3\x81\x08\x42\x82\x84webm\x42\x87\x81\x04\x42\x85\x81\x02"
)
_MINIMAL_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _InMemoryStorage:
    """In-memory object storage fake matching MinIO client interface used by hosted services."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}

    def bucket_exists(self, bucket_name: str) -> bool:
        return True

    def make_bucket(self, bucket_name: str) -> None:
        return None

    def put_object(
        self,
        bucket_name: str,
        object_name: str,
        data: Any,
        length: int,
        content_type: str = "application/octet-stream",
        **kwargs: Any,
    ) -> None:
        raw = data.read()
        assert len(raw) == length
        self.objects[(bucket_name, object_name)] = (raw, content_type)

    def get_object(self, bucket_name: str, object_name: str) -> Any:
        raw, _ct = self.objects[(bucket_name, object_name)]

        class _Resp:
            def __init__(self, payload: bytes) -> None:
                self._buf = io.BytesIO(payload)

            def read(self) -> bytes:
                return self._buf.read()

            def close(self) -> None:
                return None

            def release_conn(self) -> None:
                return None

        return _Resp(raw)

    def stat_object(self, bucket_name: str, object_name: str) -> Any:
        if (bucket_name, object_name) not in self.objects:
            raise S3Error(Mock(), "NoSuchKey", "missing", object_name, "req", "host")
        return Mock()

    def remove_object(self, bucket_name: str, object_name: str) -> None:
        self.objects.pop((bucket_name, object_name), None)

    def presigned_get_object(
        self, bucket_name: str, object_name: str, expires: Any = None
    ) -> str:
        return f"https://storage.example.test/{bucket_name}/{object_name}?sig=test"


def _write_json(path: Path, doc: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _write_bin(directory: Path, kind: str, data: bytes) -> tuple[Path, str]:
    directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()
    target = directory / f"{kind}-{digest}.bin"
    target.write_bytes(data)
    return target, digest


def _cert_doc(*, certified: bool = True) -> dict[str, Any]:
    return {
        "schema_version": "alk.cua-certification.v1",
        "certified": certified,
        "checks": [
            {
                "name": "reset_idempotency",
                "status": "passed",
                "passed": True,
                "duration_ms": 180,
                "detail": "World digest matched after reset",
            },
            {
                "name": "zero_action_baseline",
                "status": "passed",
                "passed": True,
                "duration_ms": 140,
                "detail": "Zero-action rollout failed as expected",
            },
            {
                "name": "reference_rollout",
                "status": "passed" if certified else "failed",
                "passed": certified,
                "duration_ms": 920,
                "detail": "ok" if certified else "reference rollout missed target",
            },
            {
                "name": "cheat_spoof_probe",
                "status": "passed",
                "passed": True,
                "duration_ms": 310,
                "detail": "Spoof attempt rejected by guards",
            },
        ],
    }


def _create_alk_out_dir(
    root: Path,
    *,
    scenario_keys: list[str],
    certified: bool | None = True,
    surface_kind: str = "browser",
    env_name: str = "taskly-browser-cua",
) -> tuple[Path, Path]:
    """Create a realistic ALK authoring out dir + certified-bundle on disk."""
    out_dir = root / "alk-out"
    bundle_dir = out_dir / "generic-harness" / "certified-bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)

    _write_json(
        out_dir / "contract.json",
        {
            "name": env_name,
            "one_liner": "Browser CUA task manager agent",
            "modality": "chat",
            "environment_needs": [surface_kind],
            "tools": [{"name": "click"}, {"name": "type"}],
            "surface": {
                "kind": surface_kind,
                "sites": [
                    {
                        "name": "Taskly",
                        "host": "taskly.acme.test",
                        "mode": "simulated",
                        "pages": 4,
                        "reset_seconds": 1.2,
                    }
                ],
            },
        },
    )
    _write_json(
        bundle_dir / "manifest.json",
        {
            "schema_version": "futureagi.environment-bundle.v2",
            "name": env_name,
            "runtime": {"kind": "process", "evidence_seam": "http_tool"},
            "processes": [{"name": "taskly-web", "kind": "source"}],
            "capabilities": {},
            "metadata": {
                "surface": surface_kind,
                "simulated_sites": [
                    {
                        "name": "Taskly",
                        "host": "taskly.acme.test",
                        "pages": 4,
                        "reset_seconds": 1.2,
                    }
                ],
                "browser_viewport": {"width": 1280, "height": 800},
                "action_limit": 25,
            },
        },
    )

    if certified is not None:
        cert = _cert_doc(certified=certified)
        _write_json(out_dir / "generic-harness" / "cua-certification.json", cert)
        _write_json(bundle_dir / "cua-certification.json", cert)

    for idx, key in enumerate(scenario_keys, start=1):
        _write_json(
            bundle_dir / "scenarios" / key / "scenario.json",
            {
                "scenario_key": key,
                "number": idx,
                "name": f"Scenario {idx} ({key})",
                "instruction": f"Complete browser task {key} on taskly.acme.test.",
                "tests": f"Task {key} is marked done in the database.",
                "use_case": "task_management",
                "surface_kind": surface_kind,
                "persona": {"name": f"Alex {idx}", "role": "Operations Lead"},
                "sub_goals": [
                    {"name": "task_completed", "description": "Task updated in store"}
                ],
            },
        )

    return out_dir, bundle_dir


def _write_scenario_run(
    run_dir: Path,
    scenario_key: str,
    *,
    status: str = "passed",
    include_visual: bool = True,
    surface: str = "browser",
    webm_bytes: bytes = _MINIMAL_WEBM_BYTES,
) -> dict[str, str]:
    """Write a LocalCertifiedSink scenario directory with real .bin files and result.json."""
    scen_dir = run_dir / scenario_key
    scen_dir.mkdir(parents=True, exist_ok=True)
    digests: dict[str, str] = {}
    recording_refs: list[str] = []

    if include_visual:
        shot_bytes = _MINIMAL_PNG_BYTES
        shot_path, shot_sha = _write_bin(scen_dir, "screenshot", shot_bytes)
        digests["screenshot"] = shot_sha

        video_path, video_sha = _write_bin(scen_dir, "recording_video", webm_bytes)
        digests["recording_video"] = video_sha
        # LocalCertifiedSink returns local paths in call.recording_artifacts.
        recording_refs.append(str(video_path))

        timeline_bytes = json.dumps(
            {
                "surface": surface,
                "works_by": "screen" if surface == "desktop" else "page",
                "viewport": {"width": 1280, "height": 800},
                "task": f"Complete browser task {scenario_key}",
                "persona": {"name": "Alex", "role": "Operations Lead"},
                "expected_checks": [
                    {
                        "name": "task_completed",
                        "held": status == "passed",
                        "judged": True,
                    }
                ],
                "allowed_sites": ["taskly.acme.test"],
                "site_changes": [
                    {"table": "tasks", "action": "update", "result": "committed"}
                ],
                "steps": [
                    {
                        "step": 1,
                        "action": "click",
                        "x": 420,
                        "y": 260,
                        "t_ms": 350,
                        "after_frame": f"frames/{shot_sha[:16]}.png",
                    }
                ],
            },
            sort_keys=True,
        ).encode("utf-8")
        _, tl_sha = _write_bin(scen_dir, "visual_timeline", timeline_bytes)
        digests["visual_timeline"] = tl_sha

        guards_bytes = json.dumps(
            {
                "schema_version": "alk.cua-guards.v1",
                "all_passed": True,
                "egress_blocked": 0,
                "write_blocked": 0,
                "spoof_detected": False,
                "canary_leaked": False,
                "scenario_key": scenario_key,
            },
            sort_keys=True,
        ).encode("utf-8")
        _, guards_sha = _write_bin(scen_dir, "cua_guards", guards_bytes)
        digests["cua_guards"] = guards_sha

        rlds_bytes = (
            json.dumps(
                {
                    "schema_version": "alk.rlds-verl.v1",
                    "step": 1,
                    "action": {"type": "click", "x": 420, "y": 260},
                    "reward": 1.0 if status == "passed" else 0.0,
                    "is_terminal": True,
                },
                sort_keys=True,
            ).encode("utf-8")
            + b"\n"
        )
        _, rlds_sha = _write_bin(scen_dir, "rlds_trajectory", rlds_bytes)
        digests["rlds_trajectory"] = rlds_sha

    _write_json(
        scen_dir / "result.json",
        {
            "scenario_key": scenario_key,
            "scenario_id": f"local-{scenario_key}",
            "scenario_attempt": 1,
            "world_index": 0,
            "status": status,
            "sub_goals": [
                {
                    "name": "task_completed",
                    "held": status == "passed",
                    "reason": "Verified store row updated"
                    if status == "passed"
                    else "Store row unchanged",
                    "judged": True,
                    "evidence": ["tasks.status=done"],
                    "subject": None,
                    "verdict": "pass" if status == "passed" else "fail",
                }
            ],
            "evaluations": [],
            "call": {
                "started_at": "2026-12-07T15:00:00Z",
                "ended_at": "2026-12-07T15:00:12Z",
                "duration_ms": 12000,
                "turns": 3,
                "transcript_artifact": None,
                "recording_artifacts": recording_refs,
                "stop_reason": "completed",
                "target_metrics": None,
                "duplicate_commits": 0,
            },
            "failure": None,
            "reason": None,
        },
    )
    return digests


@pytest.fixture
def fake_storage():
    store = _InMemoryStorage()
    with (
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=store,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.get_storage_client",
            return_value=store,
        ),
        patch(
            "simulate.services.harness_storage.get_storage_client",
            return_value=store,
        ),
        patch(
            "tfc.utils.storage_client.get_storage_client",
            return_value=store,
        ),
        patch(
            "simulate.services.harness_storage.get_presigned_object_url",
            side_effect=lambda bucket, key, **kw: (
                f"https://storage.example.test/{bucket}/{key}?sig=test"
            ),
        ),
        patch(
            "simulate.services.alk_simulate_ingestion._dispatch_csat_once",
            return_value=None,
        ),
        patch(
            "simulate.services.hosted_harness_ingestion.dispatch_worker_read",
            return_value=None,
        ),
    ):
        yield store


@pytest.mark.django_db
def test_ingest_alk_local_run_populates_env_runs_and_visual_replay_end_to_end(
    tmp_path: Path, workspace, fake_storage: _InMemoryStorage
) -> None:
    scenario_keys = [f"s-{i:02d}" for i in range(1, 21)]
    out_dir, _bundle_dir = _create_alk_out_dir(
        tmp_path, scenario_keys=scenario_keys, certified=True, surface_kind="browser"
    )
    run_dir = out_dir / "runs" / "run-20261207-150000-abc"
    per_scenario_digests: dict[str, dict[str, str]] = {}
    for idx, key in enumerate(scenario_keys):
        # Give each scenario unique real WebM bytes to verify exact SHA-256 preservation.
        unique_webm = _MINIMAL_WEBM_BYTES + f"frame-{idx:02d}".encode("ascii")
        per_scenario_digests[key] = _write_scenario_run(
            run_dir,
            key,
            status="passed" if idx < 18 else "failed",
            include_visual=True,
            surface="browser",
            webm_bytes=unique_webm,
        )

    stdout = io.StringIO()
    call_command(
        "ingest_alk_local_run",
        "--bundle",
        str(out_dir),
        "--runs",
        str(run_dir),
        "--org",
        str(workspace.organization.id),
        "--workspace",
        str(workspace.id),
        "--name",
        "Taskly CUA Browser",
        "--surface",
        "browser",
        stdout=stdout,
    )
    summary = json.loads(stdout.getvalue())

    assert summary["environment_name"] == "Taskly CUA Browser"
    assert summary["surface"] == "browser"
    assert summary["rl_eligible"] is True
    assert summary["scenarios_indexed"] == 20
    assert summary["environment_created"] is True
    assert len(summary["runs"]) == 1
    assert summary["runs"][0]["scenarios"] == 20
    assert summary["runs"][0]["receipts_ingested"] == 20
    assert summary["runs"][0]["reused"] is False

    env_job = HostedHarnessJob.no_workspace_objects.get(
        id=summary["environment_job_id"]
    )
    assert env_job.state == HostedHarnessJob.State.COMPLETED
    assert env_job.run_test_id is not None
    assert env_job.payload["metadata"]["authoring_object_key"].startswith(
        "harness-authoring/"
    )
    assert "cua_certification" not in env_job.payload["metadata"]
    assert "procedural_coverage" not in env_job.payload["metadata"]

    # Appears cleanly in /dashboard/simulate/environments
    listed = list(
        with_epoch_pickable(
            with_version_contract(
                annotate_for_list(
                    listed_environment_jobs().filter(
                        organization=workspace.organization, workspace=workspace
                    )
                )
            )
        )
    )
    assert any(j.id == env_job.id for j in listed)
    rows = environment_rows(listed)
    env_row = next(r for r in rows if r["id"] == str(env_job.id))
    assert env_row["name"] == "Taskly CUA Browser"
    assert env_row["status"] == "completed"
    assert env_row["agent_type"] == "browser"
    assert env_row["scenario_count"] == 20
    assert env_row["runs_count"] == 1

    # Environment detail projects CUA cert 4/4 and RL eligibility cleanly
    detail = environment_detail(env_job)
    surface = detail["world"]["surface"]
    assert surface["kind"] == "browser"
    assert surface["cua_certification"]["certified"] is True
    assert surface["cua_certification"]["passed_count"] == 4
    assert surface["cua_certification"]["total_checks"] == 4
    assert surface["rl_blocked_reason"] is None
    assert cua_rl_refusal(env_job) is None

    # ?tab=runs and run history list the ingested run cleanly
    child_runs = list(user_environment_runs(env_job))
    assert len(child_runs) == 1
    child_job = child_runs[0]
    assert child_job.state == HostedHarnessJob.State.COMPLETED
    assert child_job.completed_count == 18
    assert child_job.failed_count == 2

    execution = TestExecution.no_workspace_objects.get(id=child_job.test_execution_id)
    assert execution.status == TestExecution.ExecutionStatus.COMPLETED
    assert execution.total_calls == 20
    assert execution.completed_calls == 20

    history = environment_history(env_job, limit=50)
    assert any(
        entry["kind"] == "run" and entry["test_execution_id"] == str(execution.id)
        for entry in history["results"]
    )

    # Exact WebM bytes & SHA-256 preserved in object storage
    first_webm_sha = per_scenario_digests["s-01"]["recording_video"]
    video_art = HostedHarnessArtifact.no_workspace_objects.get(
        job=child_job, sha256=first_webm_sha
    )
    assert video_art.kind == "recording_video"
    assert video_art.content_type == "video/webm"
    stored_bytes, stored_ct = fake_storage.objects[
        (next(iter(fake_storage.objects))[0], video_art.object_key)
    ]
    expected_webm = _MINIMAL_WEBM_BYTES + b"frame-00"
    assert stored_bytes == expected_webm
    assert hashlib.sha256(stored_bytes).hexdigest() == first_webm_sha
    assert stored_ct == "video/webm"

    # /runs/:testId/:executionId/call-details renders VisualReplayPane fields cleanly
    first_call = (
        CallExecution.no_workspace_objects.filter(test_execution=execution)
        .order_by("created_at")
        .first()
    )
    assert first_call is not None
    visual_meta = first_call.call_metadata["alk_visual_artifacts"]
    assert visual_meta["recording_video"]["sha256"] == first_webm_sha
    assert visual_meta["cua_guards"]["all_passed"] is True
    assert visual_meta["rlds_trajectory"]["format"] == "jsonl"
    assert len(visual_meta["screenshots"]) == 1
    assert visual_meta["screenshots"][0]["step"] == 1

    call_detail = build_call_execution_detail(first_call, workspace=workspace)
    ev = call_detail["visual_evidence"]
    assert ev is not None
    assert ev["surface"] == "browser"
    assert ev["video_url"].startswith("https://storage.example.test/")
    assert ev["step_count"] == 1
    assert ev["steps"][0]["action"] == "click"
    assert ev["cua_guards"]["all_passed"] is True
    assert ev["rlds_trajectory"]["format"] == "jsonl"
    assert ev["rlds_trajectory"]["url"].startswith("https://storage.example.test/")
    assert len(ev["screenshots"]) == 1
    assert ev["screenshots"][0]["url"].startswith("https://storage.example.test/")


@pytest.mark.django_db
def test_ingest_multiple_runs_and_idempotency_and_reingest(
    tmp_path: Path, workspace, fake_storage: _InMemoryStorage
) -> None:
    out_dir, bundle_dir = _create_alk_out_dir(
        tmp_path, scenario_keys=["s-01", "s-02"], certified=True, surface_kind="browser"
    )
    run_a = out_dir / "runs" / "run-20261207-150100-a"
    run_b = out_dir / "runs" / "run-20261207-150200-b"
    _write_scenario_run(
        run_a, "s-01", status="passed", webm_bytes=_MINIMAL_WEBM_BYTES + b"a1"
    )
    _write_scenario_run(
        run_b, "s-02", status="failed", webm_bytes=_MINIMAL_WEBM_BYTES + b"b2"
    )

    # Pass certified-bundle directly + org by name + multiple --runs flags
    out1 = io.StringIO()
    call_command(
        "ingest_alk_local_run",
        "--bundle",
        str(bundle_dir),
        "--runs",
        str(run_a),
        "--runs",
        str(run_b),
        "--org",
        workspace.organization.name,
        "--workspace",
        str(workspace.id),
        stdout=out1,
    )
    res1 = json.loads(out1.getvalue())
    assert len(res1["runs"]) == 2
    env_job = HostedHarnessJob.no_workspace_objects.get(id=res1["environment_job_id"])
    assert user_environment_runs(env_job).count() == 2

    # Second call without --reingest is idempotent and creates no duplicates
    out2 = io.StringIO()
    call_command(
        "ingest_alk_local_run",
        "--bundle",
        str(bundle_dir),
        "--runs",
        str(out_dir / "runs"),  # parent runs/ dir expansion
        "--org",
        str(workspace.organization.id),
        "--workspace",
        str(workspace.id),
        stdout=out2,
    )
    res2 = json.loads(out2.getvalue())
    assert res2["environment_job_id"] == res1["environment_job_id"]
    assert res2["environment_created"] is False
    assert all(r["reused"] is True for r in res2["runs"])
    assert user_environment_runs(env_job).count() == 2

    # --reingest updates surface to desktop and registers attempt #2 cleanly
    out3 = io.StringIO()
    call_command(
        "ingest_alk_local_run",
        "--bundle",
        str(bundle_dir),
        "--runs",
        str(run_a),
        "--org",
        str(workspace.organization.id),
        "--workspace",
        str(workspace.id),
        "--surface",
        "desktop",
        "--reingest",
        stdout=out3,
    )
    res3 = json.loads(out3.getvalue())
    assert res3["environment_job_id"] == res1["environment_job_id"]
    assert res3["surface"] == "desktop"
    assert res3["runs"][0]["reused"] is False
    assert res3["runs"][0]["receipts_ingested"] == 1

    env_job.refresh_from_db()
    assert env_job.payload["metadata"]["desktop_environment"] is True
    assert "browser_local_world" not in env_job.payload["metadata"]
    assert (
        HostedHarnessStageOutput.no_workspace_objects.filter(
            job=env_job, kind="cua_certification"
        ).count()
        == 1
    )

    child_a = HostedHarnessJob.no_workspace_objects.get(id=res3["runs"][0]["job_id"])
    assert child_a.current_attempt_number == 2
    assert HostedHarnessAttempt.no_workspace_objects.filter(job=child_a).count() == 2
    assert HostedHarnessReceipt.no_workspace_objects.filter(job=child_a).count() == 1
    assert (
        HostedHarnessScenario.no_workspace_objects.filter(
            job=env_job, deleted=False
        ).count()
        == 2
    )


@pytest.mark.django_db
def test_ingest_never_fabricates_missing_visual_artifacts_or_failed_cert(
    tmp_path: Path, workspace, fake_storage: _InMemoryStorage
) -> None:
    out_dir, _ = _create_alk_out_dir(
        tmp_path,
        scenario_keys=["s-01"],
        certified=False,
        surface_kind="desktop",
        env_name="uncertified-desktop-cua",
    )
    run_dir = out_dir / "runs" / "run-20261207-160000-bare"
    _write_scenario_run(run_dir, "s-01", status="passed", include_visual=False)

    stdout = io.StringIO()
    call_command(
        "ingest_alk_local_run",
        "--bundle",
        str(out_dir),
        "--runs",
        str(run_dir),
        "--org",
        str(workspace.organization.id),
        "--workspace",
        str(workspace.id),
        "--surface",
        "hybrid",
        stdout=stdout,
    )
    summary = json.loads(stdout.getvalue())
    assert summary["rl_eligible"] is False
    assert summary["surface"] == "hybrid"

    env_job = HostedHarnessJob.no_workspace_objects.get(
        id=summary["environment_job_id"]
    )
    detail = environment_detail(env_job)
    assert detail["world"]["surface"]["cua_certification"]["certified"] is False
    assert detail["world"]["surface"]["cua_certification"]["passed_count"] == 3
    assert detail["world"]["surface"]["rl_blocked_reason"] == "cua_certification_failed"
    refusal = cua_rl_refusal(env_job)
    assert refusal is not None
    assert refusal.code == "environment_cua_uncertified"

    child_job = user_environment_runs(env_job).get()
    assert HostedHarnessArtifact.no_workspace_objects.filter(job=child_job).count() == 0
    call = CallExecution.no_workspace_objects.get(
        test_execution_id=child_job.test_execution_id
    )
    assert "alk_visual_artifacts" not in (call.call_metadata or {})
    call_detail = build_call_execution_detail(call, workspace=workspace)
    assert call_detail["visual_evidence"] is None


@pytest.mark.django_db
def test_ingest_rejects_corrupt_artifact_sha256_and_unknown_scenario(
    tmp_path: Path, workspace, fake_storage: _InMemoryStorage
) -> None:
    out_dir, _ = _create_alk_out_dir(tmp_path, scenario_keys=["s-01"], certified=None)

    # Corrupt artifact whose filename digest does not match actual bytes
    bad_hash_run = out_dir / "runs" / "run-bad-hash"
    _write_scenario_run(bad_hash_run, "s-01", include_visual=False)
    (bad_hash_run / "s-01" / f"recording_video-{'a' * 64}.bin").write_bytes(
        _MINIMAL_WEBM_BYTES
    )
    with pytest.raises(CommandError, match="SHA-256 mismatch"):
        call_command(
            "ingest_alk_local_run",
            "--bundle",
            str(out_dir),
            "--runs",
            str(bad_hash_run),
            "--org",
            str(workspace.organization.id),
            "--workspace",
            str(workspace.id),
        )

    # Unknown scenario key absent from bundle
    unknown_scen_run = out_dir / "runs" / "run-unknown-scenario"
    _write_scenario_run(unknown_scen_run, "does-not-exist", include_visual=False)
    with pytest.raises(CommandError, match="absent from bundle"):
        call_command(
            "ingest_alk_local_run",
            "--bundle",
            str(out_dir),
            "--runs",
            str(unknown_scen_run),
            "--org",
            str(workspace.organization.id),
            "--workspace",
            str(workspace.id),
        )


def test_infer_surface_returns_none_for_chat_only_bundle(tmp_path: Path) -> None:
    from simulate.management.commands.ingest_alk_local_run import (
        LoadedBundle,
        _build_env_payload,
        _infer_surface,
    )

    chat_bundle = LoadedBundle(
        bundle_dir=tmp_path,
        authoring_dir=tmp_path,
        manifest={"name": "chat-only-agent", "metadata": {"generic_harness": "v1"}},
        scenarios=({"scenario_key": "s-1"},),
        contract={
            "agent": "chat_only",
            "modality": "chat",
            "environment_needs": None,
            "surface": None,
        },
        environment=None,
        sub_goals=None,
        actors=None,
        coverage=None,
        build_yield=None,
        certification=None,
        repair_history=None,
        action_certification=None,
        source_model=None,
        tool_certification=None,
        build_output=None,
        cua_certification=None,
        procedural_coverage=None,
        archive_bytes=b"",
        bundle_digest="sha256:" + "0" * 64,
    )
    surface = _infer_surface(chat_bundle, None)
    assert surface is None
    payload = _build_env_payload(
        chat_bundle,
        env_name="chat-only-agent",
        surface=surface,
        max_artifact_bytes=1024,
    )
    assert "surface" not in payload["metadata"]
    assert "browser_local_world" not in payload["metadata"]
    assert "desktop_environment" not in payload["metadata"]
