"""Tests for Step 3.10: CUA certification ingestion into stage_outputs and projection."""

from __future__ import annotations

import io
import json
import tarfile
import uuid
from types import SimpleNamespace

import pytest

from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services.browser_surface import (
    SurfaceValidationError,
    validate_surface_metadata,
)
from simulate.services.harness_environment import _world_section_with_surface
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    authoring_stage_outputs_from_archive,
)
from simulate.tests.sandbox_reads import reading_exec


class _FakeSandboxFS:
    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = dict(files)

    def download_file(self, path: str, timeout: int = 30) -> bytes:
        if path not in self._files:
            raise FileNotFoundError(path)
        return self._files[path]


def _make_sandbox(files: dict[str, bytes]) -> SimpleNamespace:
    # Progress documents are read through bounded execs, not downloads.
    return SimpleNamespace(
        fs=_FakeSandboxFS(files),
        process=SimpleNamespace(exec=reading_exec(files)),
    )


@pytest.mark.django_db
def test_sync_authoring_progress_ingests_and_replaces_cua_certification_without_duplicates(
    workspace,
) -> None:
    from datetime import timedelta

    from django.utils import timezone

    now = timezone.now()
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"cua-cert-{uuid.uuid4().hex[:8]}",
        request_digest="b" * 64,
        schema_version="futureagi.harness-job.v1",
        payload={
            "metadata": {
                "surface_works_by": "page",
                "simulated_sites": [
                    {"name": "Taskly", "host": "taskly.acme.test", "pages": 2}
                ],
            }
        },
        seed=1,
        scenario_count=5,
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

    cert_v1 = {
        "schema_version": "alk.cua-certification.v1",
        "certified": False,
        "checks": [
            {
                "name": "reset_idempotency",
                "status": "passed",
                "passed": True,
                "duration_ms": 200,
                "detail": "ok",
            },
            {
                "name": "zero_action_baseline",
                "status": "failed",
                "passed": False,
                "duration_ms": 150,
                "detail": "passed at baseline",
            },
        ],
    }
    cert_v2 = {
        "schema_version": "alk.cua-certification.v1",
        "certified": True,
        "checks": [
            {
                "name": "reset_idempotency",
                "status": "passed",
                "passed": True,
                "duration_ms": 200,
                "detail": "ok",
            },
            {
                "name": "zero_action_baseline",
                "status": "passed",
                "passed": True,
                "duration_ms": 180,
                "detail": "ok",
            },
            {
                "name": "reference_rollout",
                "status": "passed",
                "passed": True,
                "duration_ms": 900,
                "detail": "ok",
            },
            {
                "name": "cheat_spoof_probe",
                "status": "passed",
                "passed": True,
                "duration_ms": 400,
                "detail": "ok",
            },
        ],
    }

    HostedHarnessGateway._sync_authoring_progress(
        attempt,
        _make_sandbox(
            {
                "/work/authoring/generic-harness/cua-certification.json": json.dumps(
                    cert_v1
                ).encode("utf-8")
            }
        ),
    )
    job.refresh_from_db()
    cert_items = [o for o in job.stage_outputs if o.get("kind") == "cua_certification"]
    assert len(cert_items) == 1
    assert cert_items[0]["data"]["certified"] is False

    # Re-sync replaces previous item; never duplicates
    HostedHarnessGateway._sync_authoring_progress(
        attempt,
        _make_sandbox(
            {
                "/work/authoring/generic-harness/cua-certification.json": json.dumps(
                    cert_v2
                ).encode("utf-8")
            }
        ),
    )
    job.refresh_from_db()
    cert_items = [o for o in job.stage_outputs if o.get("kind") == "cua_certification"]
    assert len(cert_items) == 1
    assert cert_items[0]["data"]["certified"] is True

    # World surface projection reads certification from stage_outputs
    world = _world_section_with_surface(
        job,
        environment=None,
        personas=[],
        stores=[],
        contract={"modality": "chat", "environment_needs": ["browser"]},
        rules={},
    )
    assert world is not None
    summary = world["surface"]
    assert summary["cua_certification"]["certified"] is True
    assert summary["cua_certification"]["passed_count"] == 4
    assert summary["cua_certification"]["total_checks"] == 4


def test_authoring_stage_outputs_from_archive_extracts_cua_certification_and_coverage() -> (
    None
):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path, doc in (
            (
                "generic-harness/cua-certification.json",
                {
                    "schema_version": "alk.cua-certification.v1",
                    "certified": True,
                    "checks": [
                        {
                            "name": "reset_idempotency",
                            "status": "passed",
                            "passed": True,
                        }
                    ],
                },
            ),
            (
                "generic-harness/procedural-coverage.json",
                {
                    "schema_version": "alk.pass-at-k-filter.v1",
                    "k": 4,
                    "total_evaluated": 8,
                    "kept_count": 5,
                    "dropped_impossible_count": 1,
                    "dropped_trivial_count": 2,
                    "excluded": ["s-imp"],
                    "rl_excluded": ["s-imp", "s-triv-1", "s-triv-2"],
                },
            ),
        ):
            raw = json.dumps(doc).encode("utf-8")
            info = tarfile.TarInfo(name=path)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))

    outputs = authoring_stage_outputs_from_archive(buf.getvalue())
    by_kind = {item["kind"]: item for item in outputs}
    assert by_kind["cua_certification"]["data"]["certified"] is True
    assert by_kind["procedural_coverage"]["data"]["kept_count"] == 5


def test_user_supplied_cua_certification_and_procedural_coverage_still_rejected() -> (
    None
):
    for key in ("cua_certification", "procedural_coverage"):
        with pytest.raises(SurfaceValidationError) as exc_info:
            validate_surface_metadata({key: {"certified": True}})
        assert key in exc_info.value.errors
