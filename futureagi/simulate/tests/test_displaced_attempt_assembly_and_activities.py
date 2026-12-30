"""Tests ensuring displaced attempts cannot fill bundles, resume, or cancel."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAssembledBundle,
    HarnessEnvironmentVersion,
    HarnessSuiteVersion,
    HostedHarnessJob,
)
from simulate.models.harness_versioning import VersionOrigin, VersionStatus
from simulate.services.harness_versioning import assembly
from simulate.services.hosted_harness import (
    create_hosted_job,
    register_attempt,
    revoke_prior_attempt_credentials,
)
from simulate.temporal.activities.hosted_harness_gateway import (
    cancel_hosted_harness_attempt,
    recover_or_release_hosted_harness_launch,
)
from simulate.temporal.types.hosted_harness_gateway import (
    HostedHarnessAttemptInput,
    HostedHarnessLaunchRecoveryInput,
)
from simulate.tests.test_connected_source_lifecycle import _connector_payload
from simulate.tests.test_harness_designs import _archive
from simulate.tests.test_rerun_calls_in_run import BASE_URL

pytestmark = pytest.mark.django_db(transaction=True)


def _make_job_and_attempt(user, workspace, settings, *, key: str):
    settings.HARNESS_VERSIONING_ENABLED = False
    job, _ = create_hosted_job(
        user.organization,
        _connector_payload("repo", user, workspace),
        idempotency_key=key,
        workspace=workspace,
    )
    attempt = register_attempt(
        job.pk, endpoint_base_url=BASE_URL, provider_ref=f"sbx-{key}"
    ).attempt
    job.refresh_from_db()
    return job, attempt


def _make_pending_bundle(job: HostedHarnessJob) -> HarnessAssembledBundle:
    agent_def = AgentDefinition.no_workspace_objects.create(
        agent_name=f"bundle-agent-{uuid4().hex[:8]}",
        organization=job.organization,
        workspace=job.workspace,
        inbound=False,
    )
    agent_ver = AgentVersion.no_workspace_objects.create(
        agent_definition=agent_def,
        organization=job.organization,
        workspace=job.workspace,
        version_number=1,
        version_name="v1",
        configuration_snapshot={},
        commit_message="test",
        description="v1",
    )
    env_ver = HarnessEnvironmentVersion.no_workspace_objects.create(
        job=job,
        organization=job.organization,
        status=VersionStatus.ACTIVE,
        origin=VersionOrigin.AUTHORING,
        hash="e" * 64,
        archive_object_key="env.tar.gz",
        archive_sha256="a" * 64,
        archive_size=10,
    )
    suite_ver = HarnessSuiteVersion.no_workspace_objects.create(
        job=job,
        organization=job.organization,
        status=VersionStatus.ACTIVE,
        origin=VersionOrigin.AUTHORING,
        hash="s" * 64,
        archive_object_key="suite.tar.gz",
        archive_sha256="b" * 64,
        archive_size=10,
    )
    bundle = HarnessAssembledBundle._base_manager.create(
        organization=job.organization,
        job=job,
        agent_version=agent_ver,
        environment_version=env_ver,
        suite_version=suite_ver,
        assembly_key=f"key-{uuid4().hex}",
        state=HarnessAssembledBundle.State.PENDING,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        assembled_bundle=bundle
    )
    job.assembled_bundle_id = bundle.id
    return bundle


def test_displaced_attempt_cannot_claim_or_fill_assembled_bundle(
    user, workspace, settings
):
    job, attempt = _make_job_and_attempt(
        user, workspace, settings, key="fill-displaced"
    )
    bundle = _make_pending_bundle(job)
    digest = "a" * 64
    manifest = {"digest": digest, "files": ["manifest.json"]}

    # Revoke the attempt before fill_bundle runs -> claim must be rejected.
    revoke_prior_attempt_credentials(job)
    sandbox = MagicMock()
    assembly.fill_bundle(job, attempt, sandbox, manifest)

    bundle.refresh_from_db()
    job.refresh_from_db()
    assert bundle.state == HarnessAssembledBundle.State.PENDING
    assert job.bundle_digest is None
    sandbox.fs.upload_file.assert_not_called()


def test_fill_bundle_aborts_publication_when_displaced_during_io(
    user, workspace, settings, monkeypatch
):
    job, attempt = _make_job_and_attempt(user, workspace, settings, key="fill-mid-io")
    bundle = _make_pending_bundle(job)
    digest = "b" * 64
    cert = {"bundle_digest": digest, "runtime": {"harness_version": "1.0.0"}}
    sealed_files = {
        "manifest.json": json.dumps({"digest": digest}).encode(),
        "certificate.json": json.dumps(cert).encode(),
    }
    archive_bytes = _archive(sealed_files)

    def _exec_and_displace(_cmd, timeout=None):
        revoke_prior_attempt_credentials(job)
        return SimpleNamespace(exit_code=0, stdout="", stderr="")

    sandbox = SimpleNamespace(
        fs=SimpleNamespace(
            upload_file=MagicMock(),
            download_file_stream=lambda _path, timeout=None: (archive_bytes,),
        ),
        process=SimpleNamespace(exec=_exec_and_displace),
    )
    put_archive = MagicMock()
    monkeypatch.setattr(assembly.archives, "put_archive", put_archive)
    monkeypatch.setattr(assembly, "bundle_paths", lambda _m: ["manifest.json"])
    monkeypatch.setattr(assembly, "_filled_files", lambda _a, _p: sealed_files)
    monkeypatch.setattr(assembly, "sealed_certificate", lambda _s: cert)
    monkeypatch.setattr(assembly, "certifies_bundle", lambda _s: True)
    monkeypatch.setattr(assembly, "manifest_facts", lambda _s: (digest, "1.0.0"))
    monkeypatch.setattr(assembly, "certify_warnings", lambda _sbx: [])

    assembly.fill_bundle(job, attempt, sandbox, {"digest": digest})

    bundle.refresh_from_db()
    job.refresh_from_db()
    assert bundle.state == HarnessAssembledBundle.State.PENDING
    assert job.bundle_digest is None
    put_archive.assert_not_called()


def test_mark_failed_skips_displaced_attempt(user, workspace, settings):
    job, attempt = _make_job_and_attempt(
        user, workspace, settings, key="mark-failed-displaced"
    )
    bundle = _make_pending_bundle(job)
    payload = dict(job.payload or {})
    meta = dict(payload.get("metadata") or {})
    meta["assembly"] = {"outcome": "miss"}
    payload["metadata"] = meta
    job.payload = payload
    job.save(update_fields=["payload", "updated_at"])

    revoke_prior_attempt_credentials(job)
    assembly.mark_failed(
        job,
        {"code": "failed", "message": "stale failure"},
        attempt=attempt,
    )

    bundle.refresh_from_db()
    assert bundle.state == HarnessAssembledBundle.State.PENDING


def test_launch_recovery_does_not_resume_revoked_attempt(user, workspace, settings):
    job, attempt = _make_job_and_attempt(
        user, workspace, settings, key="recover-revoked"
    )
    # Control: an active, non-revoked attempt IS resumed.
    resumed = asyncio.run(
        recover_or_release_hosted_harness_launch(
            HostedHarnessLaunchRecoveryInput(job_id=str(job.id), slot_id="")
        )
    )
    assert resumed.attempt_id == str(attempt.id)

    # Once revoked (e.g. build retry or Continue before replacement registers),
    # launch recovery must NOT resume the revoked attempt.
    revoke_prior_attempt_credentials(job)
    after_revoke = asyncio.run(
        recover_or_release_hosted_harness_launch(
            HostedHarnessLaunchRecoveryInput(job_id=str(job.id), slot_id="")
        )
    )
    assert after_revoke.attempt_id is None


def test_cancel_activity_ignores_revoked_attempt_at_same_attempt_number(
    user, workspace, settings
):
    job, attempt = _make_job_and_attempt(
        user, workspace, settings, key="cancel-revoked"
    )
    revoke_prior_attempt_credentials(job)

    with patch(
        "simulate.services.hosted_harness_gateway.HostedHarnessGateway.cancel"
    ) as mock_cancel:
        result = asyncio.run(
            cancel_hosted_harness_attempt(
                HostedHarnessAttemptInput(attempt_id=str(attempt.id))
            )
        )

    assert result.done is True
    assert result.state == str(HostedHarnessJob.State.CANCELED)
    mock_cancel.assert_not_called()
