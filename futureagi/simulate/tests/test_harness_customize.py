"""Customize a ready environment: a private copy built from the ready world with a change."""

# The retail and shopmate fixtures are imported, so test arguments name them again.
# ruff: noqa: F811

import json
import uuid
from pathlib import Path

import pytest

from accounts.models.organization import Organization
from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedHarnessJob,
)
from simulate.services import harness_releases
from simulate.services.harness_releases import (
    ANY_WORKSPACE,
    complete_customization,
    customization_launch_for,
    design_name,
    list_releases,
)
from simulate.tests.test_harness_release_fit import retail, shopmate  # noqa: F401

CUSTOMIZE = "/simulate/api/harness-releases/customize/"
CHANGE = "Refunds over $500 need a supervisor"


@pytest.fixture
def submit(auth_client, retail, monkeypatch):
    from simulate.temporal import client

    started = []
    monkeypatch.setattr(
        client,
        "start_hosted_harness_gateway_workflow",
        lambda job_id, *args: started.append(job_id),
    )
    # The gateway workflow of a paused copy has exited unless a test says otherwise.
    monkeypatch.setattr(
        client,
        "hosted_harness_gateway_workflow_running",
        lambda job_id: send.workflow_running(job_id),
    )

    def send(**changed):
        return auth_client.post(
            CUSTOMIZE,
            {
                "suite_id": str(retail.id),
                "name": "Retail copy",
                "change": CHANGE,
                "idempotency_key": f"copy-{uuid.uuid4()}",
                **changed,
            },
            format="json",
        )

    send.started = started
    send.workflow_running = lambda job_id: False
    return send


@pytest.mark.django_db
class TestCustomize:
    def test_a_copy_is_a_job_that_starts_from_the_ready_world(self, submit, retail):
        response = submit()

        assert response.status_code == 202, response.content
        job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])
        metadata = job.payload["metadata"]
        design = metadata["design"]
        assert design["requirements"] == CHANGE
        assert design["modality"] == "chat"
        assert design["name"].startswith("retail_copy_")
        assert design["template"]["environment"] == [
            {
                "digest": retail.environment.digest,
                "name": retail.environment.name,
                "object_key": retail.environment.object_key,
            }
        ]
        assert design["template"]["suite"]["digest"] == retail.digest
        source = metadata["customization"]["source"]
        assert source["suite_id"] == str(retail.id)
        assert source["environment_digest"] == retail.environment.digest
        assert metadata["customization"]["change"] == CHANGE

    def test_a_copy_needs_no_agent_and_stages_no_provider_credentials(
        self, submit, settings
    ):
        from simulate.models import AgentDefinition

        settings.HARNESS_VERSIONING_ENABLED = True
        agents = AgentDefinition.no_workspace_objects.count()

        response = submit()

        assert response.status_code == 202, response.content
        job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])
        # No customer agent: none is pinned, read or made for the copy.
        assert job.agent_version_id is None
        assert AgentDefinition.no_workspace_objects.count() == agents
        agent = job.payload["agent"]
        assert agent["connector"] == "hosted_agent"
        assert not agent.get("secret_refs")
        assert "credential_values" not in job.payload
        assert "agent_version_id" not in job.payload["metadata"]["customization"]

    def test_an_agent_is_not_accepted(self, submit, shopmate):
        response = submit(agent_version_id=str(shopmate.id))

        assert response.status_code == 400, response.content
        assert not submit.started

    def test_a_voice_world_makes_a_voice_copy(self, submit, retail):
        environment = retail.environment
        environment.manifest = {
            **(environment.manifest or {}),
            "metadata": {"catalogue": {"channel": "voice"}},
        }
        environment.save(update_fields=["manifest"])

        submit()

        job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])
        assert job.payload["metadata"]["design"]["modality"] == "voice"

    def test_a_copy_needs_a_change(self, submit):
        response = submit(change="   ")

        assert response.status_code == 400, response.content
        assert not submit.started

    def test_an_unknown_ready_environment_is_not_found(self, submit):
        response = submit(suite_id=str(uuid.uuid4()))

        assert response.status_code == 404, response.content

    def test_another_organizations_ready_environment_is_not_found(self, submit):
        other = Organization.objects.create(name="Elsewhere")
        environment = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=other,
            digest="sha256:" + "9" * 64,
            name="secret",
            object_key="releases/secret",
            manifest={},
            tools=[],
            policy={},
        )
        suite = HarnessSuiteRelease.no_workspace_objects.create(
            organization=other,
            digest="sha256:" + "8" * 64,
            name="secret_base",
            environment=environment,
            object_key="releases/secret_base",
            manifest={"scenarios": []},
            personas=[],
        )

        response = submit(suite_id=str(suite.id))

        assert response.status_code == 404, response.content
        assert not submit.started


def test_a_copys_name_is_a_release_slug():
    assert design_name("Banking · copy", "banking", "k1").startswith("banking_copy_")
    assert design_name("  ", "banking", "k1").startswith("banking_copy_")
    assert design_name("9 lives", "banking", "k1").startswith("banking_copy_")
    assert design_name("Banking copy", "banking", "k1") != design_name(
        "Banking copy", "banking", "k2"
    )


@pytest.mark.django_db
def test_the_copy_is_designed_from_the_staged_ready_world(
    submit,
    retail,
    monkeypatch,
):
    monkeypatch.setattr(harness_releases, "_download", lambda key: b"archive")
    submit()
    job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])

    launch = customization_launch_for(job)

    assert launch.command == (
        "python -m fi.alk.harness.design hosted --job /work/job.json "
        "--releases /work/releases --workspace /work/authoring"
    )
    assert [path for path, _ in launch.uploads] == [
        f"/work/release-{retail.environment.digest.removeprefix('sha256:')}.tar.gz",
        "/work/release-suite.tar.gz",
    ]
    assert "/work/releases/suite" in launch.prepare_command


@pytest.mark.django_db
def test_the_copys_design_job_names_its_attempt(submit, monkeypatch):
    """agent-learning-kit's design control process requires `metadata.design.attempt_id`; a
    copy's job.json carries the attempt it was launched for, as a design's does."""
    from simulate.services import hosted_harness_gateway
    from simulate.services.harness_capacity import SandboxCapacity
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway
    from simulate.tests.test_hosted_harness_gateway import _Daytona

    monkeypatch.setattr(harness_releases, "_download", lambda key: b"archive")
    monkeypatch.setattr(
        "simulate.services.harness_capacity.configured_capacity",
        lambda *args, **kwargs: SandboxCapacity("selected", 6, 12288, 20, 1),
    )
    monkeypatch.setattr(hosted_harness_gateway, "_platform_simulator_material", dict)
    submit()
    job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64

    attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    dispatched = json.loads(gateway.client.sandbox.fs.uploads["/work/job.json"])
    design = dispatched["metadata"]["design"]
    assert design["attempt_id"] == str(attempt.id)
    assert design["template"] == job.payload["metadata"]["design"]["template"]
    # The stored job keeps no attempt: each launch names its own.
    job.refresh_from_db()
    assert "attempt_id" not in job.payload["metadata"]["design"]


def _result(directory: Path, document: dict) -> Path:
    (directory / "result.json").write_text(json.dumps(document))
    return directory


ATTEMPT = "attempt-1"


def _sealed(
    output: Path,
    *,
    derived_from: str | None,
    template_suite: str | None,
    attempt_id=ATTEMPT,
) -> Path:
    """Attempt `attempt_id`'s completed design output: the copy's environment and suite
    manifests, each sealed with its digest, naming the source they were made from."""
    from simulate.services.harness_releases import _release_digest

    for name, manifest in (
        (
            "environment/release.json",
            {"name": "copy", "provenance": {"derived_from": derived_from}},
        ),
        (
            "suite/suite.json",
            {"name": "copy_base", "metadata": {"template_suite": template_suite}},
        ),
    ):
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        manifest = {**manifest, "files": []}
        path.write_text(json.dumps({**manifest, "digest": _release_digest(manifest)}))
    return _result(output, {"status": "completed", "attempt_id": str(attempt_id)})


@pytest.mark.django_db
class TestSettleCustomization:
    @pytest.fixture
    def job(self, submit):
        submit()
        return HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])

    def test_a_sealed_copy_is_registered_as_the_organizations_own(
        self,
        job,
        retail,
        tmp_path,
        monkeypatch,
        organization,
    ):
        registered = {}

        def register(
            environment_dir,
            suite_dir,
            *,
            organization,
            workspace=None,
            expected_design=None,
        ):
            environment = HarnessEnvironmentRelease.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                digest="sha256:" + "c" * 64,
                name=job.payload["metadata"]["design"]["name"],
                object_key="releases/copy",
                manifest={
                    "provenance": {
                        "derived_from": f"release:{retail.environment.digest}"
                    }
                },
                tools=retail.environment.tools,
                policy={},
            )
            suite = HarnessSuiteRelease.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                digest="sha256:" + "d" * 64,
                name=f"{environment.name}_base",
                environment=environment,
                object_key="releases/copy_base",
                manifest={"scenarios": [{"key": "a", "origin": "base"}]},
                personas=[],
            )
            registered.update(environment=environment, suite=suite)
            return environment, suite

        monkeypatch.setattr(harness_releases, "register_release", register)
        output = _sealed(
            tmp_path,
            derived_from=f"release:{retail.environment.digest}",
            template_suite=retail.digest,
        )

        settled = complete_customization(job, output, ATTEMPT)

        assert settled.state == HostedHarnessJob.State.COMPLETED
        result = settled.payload["metadata"]["customization_result"]
        assert result["environment_release_id"] == str(registered["environment"].id)
        assert result["suite_release_id"] == str(registered["suite"].id)
        assert result["scenario_count"] == 1
        # The copy stays in the workspace it was made in.
        assert registered["suite"].workspace_id == job.workspace_id
        copy = next(
            entry
            for entry in list_releases(organization, ANY_WORKSPACE)
            if entry["id"] == str(registered["environment"].id)
        )
        assert copy["system"] is False
        assert copy["derived_from"]["digest"] == retail.environment.digest
        original = next(
            entry
            for entry in list_releases(organization, ANY_WORKSPACE)
            if entry["id"] == str(retail.environment.id)
        )
        assert original["derived_from"] is None

    @pytest.mark.parametrize(
        "lineage",
        [
            {"derived_from": "release:sha256:" + "0" * 64},
            {"derived_from": None},
            {"template_suite": "sha256:" + "0" * 64},
            {"template_suite": None},
        ],
        ids=[
            "another-environment",
            "no-environment-source",
            "another-suite",
            "no-suite-source",
        ],
    )
    def test_a_copy_that_names_another_source_is_refused_before_it_is_stored(
        self, job, retail, tmp_path, monkeypatch, lineage
    ):
        stored = []
        monkeypatch.setattr(
            harness_releases, "_upload", lambda *args: stored.append(args)
        )
        output = _sealed(
            tmp_path,
            **{
                "derived_from": f"release:{retail.environment.digest}",
                "template_suite": retail.digest,
                **lineage,
            },
        )
        releases = HarnessEnvironmentRelease.no_workspace_objects.count()

        settled = complete_customization(job, output, ATTEMPT)

        assert settled.state == HostedHarnessJob.State.FAILED
        assert settled.failure["code"] == "customization_lineage_invalid"
        # Refused before register_release: nothing uploaded, no release rows.
        assert stored == []
        assert HarnessEnvironmentRelease.no_workspace_objects.count() == releases

    def test_another_attempts_sealed_copy_is_not_registered(
        self, job, retail, tmp_path, monkeypatch
    ):
        registered = []
        monkeypatch.setattr(
            harness_releases,
            "register_release",
            lambda *args, **kwargs: registered.append(args),
        )
        output = _sealed(
            tmp_path,
            derived_from=f"release:{retail.environment.digest}",
            template_suite=retail.digest,
            attempt_id="attempt-0",
        )

        settled = complete_customization(job, output, ATTEMPT)

        assert settled.state == HostedHarnessJob.State.FAILED
        assert settled.failure["code"] == "design_attempt_mismatch"
        assert registered == []

    def test_a_design_that_stopped_fails_with_its_reason(self, job, tmp_path):
        output = _result(
            tmp_path,
            {
                "status": "failed",
                "failure": {"code": "design_stopped", "message": "no such records"},
            },
        )

        settled = complete_customization(job, output, ATTEMPT)

        assert settled.state == HostedHarnessJob.State.FAILED
        assert settled.failure["code"] == "design_stopped"
        assert settled.failure["message"] == "no such records"

    def test_no_output_fails_and_a_settled_copy_keeps_its_outcome(self, job):
        settled = complete_customization(job, None)

        assert settled.state == HostedHarnessJob.State.FAILED
        assert settled.failure["code"] == "design_result_missing"
        again = complete_customization(settled, None)
        assert again.terminal_at == settled.terminal_at

    def test_the_sandbox_ending_keeps_a_settled_copys_outcome(self, job, settings):
        from simulate.services.hosted_harness import record_cleanup, register_attempt

        settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example"
        attempt = register_attempt(
            job.id, endpoint_base_url="https://platform.example"
        ).attempt
        settled = complete_customization(job, None)
        attempt.provider_ref = "sbx-copy"
        attempt.terminal_stage = "completed"
        attempt.terminal_event_received = True
        attempt.save(
            update_fields=[
                "provider_ref",
                "terminal_stage",
                "terminal_event_received",
                "updated_at",
            ]
        )

        ended = record_cleanup(
            attempt.id, provider_ref="sbx-copy", verified_absent=True
        )

        # Settled from its design output, the copy is not judged as a build's snapshot.
        assert ended.state == settled.state
        assert ended.failure["code"] == "design_result_missing"


# --- the gateway: asking the builder, and settling from the sandbox ------------------------------


@pytest.mark.django_db
def test_the_builder_is_asked_for_the_change(submit, monkeypatch):
    from simulate.services import hosted_harness_gateway
    from simulate.tasks import hosted_harness_conversation as runtime

    monkeypatch.setattr(runtime, "schedule_conversation_runtime", lambda *a: None)
    submit()
    job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])

    hosted_harness_gateway._ask_harness_to_customize(
        job, attempt=type("Attempt", (), {"id": "a1"})(), endpoint_base_url="https://x"
    )

    message = job.conversation.messages.get()
    assert message.content.startswith(
        "Make a private copy of the ready environment retail, with this change: "
        + CHANGE
    )


@pytest.mark.django_db
def test_the_gateway_settles_a_copy_from_its_design_output(submit):
    from types import SimpleNamespace

    from simulate.tests.test_harness_compositions import (
        _attempted,
        _gateway,
        _Gone,
        _targz,
    )

    submit()
    job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])
    attempt = _attempted(job)
    packed = []
    stopped = json.dumps(
        {"status": "failed", "failure": {"code": "design_stopped", "message": "no"}}
    ).encode()

    class Files:
        def download_file_stream(self, path, timeout):
            packed.append(path)
            yield _targz({"result.json": stopped})

    sandbox = SimpleNamespace(
        fs=Files(),
        process=SimpleNamespace(
            exec=lambda command, **kwargs: SimpleNamespace(exit_code=0, result=command)
        ),
    )
    # The sandbox is read once; it is gone by the time cleanup checks for it.
    found = iter([sandbox])
    client = _Gone()
    client.get = lambda *args, **kwargs: next(found, None) or _Gone().get()

    settled = _gateway(client)._finish_customization(attempt)

    assert packed == ["/tmp/design.tar.gz"]
    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure["code"] == "design_stopped"


@pytest.mark.django_db
def test_a_customize_copy_launches_and_finishes_as_a_copy_not_a_design(
    submit, monkeypatch
):
    from simulate.services.harness_designs import design_launch_for, design_of
    from simulate.tests.test_harness_compositions import _attempted, _gateway

    monkeypatch.setattr(harness_releases, "_download", lambda key: b"archive")
    submit()
    job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])
    # The copy carries its template under `design` too; it is still no design.
    assert {"customization", "design"} <= set(job.payload["metadata"])
    assert design_of(job) is None
    assert design_launch_for(job) is None
    assert customization_launch_for(job) is not None

    gateway = _gateway()
    finished = []
    monkeypatch.setattr(gateway, "inspect", lambda attempt: {"exit_code": 0})
    monkeypatch.setattr(
        gateway, "_finish_design", lambda attempt: finished.append("design")
    )
    monkeypatch.setattr(
        gateway, "_finish_customization", lambda attempt: finished.append("copy")
    )
    gateway.reconcile_completed(_attempted(job))

    assert finished == ["copy"]


# --- a design that paused on a question: parked, then continued ------------------------------------

WAITING = json.dumps(
    {
        "status": "failed",
        "failure": {
            "code": "design_waiting",
            "message": "the design is waiting for an answer; continue it to resume",
        },
    }
).encode()


def _sandbox(files_by_path):
    """A sandbox whose packed archives are `files_by_path`, read once, then gone."""
    from types import SimpleNamespace

    from simulate.tests.test_harness_compositions import _Gone

    class Files:
        def download_file_stream(self, path, timeout):
            yield files_by_path[path]

    sandbox = SimpleNamespace(
        fs=Files(),
        process=SimpleNamespace(
            exec=lambda command, **kwargs: SimpleNamespace(exit_code=0, result="")
        ),
    )
    client = _Gone()
    found = iter([sandbox])
    client.get = lambda *args, **kwargs: next(found, None) or _Gone().get()
    return client


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@pytest.fixture
def store(monkeypatch):
    """The object store: release archives and stored checkpoints."""
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(harness_releases, "_upload", stored.__setitem__)
    monkeypatch.setattr(
        harness_releases, "_download", lambda key: stored.get(key, b"archive")
    )
    monkeypatch.setattr(harness_releases, "_remove", lambda key: stored.pop(key))
    return stored


@pytest.mark.django_db
def test_a_parked_copy_continues_and_seals(
    submit, retail, store, auth_client, monkeypatch, tmp_path, organization
):
    from simulate.services import hosted_harness_gateway
    from simulate.services.harness_releases import DESIGN_CHECKPOINT_PATH
    from simulate.tasks import hosted_harness_conversation as runtime
    from simulate.tests.test_harness_compositions import _attempted, _gateway, _targz

    scheduled = []
    monkeypatch.setattr(
        runtime, "schedule_conversation_runtime", lambda *a: scheduled.append(a)
    )
    submit()
    job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])
    hosted_harness_gateway._ask_harness_to_customize(
        job, attempt=type("Attempt", (), {"id": "a1"})(), endpoint_base_url="https://x"
    )
    asked = job.conversation.messages.count()

    # 1. Nobody answered the builder's question: the design parks with its workspace.
    checkpoint = _targz(
        {
            "design.json": b'{"name": "retail_copy"}',
            ".futureagi-pending-question.json": b'{"question": "Who approves?"}',
        }
    )
    parked = _gateway(
        _sandbox(
            {
                "/tmp/design.tar.gz": _targz({"result.json": WAITING}),
                "/tmp/design-checkpoint.tar.gz": checkpoint,
            }
        )
    )._finish_customization(_attempted(job))

    assert parked.state == HostedHarnessJob.State.PARKED
    assert parked.failure is None and parked.terminal_at is None
    kept = parked.payload["metadata"]["customization_parked"]
    assert store[kept["object_key"]] == checkpoint
    # The sandbox's end was recorded and left the copy parked.
    parked.refresh_from_db()
    assert parked.state == HostedHarnessJob.State.PARKED

    # 2. Continue queues it again, to resume from that workspace.
    response = auth_client.post(f"{CUSTOMIZE}{job.id}/continue/", {}, format="json")

    assert response.status_code == 202, response.content
    assert submit.started == [job.id, job.id] or submit.started == [
        str(job.id),
        str(job.id),
    ]
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.QUEUED
    assert job.payload["metadata"]["design"]["resume_from"] == str(job.id)

    # 3. The next sandbox gets the workspace back before the design opens.
    launch = customization_launch_for(job)
    assert launch.uploads[0] == (DESIGN_CHECKPOINT_PATH, checkpoint)
    assert launch.prepare_command.startswith(
        f"mkdir -p /work/authoring && tar -xzf {DESIGN_CHECKPOINT_PATH} -C /work/authoring"
    )

    # 4. The builder isn't sent the change again: it asks its open question again itself.
    hosted_harness_gateway._ask_harness_to_customize(
        job, attempt=type("Attempt", (), {"id": "a2"})(), endpoint_base_url="https://x"
    )
    assert job.conversation.messages.count() == asked
    assert len(scheduled) == 2

    # 5. Answered and approved in the chat, the design seals the copy.
    def register(
        environment_dir,
        suite_dir,
        *,
        organization,
        workspace=None,
        expected_design=None,
    ):
        environment = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=organization,
            digest="sha256:" + "c" * 64,
            name="retail_copy",
            object_key="releases/copy",
            manifest={
                "provenance": {"derived_from": f"release:{retail.environment.digest}"}
            },
            tools=[],
            policy={},
        )
        suite = HarnessSuiteRelease.no_workspace_objects.create(
            organization=organization,
            digest="sha256:" + "d" * 64,
            name="retail_copy_base",
            environment=environment,
            object_key="releases/copy_base",
            manifest={"scenarios": [{"key": "a"}, {"key": "b"}]},
            personas=[],
        )
        return environment, suite

    monkeypatch.setattr(harness_releases, "register_release", register)
    attempt = _attempted(job)
    sealed = _tree(
        _sealed(
            tmp_path,
            derived_from=f"release:{retail.environment.digest}",
            template_suite=retail.digest,
            attempt_id=attempt.id,
        )
    )
    settled = _gateway(
        _sandbox({"/tmp/design.tar.gz": _targz(sealed)})
    )._finish_customization(attempt)

    assert settled.state == HostedHarnessJob.State.COMPLETED
    assert settled.payload["metadata"]["customization_result"]["scenario_count"] == 2
    assert settled.current_attempt_number == 2
    assert harness_releases.parked_checkpoint(settled) is None
    assert kept["object_key"] not in store


@pytest.mark.django_db
class TestParkedCopy:
    @pytest.fixture
    def parked(self, submit, store):
        submit()
        job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])
        return harness_releases.park_customization(job, _checkpoint())

    def test_continuing_again_is_idempotent(self, parked, auth_client, submit):
        first = auth_client.post(f"{CUSTOMIZE}{parked.id}/continue/", {}, format="json")
        queued = HostedHarnessJob.no_workspace_objects.get(id=parked.id)
        again = auth_client.post(f"{CUSTOMIZE}{parked.id}/continue/", {}, format="json")

        assert first.status_code == 202, first.content
        # Already continuing: the copy is left as it is, and only its start is asked again.
        assert again.status_code == 202, again.content
        job = HostedHarnessJob.no_workspace_objects.get(id=parked.id)
        assert job.state == HostedHarnessJob.State.QUEUED
        assert job.payload == queued.payload
        assert job.current_attempt_number == queued.current_attempt_number
        assert [str(started) for started in submit.started] == [str(parked.id)] * 3

    def test_continue_waits_for_the_paused_workflow_to_exit(
        self, parked, auth_client, submit
    ):
        submit.workflow_running = lambda job_id: job_id == str(parked.id)

        early = auth_client.post(f"{CUSTOMIZE}{parked.id}/continue/", {}, format="json")

        assert early.status_code == 409, early.content
        assert early.json()["error"] == "customization_still_stopping"
        assert early.json()["retryable"] is True
        job = HostedHarnessJob.no_workspace_objects.get(id=parked.id)
        assert job.state == HostedHarnessJob.State.PARKED
        assert harness_releases.parked_checkpoint(job) is not None
        assert len(submit.started) == 1

        submit.workflow_running = lambda job_id: False
        later = auth_client.post(f"{CUSTOMIZE}{parked.id}/continue/", {}, format="json")

        assert later.status_code == 202, later.content
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.QUEUED
        assert [str(started) for started in submit.started] == [str(parked.id)] * 2

    def test_continue_without_the_scheduler_leaves_the_copy_parked(
        self, parked, auth_client, submit
    ):
        def unavailable(job_id):
            raise RuntimeError("temporal down")

        submit.workflow_running = unavailable

        response = auth_client.post(
            f"{CUSTOMIZE}{parked.id}/continue/", {}, format="json"
        )

        assert response.status_code == 503, response.content
        assert response.json()["error"] == "scheduler_unavailable"
        job = HostedHarnessJob.no_workspace_objects.get(id=parked.id)
        assert job.state == HostedHarnessJob.State.PARKED
        assert len(submit.started) == 1

    def test_a_copy_left_queued_starts_on_the_next_continue(
        self, parked, auth_client, submit
    ):
        # An earlier Continue queued the copy, but its start attached to the exiting workflow.
        harness_releases.continue_customization(parked)
        assert len(submit.started) == 1
        # The paused workflow is still exiting: the queued copy is not refused, only started.
        submit.workflow_running = lambda job_id: True

        response = auth_client.post(
            f"{CUSTOMIZE}{parked.id}/continue/", {}, format="json"
        )

        assert response.status_code == 202, response.content
        assert [str(started) for started in submit.started] == [str(parked.id)] * 2
        job = HostedHarnessJob.no_workspace_objects.get(id=parked.id)
        assert job.state == HostedHarnessJob.State.QUEUED

    def test_an_ended_copy_cant_continue(self, parked, auth_client):
        parked.state = HostedHarnessJob.State.FAILED
        parked.save(update_fields=["state"])

        response = auth_client.post(
            f"{CUSTOMIZE}{parked.id}/continue/", {}, format="json"
        )

        assert response.status_code == 409, response.content

    def test_an_unknown_copy_is_not_found(self, auth_client):
        response = auth_client.post(
            f"{CUSTOMIZE}{uuid.uuid4()}/continue/", {}, format="json"
        )

        assert response.status_code == 404, response.content

    def test_cancelling_a_parked_copy_ends_it(self, parked, store):
        from simulate.services.hosted_harness import request_cancellation

        kept = harness_releases.parked_checkpoint(parked)
        assert kept is not None
        assert kept["object_key"] in store

        canceled = request_cancellation(parked, "user_canceled")

        assert canceled.state == HostedHarnessJob.State.CANCELED
        assert canceled.terminal_at is not None
        assert harness_releases.parked_checkpoint(canceled) is None
        assert kept["object_key"] not in store

    @pytest.mark.parametrize("end", ["cancel", "fail"])
    def test_ending_a_copy_removes_only_its_own_workspace(self, parked, store, end):
        from simulate.services.hosted_harness import request_cancellation

        others = [
            f"harness-authoring/{parked.organization_id}/{parked.id}/b.tar.gz",
            f"harness-customizations/{parked.organization_id}/{uuid.uuid4()}/b.tar.gz",
            f"harness-customizations/{uuid.uuid4()}/{parked.id}/b.tar.gz",
        ]
        for key in others:
            store[key] = b"kept"
            payload = dict(parked.payload)
            payload["metadata"] = {
                **payload["metadata"],
                "customization_parked": {"object_key": key},
            }
            HostedHarnessJob.no_workspace_objects.filter(id=parked.id).update(
                payload=payload, state=HostedHarnessJob.State.PARKED
            )
            parked.refresh_from_db()

            if end == "cancel":
                ended = request_cancellation(parked, "user_canceled")
                assert ended.state == HostedHarnessJob.State.CANCELED
            else:
                HostedHarnessJob.no_workspace_objects.filter(id=parked.id).update(
                    state=HostedHarnessJob.State.RUNNING
                )
                ended = harness_releases.fail_customization(parked, "x", "failed")
                assert ended.state == HostedHarnessJob.State.FAILED

            assert store[key] == b"kept"
            assert "customization_parked" not in ended.payload["metadata"]

    def test_continuing_and_reparking_with_new_workspace_removes_old_checkpoint(
        self, parked, store, auth_client
    ):
        from simulate.tests.test_harness_compositions import _targz

        first = harness_releases.parked_checkpoint(parked)
        assert first is not None
        first_key = first["object_key"]
        assert first_key in store

        resumed = auth_client.post(
            f"{CUSTOMIZE}{parked.id}/continue/", {}, format="json"
        )
        assert resumed.status_code == 202, resumed.content

        second_archive = _targz({"design.json": b'{"step": 2}'})
        reparked = harness_releases.park_customization(parked, second_archive)
        second = harness_releases.parked_checkpoint(reparked)
        assert second is not None
        second_key = second["object_key"]
        assert second_key != first_key
        assert first_key not in store
        assert store[second_key] == second_archive

    def test_settling_a_resumed_copy_with_failure_removes_its_checkpoint(
        self, parked, store, auth_client
    ):
        first = harness_releases.parked_checkpoint(parked)
        assert first is not None
        first_key = first["object_key"]
        assert first_key in store

        resumed = auth_client.post(
            f"{CUSTOMIZE}{parked.id}/continue/", {}, format="json"
        )
        assert resumed.status_code == 202, resumed.content

        settled = harness_releases.fail_customization(parked, "design_failed", "failed")
        assert settled.state == HostedHarnessJob.State.FAILED
        assert harness_releases.parked_checkpoint(settled) is None
        assert first_key not in store

    def test_a_parked_copy_keeps_waiting(self, parked):
        from simulate.services.harness_environment import (
            STATUS_AWAITING_APPROVAL,
            status_for,
        )
        from simulate.services.hosted_harness_conversation import (
            _TERMINAL_JOB_STATES,
        )

        # Its sandbox ending no longer changes it, and its chat waits for Continue.
        assert complete_customization(parked, None).state == (
            HostedHarnessJob.State.PARKED
        )
        assert status_for(parked) == STATUS_AWAITING_APPROVAL
        assert parked.state in _TERMINAL_JOB_STATES

    def test_parked_copy_reports_can_continue_and_refuses_conversation_messages(
        self, parked, auth_client
    ):
        from simulate.models import HostedHarnessConversationMessage
        from simulate.services.harness_provider import serialize_job

        serialized = serialize_job(parked)
        assert serialized["job"]["metadata"]["customization_can_continue"] is True
        assert harness_releases.continuable_customization(parked) is True

        before_msgs = HostedHarnessConversationMessage.no_workspace_objects.filter(
            conversation__job=parked
        ).count()
        response = auth_client.post(
            f"/simulate/api/harness-jobs/{parked.id}/conversation/messages/",
            {
                "content": "Approve the design proposal and proceed.",
                "client_request_id": "parked-copy-msg-1",
            },
            format="json",
        )
        assert response.status_code == 409, response.content
        body = response.json()
        assert body["code"] == "conversation_closed"
        assert "continue" in body["message"].lower()
        assert (
            HostedHarnessConversationMessage.no_workspace_objects.filter(
                conversation__job=parked
            ).count()
            == before_msgs
        )

    def test_ended_copy_reports_cannot_continue_and_refuses_conversation_messages(
        self, parked, auth_client
    ):
        from simulate.services.harness_provider import serialize_job

        parked.state = HostedHarnessJob.State.COMPLETED
        parked.save(update_fields=["state"])
        serialized = serialize_job(parked)
        assert serialized["job"]["metadata"]["customization_can_continue"] is False

        response = auth_client.post(
            f"/simulate/api/harness-jobs/{parked.id}/conversation/messages/",
            {
                "content": "Change one more rule.",
                "client_request_id": "ended-copy-msg-1",
            },
            format="json",
        )
        assert response.status_code == 409, response.content
        body = response.json()
        assert body["code"] == "conversation_closed"
        assert "start a new one" in body["message"].lower()

        # Timed-out recoverable customization (FAILED + design_unfinished + saved workspace)
        # is also refused with 409 conversation_closed pointing the caller to continue.
        from simulate.models import HostedHarnessConversation

        HostedHarnessConversation.no_workspace_objects.update_or_create(
            job=parked,
            defaults={
                "organization": parked.organization,
                "latest_workspace_object_key": "workspaces/recoverable.tar.gz",
            },
        )
        parked.state = HostedHarnessJob.State.FAILED
        parked.failure = {"code": "design_unfinished", "message": "timed out"}
        parked.save(update_fields=["state", "failure"])
        assert (
            serialize_job(parked)["job"]["metadata"]["customization_can_continue"]
            is True
        )
        recoverable_response = auth_client.post(
            f"/simulate/api/harness-jobs/{parked.id}/conversation/messages/",
            {
                "content": "Resume timed-out copy.",
                "client_request_id": "recoverable-copy-msg-1",
            },
            format="json",
        )
        assert recoverable_response.status_code == 409, recoverable_response.content
        rec_body = recoverable_response.json()
        assert rec_body["code"] == "conversation_closed"
        assert "continue" in rec_body["message"].lower()


@pytest.mark.django_db
class TestPausedSandbox:
    """A copy paused in a sandbox: Continue waits for that sandbox to be gone."""

    @pytest.fixture
    def paused(self, submit, store):
        from simulate.tests.test_harness_compositions import _attempted

        submit()
        job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])
        attempt = _attempted(job)
        return harness_releases.park_customization(job, _checkpoint()), attempt

    def test_continue_waits_until_the_paused_sandbox_is_gone(
        self, paused, auth_client, submit
    ):
        from django.utils import timezone

        job, attempt = paused

        early = auth_client.post(f"{CUSTOMIZE}{job.id}/continue/", {}, format="json")

        assert early.status_code == 409, early.content
        assert early.json()["error"] == "customization_still_stopping"
        assert early.json()["retryable"] is True
        assert early.json()["message"] == (
            "This copy is still stopping. Try again in a moment."
        )
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.PARKED
        assert harness_releases.parked_checkpoint(job) is not None
        assert len(submit.started) == 1

        attempt.cleanup_verified_at = timezone.now()
        attempt.save(update_fields=["cleanup_verified_at"])
        later = auth_client.post(f"{CUSTOMIZE}{job.id}/continue/", {}, format="json")

        assert later.status_code == 202, later.content
        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.QUEUED
        assert len(submit.started) == 2

    def test_a_resumed_copy_has_its_own_retry_budget(self, paused, auth_client):
        from django.utils import timezone

        from simulate.tests.test_harness_compositions import _attempted, _gateway

        job, attempt = paused
        attempt.cleanup_verified_at = timezone.now()
        attempt.save(update_fields=["cleanup_verified_at"])

        response = auth_client.post(f"{CUSTOMIZE}{job.id}/continue/", {}, format="json")

        assert response.status_code == 202, response.content
        job.refresh_from_db()
        assert job.payload["metadata"]["attempt_cycle_start"] == 2
        assert job.credentials_revoked_through == attempt.attempt_number == 1
        resumed = _attempted(job)
        assert resumed.attempt_number == 2
        unchanged, continued = harness_releases.continue_customization(job)
        assert not continued
        unchanged.refresh_from_db()
        assert unchanged.credentials_revoked_through == 1
        # Its first infrastructure failure is retried, as a new copy's would be.
        assert _gateway()._should_retry(resumed, "infrastructure")


@pytest.mark.django_db
def test_a_paused_design_too_large_to_keep_fails_the_copy(submit, store):
    from types import SimpleNamespace

    from simulate.services.hosted_harness_gateway import _ADAPTATION_TOO_LARGE_EXIT
    from simulate.tests.test_harness_compositions import (
        _attempted,
        _gateway,
        _Gone,
        _targz,
    )

    submit()
    job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])
    attempt = _attempted(job)

    def run(command, **kwargs):
        too_large = "design-checkpoint" in command
        return SimpleNamespace(
            exit_code=_ADAPTATION_TOO_LARGE_EXIT if too_large else 0, result=""
        )

    class Files:
        def download_file_stream(self, path, timeout):
            yield _targz({"result.json": WAITING})

    sandbox = SimpleNamespace(fs=Files(), process=SimpleNamespace(exec=run))
    client = _Gone()
    found = iter([sandbox])
    client.get = lambda *args, **kwargs: next(found, None) or _Gone().get()

    settled = _gateway(client)._finish_customization(attempt)

    # Ended for good: packing it again would find it as large.
    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure["code"] == "design_checkpoint_too_large"
    assert harness_releases.parked_checkpoint(settled) is None
    assert store == {}
    attempt.refresh_from_db()
    assert attempt.terminal_stage == HostedHarnessJob.State.FAILED


# Archives are read up to this many bytes in the tests below.
_READ_LIMIT = 64 * 1024


def _streamed_past_the_limit(submit, monkeypatch, bodies):
    """Reconcile a copy whose sandbox exited 0 and streams `bodies` by path, and any
    other archive past the read limit: the settled copy, its attempt, each path read,
    and the provider's lifecycle."""
    from simulate.services import hosted_harness_gateway
    from simulate.tests.test_harness_compositions import _attempted
    from simulate.tests.test_hosted_harness_gateway import _Daytona, _exited_gateway

    monkeypatch.setattr(hosted_harness_gateway, "_ADAPTATION_MAX_BYTES", _READ_LIMIT)
    submit()
    job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])
    attempt = _attempted(job)
    client = _Daytona()
    streamed = []

    def download_file_stream(path, timeout=None):
        streamed.append(path)
        # Any other archive is larger than the size checked when it was packed.
        yield bodies.get(path, b"\0" * (_READ_LIMIT + 1))

    client.sandbox.fs.download_file_stream = download_file_stream
    settled = _exited_gateway(client, monkeypatch).reconcile_completed(attempt)
    attempt.refresh_from_db()
    return settled, attempt, streamed, client.lifecycle


@pytest.mark.django_db
def test_a_copy_whose_output_streams_past_the_limit_fails_and_its_sandbox_is_deleted(
    submit, store, monkeypatch
):
    settled, attempt, streamed, lifecycle = _streamed_past_the_limit(
        submit, monkeypatch, {}
    )

    assert streamed == ["/tmp/design.tar.gz"]
    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure["code"] == "design_result_missing"
    assert store == {}
    assert attempt.terminal_stage == HostedHarnessJob.State.FAILED
    assert attempt.cleanup_verified_at is not None
    assert lifecycle == ["delete"]


@pytest.mark.django_db
def test_a_paused_design_streaming_past_the_limit_fails_the_copy(
    submit, store, monkeypatch
):
    from simulate.tests.test_harness_compositions import _targz

    settled, attempt, streamed, lifecycle = _streamed_past_the_limit(
        submit, monkeypatch, {"/tmp/design.tar.gz": _targz({"result.json": WAITING})}
    )

    # Paused, but its workspace can't be kept: the copy ends for good.
    assert streamed == ["/tmp/design.tar.gz", "/tmp/design-checkpoint.tar.gz"]
    assert settled.state == HostedHarnessJob.State.FAILED
    assert settled.failure["code"] == "design_checkpoint_too_large"
    assert harness_releases.parked_checkpoint(settled) is None
    assert store == {}
    assert attempt.terminal_stage == HostedHarnessJob.State.FAILED
    assert attempt.cleanup_verified_at is not None
    assert lifecycle == ["delete"]


@pytest.mark.django_db
class TestParkingRace:
    @pytest.fixture
    def job(self, submit, store):
        submit()
        return HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])

    def test_a_copy_cancelled_while_its_pause_uploads_keeps_nothing(
        self, job, store, monkeypatch
    ):
        from django.utils import timezone

        def upload(key, body):
            store[key] = body
            # Cancelled while the workspace was uploading.
            HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
                cancel_requested_at=timezone.now()
            )

        monkeypatch.setattr(harness_releases, "_upload", upload)

        ended = harness_releases.park_customization(job, _checkpoint())

        assert ended.state == HostedHarnessJob.State.CANCELED
        assert store == {}

    def test_a_copy_cancelled_before_parking_uploads_nothing(self, job, store):
        from django.utils import timezone

        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            cancel_requested_at=timezone.now()
        )

        ended = harness_releases.park_customization(job, _checkpoint())

        assert ended.state == HostedHarnessJob.State.CANCELED
        assert store == {}

    def test_parking_twice_keeps_the_stored_checkpoint(self, job, store):
        parked = harness_releases.park_customization(job, _checkpoint())
        again = harness_releases.park_customization(job, _checkpoint())

        kept = harness_releases.parked_checkpoint(again)
        assert again.state == HostedHarnessJob.State.PARKED
        assert kept == harness_releases.parked_checkpoint(parked)
        assert kept["object_key"] in store


def test_the_designer_agent_names_a_model_the_hosted_agent_admits():
    from simulate.serializers.harness_job import HOSTED_AGENT_MODELS

    agent = harness_releases.designer_agent()

    assert agent["config"]["model"] in HOSTED_AGENT_MODELS


def _checkpoint() -> bytes:
    from simulate.tests.test_harness_compositions import _targz

    return _targz({"design.json": b"{}"})


@pytest.mark.django_db
def test_copy_launch_fences_the_design_to_its_registered_attempt(submit, monkeypatch):
    from simulate.services.harness_capacity import SandboxCapacity
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway
    from simulate.tests.test_hosted_harness_gateway import _Daytona

    monkeypatch.setattr(harness_releases, "_download", lambda key: b"archive")
    monkeypatch.setattr(
        "simulate.services.harness_capacity.configured_capacity",
        lambda *args, **kwargs: SandboxCapacity("selected", 6, 12288, 20, 1),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {},
    )
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda *args: None,
    )
    assert submit().status_code == 202
    job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _Daytona()
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64

    attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    dispatched = json.loads(gateway.client.sandbox.fs.uploads["/work/job.json"])
    assert dispatched["metadata"]["design"]["attempt_id"] == str(attempt.id)
    job.refresh_from_db()
    assert "attempt_id" not in job.payload["metadata"]["design"]


@pytest.mark.django_db
class TestTimedOutCopy:
    @pytest.fixture
    def failed(self, submit, store):
        from simulate.models import HostedHarnessConversation

        submit()
        job = HostedHarnessJob.no_workspace_objects.get(id=submit.started[0])
        job.state = HostedHarnessJob.State.FAILED
        job.failure = {
            "code": "design_unfinished",
            "message": "the design did not finish in time",
        }
        job.save(update_fields=["state", "failure"])
        conversation, _ = HostedHarnessConversation.no_workspace_objects.get_or_create(
            job=job,
            defaults={
                "organization": job.organization,
                "workspace_id": job.workspace_id,
            },
        )
        key = f"harness-conversations/{job.organization_id}/{conversation.id}/a.tar.gz"
        conversation.latest_workspace_object_key = key
        conversation.save(update_fields=["latest_workspace_object_key"])
        store[key] = _checkpoint()
        return job

    def test_continue_restores_checkpoint_and_clears_failure(
        self, failed, auth_client, store
    ):
        response = auth_client.post(
            f"{CUSTOMIZE}{failed.id}/continue/", {}, format="json"
        )
        assert response.status_code == 202, response.content
        failed.refresh_from_db()
        assert failed.state == HostedHarnessJob.State.QUEUED
        assert failed.failure is None
        assert failed.terminal_at is None
        launch = customization_launch_for(failed)
        checkpoint = dict(launch.uploads)[harness_releases.DESIGN_CHECKPOINT_PATH]
        import io
        import tarfile

        with tarfile.open(fileobj=io.BytesIO(checkpoint)) as archive:
            assert archive.extractfile("design.json").read() == b"{}"

    def test_a_copy_starts_again_only_from_its_own_chat_workspace(self, failed, store):
        organization_id = failed.organization_id
        for key in (
            f"harness-conversations/{organization_id}/{uuid.uuid4()}/a.tar.gz",
            f"harness-conversations/{uuid.uuid4()}/{failed.conversation.id}/a.tar.gz",
            f"harness-authoring/{organization_id}/{failed.id}/a.tar.gz",
        ):
            store[key] = _checkpoint()
            failed.payload["metadata"]["customization_resume_object_key"] = key

            launch = customization_launch_for(failed)

            assert harness_releases.DESIGN_CHECKPOINT_PATH not in dict(launch.uploads)

    def test_without_a_checkpoint_cannot_continue(self, failed, auth_client):
        from simulate.models import HostedHarnessConversation

        HostedHarnessConversation.no_workspace_objects.filter(job=failed).update(
            latest_workspace_object_key=None
        )
        response = auth_client.post(
            f"{CUSTOMIZE}{failed.id}/continue/", {}, format="json"
        )
        assert response.status_code == 409

    def test_still_running_workflow_cannot_overlap(self, failed, auth_client, submit):
        submit.workflow_running = lambda _: True
        response = auth_client.post(
            f"{CUSTOMIZE}{failed.id}/continue/", {}, format="json"
        )
        assert response.status_code == 409
        failed.refresh_from_db()
        assert failed.state == HostedHarnessJob.State.FAILED

    @pytest.mark.parametrize("reason", ["design_stopped", "design_invalid"])
    def test_other_failures_do_not_offer_resume(self, failed, reason):
        failed.failure = {"code": reason}
        assert not harness_releases.recoverable_customization(failed)

    def test_cancellation_wins(self, failed):
        from django.utils import timezone

        failed.cancel_requested_at = timezone.now()
        assert not harness_releases.recoverable_customization(failed)


@pytest.mark.parametrize(
    "change,selection,valid",
    [
        ("", None, False),
        ("  ", None, False),
        ("A rule change", None, True),
        ("", {}, False),
        ("", {"document_ids": [str(uuid.uuid4())]}, True),
        ("A rule change", {"document_ids": [str(uuid.uuid4())]}, True),
    ],
)
def test_customization_accepts_changes_or_sources(change, selection, valid):
    from simulate.serializers.harness_release import (
        HarnessReleaseCustomizeRequestSerializer,
    )

    data = {
        "suite_id": str(uuid.uuid4()),
        "name": "My copy",
        "change": change,
        "idempotency_key": "sources-validation",
    }
    if selection is not None:
        data["source_selection"] = selection
    serializer = HarnessReleaseCustomizeRequestSerializer(data=data)
    assert serializer.is_valid() is valid, serializer.errors
