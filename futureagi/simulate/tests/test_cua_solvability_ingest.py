"""Tests for Step 5.4: post-seal solvability launch, coverage sync, archiving 0% impossible
keys once per suite digest, and filtering 100% trivial keys from RL while keeping them in eval."""

from __future__ import annotations

import io
import json
import tarfile
import uuid
from contextlib import ExitStack, nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services import rl_sessions
from simulate.services.harness_scenario_actions import ARCHIVE_KEYS_MAX
from simulate.services.hosted_harness import (
    RERUN_EXECUTION_KEYS,
    HostedHarnessError,
    exclude_from_suite,
)
from simulate.services.hosted_harness_gateway import (
    _AUTHORING_DOCUMENT_MAX_BYTES,
    HostedHarnessGateway,
    _authoring_archive_has_complete_solvability_coverage,
    _is_solvability_coverage_complete,
    _is_solvability_coverage_failed,
    _late_evidence_digest,
    _sandbox_model_allowlist,
    _solvability_model,
    _solvability_step,
)
from simulate.tests.sandbox_reads import reading_exec, refuse_read


def test_solvability_step_added_only_for_non_live_cua_jobs(settings) -> None:
    cua_job = SimpleNamespace(
        stage_outputs=[
            {
                "kind": "contract",
                "data": {"modality": "chat", "environment_needs": ["browser"]},
            }
        ]
    )
    sim_payload = {
        "metadata": {
            "simulated_sites": [
                {"name": "Taskly", "host": "taskly.acme.test", "pages": 2}
            ]
        }
    }
    sim_env = {
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
        "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.8-flash",
    }
    step = _solvability_step(cua_job, sim_payload, simulator_env=sim_env)
    assert step is not None
    assert "fi.alk.harness.cli solvability" in step.command
    assert "--k 4" in step.command
    assert "--per-category 2" in step.command
    assert "--model vertex_ai/gemini-3.8-flash" in step.command

    # Explicit kill-switch disables the step cleanly
    settings.ALK_CUA_SOLVABILITY_ENABLED = False
    assert _solvability_step(cua_job, sim_payload, simulator_env=sim_env) is None
    settings.ALK_CUA_SOLVABILITY_ENABLED = True

    # Live site -> no solvability step
    live_payload = {"browser": {"allowed_sites": ["live.example.com"]}, "metadata": {}}
    assert _solvability_step(cua_job, live_payload, simulator_env=sim_env) is None

    # Voice/chat job -> no solvability step
    voice_job = SimpleNamespace(
        stage_outputs=[{"kind": "contract", "data": {"modality": "voice"}}]
    )
    assert _solvability_step(voice_job, {"metadata": {}}, simulator_env=sim_env) is None


@pytest.mark.django_db
def test_sync_stores_coverage_archives_impossible_once_per_digest_and_chunks(
    workspace,
) -> None:
    from datetime import timedelta

    from django.utils import timezone

    now = timezone.now()
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"cua-solv-{uuid.uuid4().hex[:8]}",
        request_digest="c" * 64,
        schema_version="futureagi.harness-job.v1",
        payload={"metadata": {"authoring_object_key": "authoring/suite-v1.tar.gz"}},
        seed=1,
        scenario_count=10,
        artifact_level="traces-and-recordings",
        max_artifact_bytes=1024 * 1024,
        deadline_at=now + timedelta(hours=1),
    )
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=now + timedelta(hours=1),
        state=HostedHarnessAttempt.State.RUNNING,
    )

    # Exceed ARCHIVE_KEYS_MAX to verify chunking
    impossible_keys = [f"imp-{i}" for i in range(ARCHIVE_KEYS_MAX + 3)]
    proc_doc = {
        "schema_version": "alk.pass-at-k-filter.v1",
        "k": 4,
        "total_variants": len(impossible_keys) + 2,
        "total_evaluated": len(impossible_keys) + 2,
        "kept_count": 1,
        "dropped_impossible_count": len(impossible_keys),
        "dropped_too_hard_count": 0,
        "dropped_trivial_count": 1,
        "dropped_ungraded_count": 0,
        "splits": {},
        "excluded": impossible_keys,
        "rl_excluded": [*impossible_keys, "trivial-1"],
    }
    files = {
        "/work/authoring/generic-harness/procedural-coverage.json": json.dumps(
            proc_doc
        ).encode("utf-8")
    }
    # Progress documents are read through bounded execs. A whole-file read
    # fails the test, past any broad except in the gateway.
    sandbox = SimpleNamespace(
        fs=SimpleNamespace(download_file=refuse_read, download_file_stream=refuse_read),
        process=SimpleNamespace(exec=reading_exec(files)),
    )

    archive_calls: list[tuple[list[str], str, object]] = []

    def _fake_archive(target_job, keys, *, reason, user):
        assert len(keys) <= ARCHIVE_KEYS_MAX
        archive_calls.append((list(keys), reason, user))
        return SimpleNamespace(archived=[], skipped=[])

    with patch(
        "simulate.services.harness_scenario_actions.archive_scenarios",
        side_effect=_fake_archive,
    ):
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)

    job.refresh_from_db()
    proc_items = [
        o for o in job.stage_outputs if o.get("kind") == "procedural_coverage"
    ]
    assert len(proc_items) == 1
    assert proc_items[0]["data"]["kept_count"] == 1
    assert proc_items[0]["data"]["archived_for_digest"] == "authoring/suite-v1.tar.gz"
    assert len(archive_calls) == 2
    assert len(archive_calls[0][0]) == ARCHIVE_KEYS_MAX
    assert len(archive_calls[1][0]) == 3
    assert all(
        reason == "unsolvable_pass_at_k" and actor is None
        for _, reason, actor in archive_calls
    )

    # Re-sync on the same suite digest is a no-op (does not re-archive)
    archive_calls.clear()
    with patch(
        "simulate.services.harness_scenario_actions.archive_scenarios",
        side_effect=_fake_archive,
    ):
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
    assert archive_calls == []


def test_rl_create_refuses_trivial_key_while_eval_keeps_trivial_key() -> None:
    lock = SimpleNamespace(
        id=uuid.uuid4(),
        label="v1",
        environment=SimpleNamespace(
            payload={"metadata": {}},
            stage_outputs=[
                {
                    "kind": "procedural_coverage",
                    "data": {
                        "excluded": ["imp-1"],
                        "rl_excluded": ["imp-1", "trivial-1"],
                    },
                }
            ],
        ),
    )

    with (
        patch.object(
            rl_sessions,
            "locked_version_splits",
            return_value=SimpleNamespace(
                splits={"kept-1": "train", "trivial-1": "train", "test-1": "test"}
            ),
        ),
        patch.object(rl_sessions, "served_releases", return_value=(None, None)),
        patch.object(rl_sessions.rl_built, "is_built", return_value=True),
        patch.object(rl_sessions.rl_built, "unserved", return_value={}),
    ):
        playable = rl_sessions.Playable.of(lock)

    assert playable.unserved["trivial-1"] == "excluded_pass_at_k"
    assert "trivial-1" not in playable.train_tasks()
    assert playable.train_tasks() == ["kept-1"]

    with pytest.raises(HostedHarnessError) as exc_info:
        rl_sessions.check_create({"task_spec": "trivial-1"}, playable)
    assert exc_info.value.code == "task_unservable"
    assert exc_info.value.status_code == 409

    # Eval selection over the same suite keeps trivial-1 (only archived/excluded keys are dropped).
    eval_keys = exclude_from_suite(
        None, include=None, suite=lambda: ["kept-1", "trivial-1", "test-1"]
    )
    assert (
        eval_keys is None
    )  # no exclusion applied -> all live suite keys including trivial-1 run


def _make_tar_gz(entries: list[tuple[str, bytes | None, int | None]]) -> bytes:
    """Build a tar.gz from ``(name, content_or_None, tar_type_or_None)`` tuples."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                info.type = kind
                info.linkname = "target.json"
                tar.addfile(info)
            elif kind == tarfile.DIRTYPE:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                raw = data or b""
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


_COMPLETE_COVERAGE: dict = {
    "schema_version": "alk.pass-at-k-filter.v1",
    "k": 4,
    "total_variants": 2,
    "total_evaluated": 2,
    "kept_count": 1,
    "dropped_impossible_count": 1,
    "dropped_too_hard_count": 0,
    "dropped_trivial_count": 0,
    "dropped_ungraded_count": 0,
    "splits": {},
    "excluded": ["imp-1"],
    "rl_excluded": ["imp-1"],
}

_FAILED_COVERAGE: dict = {
    "schema_version": "alk.pass-at-k-filter.v1",
    "k": 4,
    "total_variants": 2,
    "total_evaluated": 2,
    "kept_count": 0,
    "dropped_impossible_count": 0,
    "dropped_too_hard_count": 0,
    "dropped_trivial_count": 0,
    "dropped_ungraded_count": 2,
    "splits": {},
    "excluded": [],
    "rl_excluded": [],
    "runner_error": "environment:surface_observe_failed: ValueError: desktop session is already terminated",
    "runner_fatal": True,
}


@pytest.mark.parametrize(
    ("doc", "expected_failed", "expected_complete"),
    [
        ({"skipped": "not_cua"}, False, True),
        ({"skipped": "live_site"}, False, True),
        ({"skipped": "not_cua", "runner_fatal": True}, True, False),
        ({**_COMPLETE_COVERAGE, "skipped": "unexpected_reason"}, False, False),
        (_FAILED_COVERAGE, True, False),
        (
            {k: v for k, v in _FAILED_COVERAGE.items() if k != "runner_fatal"},
            True,
            False,
        ),
        (
            {
                **_FAILED_COVERAGE,
                "runner_error": "ScenarioDocumentInvalid: invalid setup",
                "runner_fatal": False,
            },
            False,
            True,
        ),
        (
            {
                "schema_version": "alk.pass-at-k-filter.v1",
                "k": 4,
                "total_evaluated": 2,
                "kept_count": 0,
                "dropped_impossible_count": 0,
                "dropped_trivial_count": 0,
                "dropped_ungraded_count": 2,
                "runner_error": "ScenarioDocumentInvalid: bad scenario",
            },
            False,
            True,
        ),
        (
            {
                "schema_version": "alk.pass-at-k-filter.v1",
                "k": 4,
                "total_evaluated": 2,
                "kept_count": 0,
                "dropped_impossible_count": 0,
                "dropped_trivial_count": 0,
                "dropped_ungraded_count": 2,
            },
            False,
            True,
        ),
        (
            {
                **_COMPLETE_COVERAGE,
                "kept_count": 1,
                "dropped_impossible_count": 0,
                "dropped_ungraded_count": 1,
                "runner_error": "infrastructure:timeout: partial run",
            },
            False,
            True,
        ),
        (_COMPLETE_COVERAGE, False, True),
        (
            {
                "schema_version": "alk.pass-at-k-filter.v1",
                "k": 4,
                "total_evaluated": 0,
                "kept_count": 0,
                "dropped_impossible_count": 0,
                "dropped_trivial_count": 0,
                "dropped_ungraded_count": 0,
            },
            False,
            True,
        ),
        (
            {
                "schema_version": "alk.pass-at-k-filter.v1",
                "k": 4,
                "total_evaluated": 2,
                "kept_count": 0,
                "dropped_impossible_count": 0,
                "dropped_trivial_count": 0,
                "dropped_ungraded_count": 0,
            },
            False,
            False,
        ),
        (
            {
                **_COMPLETE_COVERAGE,
                "total_evaluated": None,
            },
            False,
            False,
        ),
        (
            {
                **_COMPLETE_COVERAGE,
                "dropped_ungraded_count": None,
            },
            False,
            False,
        ),
        ({**_COMPLETE_COVERAGE, "kept_count": True}, False, False),
        ({**_COMPLETE_COVERAGE, "kept_count": -1}, False, False),
        ({}, False, False),
        (None, False, False),
    ],
)
def test_solvability_coverage_classification_truth_table(
    doc, expected_failed: bool, expected_complete: bool
) -> None:
    assert _is_solvability_coverage_failed(doc) is expected_failed
    assert _is_solvability_coverage_complete(doc) is expected_complete


def test_authoring_archive_has_complete_solvability_coverage_checks_canonical_member() -> (
    None
):
    complete_bytes = json.dumps(_COMPLETE_COVERAGE).encode("utf-8")
    failed_bytes = json.dumps(_FAILED_COVERAGE).encode("utf-8")
    contract_bytes = json.dumps(
        {"modality": "chat", "environment_needs": ["desktop"]}
    ).encode("utf-8")

    # Missing coverage -> False
    assert (
        _authoring_archive_has_complete_solvability_coverage(
            _make_tar_gz([("contract.json", contract_bytes, None)])
        )
        is False
    )
    # Canonical generic-harness/procedural-coverage.json (with or without ./) -> True
    assert (
        _authoring_archive_has_complete_solvability_coverage(
            _make_tar_gz(
                [
                    ("./contract.json", contract_bytes, None),
                    (
                        "./generic-harness/procedural-coverage.json",
                        complete_bytes,
                        None,
                    ),
                ]
            )
        )
        is True
    )
    # Root-only procedural-coverage.json (no canonical path) -> False
    assert (
        _authoring_archive_has_complete_solvability_coverage(
            _make_tar_gz([("procedural-coverage.json", complete_bytes, None)])
        )
        is False
    )
    # Duplicate canonical members -> False (fail closed)
    assert (
        _authoring_archive_has_complete_solvability_coverage(
            _make_tar_gz(
                [
                    ("generic-harness/procedural-coverage.json", complete_bytes, None),
                    (
                        "./generic-harness/procedural-coverage.json",
                        complete_bytes,
                        None,
                    ),
                ]
            )
        )
        is False
    )
    # Symlink at canonical path -> False
    assert (
        _authoring_archive_has_complete_solvability_coverage(
            _make_tar_gz(
                [
                    (
                        "generic-harness/procedural-coverage.json",
                        None,
                        tarfile.SYMTYPE,
                    )
                ]
            )
        )
        is False
    )
    # Leading slash canonical path -> False (alone or alongside canonical member)
    assert (
        _authoring_archive_has_complete_solvability_coverage(
            _make_tar_gz(
                [("/generic-harness/procedural-coverage.json", complete_bytes, None)]
            )
        )
        is False
    )
    assert (
        _authoring_archive_has_complete_solvability_coverage(
            _make_tar_gz(
                [
                    ("generic-harness/procedural-coverage.json", complete_bytes, None),
                    ("/generic-harness/procedural-coverage.json", complete_bytes, None),
                ]
            )
        )
        is False
    )
    # Hardlink and directory at canonical path -> False
    assert (
        _authoring_archive_has_complete_solvability_coverage(
            _make_tar_gz(
                [("generic-harness/procedural-coverage.json", None, tarfile.LNKTYPE)]
            )
        )
        is False
    )
    assert (
        _authoring_archive_has_complete_solvability_coverage(
            _make_tar_gz(
                [("generic-harness/procedural-coverage.json", None, tarfile.DIRTYPE)]
            )
        )
        is False
    )
    # Oversize canonical member (> _AUTHORING_DOCUMENT_MAX_BYTES) -> False
    oversize = b"{" + b" " * (_AUTHORING_DOCUMENT_MAX_BYTES + 16) + b"}"
    assert (
        _authoring_archive_has_complete_solvability_coverage(
            _make_tar_gz([("generic-harness/procedural-coverage.json", oversize, None)])
        )
        is False
    )
    # Failed coverage -> False
    assert (
        _authoring_archive_has_complete_solvability_coverage(
            _make_tar_gz(
                [("generic-harness/procedural-coverage.json", failed_bytes, None)]
            )
        )
        is False
    )
    # Corrupt / non-gzip bytes -> False
    assert _authoring_archive_has_complete_solvability_coverage(b"not-a-tar") is False
    assert _authoring_archive_has_complete_solvability_coverage(None) is False


def test_solvability_step_uses_contract_fallback_when_stage_outputs_empty() -> None:
    empty_job = SimpleNamespace(stage_outputs=[])
    desktop_contract = {"modality": "chat", "environment_needs": ["desktop"]}
    sim_env = {
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
        "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.8-flash",
    }
    assert _solvability_step(empty_job, {"metadata": {}}, simulator_env=sim_env) is None
    step = _solvability_step(
        empty_job,
        {"metadata": {}},
        simulator_env=sim_env,
        contract=desktop_contract,
    )
    assert step is not None
    assert "fi.alk.harness.cli solvability" in step.command
    assert "--model vertex_ai/gemini-3.8-flash" in step.command


def test_late_evidence_digest_tracks_only_complete_procedural_coverage() -> None:
    base = _late_evidence_digest({"ok": True}, {"certified": True}, {"version": 1})
    with_failed = _late_evidence_digest(
        {"ok": True},
        {"certified": True},
        {"version": 1},
        procedural_coverage=_FAILED_COVERAGE,
    )
    with_complete = _late_evidence_digest(
        {"ok": True},
        {"certified": True},
        {"version": 1},
        procedural_coverage=_COMPLETE_COVERAGE,
    )
    assert with_failed == base
    assert with_complete != base
    assert (
        _late_evidence_digest(None, None, None, procedural_coverage=_FAILED_COVERAGE)
        == ""
    )
    assert _late_evidence_digest(
        None, None, None, procedural_coverage=_COMPLETE_COVERAGE
    )


@pytest.mark.django_db
def test_sync_failed_coverage_does_not_stamp_digest_or_refreeze_and_complete_coverage_refreezes_once(
    workspace, monkeypatch
) -> None:
    from datetime import timedelta

    from django.utils import timezone

    now = timezone.now()
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"cua-late-freeze-{uuid.uuid4().hex[:8]}",
        request_digest="d" * 64,
        schema_version="futureagi.harness-job.v1",
        payload={"metadata": {}},
        seed=1,
        scenario_count=1,
        artifact_level="traces-and-recordings",
        max_artifact_bytes=1024 * 1024,
        deadline_at=now + timedelta(hours=1),
    )
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        token_hash="u" * 64,
        fence_hash="v" * 64,
        expires_at=now + timedelta(hours=1),
        state=HostedHarnessAttempt.State.RUNNING,
    )
    files = {
        "/work/authoring/contract.json": b'{"modality":"chat","environment_needs":["desktop"]}',
        "/work/authoring/environment-bundle/environment-plan.json": b'{"runtime":{}}',
        "/work/authoring/scenarios.json": b'[{"scenario_key":"imp-1"}]',
        "/work/authoring/generic-harness/certification.json": b'{"certified":true}',
        "/work/bundle/manifest.json": b'{"schema_version":"v2"}',
        "/tmp/authoring-rerun.tar.gz": b"early-authoring-no-coverage",
    }
    sandbox = SimpleNamespace(
        fs=SimpleNamespace(download_file_stream=lambda path, timeout: (files[path],)),
        process=SimpleNamespace(exec=reading_exec(files)),
    )
    monkeypatch.setattr(
        "simulate.services.harness_usage.record_sandbox_runtime",
        lambda *args, **kwargs: None,
    )

    frozen: list[bytes] = []
    archive_calls: list[list[str]] = []

    def _store(stored_job, body, **kwargs):
        key = f"harness-authoring/{stored_job.organization_id}/{stored_job.id}.tar.gz"
        payload = dict(stored_job.payload)
        payload["metadata"] = {**payload["metadata"], "authoring_object_key": key}
        type(stored_job).no_workspace_objects.filter(id=stored_job.id).update(
            payload=payload
        )
        frozen.append(body)
        return key

    def _fake_archive(_target_job, keys, *, reason, user):
        archive_calls.append(list(keys))
        return SimpleNamespace(archived=list(keys), skipped=[])

    with (
        patch(
            "simulate.services.hosted_harness_gateway.store_authoring_archive",
            side_effect=_store,
        ),
        patch(
            "simulate.services.harness_scenario_actions.archive_scenarios",
            side_effect=_fake_archive,
        ),
    ):
        # 1. Early freeze before procedural-coverage.json exists
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        assert frozen == [b"early-authoring-no-coverage"]

        # 2. Failed 0-graded coverage appears -> MUST NOT re-freeze and MUST NOT stamp archived_for_digest
        files["/work/authoring/generic-harness/procedural-coverage.json"] = json.dumps(
            _FAILED_COVERAGE
        ).encode("utf-8")
        files["/tmp/authoring-rerun.tar.gz"] = b"should-not-freeze-failed"
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        assert frozen == [b"early-authoring-no-coverage"]
        assert archive_calls == []
        job.refresh_from_db()
        proc_item = next(
            o for o in job.stage_outputs if o.get("kind") == "procedural_coverage"
        )
        assert "archived_for_digest" not in proc_item["data"]

        # 3. Completed coverage lands -> MUST re-freeze once AND archive impossible scenarios
        files["/work/authoring/generic-harness/procedural-coverage.json"] = json.dumps(
            _COMPLETE_COVERAGE
        ).encode("utf-8")
        files["/tmp/authoring-rerun.tar.gz"] = b"final-authoring-with-coverage"
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        assert frozen == [
            b"early-authoring-no-coverage",
            b"final-authoring-with-coverage",
        ]
        assert archive_calls == [["imp-1"]]
        job.refresh_from_db()
        proc_item = next(
            o for o in job.stage_outputs if o.get("kind") == "procedural_coverage"
        )
        assert proc_item["data"].get("archived_for_digest")

        # 4. Subsequent poll with same completed coverage -> no duplicate freeze or archive
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        assert frozen == [
            b"early-authoring-no-coverage",
            b"final-authoring-with-coverage",
        ]
        assert archive_calls == [["imp-1"]]


def _launch_for_solvability_test(
    *,
    authoring_archive: bytes | None,
    stage_outputs: list[dict] | None = None,
    metadata: dict | None = None,
    extra_payload: dict | None = None,
    environment_id: uuid.UUID | None = None,
    extend_command: str | None = None,
) -> dict:
    """Exercise real HostedHarnessGateway.launch() and capture steps + env exports."""
    from datetime import timedelta

    from django.utils import timezone

    now = timezone.now()
    org_id = uuid.uuid4()
    job_id = uuid.uuid4()
    job_meta = {
        "authoring_object_key": f"harness-authoring/{org_id}/{job_id}/frozen.tar.gz",
        **(metadata or {}),
    }
    job = SimpleNamespace(
        id=job_id,
        name="",
        organization_id=org_id,
        organization=SimpleNamespace(id=org_id),
        workspace_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        environment_id=environment_id,
        fix_run_id=None,
        agent_version_id=None,
        assembled_bundle_id=None,
        run_test_id=None,
        test_execution_id=None,
        environment_version_id=None,
        suite_version_id=None,
        schema_version="futureagi.harness-job.v1",
        state=HostedHarnessJob.State.QUEUED,
        current_stage="queued",
        scenario_count=1,
        completed_count=0,
        failed_count=0,
        current_attempt_number=1,
        cancel_requested_at=None,
        cancel_reason=None,
        cancel_confirmed_at=None,
        cancel_confirmed_by="",
        deleted=False,
        deleted_at=None,
        failure=None,
        terminal_at=None,
        content_updated_at=now,
        updated_at=now,
        stage_outputs=list(stage_outputs or []),
        payload={
            "source": {"kind": "archive", "archive_artifact_id": str(uuid.uuid4())},
            "agent": {
                "connector": "http",
                "mode": "source",
                "config": {},
                "secret_refs": {},
            },
            "runtime": {"parallelism": 1, "max_duration_seconds": 3600},
            "security": {"allowed_egress_domains": []},
            "metadata": job_meta,
            **(extra_payload or {}),
        },
        deadline_at=now + timedelta(hours=1),
        bundle_digest="",
        save=MagicMock(),
        refresh_from_db=MagicMock(),
    )
    attempt = SimpleNamespace(
        id=uuid.uuid4(),
        pk=uuid.uuid4(),
        job_id=job_id,
        job=job,
        attempt_number=2,
        provider_ref="sbx-solv",
        state=HostedHarnessAttempt.State.PROVISIONING,
        source_digest="",
        bundle_digest="",
        updated_at=now,
        save=MagicMock(),
        refresh_from_db=MagicMock(),
    )
    captured: dict = {"command": None, "steps": (), "env": {}}

    def _fake_exec_session(_session, req):
        captured["command"] = req.command
        captured["steps"] = req.steps
        captured["env"] = dict(req.env or {})
        return SimpleNamespace(cmd_id="cmd-1")

    sandbox = SimpleNamespace(
        id="sbx-solv",
        fs=SimpleNamespace(upload_file=lambda *_a, **_kw: None),
        process=SimpleNamespace(
            exec=lambda *_a, **_kw: SimpleNamespace(exit_code=0, result=""),
            create_session=lambda *_a, **_kw: None,
            execute_session_command=_fake_exec_session,
        ),
    )
    gateway = object.__new__(HostedHarnessGateway)
    gateway._provider_error = None
    gateway.client = SimpleNamespace(
        name="e2b",
        runtime_name="snap-1",
        runtime_digest="sha256:snap",
        max_egress_domains=50,
        create_timeout_seconds=120,
        create=lambda _spec, **_kw: sandbox,
        renew_ttl=lambda *_a, **_kw: None,
    )
    gateway._delete_superseded_sandboxes = MagicMock()
    gateway._delete_superseded_attempts_by_ids = MagicMock()
    gateway._acquire_slot_inline_for_launch = MagicMock(return_value="slot-1")

    capability = SimpleNamespace(
        attempt=attempt, admitted_parallelism=1, document={"token": "tok"}
    )
    capacity = SimpleNamespace(
        snapshot_name="snap-1",
        snapshot_digest="sha256:snap",
        cpu_units=2,
        memory_mb=4096,
        disk_gb=20,
    )
    qs = MagicMock()
    qs.get.return_value = job
    qs.select_for_update.return_value.get.return_value = job
    qs.select_for_update.return_value.filter.return_value.first.return_value = job
    qs.filter.return_value.first.return_value = job
    qs.filter.return_value.update.return_value = 1
    qs.filter.return_value.values.return_value.first.return_value = {
        "deleted": job.deleted,
        "cancel_requested_at": job.cancel_requested_at,
        "state": job.state,
    }

    patches = [
        patch.object(HostedHarnessJob, "no_workspace_objects", qs),
        patch.object(HostedHarnessJob._base_manager, "filter", qs.filter),
        patch(
            "simulate.services.hosted_harness_gateway.slot_lease_heartbeat",
            side_effect=lambda *_a, **_kw: nullcontext(),
        ),
        patch(
            "simulate.services.hosted_harness_gateway.prepare_launch_before_sandbox",
            return_value=(job, 1, []),
        ),
        patch(
            "simulate.services.hosted_harness_gateway.refresh_acquiring_lease",
            return_value=True,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.activate_slot",
            return_value=True,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.renew_slot_lease",
            return_value=True,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.launched_attempt",
            return_value=None,
        ),
        patch(
            "simulate.services.phone_telephony.refuse_while_platform_telephony_paused",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_versioning.validation.certify_only",
            return_value=False,
        ),
        patch(
            "simulate.services.harness_versioning.validation.reading_only",
            return_value=False,
        ),
        patch(
            "simulate.services.harness_versioning.validation.proving_only",
            return_value=False,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.reviewed_builds.launch_material",
            return_value=None,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.reviewed_builds.controller_args",
            return_value="/work/job.json",
        ),
        patch(
            "simulate.services.harness_versioning.assembly.peek_certify_wait",
            return_value=None,
        ),
        patch("simulate.services.hosted_harness_gateway._mark_stage"),
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            return_value=(b"src-tar", "a" * 40),
        ),
        patch(
            "simulate.services.hosted_harness_gateway._prepare_assembly",
            return_value=(None, None),
        ),
        patch(
            "simulate.services.hosted_harness_gateway._authoring_archive_for",
            return_value=authoring_archive,
        ),
        patch(
            "simulate.services.harness_designs.design_launch_for",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_releases.release_launch_for",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_releases.adaptation_launch_for",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_releases.customization_launch_for",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_releases.adaptation_of",
            return_value=None,
        ),
        patch(
            "simulate.services.public_benchmark_runtime.e2b_jobs.benchmark_launch_for",
            return_value=None,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.resolve_authored_connector",
            side_effect=lambda p, _a: p,
        ),
        patch(
            "simulate.services.hosted_harness_gateway._platform_simulator_material",
            return_value={
                "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
                "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.8-flash",
            },
        ),
        patch(
            "simulate.services.hosted_harness_gateway._extend_command_for",
            return_value=extend_command,
        ),
        patch(
            "simulate.services.hosted_harness_gateway._seed_contract_for",
            return_value=None,
        ),
        patch("simulate.services.hosted_harness_gateway._read_connected_profile"),
        patch("simulate.services.harness_agent_versions.stamp_built_commit"),
        patch(
            "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
            return_value={},
        ),
        patch("simulate.services.rl_runs.policy_launch", return_value=None),
        patch(
            "simulate.services.hosted_harness_gateway._provider_import_authoring_material",
            return_value=({}, ""),
        ),
        patch(
            "simulate.services.harness_capacity.configured_capacity",
            return_value=capacity,
        ),
        patch(
            "simulate.services.hosted_harness_gateway._resolved_egress_domains",
            return_value=set(),
        ),
        patch(
            "simulate.services.hosted_harness_gateway._authoring_egress_domains",
            return_value=set(),
        ),
        patch("simulate.services.hosted_harness_gateway._validate_egress_domains"),
        patch(
            "simulate.services.hosted_harness_gateway._validate_resolved_egress_domains",
            side_effect=lambda domains, **_kw: set(domains),
        ),
        patch(
            "simulate.services.hosted_harness_gateway._plan_observability_export",
            return_value=SimpleNamespace(
                secrets=(), egress_domains=None, redaction_values=()
            ),
        ),
        patch(
            "simulate.services.hosted_harness_gateway._simulation_mark",
            return_value=(None, False),
        ),
        patch(
            "simulate.services.hosted_harness_gateway.prepare_dispatch_payload",
            side_effect=lambda p, *_a, **_kw: p,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.scope_dispatch_to_rerun",
            side_effect=lambda p: p,
        ),
        patch(
            "simulate.services.hosted_harness_gateway._with_used_scenario_keys",
            side_effect=lambda p, _j: p,
        ),
        patch(
            "simulate.services.hosted_harness_gateway._with_simulation_mark",
            side_effect=lambda p, _m: p,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.register_attempt",
            return_value=capability,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.scope_dispatch_to_registered",
            side_effect=lambda p, _j: p,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.HostedHarnessGateway._finish_refused_cleanup",
            return_value=None,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.HostedHarnessGateway._record_created_sandbox",
            return_value=True,
        ),
        patch(
            "simulate.services.hosted_harness_gateway.ensure_conversation",
            return_value=SimpleNamespace(id=uuid.uuid4()),
        ),
        patch(
            "simulate.services.hosted_harness_gateway.HostedHarnessConversationLease.no_workspace_objects",
            MagicMock(),
        ),
        patch("simulate.services.harness_usage.record_sandbox_runtime"),
        patch("simulate.services.hosted_harness_gateway.mount_credential_files"),
        patch(
            "simulate.services.hosted_harness_gateway.activate_attempt_capability",
            return_value=capability,
        ),
        patch(
            "simulate.services.hosted_harness_gateway._alk_source_overlay",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_design_review.approved_seed_key",
            return_value="",
        ),
        patch(
            "simulate.services.hosted_harness_gateway.claim_dispatch",
            return_value=True,
        ),
        patch("simulate.services.hosted_harness_gateway._store_entrypoint_command_id"),
        patch(
            "simulate.services.hosted_harness_gateway._claim_stands_after_submission",
            return_value=True,
        ),
        patch("simulate.services.hosted_harness_gateway._resume_follow_up"),
    ]
    with ExitStack() as stack:
        for ctx in patches:
            stack.enter_context(ctx)
        gateway.launch(job, endpoint_base_url="https://api.example.com")
    return captured


def test_checkpoint_retry_reruns_solvability_when_archive_lacks_or_has_failed_coverage() -> (
    None
):
    desktop_contract = {"modality": "chat", "environment_needs": ["desktop"]}
    contract_bytes = json.dumps(desktop_contract).encode("utf-8")
    stage_outputs = [{"kind": "contract", "data": desktop_contract}]

    # 1. Defect 2 repro: frozen archive without procedural-coverage.json MUST rerun solvability
    archive_no_cov = _make_tar_gz([("contract.json", contract_bytes, None)])
    retried = _launch_for_solvability_test(
        authoring_archive=archive_no_cov, stage_outputs=stage_outputs
    )
    assert "fi.alk.harness.cli solvability" in retried["command"]
    assert retried["env"].get("ALK_REQUIRE_SOLVABILITY_COVERAGE") == "1"
    cmds = [step.command for step in retried["steps"]]
    rm_idx = next(
        i
        for i, c in enumerate(cmds)
        if "rm -f /work/authoring/generic-harness/procedural-coverage.json" in c
    )
    bundle_idx = next(i for i, c in enumerate(cmds) if "bundle_author_v2" in c)
    solv_idx = next(i for i, c in enumerate(cmds) if "cli solvability" in c)
    entry_idx = next(i for i, c in enumerate(cmds) if "hosted_entrypoint" in c)
    assert rm_idx < bundle_idx < solv_idx < entry_idx
    assert retried["steps"][rm_idx].harness is False

    # 2. Archive containing failed (runner_fatal) coverage MUST rerun solvability
    archive_failed_cov = _make_tar_gz(
        [
            ("contract.json", contract_bytes, None),
            (
                "generic-harness/procedural-coverage.json",
                json.dumps(_FAILED_COVERAGE).encode("utf-8"),
                None,
            ),
        ]
    )
    retried_failed = _launch_for_solvability_test(
        authoring_archive=archive_failed_cov, stage_outputs=stage_outputs
    )
    assert "fi.alk.harness.cli solvability" in retried_failed["command"]
    assert retried_failed["env"].get("ALK_REQUIRE_SOLVABILITY_COVERAGE") == "1"

    # 3. Archive containing completed coverage MUST skip solvability on valid resume
    archive_complete_cov = _make_tar_gz(
        [
            ("contract.json", contract_bytes, None),
            (
                "generic-harness/procedural-coverage.json",
                json.dumps(_COMPLETE_COVERAGE).encode("utf-8"),
                None,
            ),
        ]
    )
    resumed_ok = _launch_for_solvability_test(
        authoring_archive=archive_complete_cov, stage_outputs=stage_outputs
    )
    assert "fi.alk.harness.cli solvability" not in resumed_ok["command"]
    assert (
        "rm -f /work/authoring/generic-harness/procedural-coverage.json"
        not in resumed_ok["command"]
    )
    assert "ALK_REQUIRE_SOLVABILITY_COVERAGE" not in resumed_ok["env"]

    # 4. Archive-only contract fallback (stage_outputs empty) STILL schedules solvability
    archive_only_contract = _launch_for_solvability_test(
        authoring_archive=archive_no_cov, stage_outputs=[]
    )
    assert "fi.alk.harness.cli solvability" in archive_only_contract["command"]
    assert archive_only_contract["env"].get("ALK_REQUIRE_SOLVABILITY_COVERAGE") == "1"


def test_extend_clears_stale_coverage_before_extend_and_bundle_steps() -> None:
    desktop_contract = {"modality": "chat", "environment_needs": ["desktop"]}
    archive_complete_cov = _make_tar_gz(
        [
            ("contract.json", json.dumps(desktop_contract).encode("utf-8"), None),
            (
                "generic-harness/procedural-coverage.json",
                json.dumps(_COMPLETE_COVERAGE).encode("utf-8"),
                None,
            ),
        ]
    )
    extended = _launch_for_solvability_test(
        authoring_archive=archive_complete_cov,
        stage_outputs=[{"kind": "contract", "data": desktop_contract}],
        extend_command="python -m fi.alk.harness.extend_scenarios --count 5",
    )
    cmds = [step.command for step in extended["steps"]]
    rm_idx = next(
        i
        for i, c in enumerate(cmds)
        if "rm -f /work/authoring/generic-harness/procedural-coverage.json" in c
    )
    ext_idx = next(i for i, c in enumerate(cmds) if "extend_scenarios" in c)
    bundle_idx = next(i for i, c in enumerate(cmds) if "bundle_author_v2" in c)
    solv_idx = next(i for i, c in enumerate(cmds) if "cli solvability" in c)
    assert rm_idx < ext_idx < bundle_idx < solv_idx
    assert extended["env"].get("ALK_REQUIRE_SOLVABILITY_COVERAGE") == "1"


def test_simulation_only_existing_env_and_non_cua_unaffected_by_retry_solvability_gate(
    settings,
) -> None:
    desktop_contract = {"modality": "chat", "environment_needs": ["desktop"]}
    archive_no_cov = _make_tar_gz(
        [("contract.json", json.dumps(desktop_contract).encode("utf-8"), None)]
    )
    stage_outputs = [{"kind": "contract", "data": desktop_contract}]

    # Selected-call rerun of a build job (rerun_execution_keys set) must NOT run solvability
    call_rerun = _launch_for_solvability_test(
        authoring_archive=archive_no_cov,
        stage_outputs=stage_outputs,
        metadata={RERUN_EXECUTION_KEYS: ["sc-1"]},
    )
    assert "fi.alk.harness.cli solvability" not in call_rerun["command"]
    assert (
        "rm -f /work/authoring/generic-harness/procedural-coverage.json"
        not in call_rerun["command"]
    )
    assert "ALK_REQUIRE_SOLVABILITY_COVERAGE" not in call_rerun["env"]

    # Simulation-only run (tested independently with environment_id=None) must NOT run solvability
    sim_only = _launch_for_solvability_test(
        authoring_archive=archive_no_cov,
        stage_outputs=stage_outputs,
        metadata={"simulation_only": True},
        environment_id=None,
    )
    assert "fi.alk.harness.cli solvability" not in sim_only["command"]
    assert "ALK_REQUIRE_SOLVABILITY_COVERAGE" not in sim_only["env"]

    # Existing-environment run (tested independently with simulation_only=False) must NOT run solvability
    existing_env = _launch_for_solvability_test(
        authoring_archive=archive_no_cov,
        stage_outputs=stage_outputs,
        metadata={},
        environment_id=uuid.uuid4(),
    )
    assert "fi.alk.harness.cli solvability" not in existing_env["command"]
    assert "ALK_REQUIRE_SOLVABILITY_COVERAGE" not in existing_env["env"]

    # Live-site CUA build retry must NOT run solvability
    live_cua = _launch_for_solvability_test(
        authoring_archive=archive_no_cov,
        stage_outputs=stage_outputs,
        extra_payload={"browser": {"allowed_sites": ["live.example.com"]}},
    )
    assert "fi.alk.harness.cli solvability" not in live_cua["command"]
    assert (
        "rm -f /work/authoring/generic-harness/procedural-coverage.json"
        not in live_cua["command"]
    )
    assert "ALK_REQUIRE_SOLVABILITY_COVERAGE" not in live_cua["env"]

    # Non-CUA (voice) build retry must NOT run solvability
    voice_contract = {"modality": "voice"}
    voice_retry = _launch_for_solvability_test(
        authoring_archive=_make_tar_gz(
            [("contract.json", json.dumps(voice_contract).encode("utf-8"), None)]
        ),
        stage_outputs=[{"kind": "contract", "data": voice_contract}],
    )
    assert "fi.alk.harness.cli solvability" not in voice_retry["command"]
    assert "ALK_REQUIRE_SOLVABILITY_COVERAGE" not in voice_retry["env"]

    # Kill-switch off must NOT run solvability
    settings.ALK_CUA_SOLVABILITY_ENABLED = False
    disabled = _launch_for_solvability_test(
        authoring_archive=archive_no_cov, stage_outputs=stage_outputs
    )
    assert "fi.alk.harness.cli solvability" not in disabled["command"]
    assert "ALK_REQUIRE_SOLVABILITY_COVERAGE" not in disabled["env"]


@pytest.mark.parametrize(
    ("env_vars", "simulator_env", "expected_model"),
    [
        pytest.param(
            {},
            {
                "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
                "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash",
            },
            "vertex_ai/gemini-3.7-flash",
            id="prod-default-preserves-harness-model",
        ),
        pytest.param(
            {"ALK_HOSTED_AGENTCC_MODEL": "vertex_ai/gemini-3.8-flash"},
            {
                "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
                "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.8-flash",
            },
            "vertex_ai/gemini-3.8-flash",
            id="dev-3.8-flash-bug-30",
        ),
        pytest.param(
            {"ALK_HOSTED_AGENTCC_MODEL": "vertex_ai/gemini-3.8-flash"},
            {
                "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
                "ALK_HARNESS_MODEL": "claude-sonnet-4-6",
            },
            "vertex_ai/gemini-3.8-flash",
            id="agentcc-model-preferred-over-non-cua-harness-model",
        ),
        pytest.param(
            {},
            {"SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash"},
            "vertex_ai/gemini-3.8-flash",
            id="simulator-llm-model-only-fallback",
        ),
    ],
)
def test_solvability_step_model_is_always_in_sandbox_model_allowlist(
    monkeypatch, env_vars, simulator_env, expected_model
) -> None:
    import shlex

    monkeypatch.delenv("ALK_HOSTED_AGENTCC_MODEL", raising=False)
    for key, value in env_vars.items():
        monkeypatch.setenv(key, value)

    cua_job = SimpleNamespace(
        id=uuid.uuid4(),
        stage_outputs=[
            {
                "kind": "contract",
                "data": {"modality": "chat", "environment_needs": ["desktop"]},
            }
        ],
    )
    step = _solvability_step(cua_job, {"metadata": {}}, simulator_env=simulator_env)
    assert step is not None

    tokens = shlex.split(step.command)
    model_arg = tokens[tokens.index("--model") + 1]
    allowlist = [m for m in _sandbox_model_allowlist(simulator_env) if m]
    assert model_arg == expected_model
    assert model_arg in allowlist
    assert _solvability_model(simulator_env) == expected_model


def test_solvability_step_skips_when_sandbox_allowlist_is_empty(monkeypatch) -> None:
    monkeypatch.delenv("ALK_HOSTED_AGENTCC_MODEL", raising=False)
    cua_job = SimpleNamespace(
        id=uuid.uuid4(),
        stage_outputs=[
            {
                "kind": "contract",
                "data": {"modality": "chat", "environment_needs": ["desktop"]},
            }
        ],
    )

    assert _solvability_model({}) is None
    assert _solvability_step(cua_job, {"metadata": {}}, simulator_env={}) is None


def test_solvability_step_shell_quotes_model_argument(monkeypatch) -> None:
    monkeypatch.delenv("ALK_HOSTED_AGENTCC_MODEL", raising=False)
    cua_job = SimpleNamespace(
        id=uuid.uuid4(),
        stage_outputs=[
            {
                "kind": "contract",
                "data": {"modality": "chat", "environment_needs": ["desktop"]},
            }
        ],
    )
    sim_env = {"SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash;echo_pwned"}
    step = _solvability_step(cua_job, {"metadata": {}}, simulator_env=sim_env)
    assert step is not None
    assert "--model 'vertex_ai/gemini-3.8-flash;echo_pwned'" in step.command


def test_solvability_model_matches_ephemeral_key_issued_models(monkeypatch) -> None:
    import shlex

    from simulate.services.hosted_harness_gateway import _mint_ephemeral_sandbox_key

    monkeypatch.setenv("ALK_HOSTED_AGENTCC_MODEL", "vertex_ai/gemini-3.8-flash")
    simulator_env = {
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
        "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.8-flash",
        "AGENTCC_API_KEY": "sk-platform-shared",
    }
    captured_models: list[str] = []

    def _fake_issue(*, models, **_kwargs):
        captured_models.extend(m for m in models if m)
        return SimpleNamespace(api_key="sk-ephemeral", key_id="key-1")

    with patch(
        "simulate.services.sandbox_ephemeral_key.issue_platform_sandbox_key",
        side_effect=_fake_issue,
    ):
        updated_env, key_id = _mint_ephemeral_sandbox_key(
            simulator_env, run_id="run-bug30"
        )

    assert key_id == "key-1"
    cua_job = SimpleNamespace(
        id=uuid.uuid4(),
        stage_outputs=[
            {
                "kind": "contract",
                "data": {"modality": "chat", "environment_needs": ["desktop"]},
            }
        ],
    )
    step = _solvability_step(cua_job, {"metadata": {}}, simulator_env=updated_env)
    assert step is not None
    tokens = shlex.split(step.command)
    solvability_model = tokens[tokens.index("--model") + 1]
    assert solvability_model == "vertex_ai/gemini-3.8-flash"
    assert solvability_model in captured_models
