import io
import json
import os
import shlex
import subprocess
import sys
import tarfile
import threading
import uuid
from datetime import timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connections
from django.utils import timezone
from minio.error import S3Error
from structlog.testing import capture_logs

from simulate.models import (
    CallExecution,
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HostedHarnessAttempt,
    HostedHarnessJob,
    HostedHarnessScenario,
    TestExecution,
)
from simulate.services import hosted_harness_gateway as gateway_module
from simulate.services.harness_capacity import SandboxCapacity
from simulate.services.harness_versioning import archives, assembly
from simulate.services.harness_versioning.backfill import (
    backfill_environment,
    effective_runtime,
)
from simulate.services.harness_versioning.versions import record_authoring
from simulate.services.hosted_harness import (
    AlreadyLaunched,
    HostedHarnessError,
    LaunchOutdated,
    LaunchStopped,
    VersionPicks,
    create_selected_harness_run,
    next_run_cycle,
    register_attempt,
    rerun_calls_in_run,
    resume_run,
)
from simulate.services.hosted_harness_gateway import (
    BUNDLE_SOURCE_STALE,
    HostedHarnessGateway,
    _empty_source_archive,
)
from simulate.tests.sandbox_reads import answer_read
from simulate.tests.test_harness_amend_archive import NAMES, _key
from simulate.tests.test_harness_versioning_backfill import (
    _agent_version,
    _definition,
    _legacy,
)
from simulate.tests.test_harness_versioning_backfill import (
    storage as storage,  # noqa: F401 - fixture
)
from simulate.tests.test_harness_versioning_record import _authoring, _scenario
from simulate.tests.test_harness_versioning_runs import _run
from simulate.tests.test_hosted_harness_gateway import (
    _Daytona,
    assert_only_the_entrypoints_are_harness_steps,
)

pytestmark = pytest.mark.django_db

SOURCE_DIGEST = "e" * 64
BUNDLE_DIGEST = "sha256:" + "d" * 64
MANIFEST = {
    "files": [{"path": "world.sqlite", "sha256": "a" * 64, "size": 2}],
    "digest": BUNDLE_DIGEST,
    "provenance": {"source_digest": SOURCE_DIGEST},
}


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


def _certificate(digest=BUNDLE_DIGEST):
    return {"status": "passed", "compiler": {"bundle_digest": digest}}


def _sealed_authoring(*, digest=BUNDLE_DIGEST, certified=None, **extra):
    """An authoring tree whose sealed bundle has ``digest`` and a certificate for
    ``certified`` (the same bundle unless given)."""
    return _authoring(
        **{
            "environment-bundle/manifest.json": json.dumps(
                {**MANIFEST, "digest": digest}
            ),
            "runtime-validation.json": json.dumps(_certificate(certified or digest)),
            "generic-harness/certification.json": json.dumps({"status": "certified"}),
            **extra,
        }
    )


def _graded_authoring(sub_goals):
    """A sealed tree whose scenarios grade these sub-goals; its catalogue is ``refunded``.

    A scenario given ``None`` has no ``sub_goals`` field.
    """
    documents = [
        {**_scenario(name), **({} if goals is None else {"sub_goals": goals})}
        for name, goals in sub_goals.items()
    ]
    files = {"scenarios.json": json.dumps(documents)}
    for document in documents:
        files[f"scenarios/{document['name']}/scenario.json"] = json.dumps(document)
    return _sealed_authoring(**files)


def _environment(user, workspace, key, storage, *, body=None):
    """A backfilled environment whose sealed bundle is cached for A1 × E1 × S1."""
    definition = _definition(user, workspace)
    _agent_version(definition)
    environment = _legacy(
        user,
        workspace,
        key,
        storage,
        body=_sealed_authoring() if body is None else body,
        definition=definition,
    )
    backfill_environment(environment.id)
    environment.refresh_from_db()
    assert environment.assembled_bundle_id is not None
    # Its build proved every case on this pair, so a run sends them.
    from simulate.tests.harness_validation import prove_pair

    prove_pair(environment)
    return environment


def _row(environment):
    return HarnessAssembledBundle.no_workspace_objects.get(
        id=environment.assembled_bundle_id
    )


def _uncache(environment):
    HarnessAssembledBundle._base_manager.filter(job=environment).update(
        state="pending", object_key=None, certificate=None
    )


def _files(body):
    return archives.read_archive(body)


@pytest.fixture
def gateway(monkeypatch, settings):
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
        lambda _self, _job: (_empty_source_archive(), ""),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
        lambda _self, _job: {},
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {"AGENTCC_BASE_URL": "https://gateway.example.test"},
    )
    monkeypatch.setattr(
        "simulate.services.harness_capacity.configured_capacity",
        lambda _payload: SandboxCapacity("selected", 2, 4096, 10, 1),
    )
    instance = object.__new__(HostedHarnessGateway)
    instance.client = _Daytona()
    instance.snapshot = "alk-hosted-v1"
    instance.snapshot_digest = ""
    return instance


def _launch(gateway, run):
    attempt = gateway.launch(run, endpoint_base_url="https://platform.example.com")
    run.refresh_from_db()
    return attempt


def _command(gateway):
    return gateway.client.sandbox.process.session_request.command


def _move_defaults(environment):
    """A new build, so runs made before it are pinned to other than the defaults."""
    record_authoring(
        environment,
        _sealed_authoring(contract={"agent": "other", "tools": []}),
        origin="authoring",
    )
    environment.refresh_from_db()


def _off_defaults(run):
    """As a rerun pinned to versions other than its environment's defaults."""
    payload = dict(run.payload)
    metadata = dict(payload["metadata"])
    metadata["assembly"] = {**metadata["assembly"], "defaults": False}
    payload["metadata"] = metadata
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(payload=payload)
    run.refresh_from_db()
    return run


def _as_provider_agent(run):
    payload = dict(run.payload)
    payload["source"] = {"kind": "provider"}
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(payload=payload)
    run.refresh_from_db()


def _exit_78(gateway, monkeypatch):
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _: {"exit_code": 78, "logs": "rejected", "process_logs": ""},
    )
    monkeypatch.setattr(
        gateway,
        "_delete_and_record",
        lambda attempt, *, retry_pending=False: attempt.job,
    )


def _run_source_check(tmp_path, found, old=None):
    package = tmp_path / "fi" / "alk" / "harness"
    package.mkdir(parents=True, exist_ok=True)
    for folder in (tmp_path / "fi", tmp_path / "fi" / "alk", package):
        (folder / "__init__.py").write_text("")
    provision = (
        "import os\n\n\n"
        "def source_fingerprint(path):\n"
        "    assert path == '/work/source'\n"
        "    return os.environ['FOUND']\n"
    )
    if old is not None:
        provision += (
            "\n\n"
            "def local_build_fingerprint(path, *, exclude=None):\n"
            "    assert path == '/work/source'\n"
            "    return os.environ['OLD']\n"
        )
    (package / "provision.py").write_text(provision)
    command = assembly.source_check_command(SOURCE_DIGEST)
    assert command.startswith("python -c ") and command.endswith(" && ")
    runnable = shlex.quote(sys.executable) + command.removeprefix("python") + "true"
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "FOUND": found}
    if old is not None:
        env["OLD"] = old
    return subprocess.run(
        runnable,
        shell=True,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


class TestKey:
    def test_runs_and_the_backfill_agree_on_the_key(self, user, workspace, storage):
        environment = _environment(user, workspace, "asm-key", storage)
        row = _row(environment)
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=environment.agent_version_id
        )

        run = _run(environment)

        assert row.assembly_key == assembly.bundle_key(
            runtime, environment.environment_version, environment.suite_version
        )
        assert run.assembled_bundle_id == row.id
        assert run.payload["metadata"]["version_pins"]["assembly_key"] == (
            row.assembly_key
        )

    def test_the_backfilled_row_keeps_the_source_it_was_built_from(
        self, user, workspace, storage
    ):
        row = _row(_environment(user, workspace, "asm-key-digest", storage))

        assert row.certificate == {
            **_certificate(),
            "source_digest": SOURCE_DIGEST,
        }
        assert row.bundle_digest == BUNDLE_DIGEST


class TestSeeding:
    def _rebuilt(self, environment, origin="authoring", **sealed):
        body = _sealed_authoring(
            contract={"agent": "support", "tools": ["refund"]}, **sealed
        )
        return record_authoring(environment, body, origin=origin)

    def test_a_build_caches_its_sealed_bundle_for_the_new_pair(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "asm-seed", storage)

        recorded = self._rebuilt(environment)

        row = HarnessAssembledBundle.no_workspace_objects.get(
            job=environment, environment_version=recorded.environment
        )
        assert (row.state, row.agent_version_id) == (
            "ready",
            environment.agent_version_id,
        )
        assert row.suite_version_id == recorded.suite.id
        assert row.certificate["source_digest"] == SOURCE_DIGEST
        assert row.bundle_digest == BUNDLE_DIGEST
        files = _files(storage.objects[row.object_key])
        assert "environment-bundle/manifest.json" in files
        environment.refresh_from_db()
        assert _run(environment).assembled_bundle_id == row.id

    def test_an_edit_does_not_cache_the_bundle_it_carries(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "asm-seed-edit", storage)

        recorded = self._rebuilt(environment, origin="manual")

        assert not HarnessAssembledBundle.no_workspace_objects.filter(
            environment_version=recorded.environment
        ).exists()

    def test_a_bundle_its_certificate_is_not_for_is_not_cached(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "asm-seed-stale", storage)

        with capture_logs() as logs:
            recorded = self._rebuilt(environment, certified="sha256:" + "0" * 64)

        assert not HarnessAssembledBundle.no_workspace_objects.filter(
            environment_version=recorded.environment
        ).exists()
        assert {
            "outcome": "seed_skipped",
            "reason": "certificate_digest_mismatch",
        }.items() <= next(one for one in logs if "outcome" in one).items()

    def test_a_bundle_without_a_digest_is_not_cached(self, user, workspace, storage):
        older = _authoring()
        assert not assembly.certifies_bundle(_files(older))

        environment = _legacy(user, workspace, "asm-seed-older", storage, body=older)
        backfill_environment(environment.id)

        environment.refresh_from_db()
        assert environment.environment_version_id is not None
        assert environment.assembled_bundle_id is None

    def test_a_newer_build_replaces_the_bundle_of_the_same_pair(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "asm-seed-newer", storage)
        recorded = self._rebuilt(environment)
        before = HarnessAssembledBundle.no_workspace_objects.get(
            job=environment, environment_version=recorded.environment
        )
        newer = "sha256:" + "a" * 64

        again = self._rebuilt(environment, digest=newer)

        after = HarnessAssembledBundle.no_workspace_objects.get(id=before.id)
        assert (again.environment, again.suite) == (
            recorded.environment,
            recorded.suite,
        )
        assert (after.state, after.bundle_digest) == ("ready", newer)
        assert after.object_key != before.object_key

    def test_a_seeding_error_never_fails_the_save(
        self, user, workspace, storage, monkeypatch
    ):
        environment = _environment(user, workspace, "asm-seed-error", storage)

        def broken(*_args, **_kwargs):
            HarnessAssembledBundle._base_manager.filter(job=environment).delete()
            raise RuntimeError("seeding broke")

        monkeypatch.setattr(assembly, "seed_from_build", broken)

        recorded = self._rebuilt(environment)

        environment.refresh_from_db()
        assert environment.environment_version_id == recorded.environment.id
        # The savepoint rolled the half-done seeding back.
        assert HarnessAssembledBundle.no_workspace_objects.filter(
            job=environment
        ).exists()

    def test_nothing_is_cached_without_an_agent_side_row(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "asm-seed-noside", storage)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=environment.agent_version_id
        ).delete()

        recorded = self._rebuilt(environment)

        assert not HarnessAssembledBundle.no_workspace_objects.filter(
            environment_version=recorded.environment
        ).exists()


class TestRunCreate:
    def test_a_ready_row_is_a_hit(self, user, workspace, storage):
        environment = _environment(user, workspace, "asm-hit", storage)
        row = _row(environment)

        run = _run(environment)

        assert run.payload["metadata"]["assembly"] == {
            "key": row.assembly_key,
            "bundle_id": str(row.id),
            "cached": True,
            "defaults": True,
        }

    def test_a_new_combination_is_a_pending_miss(self, user, workspace, storage):
        environment = _environment(user, workspace, "asm-miss", storage)
        HarnessAssembledBundle._base_manager.filter(job=environment).delete()

        run = _run(environment)

        row = HarnessAssembledBundle.no_workspace_objects.get(job=environment)
        assert row.state == "pending"
        assert run.assembled_bundle_id == row.id
        assert run.payload["metadata"]["assembly"]["cached"] is False

    def test_a_failed_row_is_built_again(self, user, workspace, storage):
        environment = _environment(user, workspace, "asm-failed", storage)
        HarnessAssembledBundle._base_manager.filter(job=environment).update(
            state="failed", error={"code": "x"}
        )

        run = _run(environment)

        row = _row(environment)
        assert (row.state, row.error, row.object_key) == ("pending", None, None)
        assert run.payload["metadata"]["assembly"]["cached"] is False

    def test_without_a_side_row_the_run_is_not_assembled(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "asm-noside", storage)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=environment.agent_version_id
        ).delete()

        run = _run(environment)

        assert run.assembled_bundle_id is None
        assert "assembly" not in run.payload["metadata"]
        assert "assembly_key" not in run.payload["metadata"]["version_pins"]

    def test_with_the_flag_off_the_run_is_not_assembled(
        self, user, workspace, storage, settings
    ):
        environment = _environment(user, workspace, "asm-flag-off", storage)
        settings.HARNESS_VERSIONING_ENABLED = False

        run = _run(environment)

        assert run.assembled_bundle_id is None
        assert "assembly" not in run.payload["metadata"]

    def test_a_scenario_that_grades_no_sub_goal_is_refused(
        self, user, workspace, storage
    ):
        body = _graded_authoring({NAMES[0]: ["unknown"], NAMES[1]: ["refunded"]})
        environment = _environment(
            user, workspace, "asm-ungradable", storage, body=body
        )

        with pytest.raises(HostedHarnessError) as error:
            create_selected_harness_run(
                environment,
                scenario_keys=[_key(NAMES[0]), _key(NAMES[1])],
                trials=1,
                idempotency_key="r",
            )

        assert (error.value.code, error.value.status_code) == (
            "scenario_ungradable",
            422,
        )
        assert error.value.message.startswith(f"{_key(NAMES[0])} grades no sub-goal")
        assert _run(environment, [_key(NAMES[1])], key="r2").assembled_bundle_id

    def test_a_worker_only_scenario_is_refused_and_task_plus_worker_is_accepted(
        self, user, workspace, storage
    ):
        body = _graded_authoring(
            {
                NAMES[0]: [{"name": "w_check", "subject": "worker:refund"}],
                NAMES[1]: [
                    {"name": "refunded", "subject": "task"},
                    {"name": "w_check", "subject": "worker:refund"},
                ],
            }
        )
        environment = _environment(
            user, workspace, "asm-worker-only", storage, body=body
        )

        with pytest.raises(HostedHarnessError) as error:
            create_selected_harness_run(
                environment,
                scenario_keys=[_key(NAMES[0])],
                trials=1,
                idempotency_key="r-worker-only",
            )

        assert (error.value.code, error.value.status_code) == (
            "scenario_ungradable",
            422,
        )
        assert _key(NAMES[0]) in error.value.message
        assert "worker sub-goals" in error.value.message
        assert _run(environment, [_key(NAMES[1])], key="r-mixed").assembled_bundle_id

    def test_a_worker_only_environment_refuses_worker_only_scenario(
        self, user, workspace, storage
    ):
        from simulate.models import HarnessEnvironmentVersion

        body = _graded_authoring(
            {NAMES[0]: [{"name": "w_check", "subject": "worker:refund"}]}
        )
        environment = _environment(
            user, workspace, "asm-worker-env", storage, body=body
        )
        HarnessEnvironmentVersion._base_manager.filter(
            id=environment.environment_version_id
        ).update(
            documents={"sub_goals": [{"name": "w_check", "subject": "worker:refund"}]}
        )

        with pytest.raises(HostedHarnessError) as error:
            create_selected_harness_run(
                environment,
                scenario_keys=[_key(NAMES[0])],
                trials=1,
                idempotency_key="r-worker-env",
            )

        assert (error.value.code, error.value.status_code) == (
            "scenario_ungradable",
            422,
        )
        assert _key(NAMES[0]) in error.value.message
        assert "worker sub-goals" in error.value.message

    def test_a_scenario_without_sub_goals_is_not_refused(
        self, user, workspace, storage
    ):
        body = _graded_authoring({NAMES[0]: None, NAMES[1]: ["refunded"]})
        environment = _environment(
            user, workspace, "asm-no-sub-goals", storage, body=body
        )

        run = _run(environment, [_key(NAMES[0])])

        assert run.payload["metadata"]["assembly"]["cached"] is True

    @pytest.mark.parametrize("certify", [False, True])
    def test_a_miss_that_runs_the_default_pair_is_not_refused(
        self, certify, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = certify
        body = _graded_authoring({NAMES[0]: ["unknown"], NAMES[1]: ["refunded"]})
        environment = _environment(
            user, workspace, f"asm-ungradable-miss-{certify}", storage, body=body
        )
        _uncache(environment)

        run = _run(environment, [_key(NAMES[0])])

        assert run.payload["metadata"]["assembly"]["cached"] is False

    def test_todays_path_never_refuses_an_ungradable_scenario(
        self, user, workspace, storage, settings
    ):
        body = _graded_authoring({NAMES[0]: [], NAMES[1]: ["refunded"]})
        environment = _environment(
            user, workspace, "asm-ungradable-off", storage, body=body
        )
        settings.HARNESS_VERSIONING_ENABLED = False

        run = _run(environment, [_key(NAMES[0])])

        assert run.assembled_bundle_id is None


class TestLaunchHit:
    def test_a_bundle_run_replays_its_pins_without_certifying_or_authoring_egress(
        self, user, workspace, storage, gateway, monkeypatch
    ):
        environment = _environment(user, workspace, "bundle-run-pins", storage)
        environment.payload["metadata"].update(
            provided_bundle=True, provided_bundle_recorded=True
        )
        environment.save(update_fields=["payload"])
        run = _run(environment)
        pinned_environment_id = run.environment_version_id
        pinned_suite_id = run.suite_version_id
        # Move the default after creating the run: its recorded picks still win.
        _move_defaults(environment)
        assert environment.environment_version_id != pinned_environment_id
        with patch(
            "simulate.services.hosted_harness_gateway._with_certify_egress"
        ) as egress:
            _launch(gateway, run)
        egress.assert_not_called()
        assert "provided_bundle" not in run.payload["metadata"]
        assert run.environment_version_id == pinned_environment_id
        assert run.suite_version_id == pinned_suite_id
        assert run.payload["metadata"]["assembly"]["outcome"] == "hit"
        assert "--certify-only" not in _command(gateway)
        assert "/work/certify-job.json" not in gateway.client.sandbox.fs.uploads
        replayed = _files(gateway.client.sandbox.fs.uploads["/work/authoring.tar.gz"])
        assert json.loads(replayed["environment-bundle/manifest.json"]) == MANIFEST

    def test_the_cached_bundle_is_replayed_after_a_source_check(
        self, user, workspace, storage, gateway
    ):
        environment = _environment(user, workspace, "asm-launch-hit", storage)
        run = _run(environment)

        attempt = _launch(gateway, run)

        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        command = _command(gateway)
        check = "from fi.alk.harness.provision import source_fingerprint"
        copy = "cp -a /work/authoring/environment-bundle /work/bundle"
        assert check in command and SOURCE_DIGEST in command
        assert command.index(check) < command.index(copy)
        # The source check is a step of its own, without the means to run customer processes.
        steps = gateway.client.sandbox.process.session_request.steps
        checking = [step for step in steps if check in step.command]
        assert len(checking) == 1 and not checking[0].harness
        assert len([step for step in steps if step.harness]) == 2
        assert_only_the_entrypoints_are_harness_steps(steps)
        assert "sys.exit(78)" in command
        assert "--certify-only" not in command
        assert "/work/certify-job.json" not in gateway.client.sandbox.fs.uploads
        metadata = run.payload["metadata"]
        assert metadata["authoring_object_key"].startswith("harness-assembled/")
        assert metadata["assembly"]["outcome"] == "hit"
        files = _files(gateway.client.sandbox.fs.uploads["/work/authoring.tar.gz"])
        assert json.loads(files["environment-bundle/manifest.json"]) == MANIFEST
        assert "runtime-validation.json" in files
        # Every sealed file is replayed, so the run reads its certification as today.
        assert "generic-harness/certification.json" in files
        assert f"scenarios/{NAMES[0]}/scenario.json" in files
        assert run.bundle_digest == BUNDLE_DIGEST

    def test_an_extend_runs_after_authoring_without_the_grant(
        self, user, workspace, storage, gateway
    ):
        environment = _environment(user, workspace, "asm-launch-extend", storage)
        run = _run(environment)
        payload = dict(run.payload)
        payload["metadata"] = {
            **(payload.get("metadata") or {}),
            "scenario_extend": {"target_count": 3, "guidance": ["add a refund case"]},
        }
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(payload=payload)
        run.refresh_from_db()

        _launch(gateway, run)

        # The scenarios CLI, its sub-agents and their tools hold no means to start another user.
        steps = gateway.client.sandbox.process.session_request.steps
        extend = [
            step for step in steps if "fi.alk.harness.cli scenarios" in step.command
        ]
        assert len(extend) == 1 and not extend[0].harness
        assert steps.index(extend[0]) == 1
        assert_only_the_entrypoints_are_harness_steps(steps)

    def test_a_second_run_reuses_the_assembled_archive(
        self, user, workspace, storage, monkeypatch
    ):
        environment = _environment(user, workspace, "asm-reuse", storage)
        first, second = _run(environment, key="r1"), _run(environment, key="r2")
        composed = []
        real_compose = archives.compose
        monkeypatch.setattr(
            archives,
            "compose",
            lambda *parts: (composed.append(1), real_compose(*parts))[1],
        )

        assembly.prepare_launch(first)
        with patch.object(archives, "get_archive") as download:
            assert assembly.prepare_launch(second).hit

        first.refresh_from_db()
        second.refresh_from_db()
        assert len(composed) == 1
        download.assert_not_called()
        assert (
            second.payload["metadata"]["authoring_object_key"]
            == (first.payload["metadata"]["authoring_object_key"])
        )

    def test_a_row_without_a_source_digest_checks_the_certificates(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "asm-hit-old-row", storage)
        first, second = _run(environment, key="r1"), _run(environment, key="r2")
        assert assembly.prepare_launch(first).hit
        HarnessAssembledBundle._base_manager.filter(job=environment).update(
            certificate={**_certificate(), "source": {"digest": SOURCE_DIGEST}}
        )

        # The archive is built already, so only the row's certificate is read.
        with patch.object(archives, "get_archive") as download:
            plan = assembly.prepare_launch(second)

        download.assert_not_called()
        assert plan.source_digest == SOURCE_DIGEST
        assert _row(environment).certificate["source_digest"] == SOURCE_DIGEST

    def test_a_hit_keeps_the_sealed_bundles_contract(self, user, workspace, storage):
        environment = _environment(user, workspace, "asm-hit-prompt", storage)
        run = _run(environment)
        _as_provider_agent(run)

        assert assembly.prepare_launch(run).hit

        run.refresh_from_db()
        files = _files(storage.objects[run.payload["metadata"]["authoring_object_key"]])
        assert "system_prompt_excerpt" not in json.loads(files["contract.json"])

    def test_a_storage_outage_leaves_the_row_ready(
        self, user, workspace, storage, gateway, monkeypatch
    ):
        environment = _environment(user, workspace, "asm-outage", storage)
        run = _run(environment)

        def unavailable(_key):
            raise S3Error(None, "SlowDown", "busy", _key, "request", "host")

        monkeypatch.setattr(archives, "get_archive", unavailable)

        with pytest.raises(S3Error):
            gateway.launch(run, endpoint_base_url="https://platform.example.com")

        assert _row(environment).state == "ready"
        assert not run.attempts.exists()

    def test_an_unreadable_cached_object_is_built_again(self, user, workspace, storage):
        environment = _environment(user, workspace, "asm-unreadable", storage)
        run = _run(environment)
        storage.objects[_row(environment).object_key] = b"not an archive"

        with capture_logs() as logs:
            assert assembly.prepare_launch(run) is None

        assert _row(environment).state == "pending"
        assert "unreadable" in [one.get("reason") for one in logs]

    def test_a_failed_source_check_puts_the_row_back_to_pending(
        self, user, workspace, storage, gateway, monkeypatch
    ):
        environment = _environment(user, workspace, "asm-hit-78", storage)
        run = _run(environment)
        attempt = _launch(gateway, run)
        _exit_78(gateway, monkeypatch)

        gateway.reconcile_completed(attempt)

        row = _row(environment)
        assert (row.state, row.object_key, row.certificate) == ("pending", None, None)
        attempt.refresh_from_db()
        assert attempt.terminal_failure["code"] == "authoring_runtime_validation_failed"
        run.refresh_from_db()
        assert "outcome" not in run.payload["metadata"]["assembly"]

    def test_a_source_mismatch_is_retried_once_and_forgets_the_memoised_hit(
        self, user, workspace, storage, gateway, monkeypatch
    ):
        environment = _environment(user, workspace, "asm-hit-mismatch", storage)
        run = _run(environment)
        attempt = _launch(gateway, run)
        assert run.payload["metadata"]["assembly"]["outcome"] == "hit"

        captured = {}
        monkeypatch.setattr(
            gateway,
            "inspect",
            lambda _: {
                "exit_code": 78,
                "logs": (
                    "bundle_source_mismatch: the cached environment bundle was built "
                    f"from other agent source (expected {SOURCE_DIGEST}, found {'f' * 64})\n"
                ),
                "process_logs": "",
            },
        )
        monkeypatch.setattr(
            gateway,
            "_delete_and_record",
            lambda attempt, *, retry_pending=False: (
                captured.update(retry=retry_pending) or attempt.job
            ),
        )

        gateway.reconcile_completed(attempt)

        assert captured["retry"] is True
        attempt.refresh_from_db()
        assert attempt.terminal_failure["code"] == "bundle_source_mismatch"
        assert attempt.terminal_failure["retryable"] is True
        assert attempt.terminal_failure["message"] == BUNDLE_SOURCE_STALE
        assert "cause" not in attempt.terminal_failure
        run.refresh_from_db()
        for key in (
            "outcome",
            "archive_key",
            "source_digest",
            "bundle_object_key",
            "cached",
        ):
            assert key not in run.payload["metadata"]["assembly"]
        assert run.payload["metadata"]["assembly"]["defaults"] is True
        assert "bundle_id" in run.payload["metadata"]["assembly"]
        assert _row(environment).state == "pending"
        assert assembly.prepare_launch(run) is None

    def test_a_source_mismatch_reconcile_retry_keeps_classification_and_retry(
        self, user, workspace, storage, gateway, monkeypatch
    ):
        environment = _environment(user, workspace, "asm-hit-mismatch-retry", storage)
        run = _run(environment)
        attempt = _launch(gateway, run)
        assert run.payload["metadata"]["assembly"]["outcome"] == "hit"

        monkeypatch.setattr(
            gateway,
            "inspect",
            lambda _: {
                "exit_code": 78,
                "logs": (
                    "bundle_source_mismatch: the cached environment bundle was built "
                    f"from other agent source (expected {SOURCE_DIGEST}, found {'f' * 64})\n"
                ),
                "process_logs": "",
            },
        )
        calls: list[bool] = []

        def flaky_delete(att, *, retry_pending=False):
            calls.append(retry_pending)
            if len(calls) == 1:
                raise HostedHarnessError(
                    "sandbox_cleanup_unverified",
                    "cleanup unverified",
                    status_code=409,
                    retryable=True,
                )
            return att.job

        monkeypatch.setattr(gateway, "_delete_and_record", flaky_delete)

        with pytest.raises(HostedHarnessError) as exc:
            gateway.reconcile_completed(attempt)
        assert exc.value.code == "sandbox_cleanup_unverified"

        attempt.refresh_from_db()
        attempt.job.refresh_from_db()
        assert "outcome" not in attempt.job.payload["metadata"]["assembly"]

        gateway.reconcile_completed(attempt)

        attempt.refresh_from_db()
        assert attempt.terminal_failure["code"] == "bundle_source_mismatch"
        assert attempt.terminal_failure["retryable"] is True
        assert calls == [True, True]
        assert _row(environment).state == "pending"

    def test_the_source_check_is_runnable_shell(self, tmp_path):
        matched = _run_source_check(tmp_path, SOURCE_DIGEST)
        mismatched = _run_source_check(tmp_path, "f" * 64)

        assert (matched.returncode, matched.stderr) == (0, "")
        assert mismatched.returncode == 78
        assert "bundle_source_mismatch" in mismatched.stderr
        assert f"expected {SOURCE_DIGEST}, found {'f' * 64}" in mismatched.stderr

    def test_the_source_check_accepts_a_digest_made_by_the_older_fingerprint(
        self, tmp_path
    ):
        result = _run_source_check(tmp_path, "f" * 64, old=SOURCE_DIGEST)

        assert (result.returncode, result.stderr) == (0, "")

    def test_the_source_check_refuses_when_neither_fingerprint_matches(self, tmp_path):
        result = _run_source_check(tmp_path, "f" * 64, old="a" * 64)

        assert result.returncode == 78
        assert f"expected {SOURCE_DIGEST}, found {'f' * 64}" in result.stderr

    def test_the_source_check_refuses_as_before_on_a_template_without_the_older_fingerprint(
        self, tmp_path
    ):
        result = _run_source_check(tmp_path, "f" * 64, old=None)

        assert result.returncode == 78
        assert "bundle_source_mismatch" in result.stderr

    def test_the_assembled_archive_is_built_once(
        self, user, workspace, storage, monkeypatch
    ):
        environment = _environment(user, workspace, "asm-memo", storage)
        run = _run(environment)
        puts = []
        real_put = archives.put_archive
        monkeypatch.setattr(
            archives,
            "put_archive",
            lambda key, body: (puts.append(key), real_put(key, body)),
        )

        first = assembly.prepare_launch(run)
        run.refresh_from_db()
        second = assembly.prepare_launch(run)

        assert first == second
        assert first.hit
        assert len(puts) == 1

    def test_a_missing_cached_object_is_a_miss(self, user, workspace, storage, gateway):
        environment = _environment(user, workspace, "asm-gone", storage)
        run = _run(environment)
        del storage.objects[_row(environment).object_key]

        with capture_logs() as logs:
            _launch(gateway, run)

        row = _row(environment)
        assert (row.state, row.object_key) == ("pending", None)
        assert "miss_fallback" in [one.get("outcome") for one in logs]
        assert "assembly" in run.payload["metadata"]
        assert "outcome" not in run.payload["metadata"]["assembly"]


CAST = json.dumps(
    {"actors": [{"id": "alex_vance", "name": "Alex Vance", "channel": "chat_message"}]}
)


class TestCast:
    """A bundle sealed before its environment listed actors is certified again, never replayed without them."""

    @pytest.mark.parametrize(
        "sealed, outcome",
        [({}, "miss"), ({"environment-bundle/actors.json": CAST}, "hit")],
        ids=["sealed before the cast", "sealed with the cast"],
    )
    def test_a_cached_bundle_is_replayed_only_with_its_environment_s_actors(
        self, user, workspace, storage, settings, sealed, outcome
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(
            user,
            workspace,
            f"asm-cast-{outcome}",
            storage,
            body=_sealed_authoring(**{"actors.json": CAST, **sealed}),
        )
        run = _run(environment)

        assert assembly.prepare_launch(run).outcome == outcome
        assert (_row(environment).state == "ready") == (outcome == "hit")

    def test_an_environment_without_actors_replays_its_bundle_as_before(
        self, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "asm-cast-none", storage)

        assert assembly.prepare_launch(_run(environment)).hit

    def _uncast(self, user, workspace, storage, settings, key):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        return _environment(
            user,
            workspace,
            key,
            storage,
            body=_sealed_authoring(**{"actors.json": CAST}),
        )

    def test_a_bundle_is_certified_again_once_per_cast_even_when_its_new_seal_still_lacks_it(
        self, user, workspace, storage, settings
    ):
        environment = self._uncast(user, workspace, storage, settings, "asm-cast-twice")
        first = _run(environment, key="r1")
        assert not assembly.prepare_launch(first).hit
        attempt = register_attempt(
            first.id, endpoint_base_url="https://platform.example.com"
        ).attempt
        first.refresh_from_db()
        # The new seal has no actors.json either.
        HostedHarnessGateway._sync_authoring_progress(attempt, _fill_sandbox())
        assert _row(environment).state == "ready"

        assert assembly.prepare_launch(_run(environment, key="r2")).hit

    def test_of_two_launches_on_one_row_only_one_certifies_it_again(
        self, user, workspace, storage, settings
    ):
        environment = self._uncast(user, workspace, storage, settings, "asm-cast-race")
        seen_by_one, seen_by_other = _row(environment), _row(environment)

        one, other = _run(environment, key="r1"), _run(environment, key="r2")
        assert assembly._recertify(seen_by_one, "sha256:cast", one) is True
        assert assembly._recertify(seen_by_other, "sha256:cast", other) is False

    def test_with_certifying_off_a_bundle_sealed_before_the_cast_is_replayed_and_kept(
        self, user, workspace, storage
    ):
        environment = _environment(
            user,
            workspace,
            "asm-cast-off",
            storage,
            body=_sealed_authoring(**{"actors.json": CAST}),
        )

        run = _run(environment)
        assert assembly.prepare_launch(run).hit
        assert _row(environment).state == "ready"
        # Replayed without the environment's actors: said on the run.
        assert run.payload["metadata"]["assembly"]["notice"] == assembly.WITHOUT_ACTORS

    def test_a_bundle_sealed_with_the_cast_is_opened_once(
        self, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(
            user,
            workspace,
            "asm-cast-once",
            storage,
            body=_sealed_authoring(
                **{"actors.json": CAST, "environment-bundle/actors.json": CAST}
            ),
        )
        assert assembly.prepare_launch(_run(environment, key="r1")).hit

        with patch.object(assembly, "_cached_files") as opened:
            assert assembly.prepare_launch(_run(environment, key="r2")).hit

        opened.assert_not_called()

    @pytest.mark.parametrize(
        "cached", [True, False], ids=["a cached bundle", "the default pair's archive"]
    )
    def test_every_certify_is_given_the_manifest_that_records_the_provider_lifecycle(
        self, user, workspace, storage, settings, cached
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        provider_manifest = {
            **MANIFEST,
            "digest": BUNDLE_DIGEST,
            "metadata": {"provider_lifecycle": {"type": "vapi", "scope": "world"}},
        }
        environment = _environment(
            user,
            workspace,
            f"asm-provider-lifecycle-{cached}",
            storage,
            body=_sealed_authoring(
                **{
                    "actors.json": CAST,
                    "environment-bundle/manifest.json": json.dumps(provider_manifest),
                }
            ),
        )
        rows = HarnessAssembledBundle._base_manager.filter(job=environment)
        if not cached:
            _uncache(environment)

        def assembled_for(key, agent_version=None):
            run = _run(environment, key=key)
            if agent_version is not None:
                run.agent_version = agent_version
                run.save(update_fields=["agent_version"])
            assert assembly.prepare_launch(run).outcome == "miss"
            # That certify fails: the launch after it certifies again.
            rows.update(state="failed", error={"code": "x"})
            return _files(
                storage.objects[run.payload["metadata"]["authoring_object_key"]]
            )

        for key in ("r1", "r2"):
            assembled = assembled_for(key)
            assert json.loads(assembled["environment-bundle/manifest.json"]) == (
                provider_manifest
            )
            assert "runtime-validation.json" not in assembled
            assert "environment-bundle/actors.json" not in assembled
        pinned = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=environment.agent_version_id
        )
        facts = effective_runtime(environment, pinned)

        def version_reaching(source):
            version = _agent_version(pinned.agent_definition, description="prompt v2")
            HarnessAgentVersionRuntime.no_workspace_objects.create(
                agent_version=version,
                agent_definition=pinned.agent_definition,
                organization=pinned.organization,
                workspace=pinned.workspace,
                hash="sha256:" + uuid.uuid4().hex * 2,
                source_kind=facts.source_kind,
                source=source,
                agent_payload=facts.agent_payload,
                preflight_status="passed",
                trigger="creation",
            )
            return version

        # A later version of the same agent (its prompt edited, or made by a Sync) certifies with the records too.
        assert "environment-bundle/manifest.json" in assembled_for(
            "r3", version_reaching(facts.source)
        )
        assert "environment-bundle/manifest.json" in assembled_for(
            "r5", version_reaching({**facts.source, "profile_digest": "sha256:synced"})
        )
        # Another assistant is a different agent: its run is given none of this one's records.
        assert "environment-bundle/manifest.json" not in assembled_for(
            "r4", version_reaching({**facts.source, "assistant_id": "another"})
        )


class TestLostProviderRecords:
    """A cached bundle sealed without the provider target records its environment keeps is certified again."""

    RECORDS = {"provider_lifecycle": {"type": "vapi", "scope": "world"}}
    PATH = "environment-bundle/manifest.json"

    def _environment(self, user, workspace, storage, settings, key, kept, cached):
        """An environment whose kept manifest records ``kept`` and whose cached bundle was sealed with ``cached``."""
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        manifest = {**MANIFEST, "digest": BUNDLE_DIGEST}
        environment = _environment(
            user,
            workspace,
            key,
            storage,
            body=_sealed_authoring(
                **{self.PATH: json.dumps({**manifest, "metadata": kept})}
            ),
        )
        self._seal(environment, storage, cached)
        return environment

    def _seal(self, environment, storage, metadata):
        key = _row(environment).object_key
        files = _files(storage.objects[key])
        files[self.PATH] = json.dumps(
            {**json.loads(files[self.PATH]), "metadata": metadata}
        ).encode()
        storage.objects[key] = archives.pack_archive(files)

    def _tried_long_ago(self, environment, hours=24):
        row = _row(environment)
        raw = row.certificate.get("provider_heal_tried")
        base = dict(raw) if isinstance(raw, dict) else {"attempts": 0}
        row.certificate = {
            **row.certificate,
            "provider_heal_tried": {
                **base,
                "at": (timezone.now() - timedelta(hours=hours)).isoformat(),
            },
        }
        row.save(update_fields=["certificate"])

    def _provider_run(self, environment, key, connector="vapi"):
        run = _run(environment, key=key)
        run.payload = {
            **run.payload,
            "agent": {**run.payload["agent"], "connector": connector},
        }
        run.save(update_fields=["payload"])
        return run

    def test_a_cached_bundle_that_lost_its_provider_records_is_certified_again_with_them(
        self, user, workspace, storage, settings
    ):
        environment = self._environment(
            user, workspace, storage, settings, "asm-records-lost", self.RECORDS, {}
        )

        first = self._provider_run(environment, key="r1")
        assert assembly.prepare_launch(first).outcome == "miss"
        assembled = _files(
            storage.objects[first.payload["metadata"]["authoring_object_key"]]
        )
        assert json.loads(assembled[self.PATH])["metadata"] == self.RECORDS

        # Its new seal lacks them as well (an older harness): it is replayed, not certified on every launch.
        attempt = register_attempt(
            first.id, endpoint_base_url="https://platform.example.com"
        ).attempt
        first.refresh_from_db()
        HostedHarnessGateway._sync_authoring_progress(attempt, _fill_sandbox())
        assert _row(environment).state == "ready"
        assert assembly.prepare_launch(self._provider_run(environment, key="r2")).hit

        # Later it is tried once more, so a harness that can restore them by then does.
        self._tried_long_ago(environment)
        third = self._provider_run(environment, key="r3")
        assert assembly.prepare_launch(third).outcome == "miss"

        # After the cap (2 attempts) on this harness, it stops recertifying on it and says so on the run.
        attempt3 = register_attempt(
            third.id, endpoint_base_url="https://platform.example.com"
        ).attempt
        third.refresh_from_db()
        HostedHarnessGateway._sync_authoring_progress(attempt3, _fill_sandbox())
        self._tried_long_ago(environment)
        fourth = self._provider_run(environment, key="r4")
        assert assembly.prepare_launch(fourth).hit
        assert (
            fourth.payload["metadata"]["assembly"]["notice"]
            == assembly.WITHOUT_PROVIDER_RECORDS
        )

    def test_a_bundle_certified_again_with_its_records_is_not_certified_for_them_again(
        self, user, workspace, storage, settings
    ):
        environment = self._environment(
            user, workspace, storage, settings, "asm-records-back", self.RECORDS, {}
        )
        first = self._provider_run(environment, key="r1")
        assert assembly.prepare_launch(first).outcome == "miss"
        attempt = register_attempt(
            first.id, endpoint_base_url="https://platform.example.com"
        ).attempt
        first.refresh_from_db()
        HostedHarnessGateway._sync_authoring_progress(attempt, _fill_sandbox())
        # The new seal holds them.
        self._seal(environment, storage, self.RECORDS)
        self._tried_long_ago(environment)

        assert assembly.prepare_launch(self._provider_run(environment, key="r2")).hit
        assert _row(environment).certificate["provider_checked"] is True

    def test_a_bundle_that_lacks_only_its_connect_only_record_is_replayed(
        self, user, workspace, storage, settings
    ):
        environment = self._environment(
            user,
            workspace,
            storage,
            settings,
            "asm-records-connect",
            {"provider_connect_only": {"connector": "http"}},
            {},
        )

        assert assembly.prepare_launch(self._provider_run(environment, key="r1")).hit

    def _provider_launch(self, environment, key, connector="vapi"):
        """The launch of a run of a provider-hosted agent."""
        run = self._provider_run(environment, key=key, connector=connector)
        return assembly.prepare_launch(run), run

    def _another_bundle_with_the_records(self, environment, storage, **fields):
        """A second cached bundle of the environment, sealed with the records its latest one lacks."""
        latest = _row(environment)
        files = _files(storage.objects[latest.object_key])
        files[self.PATH] = json.dumps(
            {**json.loads(files[self.PATH]), "metadata": self.RECORDS}
        ).encode()
        other = _row(environment)
        other.pk = other.id = uuid.uuid4()
        other._state.adding = True
        other.assembly_key = "sha256:" + "e" * 64
        other.object_key = f"{latest.object_key}.other"
        for name, value in fields.items():
            setattr(other, name, value)
        other.save()
        storage.objects[other.object_key] = archives.pack_archive(files)

    def test_another_assistant_s_bundle_never_gives_its_records_to_this_agent(
        self, user, workspace, storage, settings
    ):
        environment = self._environment(
            user, workspace, storage, settings, "asm-records-other", {}, {}
        )
        pinned = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=environment.agent_version_id
        )
        self._another_bundle_with_the_records(
            environment,
            storage,
            agent_version=_agent_version(
                pinned.agent_definition, description="another assistant"
            ),
        )

        plan, run = self._provider_launch(environment, "r1")

        # Neither its heal nor a certify of it is given them.
        assert plan.hit
        assert assembly._provider_manifest(run) is None

    def test_records_only_an_earlier_version_s_bundle_still_holds_are_restored(
        self, user, workspace, storage, settings
    ):
        # The environment's own copies and its latest bundle were all sealed without them.
        environment = self._environment(
            user, workspace, storage, settings, "asm-records-earlier", {}, {}
        )
        self._another_bundle_with_the_records(environment, storage)

        plan, run = self._provider_launch(environment, "r1")

        assert plan.outcome == "miss"
        assembled = _files(
            storage.objects[run.payload["metadata"]["authoring_object_key"]]
        )
        assert json.loads(assembled[self.PATH])["metadata"] == self.RECORDS

    def test_a_provider_agent_s_bundle_with_no_record_kept_anywhere_is_not_marked_whole(
        self, user, workspace, storage, settings
    ):
        environment = self._environment(
            user, workspace, storage, settings, "asm-records-nowhere", {}, {}
        )

        plan, _ = self._provider_launch(environment, "r1")

        # Replayed, there being nothing to certify it with, and looked at again later.
        assert plan.hit
        assert "provider_checked" not in _row(environment).certificate

    def test_a_launch_racing_the_one_that_certifies_it_again_waits_for_the_new_seal(
        self, user, workspace, storage, settings, monkeypatch
    ):
        environment = self._environment(
            user, workspace, storage, settings, "asm-records-race", self.RECORDS, {}
        )
        winner = self._provider_run(environment, key="r1")
        loser = self._provider_run(environment, key="r2")
        recertify = assembly._recertify

        def lose(bundle, cast, job, **marks):
            # The other launch's update lands first, and it claims the certify.
            assert recertify(bundle, cast, winner, **marks)
            assembly._claim_certify(bundle.id, winner)
            return False

        monkeypatch.setattr(assembly, "_recertify", lose)

        with pytest.raises(assembly.CertifyWaitRequired):
            assembly.prepare_launch(loser)

    def test_non_provider_run_never_reads_provider_manifest_or_marks_bundle(
        self, user, workspace, storage, settings, monkeypatch
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "asm-records-none", storage)
        read = []
        kept_manifest = assembly._provider_manifest
        monkeypatch.setattr(
            assembly,
            "_provider_manifest",
            lambda job: read.append(job.id) or kept_manifest(job),
        )

        assert assembly.prepare_launch(_run(environment, key="r1")).hit
        assert assembly.prepare_launch(_run(environment, key="r2")).hit
        assert read == []
        assert "provider_checked" not in _row(environment).certificate
        assert "provider_heal_tried" not in _row(environment).certificate

    def test_a_whole_provider_bundle_is_checked_once_and_reads_archive_once(
        self, user, workspace, storage, settings, monkeypatch
    ):
        environment = self._environment(
            user,
            workspace,
            storage,
            settings,
            "asm-records-whole",
            self.RECORDS,
            self.RECORDS,
        )
        read_manifest = []
        kept_manifest = assembly._provider_manifest
        monkeypatch.setattr(
            assembly,
            "_provider_manifest",
            lambda job: read_manifest.append(job.id) or kept_manifest(job),
        )
        read_cached = []
        orig_cached = assembly._cached_files
        monkeypatch.setattr(
            assembly,
            "_cached_files",
            lambda bundle: read_cached.append(bundle.id) or orig_cached(bundle),
        )

        assert self._provider_launch(environment, "r1")[0].hit
        assert self._provider_launch(environment, "r2")[0].hit
        assert len(read_manifest) == 1
        assert len(read_cached) == 1
        assert _row(environment).certificate["provider_checked"] is True

    def test_a_cache_hit_that_marks_provider_notes_leaves_evidence_revision_unchanged(
        self, user, workspace, storage, settings
    ):
        from simulate.services import harness_readiness

        env_checked = self._environment(
            user,
            workspace,
            storage,
            settings,
            "asm-rev-checked",
            self.RECORDS,
            self.RECORDS,
        )
        pairing_checked = harness_readiness.resolve_pairing(env_checked)
        rev_before_checked = harness_readiness.evidence_revision(
            pairing_checked, _row(env_checked)
        )
        assert self._provider_launch(env_checked, "r1")[0].hit
        assert _row(env_checked).certificate["provider_checked"] is True
        assert (
            harness_readiness.evidence_revision(pairing_checked, _row(env_checked))
            == rev_before_checked
        )

        env_tried = self._environment(
            user, workspace, storage, settings, "asm-rev-tried", {}, {}
        )
        pairing_tried = harness_readiness.resolve_pairing(env_tried)
        rev_before_tried = harness_readiness.evidence_revision(
            pairing_tried, _row(env_tried)
        )
        assert self._provider_launch(env_tried, "r1")[0].hit
        assert "provider_heal_tried" in _row(env_tried).certificate
        assert (
            harness_readiness.evidence_revision(pairing_tried, _row(env_tried))
            == rev_before_tried
        )

    def test_cast_recertify_preserves_provider_heal_tried(
        self, user, workspace, storage, settings
    ):
        environment = self._environment(
            user, workspace, storage, settings, "asm-cast-keeps-heal", {}, {}
        )
        self._tried_long_ago(environment)
        bundle = _row(environment)
        stamp = bundle.certificate["provider_heal_tried"]
        run = self._provider_run(environment, key="r1")

        assert assembly._recertify(bundle, "cast-digest", run, heals=False)
        assert _row(environment).certificate["provider_heal_tried"] == stamp

    def test_earlier_bundle_walk_orders_by_created_at_and_skips_deleted(
        self, user, workspace, storage, settings
    ):
        environment = self._environment(
            user, workspace, storage, settings, "asm-walk-order", {}, {}
        )
        older_records = {"provider_lifecycle": {"type": "vapi", "id": "older"}}
        newer_records = {"provider_lifecycle": {"type": "vapi", "id": "newer"}}
        deleted_records = {"provider_lifecycle": {"type": "vapi", "id": "deleted"}}

        now = timezone.now()
        self._another_bundle_with_the_records(environment, storage)
        rows = list(
            HarnessAssembledBundle._base_manager.filter(job=environment).exclude(
                id=environment.assembled_bundle_id
            )
        )
        older_row = rows[0]
        # Give older_row a newer updated_at than newer_row, but an older created_at.
        self._seal_row(older_row, storage, older_records)
        HarnessAssembledBundle._base_manager.filter(id=older_row.id).update(
            created_at=now - timedelta(hours=3),
            updated_at=now,
        )

        # Create newer non-deleted bundle with older updated_at.
        self._another_bundle_with_the_records(
            environment,
            storage,
            assembly_key="sha256:" + "f" * 64,
            object_key=f"{_row(environment).object_key}.newer",
        )
        newer_row = HarnessAssembledBundle._base_manager.get(
            job=environment, assembly_key="sha256:" + "f" * 64
        )
        self._seal_row(newer_row, storage, newer_records)
        HarnessAssembledBundle._base_manager.filter(id=newer_row.id).update(
            created_at=now - timedelta(hours=1),
            updated_at=now - timedelta(hours=2),
        )

        # Create newest bundle that is soft-deleted: must be skipped.
        self._another_bundle_with_the_records(
            environment,
            storage,
            assembly_key="sha256:" + "d" * 64,
            object_key=f"{_row(environment).object_key}.deleted",
        )
        deleted_row = HarnessAssembledBundle._base_manager.get(
            job=environment, assembly_key="sha256:" + "d" * 64
        )
        self._seal_row(deleted_row, storage, deleted_records)
        HarnessAssembledBundle._base_manager.filter(id=deleted_row.id).update(
            created_at=now,
            updated_at=now,
            deleted=True,
        )

        run = self._provider_run(environment, key="r1")
        manifest = json.loads(assembly._provider_manifest(run))
        assert manifest["metadata"] == newer_records

    def _seal_row(self, row, storage, metadata):
        files = _files(storage.objects[row.object_key])
        files[self.PATH] = json.dumps(
            {**json.loads(files[self.PATH]), "metadata": metadata}
        ).encode()
        storage.objects[row.object_key] = archives.pack_archive(files)

    @pytest.mark.parametrize("connector", ["retell", "retell_chat"])
    def test_retell_and_retell_chat_lost_provider_import_records_are_restored(
        self, user, workspace, storage, settings, connector
    ):
        kept = {"provider_import": {"type": connector, "agent_id": "ag_123"}}
        environment = self._environment(
            user, workspace, storage, settings, f"asm-{connector}", kept, {}
        )

        plan, run = self._provider_launch(environment, "r1", connector=connector)

        assert plan.outcome == "miss"
        assembled = _files(
            storage.objects[run.payload["metadata"]["authoring_object_key"]]
        )
        assert json.loads(assembled[self.PATH])["metadata"] == kept

    def test_provider_bundle_with_nothing_kept_never_counts_toward_cap_or_shows_notice(
        self, user, workspace, storage, settings
    ):
        environment = self._environment(
            user, workspace, storage, settings, "asm-no-kept-cap", {}, {}
        )

        for idx in range(1, 5):
            plan, run = self._provider_launch(environment, f"r{idx}")
            assert plan.hit
            assert run.payload["metadata"]["assembly"].get("notice") is None
            assert _row(environment).certificate["provider_heal_tried"]["attempts"] == 0
            self._tried_long_ago(environment, hours=8)

    def test_exhausted_row_whose_archive_rebuilds_does_not_show_without_records_notice(
        self, user, workspace, storage, settings
    ):
        environment = self._environment(
            user, workspace, storage, settings, "asm-rebuild-clears", self.RECORDS, {}
        )
        row = _row(environment)
        row.certificate = {
            **(row.certificate or {}),
            "provider_heal_tried": {
                "at": (timezone.now() - timedelta(hours=8)).isoformat(),
                "attempts": 2,
            },
        }
        row.save(update_fields=["certificate"])
        # Drop the cached archive so the hit turns into a rebuild.
        storage.objects.pop(row.object_key, None)

        run = _off_defaults(self._provider_run(environment, "r1"))
        plan = assembly.prepare_launch(run)

        assert plan is not None
        assert plan.hit is False
        assert run.payload["metadata"]["assembly"].get("notice") is None

    def test_harness_version_upgrade_rearms_exhausted_provider_heal(
        self, user, workspace, storage, settings
    ):
        from django.core.cache import cache

        cache.delete(f"harness-current-version:{workspace.organization_id}")
        environment = self._environment(
            user, workspace, storage, settings, "asm-harness-upgrade", self.RECORDS, {}
        )
        row = _row(environment)
        row.certificate = {
            **(row.certificate or {}),
            "runtime": {"harness_version": "harness-v1"},
            "provider_heal_tried": {
                "at": (timezone.now() - timedelta(hours=8)).isoformat(),
                "attempts": 2,
                "harness": "harness-v1",
            },
        }
        row.save(update_fields=["certificate"])

        # Same harness: capped and surfaces notice.
        capped_plan, capped_run = self._provider_launch(environment, "r1")
        assert capped_plan.hit
        assert (
            capped_run.payload["metadata"]["assembly"]["notice"]
            == assembly.WITHOUT_PROVIDER_RECORDS
        )

        # Harness upgrades to harness-v2: immediately re-arms without waiting 6h.
        HarnessAssembledBundle._base_manager.filter(id=row.id).update(
            certificate={
                **row.certificate,
                "runtime": {"harness_version": "harness-v2"},
            },
            updated_at=timezone.now(),
        )
        cache.delete(f"harness-current-version:{workspace.organization_id}")

        rearmed_plan, rearmed_run = self._provider_launch(environment, "r2")
        assert rearmed_plan.outcome == "miss"
        assert rearmed_run.payload["metadata"]["assembly"].get("notice") is None
        stamp = _row(environment).certificate["provider_heal_tried"]
        assert stamp["attempts"] == 1
        assert stamp["harness"] == "harness-v2"

    def test_launch_note_on_older_harness_bundle_does_not_flip_current_harness_or_rearm_cap(
        self, user, workspace, storage, settings
    ):
        from django.core.cache import cache

        from simulate.services import harness_readiness

        now = timezone.now()
        env_old = self._environment(
            user,
            workspace,
            storage,
            settings,
            "asm-note-old",
            self.RECORDS,
            self.RECORDS,
        )
        old_row = _row(env_old)
        HarnessAssembledBundle._base_manager.filter(id=old_row.id).update(
            certificate={"runtime": {"harness_version": "harness-v1"}},
            updated_at=now - timedelta(hours=2),
        )

        env_new = self._environment(
            user, workspace, storage, settings, "asm-note-new", self.RECORDS, {}
        )
        new_row = _row(env_new)
        HarnessAssembledBundle._base_manager.filter(id=new_row.id).update(
            certificate={
                "runtime": {"harness_version": "harness-v2"},
                "provider_heal_tried": {
                    "at": (now - timedelta(hours=8)).isoformat(),
                    "attempts": 2,
                    "harness": "harness-v2",
                },
            },
            updated_at=now - timedelta(hours=1),
        )
        cache.delete(f"harness-current-version:{workspace.organization_id}")

        pairing_old = harness_readiness.resolve_pairing(env_old)
        rev_before = harness_readiness.evidence_revision(pairing_old, _row(env_old))

        # A hit on the older bundle writes provider_checked without bumping updated_at.
        assert self._provider_launch(env_old, "r-old")[0].hit
        assert _row(env_old).certificate["provider_checked"] is True
        assert (
            harness_readiness.evidence_revision(pairing_old, _row(env_old))
            == rev_before
        )

        cache.delete(f"harness-current-version:{workspace.organization_id}")
        assert (
            assembly.current_harness_version(workspace.organization_id) == "harness-v2"
        )

        capped_plan, capped_run = self._provider_launch(env_new, "r-new")
        assert capped_plan.hit
        assert (
            capped_run.payload["metadata"]["assembly"]["notice"]
            == assembly.WITHOUT_PROVIDER_RECORDS
        )

    def test_launch_notes_preserve_updated_at_history_order_seals_and_frameworks(
        self, user, workspace, storage, settings
    ):
        from django.core.cache import cache

        from simulate.services import harness_readiness
        from simulate.services.harness_readiness import release, rules

        now = timezone.now()
        environment = self._environment(
            user,
            workspace,
            storage,
            settings,
            "asm-note-readers",
            self.RECORDS,
            self.RECORDS,
        )
        newer = _row(environment)
        # Seed a second READY bundle on the same environment/agent/env_version with an older updated_at.
        self._another_bundle_with_the_records(
            environment,
            storage,
            assembly_key="sha256:" + "a" * 64,
            object_key=f"{newer.object_key}.older",
        )
        older = HarnessAssembledBundle._base_manager.get(
            job=environment, assembly_key="sha256:" + "a" * 64
        )
        HarnessAssembledBundle._base_manager.filter(id=older.id).update(
            certificate={"runtime": {"frameworks": {"agent": "old_fw"}}},
            updated_at=now - timedelta(hours=2),
        )
        HarnessAssembledBundle._base_manager.filter(id=newer.id).update(
            certificate={"runtime": {"frameworks": {"agent": "new_fw"}}},
            updated_at=now - timedelta(hours=1),
        )
        older.refresh_from_db()
        newer.refresh_from_db()

        # Give environment_version actor_digests and both bundles distinct sealed contracts,
        # plus actors.json + runtime-validation.json on `older` so all three launch notes land.
        env_version = environment.environment_version
        env_version.documents = {
            **(env_version.documents or {}),
            "actor_digests": {"a": "digest-a"},
        }
        env_version.save(update_fields=["documents"])
        newer_files = _files(storage.objects[newer.object_key])
        newer_files[archives.SEALED_CONTRACT] = json.dumps({"agent": "newer"}).encode()
        storage.objects[newer.object_key] = archives.pack_archive(newer_files)
        older_files = _files(storage.objects[older.object_key])
        older_files[archives.SEALED_CONTRACT] = json.dumps({"agent": "older"}).encode()
        older_files[assembly.BUNDLE_ROOT + "actors.json"] = (
            b'{"actors": [{"name": "a"}]}'
        )
        storage.objects[older.object_key] = archives.pack_archive(older_files)
        cache.delete(assembly._SEAL_CACHE + newer.object_key)
        cache.delete(assembly._SEAL_CACHE + older.object_key)

        pairing = harness_readiness.resolve_pairing(environment)
        history_before = release.certified_pairings(environment, cursor=None)["items"]
        seal_before = assembly.latest_seal(env_version)
        frameworks_before = rules._picked_agent_frameworks(pairing)
        assert seal_before is not None
        assert seal_before.contract == {"agent": "newer"}
        assert [item["bundle_id"] for item in history_before] == [
            str(newer.id),
            str(older.id),
        ]
        assert frameworks_before == {"agent": "new_fw"}

        # Write all three launch-note families onto `older`.
        provider_run = self._provider_run(environment, key="r-notes")
        assembly._check_provider_records(older, provider_run)
        assembly._predates_cast(older, env_version)
        assembly._hit_source_digest(older, older_files)

        older.refresh_from_db()
        assert older.certificate.get("provider_checked") is True
        assert older.certificate.get("sealed_cast")
        assert older.certificate.get("source_digest") == SOURCE_DIGEST
        assert older.updated_at == now - timedelta(hours=2)
        assert (
            release.certified_pairings(environment, cursor=None)["items"]
            == history_before
        )
        cache.delete(assembly._SEAL_CACHE + newer.object_key)
        cache.delete(assembly._SEAL_CACHE + older.object_key)
        assert assembly.latest_seal(env_version) == seal_before
        assert rules._picked_agent_frameworks(pairing) == frameworks_before

    def test_heal_succeeding_on_last_attempt_marks_whole_and_never_shows_false_notice(
        self, user, workspace, storage, settings
    ):
        environment = self._environment(
            user, workspace, storage, settings, "asm-heal-last-ok", self.RECORDS, {}
        )

        # Attempt 1 fails to restore the records (older harness).
        first = self._provider_run(environment, key="r1")
        assert assembly.prepare_launch(first).outcome == "miss"
        attempt1 = register_attempt(
            first.id, endpoint_base_url="https://platform.example.com"
        ).attempt
        first.refresh_from_db()
        HostedHarnessGateway._sync_authoring_progress(attempt1, _fill_sandbox())
        assert "provider_heal_tried" in _row(environment).certificate
        assert "provider_checked" not in _row(environment).certificate

        # Attempt 2 (last attempt) restores the records in the newly sealed manifest.
        self._tried_long_ago(environment, hours=8)
        second = self._provider_run(environment, key="r2")
        assert assembly.prepare_launch(second).outcome == "miss"
        attempt2 = register_attempt(
            second.id, endpoint_base_url="https://platform.example.com"
        ).attempt
        second.refresh_from_db()
        restored_manifest = json.dumps(
            {**MANIFEST, "digest": BUNDLE_DIGEST, "metadata": self.RECORDS}
        ).encode()
        HostedHarnessGateway._sync_authoring_progress(
            attempt2, _fill_sandbox(extra={"bundle/manifest.json": restored_manifest})
        )

        cert = _row(environment).certificate
        assert cert.get("provider_checked") is True
        assert "provider_heal_tried" not in cert

        # Later hits replay the healed bundle with no false notice.
        third_plan, third_run = self._provider_launch(environment, "r3")
        assert third_plan.hit
        assert third_run.payload["metadata"]["assembly"].get("notice") is None

    def test_partial_heal_restore_keeps_attempts_and_does_not_mark_checked(
        self, user, workspace, storage, settings
    ):
        kept = {
            "provider_import": {"type": "vapi", "assistant_id": "asst_1"},
            **self.RECORDS,
        }
        environment = self._environment(
            user, workspace, storage, settings, "asm-heal-partial", kept, {}
        )

        first = self._provider_run(environment, key="r1")
        assert assembly.prepare_launch(first).outcome == "miss"
        attempt1 = register_attempt(
            first.id, endpoint_base_url="https://platform.example.com"
        ).attempt
        first.refresh_from_db()
        # Only one of the two kept target records is restored in the new seal.
        partial_manifest = json.dumps(
            {
                **MANIFEST,
                "digest": BUNDLE_DIGEST,
                "metadata": {"provider_import": kept["provider_import"]},
            }
        ).encode()
        HostedHarnessGateway._sync_authoring_progress(
            attempt1, _fill_sandbox(extra={"bundle/manifest.json": partial_manifest})
        )

        cert = _row(environment).certificate
        assert "provider_checked" not in cert
        assert cert["provider_heal_tried"]["attempts"] == 1


class TestTodaysPath:
    def _unassembled(self, setup, user, workspace, storage, settings):
        key = f"asm-today-{setup}"
        if setup == "unversioned":
            return _legacy(user, workspace, key, storage, body=_sealed_authoring())
        environment = _environment(user, workspace, key, storage)
        if setup == "flag_off":
            settings.HARNESS_VERSIONING_ENABLED = False
        else:
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=environment.agent_version_id
            ).delete()
        return environment

    @pytest.mark.parametrize("setup", ["flag_off", "unversioned", "no_side_row"])
    def test_an_unassembled_run_launches_exactly_as_today(
        self, setup, user, workspace, storage, gateway, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = self._unassembled(setup, user, workspace, storage, settings)
        run = _run(environment)
        default_pair = run.payload["metadata"]["authoring_object_key"]

        attempt = _launch(gateway, run)

        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert _command(gateway) == (
            "if [ ! -f /work/authoring/contract.json ]; then "
            "python -m "
            "fi.alk.harness.hosted_authoring_entrypoint /work/job.json "
            "--source /work/source --output /work/authoring "
            f"--adjustments {gateway_module._ADJUSTMENTS_PATH} ; fi && "
            "rm -rf /work/bundle && "
            "cp -a /work/authoring/environment-bundle /work/bundle && "
            "if [ -f /work/authoring/runtime-validation.json ]; then "
            "cp /work/authoring/runtime-validation.json /work/runtime-validation.json; "
            "fi && "
            "python -m fi.alk.harness.hosted_entrypoint /work/job.json "
            "--source /work/source --output /work/artifacts"
        )
        uploads = gateway.client.sandbox.fs.uploads
        assert set(uploads) == {
            gateway_module._CHAT_POLICY_PATH,
            "/work/source.tar.gz",
            "/work/job.json",
            "/run/futureagi/secrets.json",
            gateway_module._SIMULATOR_SECRETS_PATH,
            "/run/futureagi/capabilities.json",
            "/work/authoring.tar.gz",
            gateway_module._ENTRYPOINT_COMMAND_ID_FILE,
        }
        assert uploads["/work/authoring.tar.gz"] == storage.objects[default_pair]
        assert run.payload["metadata"]["authoring_object_key"] == default_pair
        # A simulation-only code run also reaches the package indexes it installs from.
        assert set(gateway.client.params.allowed_domains) == {
            *gateway_module._resolved_egress_domains(
                run.payload,
                {},
                {"AGENTCC_BASE_URL": "https://gateway.example.test"},
                "platform.example.com",
                browser_sites=(),
            ),
            "pypi.org",
            "files.pythonhosted.org",
        }


class TestLaunchFailure:
    def _broken(self, monkeypatch):
        def broken(_job, _launch):
            raise HostedHarnessError("archive_invalid", "unreadable", status_code=422)

        monkeypatch.setattr(assembly, "prepare_launch", broken)

    def test_a_run_of_the_default_pair_falls_back_to_today(
        self, user, workspace, storage, gateway, monkeypatch
    ):
        environment = _environment(user, workspace, "asm-broken-default", storage)
        run = _run(environment)
        default_pair = run.payload["metadata"]["authoring_object_key"]
        self._broken(monkeypatch)

        attempt = _launch(gateway, run)

        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert "source_fingerprint" not in _command(gateway)
        assert (
            gateway.client.sandbox.fs.uploads["/work/authoring.tar.gz"]
            == (storage.objects[default_pair])
        )

    def test_a_run_of_other_versions_fails_without_a_retry(
        self, user, workspace, storage, gateway, monkeypatch
    ):
        environment = _environment(user, workspace, "asm-broken-pinned", storage)
        run = _off_defaults(_run(environment))
        self._broken(monkeypatch)

        attempt = _launch(gateway, run)

        assert gateway.client.params is None
        assert attempt.terminal_failure["code"] == "assembly_unavailable"
        assert attempt.terminal_failure["stage"] == "validating_environment"
        assert run.state == HostedHarnessJob.State.FAILED
        assert run.failure["code"] == "assembly_unavailable"


class TestLaunchMiss:
    @pytest.mark.parametrize("certify", [False, True])
    def test_a_miss_of_the_default_pair_takes_todays_path(
        self, certify, user, workspace, storage, gateway, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = certify
        environment = _environment(user, workspace, f"asm-fallback-{certify}", storage)
        _uncache(environment)
        run = _run(environment)
        default_pair = run.payload["metadata"]["authoring_object_key"]

        with capture_logs() as logs:
            _launch(gateway, run)

        assert [one["outcome"] for one in logs if "outcome" in one] == ["miss_fallback"]
        assert run.payload["metadata"]["authoring_object_key"] == default_pair
        command = _command(gateway)
        assert "--certify-only" not in command
        assert "source_fingerprint" not in command
        assert "cp -a /work/authoring/environment-bundle /work/bundle" in command
        assert "/work/certify-job.json" not in gateway.client.sandbox.fs.uploads
        assert (
            gateway.client.sandbox.fs.uploads["/work/authoring.tar.gz"]
            == (storage.objects[default_pair])
        )

    @pytest.mark.parametrize(
        "sealed, outcome",
        [({}, "miss"), ({"environment-bundle/actors.json": CAST}, "miss_fallback")],
        ids=["sealed before the cast", "sealed with the cast"],
    )
    def test_a_default_pair_miss_whose_seal_predates_the_cast_certifies_with_it(
        self, sealed, outcome, user, workspace, storage, gateway, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(
            user,
            workspace,
            f"asm-fallback-cast-{outcome}",
            storage,
            body=_sealed_authoring(**{"actors.json": CAST, **sealed}),
        )
        _uncache(environment)
        run = _run(environment)

        with capture_logs() as logs:
            _launch(gateway, run)

        outcomes = [one["outcome"] for one in logs if "outcome" in one]
        assert outcome in outcomes
        # Certified in the run's own sandbox, with the cast, instead of replaying a seal without it.
        assert ("--certify-only" in _command(gateway)) == (outcome == "miss")

    def _castless(self, user, workspace, storage, settings, key):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(
            user,
            workspace,
            key,
            storage,
            body=_sealed_authoring(**{"actors.json": CAST}),
        )
        _uncache(environment)
        return environment

    def test_a_certify_for_the_cast_that_failed_is_claimed_again_by_the_next_launch(
        self, user, workspace, storage, settings
    ):
        environment = self._castless(
            user, workspace, storage, settings, "asm-cast-retry"
        )
        first = _run(environment, key="r1")
        assert assembly.prepare_launch(first).outcome == "miss"

        assembly.mark_failed(first, {"message": "the certify did not pass"})
        assert _row(environment).certificate is None

        assert assembly.prepare_launch(_run(environment, key="r2")).outcome == "miss"

    def test_a_launch_that_replays_a_build_without_the_cast_says_so_on_the_run(
        self, user, workspace, storage, settings
    ):
        environment = self._castless(
            user, workspace, storage, settings, "asm-cast-lost"
        )
        certifying = _run(environment, key="r0")
        cast = assembly._cast(certifying.environment_version)
        # Another launch is certifying this row for the cast: this one replays the build it has.
        assert assembly._claim_cast(_row(environment), cast, certifying)
        run = _run(environment, key="r1")

        assert assembly.prepare_launch(run) is None
        run.refresh_from_db()
        assert run.payload["metadata"]["assembly"]["notice"] == assembly.WITHOUT_ACTORS

    @pytest.mark.parametrize(
        "cached", [True, False], ids=["cached bundle", "default-pair miss"]
    )
    def test_with_certifying_off_a_build_without_the_cast_is_read_once_per_cast(
        self, cached, user, workspace, storage, settings, monkeypatch
    ):
        environment = _environment(
            user,
            workspace,
            f"asm-cast-read-once-{cached}",
            storage,
            body=_sealed_authoring(**{"actors.json": CAST}),
        )
        if not cached:
            _uncache(environment)
        reads = []
        real_get = archives.get_archive
        monkeypatch.setattr(
            archives, "get_archive", lambda key: (reads.append(key), real_get(key))[1]
        )

        first, second = _run(environment, key="r1"), _run(environment, key="r2")
        checked = (
            _row(environment).object_key
            if cached
            else first.payload["metadata"]["authoring_object_key"]
        )
        read_by = []
        for run in (first, second):
            before = reads.count(checked)
            assembly.prepare_launch(run)
            read_by.append(reads.count(checked) - before)
            run.refresh_from_db()
            assert (
                run.payload["metadata"]["assembly"]["notice"] == assembly.WITHOUT_ACTORS
            )

        # The first launch reads it (a cached one also once more, to compose the run's archive); the next never does.
        assert read_by[0] >= 1 and read_by[1] == 0

    def test_of_two_misses_on_one_row_only_one_certifies_it_for_the_cast(
        self, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(
            user,
            workspace,
            "asm-fallback-cast-race",
            storage,
            body=_sealed_authoring(**{"actors.json": CAST}),
        )
        _uncache(environment)
        seen_by_one, seen_by_other = _row(environment), _row(environment)
        one, other = _run(environment, key="r1"), _run(environment, key="r2")

        assert assembly._claim_cast(seen_by_one, "sha256:cast", one) is True
        assert assembly._claim_cast(seen_by_other, "sha256:cast", other) is False

    @pytest.mark.parametrize("ended", ["failed", "canceled"])
    def test_a_certify_for_the_cast_whose_run_ended_without_marking_the_row_is_claimed_again(
        self, ended, user, workspace, storage, settings
    ):
        """The certifying run failed on the platform's side (or was canceled), so nothing marked the row failed: its
        claim lapses with it, and the next default launch certifies again instead of replaying the build without the
        environment's actors."""
        environment = self._castless(
            user, workspace, storage, settings, f"asm-cast-ended-{ended}"
        )
        first = _run(environment, key="r1")
        assert assembly.prepare_launch(first).outcome == "miss"
        assert _row(environment).certificate["claimed_by"] == str(first.id)
        HostedHarnessJob.no_workspace_objects.filter(id=first.id).update(state=ended)

        later = _run(environment, key="r2")

        assert assembly.prepare_launch(later).outcome == "miss"
        assert _row(environment).certificate["claimed_by"] == str(later.id)
        later.refresh_from_db()
        assert "notice" not in later.payload["metadata"]["assembly"]

    def test_certifying_is_off_so_other_pins_cannot_run(self, user, workspace, storage):
        environment = _environment(user, workspace, "asm-fallback-pinned", storage)
        _uncache(environment)

        with pytest.raises(HostedHarnessError) as raised:
            assembly.prepare_launch(_off_defaults(_run(environment)))

        assert raised.value.code == "assembly_unavailable"
        assert raised.value.status_code == 422
        assert not raised.value.retryable

    def test_a_run_made_on_the_defaults_keeps_todays_path_after_they_move(
        self, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "asm-defaults-moved", storage)
        _uncache(environment)
        run = _run(environment)
        _move_defaults(environment)

        assert assembly.pins_are_defaults(run)
        assert assembly.prepare_launch(run) is None

    def test_a_run_made_before_defaults_were_recorded_compares_the_current_pair(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, "asm-defaults-legacy", storage)
        run = _run(environment)
        payload = dict(run.payload)
        payload["metadata"]["assembly"].pop("defaults")
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(payload=payload)
        run.refresh_from_db()
        assert assembly.pins_are_defaults(run)

        _move_defaults(environment)

        assert not assembly.pins_are_defaults(run)

    def test_a_miss_certifies_the_pinned_pair(
        self, user, workspace, storage, gateway, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "asm-certify", storage)
        _uncache(environment)
        run = _off_defaults(_run(environment))

        _launch(gateway, run)

        uploads = gateway.client.sandbox.fs.uploads
        certify = json.loads(uploads["/work/certify-job.json"])
        job = json.loads(uploads["/work/job.json"])
        assert certify["scenario_count"] == 2
        assert job["scenario_count"] == 1
        for name in (
            "execution_manifest",
            "selected_scenario_keys",
            "trials",
            "simulation_only",
        ):
            assert name not in certify["metadata"]
            assert name in job["metadata"]
        assert certify["metadata"]["generic_harness_v1"] is True
        command = _command(gateway)
        chain = (
            "if [ -f /work/authoring/scenarios.json ]; then "
            "cp /work/authoring/scenarios.json /work/suite-scenarios.json; fi && "
            "python -m "
            "fi.alk.harness.hosted_authoring_entrypoint /work/certify-job.json "
            "--source /work/source --output /work/authoring --certify-only "
            f"--bundle-output /work/bundle{assembly.AGENT_DOCUMENT_FLAG} "
            "&& rm -rf /work/authoring/environment-bundle "
            "&& cp -a /work/bundle /work/authoring/environment-bundle && "
            "python -m fi.alk.harness.hosted_entrypoint /work/job.json"
        )
        assert chain in command
        # Certifying writes the run's certificate itself, after the bundle is in place.
        assert "/work/runtime-validation.json" not in command
        assert "cp -a /work/authoring/environment-bundle /work/bundle" not in command
        assert "/work/certify-job.json" in gateway.client.sandbox.process.exec_calls[0]
        assert {"pypi.org", "github.com"} <= set(gateway.client.params.allowed_domains)
        files = _files(uploads["/work/authoring.tar.gz"])
        assert not any(path.startswith("environment-bundle/") for path in files)
        assert "runtime-validation.json" not in files
        assert "contract.json" in files
        assert run.payload["metadata"]["assembly"]["outcome"] == "miss"

    def test_a_miss_overlays_the_pinned_prompt(
        self, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "asm-miss-prompt", storage)
        _uncache(environment)
        run = _off_defaults(_run(environment))
        _as_provider_agent(run)

        assert not assembly.prepare_launch(run).hit

        run.refresh_from_db()
        files = _files(storage.objects[run.payload["metadata"]["authoring_object_key"]])
        contract = json.loads(files["contract.json"])
        assert contract["system_prompt_excerpt"] == run.agent_version.description

    def test_a_provider_agent_certifies_without_provider_secrets(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True

        def provider_material(*_args):
            raise AssertionError("certifying fetched provider secrets")

        monkeypatch.setattr(
            gateway_module, "_provider_import_authoring_material", provider_material
        )
        environment = _environment(user, workspace, "asm-certify-vapi", storage)
        _uncache(environment)
        run = _off_defaults(_run(environment))
        payload = dict(run.payload)
        payload["agent"] = {
            **payload["agent"],
            "mode": "provider_import",
            "connector": "vapi",
        }
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(payload=payload)
        run.refresh_from_db()

        attempt = _launch(gateway, run)

        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        command = _command(gateway)
        assert (
            f"--certify-only --bundle-output /work/bundle{assembly.AGENT_DOCUMENT_FLAG}"
            in command
        )
        # Certify is an entrypoint too: it runs the suite's customer processes, so it is a harness
        # step, and the copies around it are not.
        steps = gateway.client.sandbox.process.session_request.steps
        harness = [step.command for step in steps if step.harness]
        assert len(harness) == 3 and "--certify-only" in harness[1]
        assert [step.command for step in steps if not step.harness] == [
            step.command for step in assembly.certify_steps() if not step.harness
        ]
        assert_only_the_entrypoints_are_harness_steps(steps)
        assert "--target-secrets" not in command
        assert "--provider-profile-cache" not in command
        uploads = gateway.client.sandbox.fs.uploads
        assert "/work/certify-job.json" in uploads
        assert "/run/futureagi/authoring-target-secrets.json" not in uploads

    def test_too_many_egress_domains_fail_the_run(
        self, user, workspace, storage, gateway, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        settings.ALK_HOSTED_AUTHORING_EGRESS_DOMAINS = [
            f"pkg{index}.example.com" for index in range(25)
        ]
        environment = _environment(user, workspace, "asm-egress", storage)
        _uncache(environment)
        run = _off_defaults(_run(environment))

        attempt = _launch(gateway, run)

        assert attempt.terminal_failure["code"] == "bundle_cache_miss_egress"
        assert attempt.terminal_failure["stage"] == "validating_environment"
        assert gateway.client.params is None
        assert run.state == HostedHarnessJob.State.FAILED
        assert run.failure["code"] == "bundle_cache_miss_egress"

    def test_a_cache_hit_run_reaches_the_package_indexes_but_not_the_source_hosts(
        self, user, workspace, storage, gateway, settings
    ):
        settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
        environment = _environment(user, workspace, "asm-hit-install", storage)
        run = _run(environment)
        assert run.payload["source"]["kind"] == "github"
        assert run.payload["metadata"]["simulation_only"] is True

        _launch(gateway, run)

        assert run.payload["metadata"]["assembly"]["outcome"] == "hit"
        dispatched = json.loads(gateway.client.sandbox.fs.uploads["/work/job.json"])
        packages = {"pypi.org", "files.pythonhosted.org"}
        sources = {
            "github.com",
            "codeload.github.com",
            "api.github.com",
            "objects.githubusercontent.com",
            "raw.githubusercontent.com",
        }
        assert packages <= set(gateway.client.params.allowed_domains)
        assert packages <= set(dispatched["metadata"]["egress_allowed_hosts"])
        assert not sources & set(gateway.client.params.allowed_domains)
        assert not sources & set(dispatched["metadata"]["egress_allowed_hosts"])

    def test_a_cache_miss_run_keeps_the_authoring_hosts(
        self, user, workspace, storage, gateway, settings
    ):
        settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "asm-miss-install", storage)
        _uncache(environment)
        run = _off_defaults(_run(environment))

        _launch(gateway, run)

        assert run.payload["metadata"]["assembly"]["outcome"] == "miss"
        assert {"github.com", "pypi.org", "files.pythonhosted.org"} <= set(
            gateway.client.params.allowed_domains
        )

    def test_a_cache_miss_run_takes_the_authoring_hosts_not_the_package_index_setting(
        self, user, workspace, storage, gateway, settings
    ):
        settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        settings.ALK_HOSTED_PACKAGE_EGRESS_DOMAINS = ["pkgs.example-mirror.test"]
        environment = _environment(user, workspace, "asm-miss-mirror", storage)
        _uncache(environment)
        run = _off_defaults(_run(environment))

        _launch(gateway, run)

        assert run.payload["metadata"]["assembly"]["outcome"] == "miss"
        allowed = set(gateway.client.params.allowed_domains)
        assert {"github.com", "pypi.org"} <= allowed
        assert "pkgs.example-mirror.test" not in allowed

    def test_too_many_egress_domains_for_the_package_install_fail_the_run(
        self, user, workspace, storage, gateway, settings
    ):
        settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
        environment = _environment(user, workspace, "asm-hit-install-cap", storage)
        run = _run(environment)
        own = gateway_module._resolved_egress_domains(
            run.payload,
            {},
            {"AGENTCC_BASE_URL": "https://gateway.example.test"},
            "platform.example.com",
            browser_sites=(),
        )
        # The run's own domains fit; adding the two package hosts does not.
        gateway.client.max_egress_domains = len(own) + 1

        attempt = _launch(gateway, run)

        assert attempt.terminal_failure["code"] == "agent_install_egress"
        assert attempt.terminal_failure["stage"] == "validating_environment"
        assert attempt.terminal_failure["domain"] == "environment"
        assert gateway.client.params is None
        assert run.state == HostedHarnessJob.State.FAILED
        assert run.failure["code"] == "agent_install_egress"

    @staticmethod
    def _own_domains(run):
        return gateway_module._resolved_egress_domains(
            run.payload,
            {},
            {"AGENTCC_BASE_URL": "https://gateway.example.test"},
            "platform.example.com",
            browser_sites=(),
        )

    def test_a_trainer_policy_run_gains_the_package_hosts_and_keeps_models_closed(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
        environment = _environment(user, workspace, "asm-hit-policy", storage)
        run = _run(environment)
        payload = dict(run.payload)
        payload["agent"] = {
            **payload["agent"],
            "secret_refs": {
                "OPENAI_API_KEY": {
                    "manager": "platform-vault",
                    "key": "vault-openai",
                    "purpose": "target_provider",
                }
            },
        }
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(payload=payload)
        run.refresh_from_db()
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.PlatformSecretResolver.resolve",
            lambda _self, _job: {"OPENAI_API_KEY": "sk-test"},
        )
        monkeypatch.setattr(
            "simulate.services.rl_runs.policy_launch",
            lambda _job: ("https://trainer.example.test/v1", "trainer-key", "header"),
        )
        monkeypatch.setattr(
            "simulate.services.rl_runs.policy_model", lambda _job: "policy-model"
        )

        _launch(gateway, run)

        domains = set(gateway.client.params.allowed_domains)
        assert {"pypi.org", "files.pythonhosted.org"} <= domains
        assert "trainer.example.test" in domains
        assert "api.openai.com" not in domains

    def test_the_package_index_setting_replaces_the_default_hosts(
        self, user, workspace, storage, gateway, settings
    ):
        settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
        settings.ALK_HOSTED_PACKAGE_EGRESS_DOMAINS = ["pkgs.example-mirror.test"]
        environment = _environment(user, workspace, "asm-hit-mirror", storage)
        run = _run(environment)

        _launch(gateway, run)

        dispatched = json.loads(gateway.client.sandbox.fs.uploads["/work/job.json"])
        for reached in (
            set(gateway.client.params.allowed_domains),
            set(dispatched["metadata"]["egress_allowed_hosts"]),
        ):
            assert "pkgs.example-mirror.test" in reached
            assert not {"pypi.org", "files.pythonhosted.org"} & reached

    @pytest.mark.parametrize(
        "configured, expected",
        [
            (None, ["pypi.org", "files.pythonhosted.org"]),
            ("pkgs.example-mirror.test", []),
            (42, []),
            ([], []),
            (["*.com"], []),
            (["*"], []),
            (["pkgs.*.test"], []),
            (["10.0.0.5"], []),
            (["127.0.0.1", 7, ""], []),
            (["pypi.org,10.0.0.5"], []),
            (["pypi.org:443"], []),
            (["https://pypi.org"], []),
            (["pypi.org/simple"], []),
            (["a" * 64 + ".org"], []),
            (["-bad.org"], []),
            (["0x7f.0.0.1"], []),
            (["0177.0.0.1"], []),
            (["127.000.000.001"], []),
            (["mirror-1.example.test"], ["mirror-1.example.test"]),
            (["Pkgs.Example-Mirror.test."], ["pkgs.example-mirror.test"]),
            (
                ("a.example-mirror.test", "a.example-mirror.test", "b.example.test"),
                ["a.example-mirror.test", "b.example.test"],
            ),
            (
                ["*.com", "pkgs.example-mirror.test", "10.0.0.5"],
                ["pkgs.example-mirror.test"],
            ),
        ],
    )
    def test_the_package_index_setting_keeps_only_public_concrete_hosts(
        self, settings, configured, expected
    ):
        # None leaves the setting undefined, as a deployment that does not set it.
        if configured is not None:
            settings.ALK_HOSTED_PACKAGE_EGRESS_DOMAINS = configured

        assert gateway_module._package_install_egress_domains() == expected

    @pytest.mark.parametrize(
        "configured, dropped", [(["10.0.0.5", "*.com"], 2), ([], 0)]
    )
    def test_a_configured_override_with_no_valid_host_fails_the_install(
        self, settings, configured, dropped
    ):
        settings.ALK_HOSTED_PACKAGE_EGRESS_DOMAINS = configured

        with capture_logs() as logs, pytest.raises(HostedHarnessError) as raised:
            gateway_module._with_package_install_egress(
                {"api.example.test"}, max_domains=5
            )

        assert raised.value.code == "agent_install_egress"
        (entry,) = [
            one for one in logs if one["event"] == "package_egress_override_empty"
        ]
        assert entry["dropped"] == dropped
        assert "10.0.0.5" not in str(logs) and "*.com" not in str(logs)

    @pytest.mark.parametrize("configured", [[], ["10.0.0.5"]])
    def test_a_run_with_an_empty_override_fails_with_agent_install_egress(
        self, user, workspace, storage, gateway, settings, configured
    ):
        settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
        settings.ALK_HOSTED_PACKAGE_EGRESS_DOMAINS = configured
        environment = _environment(user, workspace, "asm-hit-empty-override", storage)
        run = _run(environment)

        attempt = _launch(gateway, run)

        assert attempt.terminal_failure["code"] == "agent_install_egress"
        assert attempt.terminal_failure["stage"] == "validating_environment"
        assert gateway.client.params is None
        assert run.state == HostedHarnessJob.State.FAILED

    def _export_stubs(self, settings, monkeypatch):
        """A live export for the run: every producer it reads, recording its calls."""
        calls = {"hidden": [], "key": []}
        # The launch resolves its snapshot to the client's runtime name.
        snapshot = "alk-hosted-v1"
        settings.ALK_HOSTED_OBSERVABILITY_EXPORT_SNAPSHOTS = [snapshot]
        settings.ALK_HOSTED_OBSERVABILITY_MEASURE_SNAPSHOTS = [snapshot]
        monkeypatch.setenv("ALK_HOSTED_FI_BASE_URL", "https://collector.example.com")
        agent = SimpleNamespace(id="agent-1", workspace="w1")
        monkeypatch.setattr(
            gateway_module, "_bound_agent_definition", lambda _job, _payload: agent
        )
        summary = ModuleType("simulate.services.agent_setup")
        summary.launched_agent_summary = lambda _id, *, agent_version_id: (
            SimpleNamespace(kind="source", instrumentation="none")
        )
        monkeypatch.setitem(sys.modules, "simulate.services.agent_setup", summary)

        def ensure_simulation_project(bound):
            calls["hidden"].append(bound.id)
            return SimpleNamespace(workspace_id="w1", name="fi-simulation-agent-1")

        monkeypatch.setattr(
            "tracer.services.simulation_project.ensure_simulation_project",
            ensure_simulation_project,
        )
        ingest = ModuleType("tracer.services.collector_ingest")

        def get_or_create_export_credentials(
            *, organization_id, workspace_id, agent_definition_id
        ):
            calls["key"].append(agent_definition_id)
            return SimpleNamespace(api_key="api-key", secret_key="secret", enabled=True)

        ingest.get_or_create_export_credentials = get_or_create_export_credentials
        monkeypatch.setitem(sys.modules, "tracer.services.collector_ingest", ingest)
        return calls

    def test_a_run_that_fails_for_its_package_hosts_plans_no_export(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
        environment = _environment(user, workspace, "asm-hit-doomed", storage)
        run = _run(environment)
        calls = self._export_stubs(settings, monkeypatch)
        gateway.client.max_egress_domains = len(self._own_domains(run)) + 1

        attempt = _launch(gateway, run)

        assert attempt.terminal_failure["code"] == "agent_install_egress"
        assert attempt.terminal_failure["stage"] == "validating_environment"
        assert gateway.client.params is None
        assert calls == {"hidden": [], "key": []}

    def test_an_export_past_the_cap_is_dropped_and_the_package_hosts_stay(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
        environment = _environment(user, workspace, "asm-hit-drop", storage)
        run = _run(environment)
        calls = self._export_stubs(settings, monkeypatch)
        # The run's domains plus the two package hosts fill the cap; the collector
        # host would be one more.
        gateway.client.max_egress_domains = len(self._own_domains(run)) + 2

        with capture_logs() as logs:
            attempt = _launch(gateway, run)

        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert not attempt.terminal_failure
        assert run.state != HostedHarnessJob.State.FAILED
        domains = set(gateway.client.params.allowed_domains)
        assert {"pypi.org", "files.pythonhosted.org"} <= domains
        assert "collector.example.com" not in domains
        assert len(domains) == gateway.client.max_egress_domains
        (dropped,) = [
            one for one in logs if one["event"] == "observability_export_unavailable"
        ]
        assert dropped["reason"] == "egress_cap"
        assert calls["hidden"] == ["agent-1"]

    def test_a_dropped_package_index_entry_is_counted_and_never_named(self, settings):
        settings.ALK_HOSTED_PACKAGE_EGRESS_DOMAINS = [
            "*.com",
            "10.0.0.5",
            "pkgs.example-mirror.test",
        ]

        with capture_logs() as logs:
            hosts = gateway_module._package_install_egress_domains()

        assert hosts == ["pkgs.example-mirror.test"]
        (entry,) = [
            one
            for one in logs
            if one["event"] == "package_egress_override_entries_dropped"
        ]
        assert entry["dropped"] == 2
        assert "10.0.0.5" not in str(logs) and "*.com" not in str(logs)

    def test_a_code_agent_release_run_keeps_the_authoring_hosts_not_the_index_setting(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        from simulate.services import harness_releases

        settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
        settings.ALK_HOSTED_PACKAGE_EGRESS_DOMAINS = ["pkgs.example-mirror.test"]
        environment = _environment(user, workspace, "asm-release-code", storage)
        run = _run(environment)
        payload = dict(run.payload)
        payload["metadata"] = {
            **payload["metadata"],
            "code_agent": {"runtime": {"language": "python"}},
        }
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(payload=payload)
        run.refresh_from_db()
        assert run.payload["source"]["kind"] == "github"
        assert run.payload["metadata"]["simulation_only"] is True
        frozen = ("frozen-image", "sha256:" + "f" * 64)
        monkeypatch.setattr(
            "simulate.services.harness_capacity.configured_capacity",
            lambda _payload: SandboxCapacity("frozen", 2, 4096, 10, 1, *frozen),
        )
        monkeypatch.setattr(
            harness_releases,
            "release_launch_for",
            lambda _job: harness_releases.ReleaseLaunch(
                uploads=(),
                prepare_command="true",
                bundle_command="true",
                simulator={"llm": {"provider": "vertex", "model": "m"}},
                runtime={"image_name": frozen[0], "image_digest": frozen[1]},
            ),
        )
        monkeypatch.setattr(gateway_module, "_platform_simulator_material", lambda: {})

        _launch(gateway, run)

        domains = set(gateway.client.params.allowed_domains)
        assert {"github.com", "pypi.org", "files.pythonhosted.org"} <= domains
        assert "pkgs.example-mirror.test" not in domains

    def test_an_unrestricted_provider_takes_no_package_hosts_and_no_cap(
        self, user, workspace, storage, gateway, settings
    ):
        settings.ALK_HOSTED_EGRESS_UNRESTRICTED = True
        environment = _environment(user, workspace, "asm-hit-unrestricted", storage)
        run = _run(environment)
        # The run's own domains fit; adding the two package hosts would not.
        gateway.client.max_egress_domains = len(self._own_domains(run)) + 1

        attempt = _launch(gateway, run)

        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert not attempt.terminal_failure
        assert run.state != HostedHarnessJob.State.FAILED
        assert gateway.client.params.unrestricted_egress is True
        assert not {"pypi.org", "files.pythonhosted.org"} & set(
            gateway.client.params.allowed_domains
        )

    def test_the_package_hosts_are_in_the_list_before_the_export_is_planned(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False
        environment = _environment(user, workspace, "asm-hit-export", storage)
        run = _run(environment)
        # The run's domains plus the two package hosts fit the cap exactly.
        gateway.client.max_egress_domains = len(self._own_domains(run)) + 2
        planned = []
        original = gateway_module._plan_observability_export

        def spy(job, payload, **kwargs):
            planned.append(set(kwargs["allowed_domains"]))
            return original(job, payload, **kwargs)

        monkeypatch.setattr(gateway_module, "_plan_observability_export", spy)

        attempt = _launch(gateway, run)

        assert attempt.state == HostedHarnessAttempt.State.RUNNING
        assert run.state != HostedHarnessJob.State.FAILED
        (seen,) = planned
        assert {"pypi.org", "files.pythonhosted.org"} <= seen
        assert len(seen) == gateway.client.max_egress_domains
        assert {"pypi.org", "files.pythonhosted.org"} <= set(
            gateway.client.params.allowed_domains
        )


class TestOverlay:
    def _tree(self):
        return {
            "contract.json": json.dumps(
                {"agent": "support", "system_prompt_excerpt": "old"}
            ).encode()
        }

    def test_a_provider_agent_gets_the_pinned_prompt(self):
        tree = self._tree()

        changed = assembly.overlay_agent_prompt(
            tree,
            {"source": {"kind": "provider"}},
            SimpleNamespace(description="be kind"),
        )

        assert changed
        assert json.loads(tree["contract.json"])["system_prompt_excerpt"] == "be kind"

    def test_a_code_agent_keeps_its_prompt(self):
        tree = self._tree()

        changed = assembly.overlay_agent_prompt(
            tree,
            {"source": {"kind": "github"}},
            SimpleNamespace(description="be kind"),
        )

        assert not changed
        assert tree == self._tree()


class _FillFilesystem:
    def __init__(self, files):
        self.files = files
        self.uploads = {}
        self.downloads = []

    def upload_file(self, content, path):
        self.uploads[path] = content

    def download_file_stream(self, path, timeout=None):
        self.downloads.append(path)
        if path not in self.files:
            raise FileNotFoundError(path)
        yield self.files[path]


class _FillProcess:
    def __init__(self, fs, exit_code=0):
        self.fs = fs
        self.exit_code = exit_code
        self.exec_calls = []
        self.reads = []

    def exec(self, command, **kwargs):
        answered = answer_read(self.fs.files, command, self.reads)
        if answered is not None:
            return answered
        self.exec_calls.append(command)
        return SimpleNamespace(exit_code=self.exit_code, result="")


def _tar(files):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for path, data in files.items():
            member = tarfile.TarInfo(path)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return out.getvalue()


def _fill_sandbox(
    *,
    exit_code=0,
    digest=BUNDLE_DIGEST,
    certified=None,
    complete=True,
    report=None,
    extra=None,
):
    manifest = json.dumps({**MANIFEST, "digest": digest}).encode()
    certificate = json.dumps(
        {
            "status": "certified",
            "api_key": "x",
            "compiler": {"bundle_digest": certified or digest},
        }
    ).encode()
    files = {
        "/work/bundle/manifest.json": manifest,
        "/work/runtime-validation.json": certificate,
        "/tmp/harness-bundle-fill.tar.gz": _tar(
            {
                "bundle/manifest.json": manifest,
                "bundle/world.sqlite": b"db",
                # Packed while the certificate is still being written.
                "runtime-validation.json": certificate if complete else certificate[:9],
                "authoring/generic-harness/certification.json": b'{"ok": true}',
                **(extra or {}),
            }
        ),
    }
    if report is not None:
        files[assembly.CERTIFY_REPORT_PATH] = json.dumps(report).encode()
    fs = _FillFilesystem(files)
    return SimpleNamespace(fs=fs, process=_FillProcess(fs, exit_code))


def _outcomes(logs):
    return [(one["outcome"], one.get("reason")) for one in logs if "outcome" in one]


class TestFill:
    def _missed(self, user, workspace, storage, key, settings):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, key, storage)
        _uncache(environment)
        run = _off_defaults(_run(environment))
        assert not assembly.prepare_launch(run).hit
        attempt = register_attempt(
            run.id, endpoint_base_url="https://platform.example.com"
        ).attempt
        run.refresh_from_db()
        return environment, run, attempt

    def test_a_certified_miss_fills_the_cache(self, user, workspace, storage, settings):
        environment, run, attempt = self._missed(
            user, workspace, storage, "asm-fill", settings
        )
        sandbox = _fill_sandbox()

        with capture_logs() as logs:
            HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)

        row = _row(environment)
        assert row.state == "ready"
        assert row.bundle_digest == BUNDLE_DIGEST
        assert row.built_by_attempt_id == attempt.id
        assert row.certificate == {
            "status": "certified",
            "api_key": "[redacted]",
            "compiler": {"bundle_digest": BUNDLE_DIGEST},
            "source_digest": SOURCE_DIGEST,
        }
        assert row.warnings == []
        assert row.object_key.startswith(f"harness-bundles/{row.organization_id}/")
        files = _files(storage.objects[row.object_key])
        assert set(files) == {
            "environment-bundle/manifest.json",
            "environment-bundle/world.sqlite",
            "runtime-validation.json",
            "generic-harness/certification.json",
        }
        command = sandbox.process.exec_calls[0]
        assert "authoring/generic-harness/certification.json" in command
        assert "bundle/world.sqlite" not in command
        assert f"--null -T {assembly._FILL_LIST} runtime-validation.json " in command
        assert sandbox.fs.uploads[assembly._FILL_LIST] == (
            b"bundle/manifest.json\0bundle/world.sqlite\0"
        )
        assert _outcomes(logs) == [("filled", None)]
        run.refresh_from_db()
        assert run.bundle_digest == BUNDLE_DIGEST

    def test_only_the_files_the_manifest_lists_are_cached(
        self, user, workspace, storage, settings
    ):
        environment, _run_job, attempt = self._missed(
            user, workspace, storage, "asm-fill-stray", settings
        )
        sandbox = _fill_sandbox(
            extra={
                "bundle/stray.log": b"written by the run",
                "bundle/__pycache__/world.cpython-312.pyc": b"cache",
            }
        )

        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)

        assert b"stray" not in sandbox.fs.uploads[assembly._FILL_LIST]
        assert b"__pycache__" not in sandbox.fs.uploads[assembly._FILL_LIST]
        files = _files(storage.objects[_row(environment).object_key])
        assert {path for path in files if path.startswith("environment-bundle/")} == {
            "environment-bundle/manifest.json",
            "environment-bundle/world.sqlite",
        }

    def test_the_manifest_names_the_files_to_pack(self):
        listed = ["world.sqlite", "runtime/__pycache__/app.pyc", "world.sqlite"]

        assert assembly.bundle_paths(
            {"files": [{"path": path} for path in listed]}
        ) == ["manifest.json", "world.sqlite"]
        for unsafe in ("../secrets.json", "/etc/passwd", "", "a\0b"):
            assert assembly.bundle_paths({"files": [{"path": unsafe}]}) is None

    def test_the_certify_report_is_kept_as_warnings(
        self, user, workspace, storage, settings
    ):
        environment, _run_job, attempt = self._missed(
            user, workspace, storage, "asm-fill-report", settings
        )
        report = {"dropped": ["refund-late"], "narrowed": {"cancel": ["refunded"]}}

        HostedHarnessGateway._sync_authoring_progress(
            attempt, _fill_sandbox(report=report)
        )

        assert _row(environment).warnings == [
            {"code": "scenario_dropped", "keys": ["refund-late"]},
            {"code": "sub_goals_narrowed", "scenarios": {"cancel": ["refunded"]}},
        ]

    def test_a_filled_attempt_stops_reading_the_certificate(
        self, user, workspace, storage, settings
    ):
        _environment_job, _run_job, attempt = self._missed(
            user, workspace, storage, "asm-fill-once", settings
        )
        sandbox = _fill_sandbox()
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        certificate = "/work/runtime-validation.json"
        assert [r.kind for r in sandbox.process.reads if r.path == certificate] == [
            "head"
        ]
        assert sandbox.fs.downloads == ["/tmp/harness-bundle-fill.tar.gz"]
        sandbox.process.reads.clear()
        sandbox.fs.downloads.clear()

        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)

        assert certificate not in {r.path for r in sandbox.process.reads}
        assert sandbox.fs.downloads == []
        assert len(sandbox.process.exec_calls) == 1

    def test_an_incomplete_bundle_is_filled_on_a_later_poll(
        self, user, workspace, storage, settings
    ):
        environment, _run_job, attempt = self._missed(
            user, workspace, storage, "asm-fill-partial", settings
        )

        with capture_logs() as logs:
            HostedHarnessGateway._sync_authoring_progress(
                attempt, _fill_sandbox(complete=False)
            )
            HostedHarnessGateway._sync_authoring_progress(attempt, _fill_sandbox())

        assert _outcomes(logs) == [("fill_skipped", "incomplete"), ("filled", None)]
        assert _row(environment).state == "ready"

    def test_a_bundle_its_certificate_is_not_for_is_not_cached(
        self, user, workspace, storage, settings
    ):
        environment, _run_job, attempt = self._missed(
            user, workspace, storage, "asm-fill-stale", settings
        )

        with capture_logs() as logs:
            HostedHarnessGateway._sync_authoring_progress(
                attempt, _fill_sandbox(certified="sha256:" + "0" * 64)
            )

        assert _outcomes(logs) == [("fill_skipped", "certificate_digest_mismatch")]
        assert _row(environment).state == "pending"

    def test_a_second_fill_changes_nothing(
        self, user, workspace, storage, settings, monkeypatch
    ):
        environment, _run_job, attempt = self._missed(
            user, workspace, storage, "asm-fill-twice", settings
        )
        first = {"object_key": "harness-bundles/first.tar.gz", "digest": BUNDLE_DIGEST}
        real_put = archives.put_archive

        def another_run_fills_first(key, body):
            # Another miss of the same combination finishes while this one packs.
            HarnessAssembledBundle._base_manager.filter(job=environment).update(
                state="ready",
                object_key=first["object_key"],
                bundle_digest=first["digest"],
            )
            real_put(key, body)

        monkeypatch.setattr(archives, "put_archive", another_run_fills_first)

        with capture_logs() as logs:
            HostedHarnessGateway._sync_authoring_progress(
                attempt, _fill_sandbox(digest="sha256:" + "f" * 64)
            )

        after = _row(environment)
        assert (after.object_key, after.bundle_digest, after.built_by_attempt_id) == (
            first["object_key"],
            first["digest"],
            None,
        )
        assert _outcomes(logs) == [("fill_skipped", "different_digest")]

    def test_a_failed_pack_never_fails_the_run_or_packs_again(
        self, user, workspace, storage, settings
    ):
        environment, run, attempt = self._missed(
            user, workspace, storage, "asm-fill-fail", settings
        )

        with capture_logs() as logs:
            HostedHarnessGateway._sync_authoring_progress(
                attempt, _fill_sandbox(exit_code=2)
            )

        assert _row(environment).state == "pending"
        assert _outcomes(logs) == [("fill_skipped", "pack_failed")]
        # The claim is kept: packing the same files would fail again.
        run.refresh_from_db()
        assert run.payload["metadata"]["assembly"]["fill_attempt"] == (
            attempt.attempt_number
        )
        sandbox = _fill_sandbox()
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        assert sandbox.process.exec_calls == []
        assert _row(environment).state == "pending"

    def test_a_transport_error_is_filled_on_a_later_poll(
        self, user, workspace, storage, settings
    ):
        environment, run, attempt = self._missed(
            user, workspace, storage, "asm-fill-transport", settings
        )
        broken = _fill_sandbox()
        del broken.fs.files["/tmp/harness-bundle-fill.tar.gz"]

        with capture_logs() as logs:
            HostedHarnessGateway._sync_authoring_progress(attempt, broken)

        assert _outcomes(logs) == [("fill_skipped", "error")]
        run.refresh_from_db()
        assert "fill_attempt" not in run.payload["metadata"]["assembly"]
        HostedHarnessGateway._sync_authoring_progress(attempt, _fill_sandbox())
        assert _row(environment).state == "ready"

    def test_a_row_already_ready_still_records_the_runs_bundle(
        self, user, workspace, storage, settings
    ):
        environment, run, attempt = self._missed(
            user, workspace, storage, "asm-fill-ready", settings
        )
        HarnessAssembledBundle._base_manager.filter(job=environment).update(
            state="ready", object_key="harness-bundles/other.tar.gz"
        )
        built = "sha256:" + "f" * 64
        sandbox = _fill_sandbox(digest=built)

        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)

        assert sandbox.process.exec_calls == []
        run.refresh_from_db()
        assert run.bundle_digest == built

    def test_a_miss_indexes_the_suite_it_was_assembled_with(
        self, user, workspace, storage, settings
    ):
        _environment_job, run, attempt = self._missed(
            user, workspace, storage, "asm-fill-index", settings
        )
        suite = [_scenario(name) for name in NAMES[:2]]
        fs = _FillFilesystem(
            {
                # Certifying pruned the authoring index to one scenario.
                "/work/authoring/scenarios.json": json.dumps(suite[:1]).encode(),
                assembly.SUITE_INDEX_PATH: json.dumps(suite).encode(),
            }
        )
        sandbox = SimpleNamespace(fs=fs, process=_FillProcess(fs))

        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)

        assert set(
            HostedHarnessScenario.no_workspace_objects.filter(job=run).values_list(
                "scenario_key", flat=True
            )
        ) == {_key(name) for name in NAMES[:2]}

    def test_a_rejected_certify_marks_the_row_failed(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "asm-78", storage)
        _uncache(environment)
        run = _off_defaults(_run(environment))
        attempt = _launch(gateway, run)
        _exit_78(gateway, monkeypatch)

        gateway.reconcile_completed(attempt)

        attempt.refresh_from_db()
        row = _row(environment)
        assert attempt.terminal_failure["code"] == "authoring_runtime_validation_failed"
        assert row.state == "failed"
        assert row.error["code"] == "authoring_runtime_validation_failed"


class TestRerun:
    def _source(self, user, workspace, storage, key):
        """A completed run of the environment's defaults, with the source it ran."""
        environment = _environment(user, workspace, key, storage)
        source = _run(environment, [_key(NAMES[1])])
        payload = dict(source.payload)
        payload["source"] = {**payload["source"], "commit_sha": "c" * 40}
        HostedHarnessJob.no_workspace_objects.filter(id=source.id).update(
            payload=payload, state=HostedHarnessJob.State.COMPLETED
        )
        source.refresh_from_db()
        return environment, source

    def _rerun(self, user, workspace, source, settings):
        from simulate.services.harness_provider import HostedHarnessProvider

        settings.HARNESS_PUBLIC_BASE_URL = "https://harness.example.test"
        with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
            result = HostedHarnessProvider().rerun_saved(
                str(source.id),
                organization=user.organization,
                workspace=workspace,
                environment_values={},
            )
        return HostedHarnessJob.no_workspace_objects.get(id=result["job"]["job_id"])

    def _uncache_source(self, source):
        HarnessAssembledBundle._base_manager.filter(
            id=source.assembled_bundle_id
        ).update(state="pending", object_key=None, certificate=None)

    @staticmethod
    def _change_agent(environment):
        payload = dict(environment.payload)
        payload["agent"] = {**payload["agent"], "config": {"model": "changed"}}
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            payload=payload
        )
        environment.refresh_from_db()

    @staticmethod
    def _pins(job):
        return (job.agent_version_id, job.environment_version_id, job.suite_version_id)

    def test_a_rerun_of_the_defaults_keeps_them(
        self, user, workspace, storage, settings
    ):
        environment, source = self._source(user, workspace, storage, "asm-rerun-def")
        _uncache(environment)

        run = self._rerun(user, workspace, source, settings)

        assert self._pins(run) == self._pins(source) == self._pins(environment)
        assert run.payload["metadata"]["rerun_of"] == str(source.id)
        assert run.payload["metadata"]["assembly"]["defaults"] is True
        assert run.payload["source"] == source.payload["source"]
        assert (
            run.payload["metadata"]["authoring_object_key"]
            == (environment.payload["metadata"]["authoring_object_key"])
        )
        assert assembly.prepare_launch(run) is None

    def test_a_rerun_replays_its_sources_cached_bundle(
        self, user, workspace, storage, settings
    ):
        environment, source = self._source(user, workspace, storage, "asm-rerun-hit")
        _move_defaults(environment)

        run = self._rerun(user, workspace, source, settings)

        assert self._pins(run) == self._pins(source) != self._pins(environment)
        assert run.assembled_bundle_id == source.assembled_bundle_id
        metadata = run.payload["metadata"]
        assert metadata["version_pins"] == source.payload["metadata"]["version_pins"]
        assert metadata["assembly"] == {
            **source.payload["metadata"]["assembly"],
            "defaults": False,
        }
        assert metadata["rerun_of"] == str(source.id)
        assert run.payload["source"] == source.payload["source"]
        assert assembly.prepare_launch(run).hit

    def test_a_rerun_keeps_the_agent_its_sources_pins_ran(
        self, user, workspace, storage, settings
    ):
        environment, source = self._source(user, workspace, storage, "asm-rerun-agent")
        _move_defaults(environment)
        self._change_agent(environment)

        run = self._rerun(user, workspace, source, settings)

        assert self._pins(run) == self._pins(source)
        assert run.payload["agent"] == source.payload["agent"]
        assert run.payload["agent"] != environment.payload["agent"]

    def test_a_rerun_of_the_defaults_runs_the_environments_agent(
        self, user, workspace, storage, settings
    ):
        environment, source = self._source(user, workspace, storage, "asm-rerun-agent2")
        _move_defaults(environment)
        self._uncache_source(source)
        self._change_agent(environment)

        run = self._rerun(user, workspace, source, settings)

        assert self._pins(run) == self._pins(environment)
        assert run.payload["agent"] == environment.payload["agent"]

    def test_a_kept_pin_whose_bundle_went_before_launch_fails_typed(
        self, user, workspace, storage, gateway, settings
    ):
        environment, source = self._source(user, workspace, storage, "asm-rerun-gone")
        _move_defaults(environment)
        run = self._rerun(user, workspace, source, settings)
        assert self._pins(run) == self._pins(source)
        self._uncache_source(source)

        attempt = _launch(gateway, run)

        assert gateway.client.params is None
        assert attempt.terminal_failure["code"] == "assembly_unavailable"
        assert attempt.terminal_failure["stage"] == "validating_environment"
        assert run.state == HostedHarnessJob.State.FAILED
        assert run.failure["code"] == "assembly_unavailable"

    def test_a_rerun_that_cannot_run_its_sources_pins_runs_the_defaults(
        self, user, workspace, storage, settings
    ):
        environment, source = self._source(user, workspace, storage, "asm-rerun-old")
        _move_defaults(environment)
        self._uncache_source(source)

        run = self._rerun(user, workspace, source, settings)

        assert self._pins(run) == self._pins(environment) != self._pins(source)
        metadata = run.payload["metadata"]
        assert "rerun_of" not in metadata
        assert metadata["assembly"]["defaults"] is True
        assert metadata["version_pins"]["environment_version_id"] == str(
            environment.environment_version_id
        )
        assert run.payload["source"] == environment.payload["source"]
        assert (
            metadata["authoring_object_key"]
            == (environment.payload["metadata"]["authoring_object_key"])
        )

    def test_a_rerun_certifies_its_sources_pins_when_they_are_not_cached(
        self, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment, source = self._source(user, workspace, storage, "asm-rerun-cert")
        _move_defaults(environment)
        self._uncache_source(source)

        run = self._rerun(user, workspace, source, settings)

        assert self._pins(run) == self._pins(source) != self._pins(environment)
        assert run.payload["metadata"]["assembly"]["defaults"] is False
        assert run.payload["source"] == source.payload["source"]
        assert assembly.prepare_launch(run).outcome == "miss"

    def test_a_rerun_of_an_environment_uses_its_defaults(
        self, user, workspace, storage, settings
    ):
        from simulate.services.harness_provider import HostedHarnessProvider

        settings.HARNESS_PUBLIC_BASE_URL = "https://harness.example.test"
        environment = _environment(user, workspace, "asm-rerun-env", storage)

        with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
            result = HostedHarnessProvider().rerun_saved(
                str(environment.id),
                organization=user.organization,
                workspace=workspace,
                environment_values={},
            )

        run = HostedHarnessJob.no_workspace_objects.get(id=result["job"]["job_id"])
        assert run.environment_version_id == environment.environment_version_id
        assert "rerun_of" not in run.payload["metadata"]


def test_certify_is_today_s_command_with_only_its_entrypoint_a_harness_step():
    """Joined, the certify steps are byte for byte the command a provider that cannot isolate runs."""
    assert assembly.certify_command() == (
        "if [ -f /work/authoring/scenarios.json ]; then "
        f"cp /work/authoring/scenarios.json {assembly.SUITE_INDEX_PATH}; fi && "
        "python -m fi.alk.harness.hosted_authoring_entrypoint "
        f"{assembly.CERTIFY_JOB_PATH} --source /work/source --output /work/authoring "
        f"--certify-only --bundle-output /work/bundle{assembly.AGENT_DOCUMENT_FLAG} "
        "&& rm -rf /work/authoring/environment-bundle "
        "&& cp -a /work/bundle /work/authoring/environment-bundle"
    )
    assert [step.harness for step in assembly.certify_steps()] == [
        False,
        True,
        False,
        False,
    ]


class TestSingleFlightCertification:
    def _uncertified_runs(self, user, workspace, storage, settings, prefix, count=3):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, prefix, storage)
        _uncache(environment)
        runs = [
            _off_defaults(_run(environment, key=f"repeat-{idx}"))
            for idx in range(1, count + 1)
        ]
        assert len({run.assembled_bundle_id for run in runs}) == 1
        return environment, runs

    def test_three_concurrent_check_runs_certify_once_and_siblings_reuse_cache(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        environment, (r1, r2, r3) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-three"
        )
        acquire_calls = []
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            lambda _self, job: (
                acquire_calls.append(job.id),
                (_empty_source_archive(), ""),
            )[1],
        )

        attempt1 = _launch(gateway, r1)
        assert "--certify-only" in _command(gateway)
        assert _row(environment).certificate[assembly.CERTIFY_CLAIM_KEY][
            "job_id"
        ] == str(r1.id)
        assert acquire_calls == [r1.id]

        # Siblings 2 and 3 defer before acquiring source or starting sandboxes.
        for sibling in (r2, r3):
            with pytest.raises(assembly.CertifyWaitRequired) as wait:
                _launch(gateway, sibling)
            assert wait.value.leader_job_id == str(r1.id)
            assert wait.value.bundle_id == str(r1.assembled_bundle_id)
            assert wait.value.wait_seconds == assembly.certify_wait_seconds()
            sibling.refresh_from_db()
            assert not sibling.attempts.exists()
            assert "outcome" not in sibling.payload["metadata"]["assembly"]
        assert acquire_calls == [r1.id]

        # Leader self-reentry succeeds and does not deadlock against its own claim.
        reentered = assembly.prepare_launch(r1)
        assert reentered is not None and reentered.outcome == "miss"

        # Leader finishes certification and fills the shared bundle cache.
        HostedHarnessGateway._sync_authoring_progress(attempt1, _fill_sandbox())
        row = _row(environment)
        assert row.state == HarnessAssembledBundle.State.READY
        assert assembly.CERTIFY_CLAIM_KEY not in (row.certificate or {})

        # Siblings immediately hit the certified cache (certify=False) and keep all repeats intact.
        for sibling in (r2, r3):
            gateway.client = _Daytona()
            attempt = _launch(gateway, sibling)
            assert attempt.state == HostedHarnessAttempt.State.RUNNING
            assert sibling.payload["metadata"]["assembly"]["outcome"] == "hit"
            command = _command(gateway)
            assert "--certify-only" not in command
            assert "cp -a /work/authoring/environment-bundle /work/bundle" in command

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_threads_race_select_exactly_one_certify_leader(
        self, user, workspace, storage, settings
    ):
        _environment_job, runs = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-race", count=3
        )
        barrier = threading.Barrier(len(runs))
        results: list[tuple[str, str, str | None]] = []
        lock = threading.Lock()

        def worker(run_id):
            try:
                job = HostedHarnessJob.no_workspace_objects.get(id=run_id)
                barrier.wait(timeout=10)
                try:
                    plan = assembly.prepare_launch(job)
                    entry = (
                        "miss" if plan and not plan.hit else "other",
                        str(run_id),
                        None,
                    )
                except assembly.CertifyWaitRequired as exc:
                    entry = ("wait", str(run_id), exc.leader_job_id)
                with lock:
                    results.append(entry)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=worker, args=(run.id,)) for run in runs]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
            assert not thread.is_alive()

        leaders = [run_id for status, run_id, _ in results if status == "miss"]
        waiters = [
            (run_id, leader_id)
            for status, run_id, leader_id in results
            if status == "wait"
        ]
        assert len(leaders) == 1
        assert len(waiters) == 2
        assert {leader_id for _, leader_id in waiters} == {leaders[0]}

    def test_leader_certify_failure_makes_waiting_siblings_fail_fast_without_sandbox(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        environment, (r1, r2, r3) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-cert-fail"
        )
        attempt1 = _launch(gateway, r1)
        with pytest.raises(assembly.CertifyWaitRequired):
            _launch(gateway, r2)

        _exit_78(gateway, monkeypatch)
        gateway.reconcile_completed(attempt1)
        row = _row(environment)
        assert row.state == HarnessAssembledBundle.State.FAILED

        for sibling in (r2, r3):
            gateway.client = _Daytona()
            attempt = _launch(gateway, sibling)
            assert gateway.client.params is None
            assert (
                attempt.terminal_failure["code"]
                == "authoring_runtime_validation_failed"
            )
            assert attempt.terminal_failure["domain"] == "environment"
            assert attempt.terminal_failure["stage"] == "validating_environment"
            assert sibling.state == HostedHarnessJob.State.FAILED
            assert sibling.failure["code"] == "authoring_runtime_validation_failed"

        # A brand-new run created after the failure resets FAILED -> PENDING and certifies again.
        r4 = _off_defaults(_run(environment, key="repeat-4"))
        assert _row(environment).state == HarnessAssembledBundle.State.PENDING
        plan4 = assembly.prepare_launch(r4)
        assert plan4 is not None and plan4.outcome == "miss"

    def test_leader_egress_blocked_certify_marks_bundle_and_fails_siblings_with_hosts(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        environment, (r1, r2, _r3) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-egress-blocked"
        )
        attempt1 = _launch(gateway, r1)
        with pytest.raises(assembly.CertifyWaitRequired):
            _launch(gateway, r2)

        monkeypatch.setattr(
            gateway,
            "inspect",
            lambda _: {
                "exit_code": 78,
                "logs": "",
                "process_logs": "",
                "refusal_file": {
                    "domain": "agent",
                    "stage": "validating_environment",
                    "code": "egress_blocked",
                    "message": "Outbound call to api.stripe.com was blocked",
                    "retryable": False,
                    "details": {"blocked_hosts": ["api.stripe.com"]},
                },
            },
        )
        monkeypatch.setattr(
            gateway,
            "_delete_and_record",
            lambda attempt, *, retry_pending=False: attempt.job,
        )
        gateway.reconcile_completed(attempt1)
        row = _row(environment)
        assert row.state == HarnessAssembledBundle.State.FAILED
        assert row.error["code"] == "egress_blocked"
        assert row.error["blocked_hosts"] == ["api.stripe.com"]

        gateway.client = _Daytona()
        attempt2 = _launch(gateway, r2)
        assert gateway.client.params is None
        assert attempt2.terminal_failure["code"] == "egress_blocked"
        assert attempt2.terminal_failure["domain"] == "agent"
        assert attempt2.terminal_failure["stage"] == "validating_environment"
        assert attempt2.terminal_failure["details"]["blocked_hosts"] == [
            "api.stripe.com"
        ]
        assert r2.state == HostedHarnessJob.State.FAILED
        assert r2.failure["code"] == "egress_blocked"

    @pytest.mark.parametrize(
        "recovery_mode",
        ["failed", "canceled", "retry_wait", "cancel_requested", "ttl_expired"],
    )
    def test_leader_crash_cancel_or_expiry_allows_sibling_takeover(
        self, recovery_mode, user, workspace, storage, settings
    ):
        environment, (r1, r2, r3) = self._uncertified_runs(
            user, workspace, storage, settings, f"asm-sf-takeover-{recovery_mode}"
        )
        assert assembly.prepare_launch(r1).outcome == "miss"
        with pytest.raises(assembly.CertifyWaitRequired) as wait:
            assembly.prepare_launch(r2)
        assert wait.value.leader_job_id == str(r1.id)

        if recovery_mode in {"failed", "canceled", "retry_wait"}:
            # The attempt that the claim was made for registered and ended.
            HostedHarnessJob.no_workspace_objects.filter(id=r1.id).update(
                state=recovery_mode, current_attempt_number=1
            )
        elif recovery_mode == "cancel_requested":
            HostedHarnessJob.no_workspace_objects.filter(id=r1.id).update(
                cancel_requested_at=timezone.now()
            )
        else:
            row = _row(environment)
            expired_at = (timezone.now() - timedelta(seconds=1)).isoformat()
            cert = dict(row.certificate)
            cert[assembly.CERTIFY_CLAIM_KEY] = {
                **cert[assembly.CERTIFY_CLAIM_KEY],
                "expires_at": expired_at,
            }
            HarnessAssembledBundle._base_manager.filter(id=row.id).update(
                certificate=cert
            )

        plan2 = assembly.prepare_launch(r2)
        assert plan2 is not None and plan2.outcome == "miss"
        assert _row(environment).certificate[assembly.CERTIFY_CLAIM_KEY][
            "job_id"
        ] == str(r2.id)

        with pytest.raises(assembly.CertifyWaitRequired) as wait3:
            assembly.prepare_launch(r3)
        assert wait3.value.leader_job_id == str(r2.id)

    def test_a_sibling_waits_for_a_retry_that_is_being_launched(
        self, user, workspace, storage, settings
    ):
        """Its job is in RETRY_WAIT until the retry registers its attempt."""
        _environment_job, (r1, r2) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-retry-launching", count=2
        )
        retrying = HostedHarnessJob.no_workspace_objects.filter(id=r1.id)
        retrying.update(
            state=HostedHarnessJob.State.RETRY_WAIT, current_attempt_number=1
        )
        r1.refresh_from_db()
        assert assembly.prepare_launch(r1).outcome == "miss"

        with pytest.raises(assembly.CertifyWaitRequired) as wait:
            assembly.prepare_launch(r2)
        assert wait.value.leader_job_id == str(r1.id)

        # Once that attempt has failed too, the claim made for it holds nobody up.
        retrying.update(current_attempt_number=2)
        assert assembly.prepare_launch(r2).outcome == "miss"

    def test_launch_error_pack_failure_and_heartbeat_manage_claim_lifecycle(
        self, user, workspace, storage, gateway, settings
    ):
        environment, (r1, r2, r3) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-lifecycle"
        )
        # 1. Pre-sandbox launch error releases claim immediately so r2 can take over.
        settings.ALK_HOSTED_AUTHORING_EGRESS_DOMAINS = [
            f"pkg{idx}.example.com" for idx in range(25)
        ]
        _launch(gateway, r1)
        assert r1.state == HostedHarnessJob.State.FAILED
        assert _row(environment).certificate is None

        settings.ALK_HOSTED_AUTHORING_EGRESS_DOMAINS = []
        gateway.client = _Daytona()
        attempt2 = _launch(gateway, r2)
        row = _row(environment)
        # Backdate expires_at slightly, then verify polling while still certifying renews it.
        old_expiry = (timezone.now() + timedelta(seconds=60)).isoformat()
        cert = dict(row.certificate)
        cert[assembly.CERTIFY_CLAIM_KEY] = {
            **cert[assembly.CERTIFY_CLAIM_KEY],
            "expires_at": old_expiry,
        }
        HarnessAssembledBundle._base_manager.filter(id=row.id).update(certificate=cert)
        pending_sandbox = SimpleNamespace(
            fs=SimpleNamespace(
                download_file=lambda *_a, **_kw: (_ for _ in ()).throw(
                    FileNotFoundError()
                )
            ),
            process=SimpleNamespace(
                exec=lambda *_a, **_kw: SimpleNamespace(exit_code=0)
            ),
        )
        HostedHarnessGateway._sync_authoring_progress(attempt2, pending_sandbox)
        renewed_expiry = _row(environment).certificate[assembly.CERTIFY_CLAIM_KEY][
            "expires_at"
        ]
        assert renewed_expiry > old_expiry

        # 2. Permanent pack_failed releases the single-flight claim so r3 does not wait until TTL.
        HostedHarnessGateway._sync_authoring_progress(
            attempt2, _fill_sandbox(exit_code=2)
        )
        assert _row(environment).certificate is None
        plan3 = assembly.prepare_launch(r3)
        assert plan3 is not None and plan3.outcome == "miss"

    def test_different_candidates_certify_in_parallel_without_blocking(
        self, user, workspace, storage, settings
    ):
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = True
        environment = _environment(user, workspace, "asm-sf-parallel-cands", storage)
        definition = environment.agent_version.agent_definition
        base_runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
            agent_version_id=environment.agent_version_id
        )

        def make_candidate(tag):
            version = _agent_version(definition)
            HarnessAgentVersionRuntime.no_workspace_objects.create(
                organization=environment.organization,
                agent_definition=definition,
                agent_version=version,
                preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
                source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
                source={"kind": "archive", "archive_artifact_id": f"cand-{tag}"},
                agent_payload=base_runtime.agent_payload,
                prompt_hash=f"sha256:{tag}" + "0" * (64 - len(tag)),
                hash=f"sha256:{tag}" + "1" * (64 - len(tag)),
            )
            return version

        cand_a = make_candidate("aaaa")
        cand_b = make_candidate("bbbb")
        picks_a = VersionPicks(
            agent_version_id=cand_a.id,
            environment_version_id=environment.environment_version_id,
            suite_version_id=environment.suite_version_id,
        )
        picks_b = VersionPicks(
            agent_version_id=cand_b.id,
            environment_version_id=environment.environment_version_id,
            suite_version_id=environment.suite_version_id,
        )
        a1, _ = create_selected_harness_run(
            environment,
            scenario_keys=[_key(NAMES[0])],
            trials=1,
            idempotency_key="cand-a-r1",
            picks=picks_a,
        )
        a2, _ = create_selected_harness_run(
            environment,
            scenario_keys=[_key(NAMES[0])],
            trials=1,
            idempotency_key="cand-a-r2",
            picks=picks_a,
        )
        b1, _ = create_selected_harness_run(
            environment,
            scenario_keys=[_key(NAMES[0])],
            trials=1,
            idempotency_key="cand-b-r1",
            picks=picks_b,
        )
        b2, _ = create_selected_harness_run(
            environment,
            scenario_keys=[_key(NAMES[0])],
            trials=1,
            idempotency_key="cand-b-r2",
            picks=picks_b,
        )
        assert a1.assembled_bundle_id == a2.assembled_bundle_id
        assert b1.assembled_bundle_id == b2.assembled_bundle_id
        assert a1.assembled_bundle_id != b1.assembled_bundle_id

        # Candidate A and Candidate B both claim and certify concurrently without blocking each other.
        assert assembly.prepare_launch(a1).outcome == "miss"
        assert assembly.prepare_launch(b1).outcome == "miss"

        # Each candidate's own sibling waits on its own candidate's leader.
        with pytest.raises(assembly.CertifyWaitRequired) as wait_a:
            assembly.prepare_launch(a2)
        assert wait_a.value.leader_job_id == str(a1.id)
        with pytest.raises(assembly.CertifyWaitRequired) as wait_b:
            assembly.prepare_launch(b2)
        assert wait_b.value.leader_job_id == str(b1.id)

    def test_leader_retry_upgrades_to_hit_after_sibling_fills_cache(
        self, user, workspace, storage, settings
    ):
        environment, (r1, r2) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-retry-upgrade", count=2
        )
        assert assembly.prepare_launch(r1).outcome == "miss"
        # Simulate r1 entering RETRY_WAIT and releasing its claim.
        HostedHarnessJob.no_workspace_objects.filter(id=r1.id).update(
            state=HostedHarnessJob.State.RETRY_WAIT
        )
        assembly.release_certify_claim(r1)

        # r2 takes over and fills the bundle cache.
        assert assembly.prepare_launch(r2).outcome == "miss"
        attempt2 = register_attempt(
            r2.id, endpoint_base_url="https://platform.example.com"
        ).attempt
        r2.refresh_from_db()
        HostedHarnessGateway._sync_authoring_progress(attempt2, _fill_sandbox())
        assert _row(environment).state == HarnessAssembledBundle.State.READY

        # When r1 retries, it upgrades from memoised miss to a cache hit instead of recertifying.
        r1.refresh_from_db()
        upgraded = assembly.prepare_launch(r1)
        assert upgraded is not None and upgraded.hit is True
        r1.refresh_from_db()
        assert r1.payload["metadata"]["assembly"]["outcome"] == "hit"

    def test_rerun_calls_in_run_resets_failed_bundle_for_sibling_and_leader(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        environment, (r1, r2) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-rerun-failed", count=2
        )
        attempt1 = _launch(gateway, r1)
        _exit_78(gateway, monkeypatch)
        gateway.reconcile_completed(attempt1)
        HostedHarnessJob.no_workspace_objects.filter(id=r1.id).update(
            state=HostedHarnessJob.State.FAILED
        )
        TestExecution.no_workspace_objects.filter(id=r1.test_execution_id).update(
            status=TestExecution.ExecutionStatus.FAILED
        )
        assert _row(environment).state == HarnessAssembledBundle.State.FAILED

        # Sibling r2 initially fails fast without starting a sandbox.
        gateway.client = _Daytona()
        _launch(gateway, r2)
        assert r2.state == HostedHarnessJob.State.FAILED
        assert gateway.client.params is None

        # Re-running r2's calls resets the FAILED bundle back to PENDING so r2 can certify.
        r2_calls = list(
            CallExecution.no_workspace_objects.filter(
                test_execution_id=r2.test_execution_id
            ).values_list("id", flat=True)
        )
        assert r2_calls
        with (
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
        ):
            rerun_calls_in_run(r2.test_execution, r2_calls)

        row = _row(environment)
        assert row.state == HarnessAssembledBundle.State.PENDING
        assert row.error is None
        r2.refresh_from_db()
        gateway.client = _Daytona()
        rerun_attempt = _launch(gateway, r2)
        assert rerun_attempt.state == HostedHarnessAttempt.State.RUNNING
        assert "--certify-only" in _command(gateway)
        row = _row(environment)
        assert row.state == HarnessAssembledBundle.State.PENDING
        assert row.certificate[assembly.CERTIFY_CLAIM_KEY]["job_id"] == str(r2.id)

        # Now fail r2 too, and verify re-running r1 also resets FAILED -> PENDING with a valid claim.
        _exit_78(gateway, monkeypatch)
        gateway.reconcile_completed(rerun_attempt)
        assert _row(environment).state == HarnessAssembledBundle.State.FAILED
        r1_calls = list(
            CallExecution.no_workspace_objects.filter(
                test_execution_id=r1.test_execution_id
            ).values_list("id", flat=True)
        )
        with (
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
        ):
            rerun_calls_in_run(r1.test_execution, r1_calls)
        r1.refresh_from_db()
        assert _row(environment).state == HarnessAssembledBundle.State.PENDING
        assert assembly.prepare_launch(r1).outcome == "miss"
        assert assembly.renew_certify_claim(r1) is True
        assert assembly.release_certify_claim(r1) is True

    def test_resume_run_resets_failed_bundle_and_allows_recertification(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        environment, (r1, r2) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-resume-failed", count=2
        )
        attempt1 = _launch(gateway, r1)
        _exit_78(gateway, monkeypatch)
        gateway.reconcile_completed(attempt1)
        assert _row(environment).state == HarnessAssembledBundle.State.FAILED

        gateway.client = _Daytona()
        _launch(gateway, r2)
        assert r2.state == HostedHarnessJob.State.FAILED
        assert gateway.client.params is None

        with (
            patch(
                "simulate.temporal.client.hosted_harness_gateway_workflow_running",
                return_value=False,
            ),
            patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
        ):
            resumed_calls = resume_run(r2.test_execution, user=user)

        assert resumed_calls
        assert _row(environment).state == HarnessAssembledBundle.State.PENDING
        r2.refresh_from_db()
        gateway.client = _Daytona()
        attempt2 = _launch(gateway, r2)
        assert attempt2.state == HostedHarnessAttempt.State.RUNNING
        assert "--certify-only" in _command(gateway)

    def test_claim_certify_resets_failed_row_on_self_reentry(
        self, user, workspace, storage, settings
    ):
        environment, (r1, r2) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-self-reentry-failed", count=2
        )
        assert assembly.prepare_launch(r1).outcome == "miss"
        assembly.mark_failed(r1, {"message": "agent failed check"})
        assert _row(environment).state == HarnessAssembledBundle.State.FAILED

        # Self-reentry resets FAILED -> PENDING under the row lock before storing certify_claim.
        plan = assembly.prepare_launch(r1)
        assert plan is not None and plan.outcome == "miss"
        row = _row(environment)
        assert row.state == HarnessAssembledBundle.State.PENDING
        assert row.error is None
        assert row.certificate[assembly.CERTIFY_CLAIM_KEY]["job_id"] == str(r1.id)
        assert assembly.renew_certify_claim(r1) is True
        with pytest.raises(assembly.CertifyWaitRequired) as wait:
            assembly.prepare_launch(r2)
        assert wait.value.leader_job_id == str(r1.id)
        assert assembly.release_certify_claim(r1) is True
        assert _row(environment).certificate is None

    def test_superseded_sandbox_cleanup_preserves_live_attempt_two_claim(
        self, user, workspace, storage, gateway, settings
    ):
        environment, (r1, r2) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-superseded", count=2
        )
        attempt1 = _launch(gateway, r1)
        assert attempt1.provider_ref
        # Simulate worker restart during provisioning: attempt 1 is left unfinished, then
        # attempt 2 supersedes attempt 1 while r1 still owns the active certification claim.
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt1.id).update(
            state=HostedHarnessAttempt.State.PROVISIONING
        )
        HostedHarnessJob.no_workspace_objects.filter(id=r1.id).update(
            state=HostedHarnessJob.State.PROVISIONING
        )
        attempt2 = register_attempt(
            r1.id, endpoint_base_url="https://platform.example.com"
        ).attempt
        attempt1.refresh_from_db()
        assert attempt1.state == HostedHarnessAttempt.State.SUPERSEDED
        assert attempt2.attempt_number == 2

        gateway._delete_and_record(attempt1)

        row = _row(environment)
        assert row.state == HarnessAssembledBundle.State.PENDING
        assert row.certificate[assembly.CERTIFY_CLAIM_KEY]["job_id"] == str(r1.id)
        with pytest.raises(assembly.CertifyWaitRequired) as wait:
            assembly.prepare_launch(r2)
        assert wait.value.leader_job_id == str(r1.id)

    def test_stale_leader_mark_failed_does_not_wipe_new_leaders_active_claim(
        self, user, workspace, storage, settings
    ):
        environment, (r1, r2) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-stale-mark-failed", count=2
        )
        assert assembly.prepare_launch(r1).outcome == "miss"
        # Expire r1's lease so r2 takes over certification.
        row = _row(environment)
        cert = dict(row.certificate)
        cert[assembly.CERTIFY_CLAIM_KEY] = {
            **cert[assembly.CERTIFY_CLAIM_KEY],
            "expires_at": (timezone.now() - timedelta(seconds=5)).isoformat(),
        }
        HarnessAssembledBundle._base_manager.filter(id=row.id).update(certificate=cert)
        assert assembly.prepare_launch(r2).outcome == "miss"
        assert _row(environment).certificate[assembly.CERTIFY_CLAIM_KEY][
            "job_id"
        ] == str(r2.id)

        # Late exit-78 from stale r1 must not mark FAILED or wipe r2's active claim.
        assembly.mark_failed(r1, {"message": "stale leader exit 78"})
        row = _row(environment)
        assert row.state == HarnessAssembledBundle.State.PENDING
        assert row.error is None
        assert row.certificate[assembly.CERTIFY_CLAIM_KEY]["job_id"] == str(r2.id)

    def test_launch_renews_certify_claim_after_sandbox_create_and_before_return(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        _environment_job, (r1,) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-launch-renew", count=1
        )
        renewed: list[str] = []
        real_renew = assembly.renew_certify_claim

        def track_renew(job, *, attempt):
            renewed.append(str(job.id))
            return real_renew(job, attempt=attempt)

        monkeypatch.setattr(assembly, "renew_certify_claim", track_renew)
        _launch(gateway, r1)

        assert renewed == [str(r1.id), str(r1.id)]

    @staticmethod
    def _claim(environment):
        return (_row(environment).certificate or {}).get(assembly.CERTIFY_CLAIM_KEY)

    @staticmethod
    def _claimed_again(run):
        """The claim of another launch of the run, which has not registered yet."""
        current = HostedHarnessJob.no_workspace_objects.get(id=run.id)
        launch = assembly.CertifyLaunch.begin(current, uuid.uuid4())
        assembly._claim_certify(run.assembled_bundle_id, current, launch)
        return launch.claim

    def test_a_launch_claims_for_the_attempt_it_registers(
        self, user, workspace, storage, gateway, settings
    ):
        environment, (r1,) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-claims-for", count=1
        )

        attempt = _launch(gateway, r1)

        claim = self._claim(environment)
        assert claim["job_id"] == str(r1.id)
        assert claim["attempt_id"] == str(attempt.id)
        assert claim["attempt_number"] == attempt.attempt_number

    @pytest.mark.parametrize("claimed_again", [False, True])
    def test_a_launch_that_cannot_store_its_archive_releases_only_its_own_claim(
        self, user, workspace, storage, settings, monkeypatch, claimed_again
    ):
        environment, (r1,) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-unstored", count=1
        )
        later = []

        def unavailable(*_args):
            if claimed_again:
                later.append(self._claimed_again(r1))
            raise OSError("the storage is unavailable")

        monkeypatch.setattr(archives, "put_archive", unavailable)
        launch = assembly.CertifyLaunch.begin(r1, uuid.uuid4())

        with pytest.raises(OSError, match="the storage is unavailable"):
            assembly.prepare_launch(r1, launch)

        assert launch.claim is None
        assert self._claim(environment) == (later[0] if claimed_again else None)

    def test_a_claim_outlasts_the_creation_of_its_sandbox(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        """However long the provider may take: siblings wait for it and do not claim."""
        environment, (r1,) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-slow-create", count=1
        )
        client = gateway.client
        client.create_timeout_seconds = 2 * assembly.certify_claim_ttl_seconds()
        create = client.create
        until = []

        def deadline():
            limit = timedelta(seconds=client.create_timeout_seconds)
            return (timezone.now() + limit).isoformat()

        def created(*args, **kwargs):
            until.append((self._claim(environment)["expires_at"], deadline()))
            return create(*args, **kwargs)

        monkeypatch.setattr(client, "create", created)
        _launch(gateway, r1)

        [(expires_at, latest)] = until
        assert expires_at > latest
        # From there on it is renewed by the poll, for its usual lease.
        assert self._claim(environment)["expires_at"] < deadline()

    @pytest.mark.parametrize("claimed", ["as it starts", "created", "not created"])
    def test_a_launch_registers_nothing_once_another_one_claimed_its_bundle(
        self, user, workspace, storage, gateway, settings, monkeypatch, claimed
    ):
        """When it has no sandbox yet, with one, and when the provider made none."""
        environment, (r1,) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-claim-taken", count=1
        )
        client = gateway.client
        later = []

        def meanwhile(step):
            def run(*args, **kwargs):
                later.append(self._claimed_again(r1))
                return step(*args, **kwargs)

            return run

        def unavailable(*_args, **_kwargs):
            raise RuntimeError("the provider is unavailable")

        with monkeypatch.context() as patched:
            if claimed == "as it starts":
                step = gateway_module._authoring_archive_for
                patched.setattr(
                    gateway_module, "_authoring_archive_for", meanwhile(step)
                )
            else:
                create = client.create if claimed == "created" else unavailable
                patched.setattr(client, "create", meanwhile(create))
            with pytest.raises(LaunchOutdated) as refused:
                _launch(gateway, r1)

        assert refused.value.code == "launch_superseded"
        assert refused.value.retryable is True
        assert self._claim(environment) == later[-1]
        r1.refresh_from_db()
        assert r1.current_attempt_number == 0
        assert not r1.attempts.exists()
        assert (client.params is not None) is (claimed == "created")
        assert client.deleted is (claimed == "created")

        # A launch that begins now takes over in turn, and registers with its own claim.
        gateway.client = _Daytona()
        attempt = _launch(gateway, r1)
        assert self._claim(environment)["attempt_id"] == str(attempt.id)

    @pytest.mark.parametrize("claimed_again", [False, True])
    def test_a_launch_refused_ahead_of_its_sandbox_spares_the_one_after_it(
        self, user, workspace, storage, gateway, settings, monkeypatch, claimed_again
    ):
        """It releases its claim, then registers the attempt that failed. In between,
        another launch of the run can claim the bundle."""
        environment, (r1,) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-prelaunch", count=1
        )
        release = HostedHarnessGateway._release_launch_claim
        later = []

        def refuse(*_args, **_kwargs):
            raise HostedHarnessError(
                "bundle_cache_miss_egress", "too many egress domains", status_code=422
            )

        def released(job, launch):
            release(job, launch)
            if claimed_again and not later:
                later.append(self._claimed_again(r1))

        monkeypatch.setattr(gateway_module, "_with_certify_egress", refuse)
        monkeypatch.setattr(
            HostedHarnessGateway, "_release_launch_claim", staticmethod(released)
        )

        if claimed_again:
            with pytest.raises(LaunchOutdated) as refused:
                _launch(gateway, r1)
            assert refused.value.code == "launch_superseded"
        else:
            attempt = _launch(gateway, r1)
            assert attempt.terminal_failure["code"] == "bundle_cache_miss_egress"

        assert gateway.client.params is None
        assert self._claim(environment) == (later[0] if claimed_again else None)
        r1.refresh_from_db()
        assert (r1.state == HostedHarnessJob.State.FAILED) is not claimed_again
        assert r1.attempts.exists() is not claimed_again

    def test_a_launch_waits_for_the_run_that_took_its_bundle_over(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        """Its lease ran out while the provider made its sandbox. That is no failed
        launch of the run, which keeps neither the sandbox nor its browser slot."""
        environment, (r1, r2) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-lapsed", count=2
        )
        create = gateway.client.create
        taken, freed = [], []

        def create_slowly(*args, **kwargs):
            lapsed = {
                **self._claim(environment),
                "expires_at": timezone.now().isoformat(),
            }
            HarnessAssembledBundle._base_manager.filter(
                id=environment.assembled_bundle_id
            ).update(certificate={assembly.CERTIFY_CLAIM_KEY: lapsed})
            taken.append(self._claimed_again(r2))
            return create(*args, **kwargs)

        monkeypatch.setattr(gateway.client, "create", create_slowly)
        monkeypatch.setattr(
            gateway_module,
            "_release_remote_browser_semaphore_best_effort",
            lambda job: freed.append(job.id),
        )

        with pytest.raises(assembly.CertifyWaitRequired) as wait:
            _launch(gateway, r1)

        assert wait.value.leader_job_id == str(r2.id)
        assert self._claim(environment) == taken[0]
        assert gateway.client.deleted
        assert freed == [r1.id]
        assert not r1.attempts.exists()

    @pytest.mark.parametrize(
        ("meanwhile", "code", "attempts"),
        [
            ("stopping", None, ["sandbox-1"]),
            ("ended", "launch_stopped", []),
            ("launched again", "launch_superseded", ["sandbox-2"]),
            ("run again", "launch_cycle_superseded", ["sandbox-2"]),
        ],
    )
    def test_a_launch_stopped_as_it_registers_leaves_the_job_to_the_next_one(
        self,
        user,
        workspace,
        storage,
        gateway,
        settings,
        monkeypatch,
        meanwhile,
        code,
        attempts,
    ):
        """It registers its attempt only for the Stop it met to end. A job that moved on
        keeps the attempt and the claim of its next launch."""
        environment, (r1,) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-stopped", count=1
        )
        row = HostedHarnessJob.no_workspace_objects.filter(id=r1.id)
        later = []

        def stopped(*_args, **_kwargs):
            assert self._claim(environment)["job_id"] == str(r1.id)
            if meanwhile == "stopping":
                row.update(cancel_requested_at=timezone.now())
            elif meanwhile == "ended":
                row.update(state=HostedHarnessJob.State.CANCELED)
            else:
                if meanwhile == "run again":
                    job = row.get()
                    metadata = {**job.payload["metadata"], **next_run_cycle(job)}
                    row.update(payload={**job.payload, "metadata": metadata})
                later.append(self._claimed_again(r1))
                register_attempt(
                    r1.id,
                    endpoint_base_url="https://platform.example.com",
                    provider_ref="sandbox-2",
                    attempt_id=uuid.UUID(later[0]["attempt_id"]),
                )
            raise LaunchStopped()

        monkeypatch.setattr(gateway_module, "register_attempt", stopped)

        if code is None:
            _launch(gateway, r1)
        else:
            with pytest.raises(HostedHarnessError) as refused:
                _launch(gateway, r1)
            assert refused.value.code == code

        assert gateway.client.deleted
        assert self._claim(environment) == (later[0] if later else None)
        assert list(r1.attempts.values_list("provider_ref", flat=True)) == attempts
        superseded = HostedHarnessAttempt.State.SUPERSEDED
        assert not r1.attempts.filter(state=superseded).exists()

    @pytest.mark.parametrize("claimed_again", [False, True])
    @pytest.mark.parametrize("cut", ["cancelled", "cancelled later", "lease lost"])
    def test_a_launch_cut_short_releases_only_its_own_claim(
        self, user, workspace, storage, gateway, settings, claimed_again, cut
    ):
        """Cancelled ahead of registering its attempt or after, or left with no lease
        of its slot, while another launch of the run may have claimed the bundle."""
        environment, (r1,) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-cut-short", count=1
        )
        cancelled, lease_lost = threading.Event(), threading.Event()
        client = gateway.client
        later = []

        def cut_during(step):
            def run(*args, **kwargs):
                assert self._claim(environment)["job_id"] == str(r1.id)
                if claimed_again and not later:
                    later.append(self._claimed_again(r1))
                (lease_lost if cut == "lease lost" else cancelled).set()
                return step(*args, **kwargs)

            return run

        if cut == "cancelled later":
            client.sandbox.fs.upload_file = cut_during(client.sandbox.fs.upload_file)
        else:
            client.create = cut_during(client.create)

        ending = (
            HostedHarnessError
            if cut == "lease lost"
            else gateway_module._LaunchCancelled
        )
        with pytest.raises(ending):
            gateway.launch(
                r1,
                endpoint_base_url="https://platform.example.com",
                cancel_event=cancelled,
                abort_event=lease_lost,
            )

        assert client.deleted
        assert r1.attempts.exists() is (cut == "cancelled later")
        assert self._claim(environment) == (later[0] if claimed_again else None)

    def test_a_launch_handed_a_running_attempt_leaves_the_bundle_to_it(
        self, user, workspace, storage, gateway, settings, monkeypatch
    ):
        environment, (r1,) = self._uncertified_runs(
            user, workspace, storage, settings, "asm-sf-handed-back", count=1
        )
        running = []

        def already_launched(job_id, *, endpoint_base_url, **_kwargs):
            registered = register_attempt(job_id, endpoint_base_url=endpoint_base_url)
            running.append(registered.attempt)
            raise AlreadyLaunched(registered.attempt)

        monkeypatch.setattr(gateway_module, "register_attempt", already_launched)

        handed_back = _launch(gateway, r1)

        assert handed_back.id == running[0].id
        assert self._claim(environment) is None
        HostedHarnessGateway._sync_authoring_progress(handed_back, _fill_sandbox())
        assert _row(environment).state == HarnessAssembledBundle.State.READY
