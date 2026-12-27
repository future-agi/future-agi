"""Only the current attempt can publish an authoring poll."""

import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import transaction

from simulate.models import HostedHarnessJob, HostedHarnessScenario
from simulate.services import hosted_harness_gateway as gateway_service
from simulate.services.harness_scenarios import index_scenarios
from simulate.services.hosted_harness import create_hosted_job, register_attempt
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.tests.sandbox_reads import reading_exec
from simulate.tests.test_connected_source_lifecycle import _connector_payload
from simulate.tests.test_harness_designs import _archive
from simulate.tests.test_hosted_harness_gateway import (
    _sandbox_holding,
    _stored_metadata,
    _write_metadata,
)
from simulate.tests.test_hosted_harness_gateway import memory_storage as memory_storage
from simulate.tests.test_rerun_calls_in_run import BASE_URL, _persona

pytestmark = pytest.mark.django_db


@pytest.fixture
def attempt(user, workspace, settings):
    settings.HARNESS_VERSIONING_ENABLED = False
    job, _ = create_hosted_job(
        user.organization,
        _connector_payload("repo", user, workspace),
        idempotency_key="attempt-publication",
        workspace=workspace,
    )
    return register_attempt(
        job.pk, endpoint_base_url=BASE_URL, provider_ref="sandbox-1"
    ).attempt


@contextmanager
def _revoked(attempt):
    # Roll back the rerun boundary so the control can publish the very same input.
    with transaction.atomic():
        HostedHarnessJob.no_workspace_objects.filter(pk=attempt.job_id).update(
            credentials_revoked_through=attempt.attempt_number
        )
        yield
        transaction.set_rollback(True)


def test_displaced_poll_does_not_freeze_the_archive_or_store_its_contract(
    attempt,
    monkeypatch,
    memory_storage,  # noqa: F811
):
    job = attempt.job
    files = {
        "contract.json": b'{"modality":"text"}',
        "scenarios.json": json.dumps([_persona("authored")]).encode(),
    }
    body = _archive(files)
    sandbox_files = {
        **{"/work/authoring/" + path: data for path, data in files.items()},
        "/work/bundle/manifest.json": b"{}",
        "/tmp/authoring-rerun.tar.gz": body,
    }
    sandbox = SimpleNamespace(
        fs=SimpleNamespace(
            download_file_stream=lambda path, timeout: (sandbox_files[path],)
        ),
        process=SimpleNamespace(exec=reading_exec(sandbox_files)),
    )
    store = Mock(wraps=gateway_service.store_build_contract)
    monkeypatch.setattr(gateway_service, "store_build_contract", store)

    with _revoked(attempt):
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        job.refresh_from_db()
        assert not memory_storage.objects
        assert not job.payload["metadata"].get("authoring_object_key")
        store.assert_not_called()

    HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
    job.refresh_from_db()
    key = job.payload["metadata"]["authoring_object_key"]
    assert memory_storage.objects[key] == body
    store.assert_called_once_with(job, archive=body)


@pytest.mark.parametrize("successor", [False, True], ids=["current", "successor"])
def test_failing_archive_download_records_only_the_current_attempt_error(
    attempt, monkeypatch, successor
):
    number = attempt.attempt_number
    limit = gateway_service.FREEZE_FAILURE_LIMIT
    failures = {str(number): limit - 1}
    _write_metadata(attempt.job_id, versioning_freeze_failures=failures)
    monkeypatch.setattr(
        "simulate.services.harness_versioning.versions.is_versioned", lambda _: True
    )
    scenarios = json.dumps([_persona("authored")]).encode()
    sandbox_files = {
        "/work/bundle/manifest.json": b"{}",
        "/work/authoring/scenarios.json": scenarios,
    }

    def download_file_stream(path, timeout):
        if successor and path == "/tmp/authoring-rerun.tar.gz":
            current = register_attempt(attempt.job_id, endpoint_base_url=BASE_URL)
            _write_metadata(
                attempt.job_id,
                versioning_error={
                    "code": "freeze_failed",
                    "attempt": current.attempt.attempt_number,
                },
            )
        # The sandbox has the suite index, but no packed archive to download.
        raise FileNotFoundError(path)

    sandbox = SimpleNamespace(
        fs=SimpleNamespace(download_file_stream=download_file_stream),
        process=SimpleNamespace(exec=reading_exec(sandbox_files)),
    )
    HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
    metadata = _stored_metadata(attempt.job_id)
    assert metadata["versioning_error"] == {
        "code": "freeze_failed",
        "attempt": number + 1 if successor else number,
    }
    assert metadata["versioning_freeze_failures"] == (
        failures if successor else {str(number): limit}
    )


def test_displaced_poll_neither_indexes_nor_prunes_registrations(attempt):
    job = attempt.job
    index_scenarios(job, [_persona("retained")])
    # Invariants mark the suite as ready to prune independently of an archive freeze.
    sandbox = _sandbox_holding(
        {
            "/work/authoring/scenarios.json": json.dumps([_persona("polled")]).encode(),
            "/work/authoring/source-data-invariants.json": b"{}",
        }
    )

    def poll_registrations():
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        rows = HostedHarnessScenario.all_objects.filter(job=job)
        return dict(rows.values_list("scenario_key", "deleted"))

    with _revoked(attempt):
        assert poll_registrations() == {"retained": False}
    with transaction.atomic():
        register_attempt(job.pk, endpoint_base_url=BASE_URL)
        assert poll_registrations() == {"retained": False}
        transaction.set_rollback(True)

    assert poll_registrations() == {"polled": False, "retained": True}


def test_authoring_poll_rechecks_publication_after_its_last_sandbox_read(
    attempt, monkeypatch
):
    job = attempt.job
    polled = [_persona("polled")]
    contract = {"kind": "contract", "data": {"modality": "text"}}
    queued_outputs = [contract, {"kind": "scenarios", "data": [_persona("rerun")]}]
    original_read_file_head = gateway_service.read_file_head

    def poll(revoked_through):
        sandbox = _sandbox_holding(
            {"/work/authoring/scenarios.json": json.dumps(polled).encode()}
        )

        def read_file_head(sbx, path, max_bytes, *, timeout):
            if path == gateway_service._ADJUSTMENT_STATUS_PATH:
                # The rerun may queue after indexing, while the poll is still reading.
                HostedHarnessJob.no_workspace_objects.filter(pk=job.pk).update(
                    credentials_revoked_through=revoked_through,
                    stage_outputs=queued_outputs,
                    current_stage="queued",
                )
                return b""
            return original_read_file_head(sbx, path, max_bytes, timeout=timeout)

        monkeypatch.setattr(gateway_service, "read_file_head", read_file_head)
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        job.refresh_from_db()

    with transaction.atomic():
        poll(attempt.attempt_number)
        assert job.stage_outputs == queued_outputs
        assert job.current_stage == "queued"
        transaction.set_rollback(True)

    poll(0)
    outputs = {item["kind"]: item for item in job.stage_outputs}
    assert outputs["scenarios"]["data"] == polled
    assert outputs["contract"] == contract
    assert job.current_stage == "generating_scenarios"
