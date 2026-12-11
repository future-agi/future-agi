"""Tests for Step 5.4: post-seal solvability launch, coverage sync, archiving 0% impossible
keys once per suite digest, and filtering 100% trivial keys from RL while keeping them in eval."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services import rl_sessions
from simulate.services.harness_scenario_actions import ARCHIVE_KEYS_MAX
from simulate.services.hosted_harness import HostedHarnessError, exclude_from_suite
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    _solvability_step,
)
from simulate.tests.sandbox_reads import reading_exec


class _FakeSandboxFS:
    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = dict(files)

    def download_file(self, path: str, timeout: int = 30) -> bytes:
        if path not in self._files:
            raise FileNotFoundError(path)
        return self._files[path]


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
    step = _solvability_step(cua_job, sim_payload)
    assert step is not None
    assert "fi.alk.harness.cli solvability" in step.command
    assert "--k 4" in step.command
    assert "--per-category 2" in step.command

    # Explicit kill-switch disables the step cleanly
    settings.ALK_CUA_SOLVABILITY_ENABLED = False
    assert _solvability_step(cua_job, sim_payload) is None
    settings.ALK_CUA_SOLVABILITY_ENABLED = True

    # Live site -> no solvability step
    live_payload = {"browser": {"allowed_sites": ["live.example.com"]}, "metadata": {}}
    assert _solvability_step(cua_job, live_payload) is None

    # Voice/chat job -> no solvability step
    voice_job = SimpleNamespace(
        stage_outputs=[{"kind": "contract", "data": {"modality": "voice"}}]
    )
    assert _solvability_step(voice_job, {"metadata": {}}) is None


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
    # Progress documents are read through bounded execs, not downloads.
    sandbox = SimpleNamespace(
        fs=_FakeSandboxFS(files),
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
