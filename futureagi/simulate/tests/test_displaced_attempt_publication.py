"""Only the job's current attempt can publish what a poll read from its sandbox."""

import asyncio
import hashlib
import json
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone

from simulate.models import (
    BenchmarkImportStatus,
    HarnessAssembledBundle,
    HarnessBenchmarkImport,
    HarnessEnvironmentVersion,
    HarnessSuiteMember,
    HarnessSuiteValidation,
    HostedHarnessAttempt,
    HostedHarnessConversationLease,
    HostedHarnessJob,
    HostedHarnessScenario,
    SandboxSlot,
)
from simulate.services import (
    harness_releases,
    reading_model_credentials,
    sandbox_ephemeral_key,
)
from simulate.services import harness_reviewed_builds as builds
from simulate.services import hosted_harness_gateway as gateway_service
from simulate.services.harness_scenarios import index_scenarios
from simulate.services.harness_versioning import (
    archives,
    assembly,
    validation,
    versions,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    LaunchOutdated,
    attempt_displaced,
    create_hosted_job,
    launch_superseded,
    next_run_cycle,
    prepare_launch_before_sandbox,
    register_attempt,
    request_cancellation,
)
from simulate.services.hosted_harness_conversation import ensure_conversation
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.hosted_sandbox import SandboxNotFoundError
from simulate.services.public_benchmark_runtime import complete_benchmark_job
from simulate.temporal.activities.hosted_harness_gateway import (
    cancel_hosted_harness_attempt,
    record_hosted_harness_launch_failure,
    recover_or_release_hosted_harness_launch,
)
from simulate.temporal.types.hosted_harness_gateway import (
    HostedHarnessAttemptInput,
    HostedHarnessLaunchFailureInput,
    HostedHarnessLaunchRecoveryInput,
)
from simulate.tests.sandbox_reads import reading_exec
from simulate.tests.test_connected_source_lifecycle import _connector_payload
from simulate.tests.test_displaced_attempt_assembly_and_activities import (
    _make_pending_bundle,
)
from simulate.tests.test_harness_compositions import (
    _adaptation,
    _attempted,
    _gateway,
    _Gone,
    _targz,
)
from simulate.tests.test_harness_customize import WAITING, _checkpoint
from simulate.tests.test_harness_customize import submit as submit
from simulate.tests.test_harness_designs import _archive
from simulate.tests.test_harness_release_fit import retail as retail
from simulate.tests.test_hosted_harness_gateway import (
    _sandbox_holding,
    _stored_metadata,
    _write_metadata,
)
from simulate.tests.test_hosted_harness_gateway import memory_storage as memory_storage
from simulate.tests.test_public_benchmarks import (
    IMPORTS_URL,
    _write_parity_result,
    _write_seal_result,
)
from simulate.tests.test_rerun_calls_in_run import BASE_URL, _persona

pytestmark = pytest.mark.django_db

# The same input, published by the current attempt and by one the job has moved past:
# it was queued again, or a launch superseded the attempt (see _displace).
current_or_displaced = pytest.mark.parametrize(
    "displaced", [None, "queued again", "superseded"], ids=lambda how: how or "current"
)
current_or_queued_again = pytest.mark.parametrize(
    "displaced", [False, True], ids=["current", "displaced"]
)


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
        # Superseded first, while the job still has this attempt's number.
        _displace(attempt, "superseded")
        assert poll_registrations() == {"retained": False}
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


def _queue_again(job_id):
    """What a rerun, a build retry or Continue leaves: the job queued, its last attempt
    revoked, and that attempt's number still the job's until the next one registers."""
    HostedHarnessJob.no_workspace_objects.filter(pk=job_id).update(
        state=HostedHarnessJob.State.QUEUED,
        current_stage=HostedHarnessJob.State.QUEUED,
        failure=None,
        terminal_at=None,
        credentials_revoked_through=F("current_attempt_number"),
    )


def _displace(attempt, how):
    """Move the job past ``attempt``, which keeps the job's number until the next one
    registers. A launch supersedes it earlier, ahead of its own sandbox; the
    ``attempt`` given stays as its poll read it."""
    if how == "queued again":
        _queue_again(attempt.job_id)
        return
    job, _parallelism, stale = prepare_launch_before_sandbox(attempt.job_id)
    assert stale == [attempt.pk]
    assert job.current_attempt_number == attempt.attempt_number
    assert attempt.state != HostedHarnessAttempt.State.SUPERSEDED


def _without_sandbox(attempt):
    """The attempt of a launch that ended with no sandbox from the provider."""
    attempt.provider_ref = None
    attempt.save(update_fields=["provider_ref", "updated_at"])


def _job_row(job_id):
    return HostedHarnessJob.no_workspace_objects.values(
        "state", "current_stage", "payload", "stage_outputs", "failure", "terminal_at"
    ).get(pk=job_id)


def _exited(files, *, on_read=lambda _path: None):
    """A provider whose exited sandbox serves the archives in ``files`` to one poll and
    is gone by its cleanup. An archive of ``None`` is too large to pack. ``on_read`` is
    called with each archive's path as the poll reads it."""

    def run(command, **_kwargs):
        for path, body in files.items():
            if body is None and path in command:
                on_read(path)
                return SimpleNamespace(
                    exit_code=gateway_service._ADAPTATION_TOO_LARGE_EXIT, result=""
                )
        return SimpleNamespace(exit_code=0, result="")

    def download_file_stream(path, timeout=None):
        on_read(path)
        yield files[path]

    sandbox = SimpleNamespace(
        fs=SimpleNamespace(download_file_stream=download_file_stream),
        process=SimpleNamespace(exec=reading_exec({}, run)),
    )
    found = iter([sandbox])
    client = _Gone()
    client.get = lambda *args, **kwargs: next(found, None) or _Gone().get()
    return client


def _displacing(attempt, last_read, *, displaced):
    """An ``on_read`` that displaces the attempt as its poll reads ``last_read``, and
    the row it left the job with."""
    queued = []

    def on_read(path):
        if displaced and path == last_read:
            _displace(attempt, displaced)
            queued.append(_job_row(attempt.job_id))

    return on_read, queued


def _assert_only_the_sandbox_was_settled(attempt, settled, queued):
    """The job is as it was left then, and the attempt took no ending from it."""
    assert [_job_row(attempt.job_id)] == queued
    assert settled.state == queued[0]["state"]
    attempt.refresh_from_db()
    assert attempt.cleanup_verified_at is not None
    assert attempt.terminal_stage is None
    assert attempt.terminal_failure is None


@current_or_displaced
def test_only_the_current_attempt_keeps_its_tool_routing(
    attempt, monkeypatch, displaced
):
    bundle = _make_pending_bundle(attempt.job)
    sealed = {"bundle_digest": "sha256:" + "a" * 64}
    HarnessAssembledBundle._base_manager.filter(pk=bundle.pk).update(certificate=sealed)
    observed = {"tools": [{"tool": "lookup_order", "routed": True}], "unobserved": []}

    def read(_sandbox):
        if displaced:
            _displace(attempt, displaced)
        return observed

    monkeypatch.setattr(assembly, "tool_routing_observations", read)
    client = SimpleNamespace(get=lambda *args, **kwargs: object())

    _gateway(client)._keep_tool_routing(attempt)

    bundle.refresh_from_db()
    assert bundle.certificate == (
        sealed if displaced else {**sealed, "tool_routing": observed}
    )


@current_or_displaced
def test_only_the_current_attempt_marks_its_bundle_failed(
    attempt, monkeypatch, displaced
):
    bundle = _make_pending_bundle(attempt.job)
    _write_metadata(attempt.job_id, assembly={"outcome": "miss"})
    attempt.refresh_from_db()
    attempt.terminal_failure = {"code": "failed", "message": "the certify was rejected"}

    def read(_sandbox):
        if displaced:
            _displace(attempt, displaced)
        return [{"action": "refund", "reason": "rejected"}]

    monkeypatch.setattr(assembly, "certify_failed_actions", read)
    client = SimpleNamespace(get=lambda *args, **kwargs: object())

    _gateway(client)._mark_bundle_cache_failed(attempt)

    bundle.refresh_from_db()
    states = HarnessAssembledBundle.State
    assert bundle.state == (states.PENDING if displaced else states.FAILED)


_QUOTED = {"kind": "file", "ref": "file:policy.md", "quote": "within 30 days"}
# What a proof says of that file when it matched the quote itself.
_MATCHED = {
    "kind": "file",
    "ref": "file:policy.md",
    "resolved": True,
    "matched_digest": "sha256:" + "a" * 64,
}


@pytest.fixture
def proving_attempt(attempt):
    """An attempt that proves one scenario, whose document quotes a file."""
    bundle = _make_pending_bundle(attempt.job)
    row = HostedHarnessScenario.no_workspace_objects.create(
        job=attempt.job, scenario_key="refund", number=1
    )
    HarnessSuiteMember.no_workspace_objects.create(
        suite_version=bundle.suite_version,
        scenario=row,
        scenario_key=row.scenario_key,
        number=row.number,
        content={"sources": [_QUOTED]},
    )
    HostedHarnessJob.no_workspace_objects.filter(pk=attempt.job_id).update(
        suite_version=bundle.suite_version,
        environment_version=bundle.environment_version,
    )
    _write_metadata(attempt.job_id, scenario_proving="only")
    attempt.refresh_from_db()
    return attempt


@current_or_displaced
def test_only_the_current_attempt_records_its_scenario_proofs(
    proving_attempt, monkeypatch, displaced
):
    attempt = proving_attempt
    row = HostedHarnessScenario.no_workspace_objects.get(job=attempt.job_id)
    sources = row.sources
    proof = {"format": 2, "holds": True, "proved": True, "sources": [_MATCHED]}

    def read(_sandbox):
        if displaced:
            _displace(attempt, displaced)
        return {"refund": proof}

    monkeypatch.setattr(assembly, "scenario_proofs", read)
    client = SimpleNamespace(get=lambda *args, **kwargs: object())

    _gateway(client)._keep_scenario_proofs(attempt)

    kept = HarnessSuiteValidation.no_workspace_objects.filter(
        suite_version=attempt.job.suite_version
    )
    row.refresh_from_db()
    metadata = _stored_metadata(attempt.job_id)
    if displaced:
        assert not kept.exists()
        assert row.sources == sources
        assert "scenario_proofs_recorded" not in metadata
        return
    assert kept.get().proofs["refund"]["proved"] is True
    assert row.sources != sources
    assert [one["ref"] for one in row.sources] == ["file:policy.md"]
    assert metadata["scenario_proofs_recorded"] is True


def test_proofs_recorded_in_part_are_kept_not_at_all(proving_attempt, monkeypatch):
    attempt = proving_attempt
    validations = HarnessSuiteValidation.no_workspace_objects
    started = []

    def record_part(
        suite_version, environment_version, proofs, job, *, resolved_sources
    ):
        started.append(list(resolved_sources))
        validations.create(
            suite_version=suite_version,
            environment_version=environment_version,
            status=HarnessSuiteValidation.Status.FAILED,
            proofs=proofs,
            job=job,
            proved_at=timezone.now(),
        )
        raise ValueError("the scenario sources could not be stored")

    proofs = {"refund": {"sources": [_MATCHED]}}
    monkeypatch.setattr(assembly, "scenario_proofs", lambda _sandbox: proofs)
    monkeypatch.setattr(versions, "record_proofs", record_part)
    client = SimpleNamespace(get=lambda *args, **kwargs: object())

    _gateway(client)._keep_scenario_proofs(attempt)

    assert started == [["refund"]]
    assert not validations.exists()
    assert _stored_metadata(attempt.job_id)["scenario_proofs_recorded"] is False


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("meanwhile", [None, "displaced", "another pair", "recited"])
def test_a_file_no_proof_matched_is_read_before_any_lock(
    proving_attempt, monkeypatch, meanwhile
):
    """The proof has no digest of the file, so it is streamed from the environment's
    stored archive: outside every transaction, and what changed while it was read
    decides what is published."""
    attempt = proving_attempt
    job_id = attempt.job_id
    row = HostedHarnessScenario.no_workspace_objects.get(job=job_id)
    unread = row.sources
    policy = b"Refunds are paid within 30 days."
    reads = []

    def stream_members(key, paths, _max_size):
        # `stored_file_results` survives any failure here: it is asserted on below.
        reads.append((key, connection.in_atomic_block))
        if meanwhile == "displaced":
            _queue_again(job_id)
        elif meanwhile == "another pair":
            environments = HarnessEnvironmentVersion.no_workspace_objects
            other = environments.get(pk=attempt.job.environment_version_id)
            other.pk, other.hash = uuid4(), "f" * 64
            other.save(force_insert=True)
            HostedHarnessJob.no_workspace_objects.filter(pk=job_id).update(
                environment_version=other.pk
            )
        elif meanwhile == "recited":
            HarnessSuiteMember.no_workspace_objects.filter(scenario=row).update(
                content={"sources": [{**_QUOTED, "ref": "file:terms.md"}]}
            )
        return {"policy.md": policy} if "policy.md" in paths else {}

    monkeypatch.setattr(archives, "stream_members", stream_members)
    proof = {"format": 2, "holds": True, "proved": True, "sources": [_QUOTED]}
    monkeypatch.setattr(assembly, "scenario_proofs", lambda _sandbox: {"refund": proof})
    client = SimpleNamespace(get=lambda *args, **kwargs: object())

    _gateway(client)._keep_scenario_proofs(attempt)

    assert reads == [("env.tar.gz", False)]
    row.refresh_from_db()
    recorded = _stored_metadata(job_id).get("scenario_proofs_recorded")
    published = HarnessSuiteValidation.no_workspace_objects.exists()
    if meanwhile in ("displaced", "another pair"):
        assert (published, row.sources) == (False, unread)
        assert recorded is (None if meanwhile == "displaced" else False)
        return
    assert (published, recorded) == (True, True)
    digest = hashlib.sha256(policy).hexdigest()
    read = {"ref": "file:policy.md", "resolved": True, "matched_digest": digest}
    unchecked = {"ref": "file:terms.md", "resolved": False, "matched_digest": None}
    assert row.sources == [unchecked if meanwhile == "recited" else read]


@pytest.fixture
def environment(attempt, user, workspace):
    """The environment the attempt's job belongs to."""
    environment, _ = create_hosted_job(
        user.organization,
        _connector_payload("repo", user, workspace),
        idempotency_key="attempt-environment",
        workspace=workspace,
    )
    HostedHarnessJob.no_workspace_objects.filter(pk=attempt.job_id).update(
        environment=environment
    )
    attempt.refresh_from_db()
    return environment


@contextmanager
def _locking(rows):
    """What is locked meanwhile of ``rows``, jobs and bundles by name, in order."""
    names = {str(row.pk): name for name, row in rows.items()}
    tables = {row._meta.db_table for row in rows.values()}
    locked = []

    def record(execute, sql, params, many, context):
        if "FOR UPDATE" in sql and any(table in sql for table in tables):
            locked.extend(name for pk, name in names.items() if pk in str(params))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(record):
        yield locked


@pytest.mark.parametrize("published", ["proofs", "failure"])
def test_a_validation_poll_locks_the_environment_before_its_job(
    proving_attempt, environment, monkeypatch, published
):
    """The order a move of the environment's defaults and its validations take them."""
    attempt = proving_attempt
    _write_metadata(attempt.job_id, assembly={"outcome": "miss"})
    attempt.refresh_from_db()
    proofs = {"refund": {"sources": [_MATCHED]}}
    monkeypatch.setattr(assembly, "scenario_proofs", lambda _sandbox: proofs)
    monkeypatch.setattr(assembly, "certify_failed_actions", lambda _sandbox: None)
    gateway = _gateway(SimpleNamespace(get=lambda *args, **kwargs: object()))

    with _locking({"environment": environment, "job": attempt.job}) as locked:
        if published == "proofs":
            gateway._keep_scenario_proofs(attempt)
        else:
            gateway._mark_bundle_cache_failed(attempt)

    assert locked[:2] == ["environment", "job"]
    if published == "proofs":
        assert _stored_metadata(attempt.job_id)["scenario_proofs_recorded"] is True
    else:
        bundle = attempt.job.assembled_bundle
        assert bundle.state == HarnessAssembledBundle.State.FAILED


_DESIGN = "/tmp/design.tar.gz"
_CHECKPOINT = "/tmp/design-checkpoint.tar.gz"


@pytest.fixture
def checkpoints(monkeypatch):
    """The object store that keeps the workspaces of paused copies."""
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(harness_releases, "_upload", stored.__setitem__)
    monkeypatch.setattr(harness_releases, "_remove", stored.pop)
    return stored


@pytest.fixture
def copy_attempt(submit, checkpoints):  # noqa: F811 -- imported pytest fixture
    """The running attempt of a private copy of a ready environment."""
    submit()
    return _attempted(HostedHarnessJob.no_workspace_objects.get(id=submit.started[0]))


@current_or_displaced
@pytest.mark.parametrize(
    ("files", "state"),
    [
        (
            {_DESIGN: _targz({"result.json": b'{"status": "completed"}'})},
            HostedHarnessJob.State.COMPLETED,
        ),
        (
            {_DESIGN: _targz({"result.json": WAITING}), _CHECKPOINT: _checkpoint()},
            HostedHarnessJob.State.PARKED,
        ),
        (
            {_DESIGN: _targz({"result.json": WAITING}), _CHECKPOINT: None},
            HostedHarnessJob.State.FAILED,
        ),
    ],
    ids=["completes", "parks", "fails"],
)
def test_only_the_current_attempt_settles_a_copy(
    copy_attempt, checkpoints, monkeypatch, files, state, displaced
):
    registered = {"suite_release_id": "suite-1"}
    monkeypatch.setattr(
        harness_releases, "_customized", lambda *_args: (registered, None)
    )
    on_read, queued = _displacing(copy_attempt, list(files)[-1], displaced=displaced)

    settled = _gateway(_exited(files, on_read=on_read))._finish_customization(
        copy_attempt
    )

    if displaced:
        _assert_only_the_sandbox_was_settled(copy_attempt, settled, queued)
        assert checkpoints == {}
        return
    assert settled.state == state
    copy_attempt.refresh_from_db()
    assert copy_attempt.terminal_stage == (
        "failed" if state == HostedHarnessJob.State.FAILED else "completed"
    )
    assert len(checkpoints) == (state == HostedHarnessJob.State.PARKED)


@pytest.mark.parametrize("kept", [False, True], ids=["another", "the-one-it-keeps"])
def test_a_copy_continued_during_the_upload_keeps_only_its_own_checkpoint(
    copy_attempt, checkpoints, monkeypatch, kept
):
    checkpoint = _checkpoint()
    job_id = copy_attempt.job_id
    key = harness_releases._parked_checkpoint_key(
        copy_attempt.job, hashlib.sha256(checkpoint).hexdigest()
    )
    if kept:
        _write_metadata(job_id, customization_parked={"object_key": key})
    queued = []

    def upload(object_key, body):
        checkpoints[object_key] = body
        _queue_again(job_id)
        queued.append(_job_row(job_id))

    monkeypatch.setattr(harness_releases, "_upload", upload)
    files = {_DESIGN: _targz({"result.json": WAITING}), _CHECKPOINT: checkpoint}

    settled = _gateway(_exited(files))._finish_customization(copy_attempt)

    _assert_only_the_sandbox_was_settled(copy_attempt, settled, queued)
    assert checkpoints == ({key: checkpoint} if kept else {})


def test_a_copy_continued_after_a_poll_read_it_settled_stays_queued(
    copy_attempt, monkeypatch
):
    HostedHarnessJob.no_workspace_objects.filter(pk=copy_attempt.job_id).update(
        state=HostedHarnessJob.State.FAILED, failure={"code": "design_unfinished"}
    )
    settled_then = harness_releases.customization_settled
    queued = []

    def continued_once_read(job):
        found = settled_then(job)
        if found and not queued:
            _queue_again(job.pk)
            queued.append(_job_row(job.pk))
        return found

    monkeypatch.setattr(harness_releases, "customization_settled", continued_once_read)

    settled = _gateway().reconcile_completed(copy_attempt)

    _assert_only_the_sandbox_was_settled(copy_attempt, settled, queued)


@current_or_displaced
def test_only_the_current_attempt_composes_an_adaptation(
    organization, monkeypatch, displaced
):
    attempt = _attempted(_adaptation(organization, mode="review"))
    composed = Mock(return_value=({"composition_id": "composition-1"}, None))
    monkeypatch.setattr(harness_releases, "_adapt", composed)
    path = "/tmp/adaptation.tar.gz"
    on_read, queued = _displacing(attempt, path, displaced=displaced)
    client = _exited({path: _targz({"result.json": b"{}"})}, on_read=on_read)

    settled = _gateway(client)._finish_adaptation(attempt)

    if displaced:
        _assert_only_the_sandbox_was_settled(attempt, settled, queued)
        composed.assert_not_called()
        return
    composed.assert_called_once()
    assert settled.state == HostedHarnessJob.State.COMPLETED
    assert settled.payload["metadata"]["adaptation_result"] == {
        "composition_id": "composition-1"
    }


@pytest.fixture
def sealing(auth_client, settings, monkeypatch, tmp_path):
    """The attempt sealing a benchmark import, and the archive its worker left."""
    settings.HARNESS_VERSIONING_ENABLED = True
    archives: dict[str, bytes] = {}
    monkeypatch.setattr(harness_releases, "_upload", archives.__setitem__)
    monkeypatch.setattr(harness_releases, "_download", archives.__getitem__)
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *_args, **_kwargs: None,
    )

    def post(path, body):
        response = auth_client.post(f"{IMPORTS_URL}{path}", body, format="json")
        assert response.status_code in (201, 202), response.content
        return response.json()

    created = post(
        "",
        {
            "benchmark_id": "tau-bench-airline",
            "task_selection_mode": "subset",
            "selected_task_ids": ["airline-1", "airline-2"],
        },
    )
    jobs = HostedHarnessJob.no_workspace_objects
    benchmark = HarnessBenchmarkImport.no_workspace_objects.get(id=created["id"])
    parity = post(f"{benchmark.id}/parity-check/", {})
    complete_benchmark_job(
        jobs.get(id=parity["parity_job_id"]),
        _write_parity_result(tmp_path / "parity", benchmark_import=benchmark),
    )
    lock = post(f"{benchmark.id}/lock/", {})
    benchmark.refresh_from_db()
    sealed = _write_seal_result(tmp_path / "seal", benchmark_import=benchmark)
    output = _targz({one.name: one.read_bytes() for one in sorted(sealed.iterdir())})
    return _attempted(jobs.get(id=lock["lock_job_id"])), benchmark, output


@current_or_displaced
@pytest.mark.parametrize("during", ["read", "upload"])
def test_only_the_current_attempt_seals_a_benchmark(
    sealing, monkeypatch, during, displaced
):
    """Displaced while its output is read, or while the sealed archives are stored."""
    attempt, benchmark, output = sealing
    path = "/tmp/benchmark-output.tar.gz"
    on_read, queued = _displacing(
        attempt, path, displaced=displaced if during == "read" else None
    )
    stored = harness_releases._upload

    def upload(object_key, body):
        stored(object_key, body)
        if displaced and during == "upload" and not queued:
            _displace(attempt, displaced)
            queued.append(_job_row(attempt.job_id))

    monkeypatch.setattr(harness_releases, "_upload", upload)
    client = _exited({path: output}, on_read=on_read)

    settled = _gateway(client)._finish_benchmark_job(attempt)

    benchmark.refresh_from_db()
    registered = HostedHarnessScenario.no_workspace_objects.filter(
        job__organization=benchmark.organization
    )
    if displaced:
        _assert_only_the_sandbox_was_settled(attempt, settled, queued)
        assert benchmark.status == BenchmarkImportStatus.LOCKING
        assert benchmark.job_failure is None
        assert benchmark.locked_suite_release_id is None
        assert not registered.exists()
        return
    assert settled.state == HostedHarnessJob.State.COMPLETED
    assert benchmark.status == BenchmarkImportStatus.LOCKED
    assert registered.exists()


@current_or_displaced
def test_only_the_current_attempt_publishes_a_reviewed_build(
    attempt, monkeypatch, displaced
):
    published = Mock()
    monkeypatch.setattr(builds, "check_archive", lambda *_args: None)
    monkeypatch.setattr(builds, "_publish", published)
    if displaced:
        _displace(attempt, displaced)
    queued = _job_row(attempt.job_id)

    job = builds.complete(attempt, b"packed")

    if displaced:
        published.assert_not_called()
        assert _job_row(attempt.job_id) == queued
        assert job.state == queued["state"]
        return
    published.assert_called_once()
    assert job.state == HostedHarnessJob.State.COMPLETED


@current_or_displaced
def test_a_reviewed_build_ends_only_its_current_attempt(
    attempt, monkeypatch, displaced
):
    _write_metadata(attempt.job_id, build_source_selection={"document_ids": ["one"]})
    monkeypatch.setattr(
        builds,
        "check_archive",
        Mock(side_effect=HostedHarnessError("source_snapshot_changed", "Changed.")),
    )
    path = "/tmp/reviewed-build.tar.gz"
    on_read, queued = _displacing(attempt, path, displaced=displaced)
    gateway = _gateway(_exited({path: b"packed"}, on_read=on_read))
    monkeypatch.setattr(gateway, "inspect", lambda _attempt: {"exit_code": 0})

    settled = gateway.reconcile_completed(attempt)

    if displaced:
        _assert_only_the_sandbox_was_settled(attempt, settled, queued)
        return
    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure["code"] == "source_snapshot_changed"
    attempt.refresh_from_db()
    assert attempt.terminal_stage == "failed"


@pytest.mark.parametrize("displaced", [None, "superseded", "replaced"])
def test_a_design_ends_only_its_current_attempt(attempt, displaced):
    _write_metadata(attempt.job_id, design={"requirements": "A refund desk."})

    def on_read(_path):
        if displaced:
            _displace(attempt, "superseded")
        if displaced == "replaced":
            register_attempt(attempt.job_id, endpoint_base_url=BASE_URL)

    files = {_DESIGN: _targz({"result.json": b'{"status": "failed"}'})}

    settled = _gateway(_exited(files, on_read=on_read))._finish_design(attempt)

    attempt.refresh_from_db()
    assert attempt.cleanup_verified_at is not None
    if displaced:
        assert settled.state == HostedHarnessJob.State.PROVISIONING
        assert attempt.terminal_stage is None
        return
    assert settled.state == HostedHarnessJob.State.FAILED
    assert attempt.terminal_stage == "failed"


@pytest.mark.parametrize("moved", [None, "earlier", "during"])
def test_cleanup_ends_only_the_chat_lease_it_read(attempt, monkeypatch, moved):
    """A conversation has one lease row: the next attempt's chat takes the same one."""
    job = attempt.job
    leases = HostedHarnessConversationLease.no_workspace_objects
    lease = leases.create(
        conversation=ensure_conversation(job),
        attempt=attempt,
        control_only=True,
        provider_ref="sandbox-1",
        state=HostedHarnessConversationLease.State.ACTIVE,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(minutes=10),
    )

    def move():
        replacement = register_attempt(
            job.pk, endpoint_base_url=BASE_URL, provider_ref="sandbox-2"
        ).attempt
        leases.filter(pk=lease.pk).update(
            attempt=replacement, provider_ref="sandbox-2", fence_hash="n" * 64
        )

    deleted = []

    def delete(sandbox, **_kwargs):
        deleted.append(sandbox)
        if moved == "during":
            move()
        return True

    monkeypatch.setattr(
        gateway_service, "release_slot_by_provider_ref", lambda *_args, **_kwargs: None
    )
    gateway = _gateway(SimpleNamespace(get=lambda ref, **_kwargs: ref, delete=delete))
    monkeypatch.setattr(
        gateway, "_read_chat_sandbox_spend", lambda *_args, **_kwargs: None
    )
    if moved == "earlier":
        move()

    gateway._cleanup_conversation_runtime(job)

    lease.refresh_from_db()
    states = HostedHarnessConversationLease.State
    assert deleted == ([] if moved == "earlier" else ["sandbox-1"])
    assert (lease.provider_ref, lease.state) == (
        ("sandbox-2", states.ACTIVE) if moved else ("sandbox-1", states.EXPIRED)
    )


@current_or_queued_again
def test_cleanup_leaves_shared_claims_to_a_job_queued_again(
    attempt, monkeypatch, displaced
):
    released = []
    monkeypatch.setattr(
        gateway_service,
        "_release_remote_browser_semaphore_best_effort",
        lambda _job: released.append("browser"),
    )
    monkeypatch.setattr(
        assembly,
        "release_certify_claim_best_effort",
        lambda _job, **_attempt: released.append("certify"),
    )
    if displaced:
        _queue_again(attempt.job_id)

    _gateway()._delete_and_record(attempt, retry_pending=True)

    assert released == ([] if displaced else ["browser", "certify"])


def _assembled(attempt):
    """The pending bundle the job is pinned to, with the record an assembled run keeps:
    its launches are numbered there."""
    bundle = _make_pending_bundle(attempt.job)
    _write_metadata(attempt.job_id, assembly={})
    attempt.job.refresh_from_db()
    return bundle


def _claimed_bundle(attempt):
    """The bundle `attempt` certifies, claimed by its launch ahead of registering, and
    what claims it for another launch of the job: one after the attempt, or one `beside`
    its launch, which began when the attempt had no number yet."""
    jobs = HostedHarnessJob.no_workspace_objects
    bundle = _assembled(attempt)

    def claim(attempt_id=None, *, beside=False):
        row = jobs.filter(pk=attempt.job_id)
        if beside:
            row.update(current_attempt_number=attempt.attempt_number - 1)
        launch = assembly.CertifyLaunch.begin(row.get(), attempt_id or uuid4())
        assembly._claim_certify(bundle.pk, row.get(), launch)
        row.update(current_attempt_number=attempt.attempt_number)
        return launch.claim

    claim(attempt.id, beside=True)
    attempt.job.refresh_from_db()
    return bundle, claim


def _held_claim(bundle):
    bundle.refresh_from_db()
    return (bundle.certificate or {}).get(assembly.CERTIFY_CLAIM_KEY)


def _packing(monkeypatch, *, certifies, exec):
    """A sandbox whose bundle a fill packs with `exec`, and caches if it certifies."""
    digest = "sha256:" + "b" * 64
    monkeypatch.setattr(assembly, "bundle_paths", lambda _manifest: ["world.db"])
    monkeypatch.setattr(assembly, "sealed_certificate", lambda _sealed: {"ok": 1})
    monkeypatch.setattr(assembly, "certifies_bundle", lambda _sealed: certifies)
    monkeypatch.setattr(assembly, "manifest_facts", lambda _sealed: (digest, None))
    monkeypatch.setattr(assembly, "certify_warnings", lambda _sandbox: [])
    monkeypatch.setattr(archives, "put_archive", lambda _key, _body: None)
    packed = _archive({"bundle/world.db": b"rows"})
    return SimpleNamespace(
        fs=SimpleNamespace(
            upload_file=lambda _body, _path: None,
            download_file_stream=lambda _path, _timeout: (packed,),
        ),
        process=SimpleNamespace(exec=exec),
    )


@pytest.mark.parametrize("ends", ["pack", "certificate", "cleanup"])
@pytest.mark.parametrize("claimed_again", [None, "rerun", "retry", "beside"])
def test_an_attempt_releases_only_the_certification_claim_it_was_launched_with(
    attempt, monkeypatch, ends, claimed_again
):
    """Another launch, not registered yet, claims the bundle for the job: here while
    the fill packs it, or while the attempt is cleaned up."""
    bundle, claim = _claimed_bundle(attempt)
    later = []

    def meanwhile(*_args, **_kwargs):
        if claimed_again == "rerun":
            _queue_again(attempt.job_id)
        if claimed_again:
            later.append(claim(beside=claimed_again == "beside"))
        return SimpleNamespace(exit_code=1 if ends == "pack" else 0, result="")

    if ends == "cleanup":
        # The last step of a cleanup ahead of releasing the claim.
        monkeypatch.setattr(
            gateway_service,
            "_release_remote_browser_semaphore_best_effort",
            meanwhile,
        )
        _gateway()._delete_and_record(attempt, retry_pending=True)
    else:
        sandbox = _packing(monkeypatch, certifies=False, exec=meanwhile)
        assembly.fill_bundle(attempt.job, attempt, sandbox, {})

    assert _held_claim(bundle) == (later[-1] if claimed_again else None)
    assert bundle.state == HarnessAssembledBundle.State.PENDING


@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.parametrize("run_again", [False, True])
def test_a_stop_releases_only_the_certification_claim_it_stopped(
    attempt, monkeypatch, registered, run_again
):
    """The job ends while the cancel still goes on, so it can be run again then. A Stop
    also finds a launch that has claimed the bundle and registered no attempt yet."""
    bundle, claim = _claimed_bundle(attempt)
    row = HostedHarnessJob.no_workspace_objects.filter(pk=attempt.job_id)
    if not registered:
        row.update(current_attempt_number=0)
    later = []

    def ended(job):
        assert job.state == HostedHarnessJob.State.CANCELED
        if run_again:
            _queue_again(job.pk)
            row.update(cancel_requested_at=None)
            later.append(claim(beside=not registered))
            row.update(current_attempt_number=job.current_attempt_number)

    monkeypatch.setattr(
        gateway_service, "_release_remote_browser_semaphore_best_effort", ended
    )

    _gateway().cancel(row.get(), reason="user_canceled")

    assert _held_claim(bundle) == (later[-1] if run_again else None)


@pytest.mark.parametrize("published", ["ready", "failed"])
@pytest.mark.parametrize("claimed_by", ["its launch", "the next launch", "beside"])
def test_an_attempt_publishes_nothing_over_another_launchs_claim(
    attempt, monkeypatch, published, claimed_by
):
    """The next launch of a job claims the bundle while the job's attempt number is
    still this attempt's, and one beside the attempt's own claims it for that number."""
    bundle, claim = _claimed_bundle(attempt)
    _write_metadata(attempt.job_id, assembly={"outcome": "miss"})
    attempt.job.refresh_from_db()
    later = []

    def pack(*_args, **_kwargs):
        if claimed_by != "its launch":
            later.append(claim(beside=claimed_by == "beside"))
        return SimpleNamespace(exit_code=0, result="")

    def failed_actions(_sandbox):
        pack()

    if published == "ready":
        sandbox = _packing(monkeypatch, certifies=True, exec=pack)
        assembly.fill_bundle(attempt.job, attempt, sandbox, {})
    else:
        attempt.terminal_failure = {"code": "failed", "message": "it was rejected"}
        monkeypatch.setattr(assembly, "certify_failed_actions", failed_actions)
        client = SimpleNamespace(get=lambda *args, **kwargs: object())
        _gateway(client)._mark_bundle_cache_failed(attempt)

    held = _held_claim(bundle)
    states = HarnessAssembledBundle.State
    if claimed_by == "its launch":
        assert held is None
        assert bundle.state == (states.READY if published == "ready" else states.FAILED)
        return
    assert held == later[-1]
    assert bundle.state == states.PENDING
    assert bundle.error is None
    job = HostedHarnessJob.no_workspace_objects.get(pk=attempt.job_id)
    assert job.bundle_digest is None


@current_or_displaced
def test_only_the_current_attempt_records_a_bundle_another_run_cached(
    attempt, monkeypatch, displaced
):
    bundle = _assembled(attempt)
    HarnessAssembledBundle._base_manager.filter(pk=bundle.pk).update(
        state=HarnessAssembledBundle.State.READY, object_key="bundles/other.tar.gz"
    )
    begin_fill = assembly._set_fill_attempt
    digest = "sha256:" + "c" * 64

    def begun(*args, **kwargs):
        filling = begin_fill(*args, **kwargs)
        if displaced:
            _displace(attempt, displaced)
        return filling

    monkeypatch.setattr(assembly, "_set_fill_attempt", begun)
    assembly.fill_bundle(attempt.job, attempt, Mock(), {"digest": digest})

    job = HostedHarnessJob.no_workspace_objects.get(pk=attempt.job_id)
    assert job.bundle_digest == (None if displaced else digest)
    attempt.refresh_from_db()
    assert attempt_displaced(attempt, job) is bool(displaced)


def test_a_superseded_attempt_caches_no_bundle(attempt, monkeypatch):
    """A launch supersedes it, and claims nothing, while the fill packs the bundle."""
    bundle = _assembled(attempt)

    def pack(*_args, **_kwargs):
        _displace(attempt, "superseded")
        return SimpleNamespace(exit_code=0, result="")

    sandbox = _packing(monkeypatch, certifies=True, exec=pack)
    assembly.fill_bundle(attempt.job, attempt, sandbox, {})

    attempt.refresh_from_db()
    assert attempt.state == HostedHarnessAttempt.State.SUPERSEDED
    assert attempt_displaced(attempt, attempt.job)
    bundle.refresh_from_db()
    assert bundle.state == HarnessAssembledBundle.State.PENDING
    job = HostedHarnessJob.no_workspace_objects.get(pk=attempt.job_id)
    assert job.current_attempt_number == attempt.attempt_number
    assert job.bundle_digest is None


@pytest.mark.parametrize("claimed_again", [False, True])
def test_a_source_mismatch_forgets_only_its_own_launchs_plan(attempt, claimed_again):
    """The launch after a replayed bundle's source check failed certifies instead, and
    keeps on the job that it does."""
    _bundle, claim = _claimed_bundle(attempt)
    replayed = {"outcome": "hit", "bundle_object_key": "bundles/replayed.tar.gz"}
    _write_metadata(attempt.job_id, assembly=replayed)
    attempt.job.refresh_from_db()
    if claimed_again:
        claim()
        _write_metadata(attempt.job_id, assembly={"outcome": "miss"})

    _gateway()._mark_bundle_cache_failed(attempt)

    kept = _stored_metadata(attempt.job_id)["assembly"]
    assert kept == ({"outcome": "miss"} if claimed_again else {})


@pytest.mark.parametrize(
    ("meanwhile", "code"),
    [
        ("claimed", "launch_superseded"),
        ("registered", "launch_superseded"),
        ("queued again", "launch_cycle_superseded"),
    ],
)
def test_a_delayed_launch_claims_nothing_once_the_job_moved_past_it(
    attempt, meanwhile, code
):
    """Two launches begin at one attempt number, and the one that began first claims
    last, by the job as it read it then."""
    jobs = HostedHarnessJob.no_workspace_objects
    bundle = _assembled(attempt)
    job = jobs.get(pk=attempt.job_id)
    delayed = assembly.CertifyLaunch.begin(job, uuid4())
    if meanwhile == "queued again":
        _write_metadata(job.pk, launch_generation=delayed.cycle + 1)
    current = jobs.get(pk=job.pk)
    later = assembly.CertifyLaunch.begin(current, uuid4())
    assembly._claim_certify(bundle.pk, current, later)
    if meanwhile == "registered":
        register_attempt(
            job.pk, endpoint_base_url=BASE_URL, attempt_id=later.attempt_id
        )
        assert assembly.release_certify_claim(current, launch=later) is True

    with pytest.raises(LaunchOutdated) as refused:
        assembly._claim_certify(bundle.pk, job, delayed)

    assert refused.value.code == code
    assert refused.value.retryable is (code == "launch_superseded")
    # It gives up nothing on its way out either: it holds no claim.
    assert assembly.release_certify_claim(job, launch=delayed) is False
    assert _held_claim(bundle) == (None if meanwhile == "registered" else later.claim)


def test_a_launch_the_job_moved_past_records_nothing_on_it(attempt, monkeypatch):
    """Also where a run that cannot be assembled takes the default pair instead."""
    outdated = launch_superseded()
    monkeypatch.setattr(assembly, "prepare_launch", Mock(side_effect=outdated))
    monkeypatch.setattr(assembly, "falls_back", lambda _job: True)
    launch = assembly.CertifyLaunch.begin(attempt.job, uuid4())

    with pytest.raises(LaunchOutdated):
        gateway_service._prepare_assembly(attempt.job, launch)


@pytest.mark.parametrize("claimed_again", [False, True])
def test_a_poll_renews_only_the_claim_of_its_own_launch(attempt, claimed_again):
    bundle, claim = _claimed_bundle(attempt)
    if claimed_again:
        claim()
    held = _held_claim(bundle)

    renewed = assembly.renew_certify_claim(attempt.job, attempt=attempt)

    after = _held_claim(bundle)
    assert renewed is not claimed_again
    assert (after == held) is claimed_again
    assert {**after, "expires_at": None} == {**held, "expires_at": None}


@pytest.mark.parametrize("step", ["claim", "register", "register unclaimed", "release"])
def test_a_claim_locks_the_environment_then_its_run_then_the_bundle(
    attempt, environment, step
):
    """So does a launch that has released its claim: it reads who holds the bundle."""
    bundle, _claim = _claimed_bundle(attempt)
    rows = {"environment": environment, "job": attempt.job, "bundle": bundle}
    launch = assembly.CertifyLaunch.begin(attempt.job, uuid4())
    if step == "register":
        assembly._claim_certify(bundle.pk, attempt.job, launch)

    with _locking(rows) as locked:
        if step == "claim":
            assembly._claim_certify(bundle.pk, attempt.job)
        elif step == "release":
            assembly.release_certify_claim(attempt.job, attempt=attempt)
        else:
            register_attempt(
                attempt.job_id, endpoint_base_url=BASE_URL, certify_launch=launch
            )

    # Registering locks the job once more, which it holds already.
    assert locked[:3] == ["environment", "job", "bundle"]
    assert locked[3:] == ([] if step in ("claim", "release") else ["job"])


@pytest.mark.parametrize(
    ("since", "refusal"),
    [
        ("expired", None),
        ("free again", None),
        ("another launch", LaunchOutdated),
        ("another run", assembly.CertifyWaitRequired),
        ("ready", assembly.CertifyWaitRequired),
    ],
)
def test_an_attempt_is_registered_only_while_its_launchs_claim_stands(
    attempt, environment, since, refusal
):
    """A claim that ran out is renewed as it registers, if nobody has the bundle then.
    Where another run has it, or settled it, the launch waits for that one."""
    jobs = HostedHarnessJob.no_workspace_objects.filter(pk=attempt.job_id)
    bundle = _assembled(attempt)
    rows = HarnessAssembledBundle._base_manager.filter(pk=bundle.pk)
    launch = assembly.CertifyLaunch.begin(jobs.get(), uuid4())
    assembly._claim_certify(bundle.pk, jobs.get(), launch)
    if since == "expired":
        past = (timezone.now() - timedelta(seconds=1)).isoformat()
        claim = {**launch.claim, "expires_at": past}
        rows.update(certificate={assembly.CERTIFY_CLAIM_KEY: claim})
    elif since == "free again":
        # A run that claimed it meanwhile has released it.
        rows.update(certificate=None)
    elif since == "another launch":
        later = assembly.CertifyLaunch.begin(jobs.get(), uuid4())
        assembly._claim_certify(bundle.pk, jobs.get(), later)
    elif since == "another run":
        claim = {**launch.claim, "job_id": str(environment.pk)}
        rows.update(certificate={assembly.CERTIFY_CLAIM_KEY: claim})
    else:
        ready = HarnessAssembledBundle.State.READY
        rows.update(state=ready, object_key="bundles/other.tar.gz", certificate=None)
    standing = _held_claim(bundle)

    def register():
        return register_attempt(
            attempt.job_id,
            endpoint_base_url=BASE_URL,
            attempt_id=launch.attempt_id,
            certify_launch=launch,
        ).attempt

    if refusal is None:
        registered = register()
        held = _held_claim(bundle)
        assert held["attempt_id"] == str(registered.pk)
        assert held["expires_at"] > timezone.now().isoformat()
        return
    with pytest.raises(refusal):
        register()
    # On its way out it leaves alone what holds the bundle now.
    assert assembly.release_certify_claim(jobs.get(), launch=launch) is False
    assert _held_claim(bundle) == standing
    attempt.refresh_from_db()
    assert attempt.state != attempt.State.SUPERSEDED
    assert jobs.get().current_attempt_number == attempt.attempt_number


@pytest.mark.parametrize("later_one", [None, "begun", "claimed", "registered"])
def test_a_launch_that_gave_up_its_claim_registers_nothing_over_a_later_one(
    attempt, later_one
):
    """A claim left by a launch that began earlier does not stand in its way."""
    bundle = _assembled(attempt)
    claiming = assembly.CertifyLaunch.begin(attempt.job, uuid4())
    launch = assembly.CertifyLaunch.begin(attempt.job, uuid4())
    if later_one:
        later = assembly.CertifyLaunch.begin(attempt.job, uuid4())
        claiming = claiming if later_one == "begun" else later
    assembly._claim_certify(bundle.pk, attempt.job, claiming)
    if later_one == "registered":
        assembly.release_certify_claim_best_effort(attempt.job, launch=claiming)
        register_attempt(attempt.job_id, endpoint_base_url=BASE_URL)
    held = _held_claim(bundle)

    def register():
        return register_attempt(
            attempt.job_id, endpoint_base_url=BASE_URL, certify_launch=launch
        ).attempt

    if later_one:
        with pytest.raises(LaunchOutdated) as refused:
            register()
        assert refused.value.code == "launch_superseded"
    else:
        assert register().attempt_number == attempt.attempt_number + 1
    assert (held is None) is (later_one == "registered")
    assert _held_claim(bundle) == held


@pytest.mark.parametrize("clock", [0, -300, 300], ids=["equal", "behind", "ahead"])
@pytest.mark.parametrize("goes_on", ["claims", "registers"])
@pytest.mark.parametrize("claimed_by", ["later", "earlier"])
def test_a_replacement_launch_is_known_whatever_the_workers_clocks_say(
    attempt, monkeypatch, claimed_by, goes_on, clock
):
    """The later of two launches reads the same time as the earlier one did, or its
    clock is five minutes off. The earlier one claims and registers nothing over its
    claim, and a claim of the earlier one does not hold it up."""
    bundle = _assembled(attempt)
    began = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: began)
    earlier = assembly.CertifyLaunch.begin(attempt.job, uuid4())
    read = began + timedelta(seconds=clock)
    monkeypatch.setattr(timezone, "now", lambda: read)
    later = assembly.CertifyLaunch.begin(attempt.job, uuid4())
    claiming, other = (later, earlier) if claimed_by == "later" else (earlier, later)
    assembly._claim_certify(bundle.pk, attempt.job, claiming)

    def go_on():
        if goes_on == "claims":
            assembly._claim_certify(bundle.pk, attempt.job, other)
            return
        register_attempt(
            attempt.job_id, endpoint_base_url=BASE_URL, certify_launch=other
        )

    if claimed_by == "later":
        with pytest.raises(LaunchOutdated) as refused:
            go_on()
        assert refused.value.code == "launch_superseded"
    else:
        go_on()

    took_over = claimed_by == "earlier" and goes_on == "claims"
    assert _held_claim(bundle) == (other if took_over else claiming).claim
    registered = claimed_by == "earlier" and goes_on == "registers"
    job = HostedHarnessJob.no_workspace_objects.get(pk=attempt.job_id)
    assert job.current_attempt_number == attempt.attempt_number + registered


def test_a_launch_is_numbered_above_the_claim_that_stands(attempt):
    """Also where the run's record was written over since, and lost its count."""
    bundle, claim = _claimed_bundle(attempt)
    held = claim()
    _write_metadata(attempt.job_id, assembly={})

    launch = assembly.CertifyLaunch.begin(attempt.job, uuid4())
    assembly._claim_certify(bundle.pk, attempt.job, launch)

    assert launch.number > held[assembly.LAUNCH_NUMBER]
    assert _held_claim(bundle) == launch.claim


def test_a_launch_held_up_before_it_is_numbered_gives_way_to_a_later_one(attempt):
    """The later one read the job after it, and began first."""
    _assembled(attempt)
    held_up = HostedHarnessJob.no_workspace_objects.get(pk=attempt.job_id)
    later = assembly.CertifyLaunch.begin(attempt.job, uuid4())

    with pytest.raises(LaunchOutdated) as refused:
        assembly.CertifyLaunch.begin(held_up, uuid4())

    assert refused.value.code == "launch_superseded"
    record = _stored_metadata(attempt.job_id)["assembly"]
    assert record == {assembly.LAUNCH_NUMBER: later.number}


def test_a_caller_that_joined_a_claim_does_not_release_it(attempt):
    bundle, _claim = _claimed_bundle(attempt)
    joining = assembly.CertifyLaunch.begin(attempt.job)

    assembly._claim_certify(bundle.pk, attempt.job, joining)

    assert assembly.release_certify_claim(attempt.job, launch=joining) is False
    assert _held_claim(bundle)["attempt_id"] == str(attempt.id)


@pytest.mark.parametrize("deleted", [False, True])
def test_an_ended_job_keeps_no_certification_claim(attempt, deleted):
    """No launch is left to hold it, whichever one made it."""
    bundle = _make_pending_bundle(attempt.job)
    assembly._claim_certify(bundle.pk, attempt.job)
    HostedHarnessJob.no_workspace_objects.filter(pk=attempt.job_id).update(
        state=HostedHarnessJob.State.CANCELED,
        credentials_revoked_through=attempt.attempt_number,
        deleted=deleted,
    )

    assert assembly.release_certify_claim(attempt.job, attempt=attempt) is True

    bundle.refresh_from_db()
    assert bundle.certificate is None


@current_or_queued_again
def test_a_refused_launch_stands_only_for_the_run_it_was_of(attempt, displaced):
    """A replayed launch hands the refused attempt back; a rerun's launch goes on."""
    jobs = HostedHarnessJob.no_workspace_objects.filter(pk=attempt.job_id)
    attempt.state = attempt.State.FAILED
    attempt.terminal_stage = "failed"
    attempt.terminal_failure = {"details": {"provider_status_code": 400}}
    attempt.save()
    if displaced:
        _queue_again(attempt.job_id)
        jobs.update(state=HostedHarnessJob.State.ADMITTED)

    refused = _gateway()._finish_refused_cleanup(jobs.get())

    attempt.refresh_from_db()
    assert attempt.cleanup_verified_at is not None
    states = HostedHarnessJob.State
    assert jobs.get().state == (states.ADMITTED if displaced else states.FAILED)
    assert (refused is None) is displaced


@pytest.fixture
def credentials(attempt, monkeypatch):
    """Mints for attempts of the job as a launch does, and says what still works."""
    run_id = f"job-{attempt.job_id}"
    keys = []
    monkeypatch.setattr(sandbox_ephemeral_key, "_ACTIVE_KEY_IDS", {})
    monkeypatch.setattr(reading_model_credentials, "_ACTIVE_RUN_TOKENS", {})
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "_build_gateway_admin_client",
        lambda: SimpleNamespace(revoke_key=keys.remove),
    )

    def mint(kind, attempt_id):
        key_id = token = None
        if kind == "key":
            key_id = f"key-{attempt_id}"
            keys.append(key_id)
            sandbox_ephemeral_key._remember_key_id(run_id, key_id, 3600)
        else:
            token, _expires_at = reading_model_credentials.mint(
                organization_id=attempt.job.organization_id,
                models=["model-1"],
                run_seconds=600,
                label=run_id,
            )
            reading_model_credentials.remember_run_token(run_id, token, 600)
        gateway_service._remember_attempt_credentials(
            attempt_id, key_id=key_id, reading_token=token
        )
        return key_id or token

    def works(credential):
        if credential.startswith("key-"):
            return credential in keys
        try:
            reading_model_credentials.authorize(credential)
        except HostedHarnessError:
            return False
        return True

    return SimpleNamespace(mint=mint, works=works)


@pytest.mark.parametrize(
    ("own", "later", "replacement"),
    [
        ("key", None, None),
        ("token", None, None),
        ("key", "key", "retried"),
        ("token", "token", "retried"),
        ("key", "key", "queued again"),
        ("token", "token", "queued again"),
        ("key", "token", "queued again"),
        ("token", "key", "queued again"),
        ("key", "key", "registered"),
        ("token", "token", "registered"),
    ],
)
def test_cleanup_revokes_only_what_was_minted_for_its_own_attempt(
    attempt, credentials, own, later, replacement
):
    """A replacement's launch mints ahead of registering, under the same job."""
    minted = credentials.mint(own, attempt.id)
    if replacement == "queued again":
        _queue_again(attempt.job_id)
    replacing = credentials.mint(later, uuid4()) if later else None
    if replacement == "registered":
        register_attempt(attempt.job_id, endpoint_base_url=BASE_URL)

    _gateway()._delete_and_record(attempt, retry_pending=replacement == "retried")

    assert not credentials.works(minted)
    assert replacing is None or credentials.works(replacing)


@pytest.mark.parametrize("kind", ["key", "token"])
def test_cleanup_revokes_nothing_it_cannot_tell_is_its_own(attempt, credentials, kind):
    latest = credentials.mint(kind, uuid4())

    _gateway()._delete_and_record(attempt, retry_pending=True)

    assert credentials.works(latest)


@pytest.mark.parametrize("kind", ["key", "token"])
@pytest.mark.parametrize("ended_by", ["cleanup", "displaced poll", "stopped rerun"])
def test_an_attempts_credentials_end_before_its_cleanup_is_recorded(
    attempt, credentials, monkeypatch, ended_by, kind
):
    """The worker exits as it records the cleanup, after which no poll comes back."""
    own = credentials.mint(kind, attempt.id)
    if ended_by != "cleanup":
        _queue_again(attempt.job_id)
    if ended_by == "stopped rerun":
        _without_sandbox(attempt)
        HostedHarnessJob.no_workspace_objects.filter(pk=attempt.job_id).update(
            cancel_requested_at=timezone.now()
        )
    monkeypatch.setattr(
        gateway_service, "record_cleanup", Mock(side_effect=RuntimeError("exited"))
    )

    with pytest.raises(RuntimeError, match="exited"):
        if ended_by == "cleanup":
            _gateway()._delete_and_record(attempt, retry_pending=True)
        else:
            _gateway()._reconcile_displaced(attempt, attempt.job)

    assert not credentials.works(own)


@pytest.mark.parametrize("kind", ["key", "token"])
def test_a_displaced_poll_ends_its_own_credentials_with_no_sandbox_to_delete(
    attempt, credentials, kind
):
    """The job goes on, so this poll records no cleanup for the attempt."""
    own = credentials.mint(kind, attempt.id)
    replacing = credentials.mint(kind, uuid4())
    _without_sandbox(attempt)
    _queue_again(attempt.job_id)

    polled = _gateway().reconcile_completed(attempt)

    assert polled.state == HostedHarnessJob.State.QUEUED
    attempt.refresh_from_db()
    assert attempt.cleanup_verified_at is None
    assert not credentials.works(own)
    assert credentials.works(replacing)


@pytest.mark.parametrize("kind", ["key", "token"])
@pytest.mark.parametrize("found_by", ["poll", "displaced poll", "stop"])
def test_a_missing_sandbox_ends_only_its_own_attempts_credentials(
    attempt, credentials, monkeypatch, found_by, kind
):
    """Its cleanup is recorded without a delete, and no later poll comes back for it."""
    own = credentials.mint(kind, attempt.id)
    replacing = credentials.mint(kind, uuid4())
    gateway = _gateway()

    def displaced_as_it_is_read(_attempt):
        _queue_again(attempt.job_id)
        raise SandboxNotFoundError("gone")

    if found_by == "displaced poll":
        monkeypatch.setattr(gateway, "inspect", displaced_as_it_is_read)

    if found_by == "stop":
        gateway.cancel(attempt.job, reason="user_canceled")
    else:
        gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    assert attempt.cleanup_verified_at is not None
    assert not credentials.works(own)
    assert credentials.works(replacing)


@pytest.mark.parametrize(
    ("decided_by", "moved_on"),
    [
        ("deadline", None),
        ("deadline", "superseded"),
        ("deadline", "queued"),
        ("deadline", "registered"),
        ("attempt", None),
        ("attempt", "queued"),
        ("attempt", "registered"),
    ],
)
def test_a_cancel_decided_for_an_attempt_spares_the_one_that_replaces_it(
    attempt, monkeypatch, decided_by, moved_on
):
    """The job moves on after the poll read its check as overdue, or the activity read
    its attempt as current, and ahead of the cancel having the job's lock."""
    job_id = attempt.job_id
    cancel = gateway_service.request_cancellation
    moved_to, released = [], []

    def moving_first(job, reason, **fence):
        if moved_on == "superseded":
            _displace(attempt, "superseded")
        elif moved_on:
            _queue_again(job_id)
        if moved_on == "registered":
            register_attempt(
                job_id, endpoint_base_url=BASE_URL, provider_ref="sandbox-2"
            )
        moved_to.append(_job_row(job_id))
        return cancel(job, reason, **fence)

    monkeypatch.setattr(gateway_service, "request_cancellation", moving_first)
    monkeypatch.setattr(validation, "overdue", lambda _job: True)
    monkeypatch.setattr(
        assembly,
        "release_certify_claim_best_effort",
        lambda _job, **_attempt: released.append("certify"),
    )
    gateway = _gateway()

    if decided_by == "deadline":
        gateway.reconcile_completed(attempt)
    else:
        gateway.cancel(
            attempt.job, reason=validation.CHECK_TIMED_OUT, attempt_id=attempt.id
        )

    job = HostedHarnessJob.no_workspace_objects.get(pk=job_id)
    attempt.refresh_from_db()
    if moved_on is None:
        assert job.state == HostedHarnessJob.State.CANCELED
        assert job.cancel_reason == validation.CHECK_TIMED_OUT
        assert released
        return
    assert [_job_row(job_id)] == moved_to
    assert job.cancel_requested_at is None
    assert released == []
    # A poll still removes its own attempt's sandbox; no attempt was canceled.
    assert (attempt.cleanup_verified_at is not None) == (decided_by == "deadline")
    assert not job.attempts.filter(terminal_stage="canceled").exists()


@pytest.mark.django_db(transaction=True)
def test_a_superseded_attempt_is_left_to_the_next_launch(attempt):
    """The launch that superseded it can end without deleting the attempt's sandbox."""
    recovery = HostedHarnessLaunchRecoveryInput(job_id=str(attempt.job_id), slot_id="")

    def resumed():
        return asyncio.run(recover_or_release_hosted_harness_launch(recovery))

    assert resumed().attempt_id == str(attempt.pk)
    _displace(attempt, "superseded")
    assert resumed().attempt_id is None

    _job, _parallelism, stale = prepare_launch_before_sandbox(attempt.job_id)
    assert stale == [attempt.pk]


@pytest.mark.django_db(transaction=True)
def test_a_stop_still_reaches_a_superseded_attempt_that_none_has_replaced(
    attempt, monkeypatch
):
    """No later attempt has registered that the Stop of the job could reach instead."""
    _displace(attempt, "superseded")
    _job, stale = HostedHarnessGateway._check_stale_cancel(attempt.job, attempt.pk)
    assert stale is False
    request_cancellation(attempt.job, "user_canceled")
    cancel = Mock(return_value=attempt.job)
    monkeypatch.setattr(HostedHarnessGateway, "cancel", cancel)

    # The launch that met the Stop hands the attempt back while its sandbox is left.
    failure = HostedHarnessLaunchFailureInput(job_id=str(attempt.job_id))
    recovered = asyncio.run(record_hosted_harness_launch_failure(failure))
    assert recovered.attempt_id == str(attempt.pk)
    cancel.assert_not_called()

    asyncio.run(
        cancel_hosted_harness_attempt(
            HostedHarnessAttemptInput(attempt_id=str(attempt.pk))
        )
    )

    cancel.assert_called_once()
    assert cancel.call_args.kwargs["attempt_id"] == attempt.pk


@pytest.mark.parametrize("ended_by", ["stop", "poll"])
@pytest.mark.parametrize("cleaned", [False, True])
def test_a_stop_ends_a_job_whose_attempt_is_superseded(attempt, ended_by, cleaned):
    """Also once the launch that superseded the attempt has deleted its sandbox."""
    _displace(attempt, "superseded")
    gateway = _gateway()
    if cleaned:
        gateway._delete_superseded_attempts_by_ids([attempt.pk])
    request_cancellation(attempt.job, "user_canceled")

    if ended_by == "stop":
        stopped = gateway.cancel(
            attempt.job, reason="user_canceled", attempt_id=attempt.pk
        )
    else:
        stopped = gateway.reconcile_completed(attempt)

    assert stopped.state == HostedHarnessJob.State.CANCELED
    assert stopped.failure is None
    attempt.refresh_from_db()
    assert attempt.state == HostedHarnessAttempt.State.SUPERSEDED
    assert attempt.cleanup_verified_at is not None


@pytest.mark.parametrize("displaced", [None, "superseded", "replaced"])
def test_a_failed_launch_ends_only_its_current_attempt(attempt, displaced):
    """Its sandbox can fail it because the launch after it has deleted that sandbox."""
    if displaced:
        _displace(attempt, "superseded")
    if displaced == "replaced":
        register_attempt(attempt.job_id, endpoint_base_url=BASE_URL)
    left = _job_row(attempt.job_id)

    failed = _gateway()._record_launch_failure(
        attempt, RuntimeError("the upload failed"), sandbox=object()
    )

    assert failed.pk == attempt.pk
    if displaced:
        assert failed.state == HostedHarnessAttempt.State.SUPERSEDED
        _assert_only_the_sandbox_was_settled(attempt, failed.job, [left])
        return
    attempt.refresh_from_db()
    assert attempt.terminal_failure["code"] == "sandbox_launch_failed"
    assert failed.job.state == HostedHarnessJob.State.RETRY_WAIT


def _slot(job, state, **fields):
    """A slot of the job's. A launch has a pending one until its sandbox is made."""
    return SandboxSlot.no_workspace_objects.create(
        organization=job.organization,
        kind=SandboxSlot.Kind.HOSTED_JOB,
        owner_id=str(job.pk),
        state=state,
        **fields,
    )


def _made_active(job, provider_ref):
    """The slot activate_slot makes for a sandbox when its launch's own has lapsed."""
    now = timezone.now()
    return _slot(
        job,
        SandboxSlot.State.ACTIVE,
        provider_ref=provider_ref,
        enqueued_at=now,
        acquired_at=now,
    )


def _later_launch(job, slot):
    """The slot of a later launch, which has registered no attempt yet: a pending one,
    or an active one for the sandbox it has made."""
    if slot == "lapsed, then active":
        _slot(job, SandboxSlot.State.RELEASED, release_reason="lease_expired")
        return _made_active(job, "sandbox-2")
    return _slot(job, slot, provider_ref="sandbox-2" if slot == "active" else "")


@pytest.fixture
def browser_released(monkeypatch):
    released = []
    monkeypatch.setattr(
        gateway_service,
        "_release_remote_browser_semaphore_best_effort",
        lambda job: released.append(job.pk),
    )
    return released


@pytest.mark.parametrize("has_sandbox", [False, True])
@pytest.mark.parametrize("later", ["waiting", "acquiring", "active", "queued again"])
def test_a_failed_launch_leaves_the_job_to_the_launch_after_it(
    attempt, browser_released, later, has_sandbox
):
    """The later launch has the job from when it is admitted, which is ahead of when it
    supersedes the attempt, until it registers its own."""
    bundle, claim = _claimed_bundle(attempt)
    own = _slot(attempt.job, SandboxSlot.State.ACTIVE, provider_ref="sandbox-1")
    if not has_sandbox:
        _without_sandbox(attempt)
    if later == "queued again":
        _queue_again(attempt.job_id)
    else:
        _later_launch(attempt.job, later)
    held = claim()
    left = _job_row(attempt.job_id)

    failed = _gateway()._record_launch_failure(
        attempt,
        RuntimeError("the upload failed"),
        sandbox=object() if has_sandbox else None,
        slot_id=str(own.pk),
    )

    assert failed.state == HostedHarnessAttempt.State.SUPERSEDED
    _assert_only_the_sandbox_was_settled(attempt, failed.job, [left])
    assert _held_claim(bundle) == held
    assert browser_released == []


@pytest.mark.parametrize("kept", ["guest started", "own slot", "no slot"])
def test_a_failed_launch_ends_an_attempt_no_later_launch_supersedes(attempt, kept):
    """A later launch is handed back an attempt whose guest was started. A slot that is
    the launch's own, or that it cannot tell from its own, is no later launch's."""
    pending = _slot(attempt.job, SandboxSlot.State.ACQUIRING)
    slot_id = str(pending.pk) if kept == "own slot" else None
    if kept == "guest started":
        own = _slot(attempt.job, SandboxSlot.State.ACTIVE, provider_ref="sandbox-1")
        slot_id = str(own.pk)
        attempt.state = HostedHarnessAttempt.State.RUNNING
        attempt.save(update_fields=["state", "updated_at"])

    failed = _gateway()._record_launch_failure(
        attempt, RuntimeError("the launch failed"), sandbox=object(), slot_id=slot_id
    )

    attempt.refresh_from_db()
    assert attempt.state == HostedHarnessAttempt.State.FAILED
    assert attempt.terminal_failure["code"] == "sandbox_launch_failed"
    assert failed.job.state == HostedHarnessJob.State.RETRY_WAIT


def test_a_failed_launch_leaves_the_job_to_one_that_began_during_its_cleanup(
    attempt, monkeypatch
):
    """The attempt keeps the failure it had by then. The job is the later launch's."""
    gateway = _gateway()
    left = []

    def deleted_meanwhile(*_args, **_kwargs):
        _displace(attempt, "superseded")
        left.append(_job_row(attempt.job_id))
        raise SandboxNotFoundError("gone")

    monkeypatch.setattr(gateway.client, "get", deleted_meanwhile)

    failed = gateway._record_launch_failure(
        attempt, RuntimeError("the upload failed"), sandbox=object()
    )

    assert [_job_row(attempt.job_id)] == left
    assert failed.job.state == left[0]["state"]
    attempt.refresh_from_db()
    assert attempt.state == HostedHarnessAttempt.State.SUPERSEDED
    assert attempt.terminal_failure["code"] == "sandbox_launch_failed"
    assert attempt.cleanup_verified_at is not None


@pytest.mark.parametrize("has_sandbox", [False, True])
@pytest.mark.parametrize(
    "later", [None, "waiting", "acquiring", "active", "queued again"]
)
def test_a_failed_launch_releases_no_browser_slot_that_a_later_one_took(
    attempt, browser_released, monkeypatch, later, has_sandbox
):
    """The browser slot is held by job, and a launch takes it once it is admitted, ahead
    of superseding the attempt. Here that happens while the failed launch cleans up."""
    own = _slot(attempt.job, SandboxSlot.State.ACTIVE, provider_ref="sandbox-1")
    if not has_sandbox:
        _without_sandbox(attempt)
    revoke = gateway_service._revoke_attempt_credentials

    def cleaning_up(ended):
        revoke(ended)
        if later == "queued again":
            _queue_again(attempt.job_id)
        elif later:
            _later_launch(attempt.job, later)

    monkeypatch.setattr(gateway_service, "_revoke_attempt_credentials", cleaning_up)

    failed = _gateway()._record_launch_failure(
        attempt,
        RuntimeError("the upload failed"),
        sandbox=object() if has_sandbox else None,
        slot_id=str(own.pk),
    )

    assert browser_released == ([] if later else [attempt.job_id])
    attempt.refresh_from_db()
    assert attempt.cleanup_verified_at is not None
    if later != "queued again":
        assert failed.job.state == HostedHarnessJob.State.RETRY_WAIT


@pytest.mark.parametrize("later", [None, "waiting", "acquiring", "active"])
def test_a_poll_with_no_sandbox_releases_no_browser_slot_of_a_later_launch(
    attempt, browser_released, later
):
    """The job waits for its retry, and the next launch has not superseded the failed
    attempt yet. The attempt names no sandbox, so its poll knows no slot of its own."""
    own = _slot(attempt.job, SandboxSlot.State.RELEASED, release_reason="create_failed")
    _without_sandbox(attempt)
    gateway = _gateway()
    failed = gateway._record_launch_failure(
        attempt, RuntimeError("the provider made none"), slot_id=str(own.pk)
    )
    assert failed.state == HostedHarnessAttempt.State.FAILED
    assert browser_released == [attempt.job_id]
    browser_released.clear()
    if later:
        _later_launch(attempt.job, later)

    polled = gateway.reconcile_completed(failed)

    assert polled.state == HostedHarnessJob.State.RETRY_WAIT
    assert browser_released == ([] if later else [attempt.job_id])


@pytest.mark.parametrize(
    "since", [None, "its own attempt", "admitted", "active", "registered", "run again"]
)
def test_a_launch_with_no_attempt_releases_only_its_own_browser_slot(
    attempt, browser_released, since
):
    job = attempt.job
    job.refresh_from_db()
    launch = assembly.CertifyLaunch.begin(job, uuid4())
    own = _slot(job, SandboxSlot.State.RELEASED, release_reason="lease_expired")
    if since in ("its own attempt", "registered"):
        _displace(attempt, "superseded")
        register_attempt(
            job.pk,
            endpoint_base_url=BASE_URL,
            attempt_id=launch.attempt_id if since == "its own attempt" else None,
        )
    elif since == "run again":
        metadata = {**(job.payload.get("metadata") or {}), **next_run_cycle(job)}
        HostedHarnessJob.no_workspace_objects.filter(pk=job.pk).update(
            payload={**job.payload, "metadata": metadata}
        )
    elif since:
        _later_launch(job, "acquiring" if since == "admitted" else since)

    gateway_service._release_browser_slot_unless_taken(
        job, launch=launch, slot_id=str(own.pk)
    )

    kept = since not in (None, "its own attempt")
    assert browser_released == ([] if kept else [job.pk])


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "later", [None, "waiting", "acquiring", "active", "lapsed, then active"]
)
def test_a_launch_recovery_ends_the_job_only_ahead_of_a_later_launch(
    attempt, browser_released, later
):
    """It comes from a launch that ended with no attempt of its own. The job's latest
    one is superseded, by that launch or by the one after it."""
    bundle, claim = _claimed_bundle(attempt)
    _displace(attempt, "superseded")
    own = _slot(attempt.job, SandboxSlot.State.RELEASED, release_reason="lease_expired")
    after = _later_launch(attempt.job, later) if later else None
    held = claim()
    left = _job_row(attempt.job_id)
    failure = HostedHarnessLaunchFailureInput(
        job_id=str(attempt.job_id), code="launch_failed", slot_id=str(own.pk)
    )

    recovered = asyncio.run(record_hosted_harness_launch_failure(failure))

    own.refresh_from_db()
    assert recovered.attempt_id is None
    if after is None:
        # Nothing else is left to end the job.
        assert recovered.state == HostedHarnessJob.State.FAILED
        assert _job_row(attempt.job_id)["failure"]["code"] == "launch_failed"
        assert _held_claim(bundle) is None
        assert browser_released == [attempt.job_id]
        assert own.release_reason == "launch_failed"
        return
    assert recovered.state == "superseded"
    assert _job_row(attempt.job_id) == left
    assert _held_claim(bundle) == held
    assert browser_released == []
    assert own.release_reason == "superseded"
    kept = after.state
    after.refresh_from_db()
    assert after.state == kept


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "other", ["released", "lapsed", "earlier", "its own", "of an attempt"]
)
def test_a_launch_recovery_ends_the_job_beside_a_slot_of_no_later_launch(
    attempt, browser_released, other
):
    """Nothing ends the job after a recovery that leaves it to a later launch, so the
    slot has to be one's: neither ended, nor left behind by an earlier launch, nor made
    for this one, nor that of an attempt."""
    job = attempt.job
    active = SandboxSlot.State.ACTIVE
    _displace(attempt, "superseded")
    if other == "earlier":
        _slot(job, active, provider_ref="sandbox-2")
    own = _slot(job, SandboxSlot.State.RELEASED, release_reason="lease_expired")
    if other == "released":
        _slot(job, SandboxSlot.State.RELEASED, provider_ref="sandbox-2")
    elif other == "lapsed":
        past = timezone.now() - timedelta(seconds=1)
        _slot(job, active, provider_ref="sandbox-2", lease_expires_at=past)
    elif other == "its own":
        _made_active(job, "sandbox-2")
    elif other == "of an attempt":
        _slot(job, active, provider_ref="sandbox-1")
    failure = HostedHarnessLaunchFailureInput(
        job_id=str(job.pk), code="launch_failed", slot_id=str(own.pk)
    )

    recovered = asyncio.run(record_hosted_harness_launch_failure(failure))

    assert recovered.state == HostedHarnessJob.State.FAILED
    assert _job_row(job.pk)["failure"]["code"] == "launch_failed"
    assert browser_released == [job.pk]
