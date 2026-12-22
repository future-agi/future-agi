"""The job documents a reading and a scan hand the sandbox carry every field
agent-learning-kit's job model requires, so the sandbox never refuses them."""

import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4, uuid5

import pytest
from django.utils import timezone

from simulate.models import (
    AgentDefinition,
    AgentScan,
    AgentVersion,
    HarnessAgentVersionRuntime,
)
from simulate.models.agent_setup import AgentVersionSetup
from simulate.services import agent_reading_sandbox
from simulate.services.agent_reading_sandbox import (
    ALK_READING_DIRECT_GATEWAY_API_KEY,
    ALK_READING_DIRECT_GATEWAY_URL,
    SECRETS_PATH,
    SIMULATOR_SECRETS_PATH,
    _launch_spec,
    _sandbox,
    _source_document,
    _store_reading,
    read_version,
    reading_job_document,
    scan_job_document,
    scan_source,
)
from simulate.services.agent_setup import store_agent
from simulate.temporal.constants import READING_ACTIVITY_TIMEOUT_SECONDS
from simulate.tests.e2b_commands import E2BBackedSandbox
from simulate.tests.test_agent_setup_service import source_agent
from simulate.tests.test_code_archives import storage as storage  # noqa: F401
from simulate.tests.test_harness_connected_versions import _connect, _runtime
from simulate.tests.test_reading_charge_ledger import (
    _cost_file,
    _credits,
    _died_early,
    _drain,
    _expected_usd,
    requires_cloud_billing,
)
from simulate.tests.test_reading_charge_ledger import (  # noqa: F401
    catalog_rl_rate as catalog_rl_rate,
)
from simulate.tests.test_reading_charge_ledger import ledger as ledger  # noqa: F401
from simulate.tests.test_reading_charge_ledger import (  # noqa: F401
    subscription as subscription,
)
from simulate.tests.test_reading_charge_ledger import (  # noqa: F401
    usage_stream as usage_stream,
)

pytestmark = pytest.mark.django_db

Status = HarnessAgentVersionRuntime.PreflightStatus
EVALS = "simulate.services.harness_evals.briefing_evals"
MATERIAL = {
    "ALK_HARNESS": "vertex-gemini",
    "ALK_HARNESS_MODEL": "gemini-3.7-flash",
    "AGENTCC_API_KEY": "harness-virtual-key",
    "LIVEKIT_URL": "wss://lk.example.test",
    "LIVEKIT_API_KEY": "lk-key",
    "LIVEKIT_API_SECRET": "lk-secret",
}
# A reading's model calls go to the platform's endpoint on a token of its own.
ORG = "7d1f6c1e-0000-4000-8000-000000000002"
ENDPOINT = "https://platform.example.test/simulate/api/agent-reading-model"


def _model_route(token: str) -> dict[str, str]:
    return {
        "ALK_CLAUDE_GATEWAY_URL": ENDPOINT,
        "ALK_CLAUDE_GATEWAY_API_KEY": token,
        "AGENTCC_BASE_URL": ENDPOINT,
        "AGENTCC_API_KEY": token,
    }


ALK_REQUIRED_JOB_FIELDS = {"job_id", "run_id", "execution", "source", "agent"}
ALK_ARTIFACT_LEVELS = {
    "metadata-only",
    "traces",
    "traces-and-recordings",
    "full",
    "local-only",
}


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


@pytest.fixture
def agent(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="support",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )


def _assert_alk_accepts(document):
    assert ALK_REQUIRED_JOB_FIELDS <= document.keys()
    assert document["execution"] == "hosted"
    level = (document.get("artifacts") or {}).get("level", "traces")
    assert level in ALK_ARTIFACT_LEVELS


def test_a_reading_job_carries_what_the_sandbox_requires(agent):
    version = _connect(agent)
    runtime = _runtime(version)

    document = reading_job_document(agent, runtime)

    _assert_alk_accepts(document)
    assert document["job_id"] == str(runtime.agent_version_id)
    assert document["metadata"]["agent_name"] == "support"
    assert document["source"]["commit_sha"] == "a" * 40


def test_each_reading_gets_its_own_run(agent):
    version = _connect(agent)
    runtime = _runtime(version)

    first = reading_job_document(agent, runtime)
    second = reading_job_document(agent, runtime)

    assert first["run_id"] != second["run_id"]


def test_a_scan_job_carries_what_the_sandbox_requires(organization, workspace):
    scan = AgentScan.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        source={"kind": "github", "repository": "acme/agent", "commit_sha": "b" * 40},
    )

    document = scan_job_document(scan)

    _assert_alk_accepts(document)
    assert document["job_id"] == str(scan.id)
    assert document["metadata"]["name"] == "acme/agent"
    assert "agent_name" not in document["metadata"]


def test_a_scan_job_carries_the_commit_resolved_for_it(organization, workspace):
    scan = AgentScan.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        source={"kind": "github", "repository": "acme/agent", "ref": "main"},
        status=AgentScan.Status.PENDING,
    )
    sent = {}

    def run_reading(source_archive, job_document, **_):
        sent.update(job_document)
        return None, {"status": "none", "agents": []}, None

    with (
        patch.object(agent_reading_sandbox, "require_harness_authoring"),
        patch(
            "simulate.services.agent_versions.branch_head_of",
            return_value="c" * 40,
        ),
        patch.object(
            agent_reading_sandbox,
            "acquire_source_archive",
            return_value=(b"archive", "c" * 40),
        ),
        patch.object(agent_reading_sandbox, "run_reading", side_effect=run_reading),
    ):
        scan_source(scan.id)

    assert sent["source"]["commit_sha"] == "c" * 40
    scan.refresh_from_db()
    assert scan.status == AgentScan.Status.NONE


@pytest.fixture
def no_evals():
    with patch(EVALS, return_value=[]) as evals:
        yield evals


@pytest.fixture
def simulator(monkeypatch, settings):
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"
    monkeypatch.setattr(
        agent_reading_sandbox,
        "_platform_simulator_material",
        lambda *_args, **_kwargs: dict(MATERIAL),
    )
    monkeypatch.setattr(
        agent_reading_sandbox,
        "_authoring_egress_domains",
        lambda *_args, **_kwargs: ["gateway.example.test"],
    )
    monkeypatch.setattr(
        agent_reading_sandbox,
        "_validate_resolved_egress_domains",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(agent_reading_sandbox, "_alk_source_overlay", lambda: None)


class _ReadingSandbox:
    id = "reading-sandbox"

    def __init__(self):
        self.uploads = {}
        self.commands = []
        self.fs = SimpleNamespace(upload_file=self._upload)
        self.process = SimpleNamespace(exec=self._exec)

    def _upload(self, body, path):
        self.uploads[path] = body

    def _exec(self, command, **_kwargs):
        self.commands.append(command)
        return SimpleNamespace(exit_code=0, result="")


class _Provider:
    name = "daytona"
    max_egress_domains = 20
    create_timeout_seconds = 60

    def __init__(self):
        self.sandbox = _ReadingSandbox()
        self.deleted = False

    def create(self, spec, timeout):
        self.spec = spec
        return self.sandbox

    def delete(self, sandbox, **_kwargs):
        self.deleted = True


def _never(*_args, **_kwargs):
    raise AssertionError("the source must not be fetched")


def _reading(monkeypatch, outcome):
    sent = {}
    monkeypatch.setattr(
        agent_reading_sandbox, "require_harness_authoring", lambda _organization: None
    )
    monkeypatch.setattr(
        agent_reading_sandbox,
        "acquire_source_archive",
        lambda *_args, **_kwargs: (b"archive", "a" * 40),
    )

    def run_reading(source_archive, job_document, **_kwargs):
        sent.update(job_document)
        return outcome

    monkeypatch.setattr(agent_reading_sandbox, "run_reading", run_reading)
    return sent


def _billed(monkeypatch):
    billed = []
    monkeypatch.setattr(
        agent_reading_sandbox,
        "record_agent_reading_usage",
        lambda **kwargs: billed.append(kwargs),
    )
    return billed


def _read(document):
    return {"agent": document, "sdk_version": "0.2.3"}


def _in_folder(runtime, subfolder):
    HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
        source={**runtime.source, "subfolder": subfolder}
    )
    runtime.refresh_from_db()
    return runtime


class TestReadingJobSource:
    def test_a_reading_of_an_installed_repository_names_its_installation(
        self, agent, no_evals
    ):
        runtime = _runtime(_connect(agent))
        runtime.agent_payload = {
            **runtime.agent_payload,
            "source_access": {
                **(runtime.agent_payload.get("source_access") or {}),
                "visibility": "private",
                "installation_id": 42,
            },
        }
        runtime.save(update_fields=["agent_payload"])

        document = reading_job_document(agent, runtime)

        assert document["source"]["installation_id"] == "42"
        assert document["source"]["visibility"] == "private"

    def test_a_public_repository_names_no_installation(self):
        document = _source_document(
            HarnessAgentVersionRuntime.SourceKind.GITHUB,
            {"repository": "acme/agent"},
            {},
        )

        assert "installation_id" not in document

    def test_an_upload_reading_names_the_entry_picked(self):
        artifact = str(uuid4())

        document = _source_document(
            HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
            {"archive_artifact_id": artifact},
            {},
            "src/server.ts",
        )

        assert document == {
            "kind": "archive",
            "archive_artifact_id": artifact,
            "entry": "src/server.ts",
        }

    def test_a_source_with_no_entry_names_none(self):
        document = _source_document(
            HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
            {"archive_artifact_id": str(uuid4())},
            {},
        )

        assert "entry" not in document

    def test_a_reading_carries_the_entry_the_agent_was_connected_with(
        self, agent, no_evals
    ):
        runtime = _runtime(_connect(agent))
        runtime.agent_payload = {**runtime.agent_payload, "entry": "agents/app.py"}
        runtime.save(update_fields=["agent_payload"])

        document = reading_job_document(agent, runtime)

        assert document["source"]["entry"] == "agents/app.py"
        assert document["source"]["kind"] == "github"

    @pytest.mark.parametrize("entry", ["../server.ts", "/src/server.ts", "a b.ts"])
    def test_a_reading_drops_an_entry_that_is_not_a_relative_path(
        self, agent, no_evals, entry
    ):
        runtime = _runtime(_connect(agent))
        runtime.agent_payload = {**runtime.agent_payload, "entry": entry}
        runtime.save(update_fields=["agent_payload"])

        document = reading_job_document(agent, runtime)

        assert "entry" not in document["source"]


class TestReadingJobEvals:
    def test_a_reading_is_offered_the_evals_a_build_would_be(self, agent):
        offered = [{"id": "eval-1", "name": "Task completion"}]
        with patch(EVALS, return_value=offered) as evals:
            document = reading_job_document(agent, _runtime(_connect(agent)))

        assert document["metadata"]["available_evals"] == offered
        assert evals.call_args.args == (agent.organization, agent.workspace)

    @pytest.mark.parametrize(
        "catalogue",
        [{"return_value": []}, {"side_effect": RuntimeError("catalogue down")}],
    )
    def test_a_reading_with_no_evals_to_offer_names_none(self, agent, catalogue):
        with patch(EVALS, **catalogue):
            document = reading_job_document(agent, _runtime(_connect(agent)))

        assert "available_evals" not in document["metadata"]


def _connected_with_entry(agent, entry):
    from simulate.services.harness_agent_versions import create_agent_version

    return create_agent_version(
        agent,
        parent=None,
        env=None,
        source={
            "kind": "github",
            "repository": "acme/agent",
            "ref": "main",
            "commit_sha": "a" * 40,
            "visibility": "public",
        },
        prompt="You help.",
        agent_payload={"connector": "auto", "config": {}, "entry": entry},
        trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
    )


class TestBuildJobSource:
    def test_a_build_of_the_agent_names_its_entry(self, agent):
        from simulate.services.harness_agent_versions import apply_agent_version

        runtime = _runtime(_connected_with_entry(agent, "agents/server.py"))
        payload = {
            "source": {"kind": "github", "repository": "acme/agent"},
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        }

        apply_agent_version(payload, runtime)

        assert payload["source"]["entry"] == "agents/server.py"
        assert payload["source"]["repository"] == "acme/agent"

    def test_a_build_of_an_agent_with_no_entry_names_none(self, agent):
        from simulate.services.harness_agent_versions import apply_agent_version

        runtime = _runtime(_connect(agent))
        payload = {
            "source": {"kind": "github", "repository": "acme/agent"},
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        }

        apply_agent_version(payload, runtime)

        assert "entry" not in payload["source"]

    def test_a_new_version_of_the_agent_keeps_its_entry(self, agent):
        from simulate.services.harness_agent_versions import create_agent_version

        parent = _connected_with_entry(agent, "agents/server.py")
        child = create_agent_version(
            agent,
            parent=parent,
            env=None,
            secret_values={"API_KEY": "fresh"},
            trigger=HarnessAgentVersionRuntime.Trigger.CREDENTIALS,
        )

        assert child.id != parent.id
        assert _runtime(child).agent_payload["entry"] == "agents/server.py"

    def test_a_build_of_a_connected_upload_names_the_agents_entry(self):
        from simulate.services.harness_provider import _connected_build_source

        artifact = str(uuid4())
        runtime = SimpleNamespace(
            source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
            source={"archive_artifact_id": artifact},
            agent_payload={"entry": "src/server.ts"},
        )
        payload = {
            "source": {"kind": "archive", "archive_artifact_id": artifact},
            "metadata": {"agent_entry": "src/main.ts"},
        }

        source = _connected_build_source(runtime, payload)

        assert source == {
            "kind": "archive",
            "archive_artifact_id": artifact,
            "entry": "src/server.ts",
        }

    def test_a_build_names_the_entry_it_asks_for_when_the_agent_has_none(self):
        from simulate.services.harness_provider import _connected_build_source

        artifact = str(uuid4())
        runtime = SimpleNamespace(
            source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
            source={"archive_artifact_id": artifact},
            agent_payload={},
        )
        payload = {
            "source": {"kind": "archive", "archive_artifact_id": artifact},
            "metadata": {"agent_entry": "../outside.ts"},
        }

        assert "entry" not in _connected_build_source(runtime, payload)
        payload["metadata"]["agent_entry"] = "src/server.ts"
        assert _connected_build_source(runtime, payload)["entry"] == "src/server.ts"


class TestScanJobName:
    def test_a_scan_of_an_upload_names_the_uploaded_folder(
        self, organization, workspace
    ):
        artifact = str(uuid4())
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source={"kind": "archive", "archive_artifact_id": artifact},
        )

        with patch.object(
            agent_reading_sandbox, "stored_upload_name", return_value="harbor-agent"
        ) as named:
            document = scan_job_document(scan)

        _assert_alk_accepts(document)
        assert named.call_args.args == (scan.organization_id, artifact)
        assert document["metadata"]["name"] == "harbor-agent"
        assert document["metadata"]["agent_name"] == "harbor-agent"

    def test_a_scan_of_an_older_upload_names_no_agent(self, organization, workspace):
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source={"kind": "archive", "archive_artifact_id": str(uuid4())},
        )

        with patch.object(
            agent_reading_sandbox, "stored_upload_name", return_value=None
        ):
            document = scan_job_document(scan)

        assert document["metadata"]["name"] == "upload"
        assert "agent_name" not in document["metadata"]

    def test_a_scan_of_a_repository_never_looks_up_an_upload(
        self, organization, workspace
    ):
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source={"kind": "github", "repository": "acme/agent"},
        )

        with patch.object(
            agent_reading_sandbox, "stored_upload_name", side_effect=_never
        ):
            document = scan_job_document(scan)

        assert document["metadata"]["name"] == "acme/agent"


class TestReadingSandbox:
    @pytest.mark.parametrize(
        "configured, timeout",
        [
            (10_000, READING_ACTIVITY_TIMEOUT_SECONDS - 600),
            (1200, 1200),
        ],
    )
    def test_a_reading_ends_inside_its_activity(
        self, settings, simulator, configured, timeout
    ):
        settings.ALK_HOSTED_READING_TIMEOUT = configured

        spec, env, _material, got, _token = _launch_spec(_Provider(), {}, ORG)

        assert got == timeout
        assert env["ALK_READING_MAX_DURATION_SECONDS"] == str(timeout - 420)
        assert spec.ttl_seconds == timeout + 300

    def test_a_short_reading_still_gets_a_minute(self, settings, simulator):
        settings.ALK_HOSTED_READING_TIMEOUT = 300

        _spec, env, _material, _timeout, _token = _launch_spec(_Provider(), {}, ORG)

        assert env["ALK_READING_MAX_DURATION_SECONDS"] == "60"

    def test_a_reading_is_given_the_platforms_call_limit(self, settings, simulator):
        settings.ALK_HOSTED_READING_MAX_MODEL_CALLS = 7

        _spec, env, material, _timeout, _token = _launch_spec(_Provider(), {}, ORG)

        assert env["ALK_READING_MAX_MODEL_CALLS"] == "7"
        assert "ALK_READING_MAX_MODEL_CALLS" not in material

    def test_the_call_limit_is_60_unless_set(self, settings, simulator):
        del settings.ALK_HOSTED_READING_MAX_MODEL_CALLS

        _spec, env, _material, _timeout, _token = _launch_spec(_Provider(), {}, ORG)

        assert env["ALK_READING_MAX_MODEL_CALLS"] == "60"

    def test_the_simulator_values_reach_the_sandbox_in_a_private_file(
        self, simulator, monkeypatch
    ):
        provider = _Provider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)

        with _sandbox(b"source", {"job_id": "job-1"}, {}, organization_id=ORG):
            pass

        uploaded = json.loads(provider.sandbox.uploads[SIMULATOR_SECRETS_PATH])
        token = uploaded["AGENTCC_API_KEY"]
        assert token.startswith("fagi_ep_rd_")
        assert uploaded == {
            "ALK_HARNESS": "vertex-gemini",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
            **_model_route(token),
            "HARNESS_OBSERVABILITY": "off",
        }
        [prepare] = provider.sandbox.commands
        assert prepare.endswith(
            f"chmod 0600 /work/job.json {SECRETS_PATH} {SIMULATOR_SECRETS_PATH}"
        )
        assert provider.deleted is True

    def test_only_the_model_gateway_values_reach_a_reading(
        self, simulator, monkeypatch
    ):
        gateway = {
            "ALK_HARNESS": "claude",
            "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash",
            "CLAUDE_CODE_USE_VERTEX": "0",
            "ALK_CLAUDE_GATEWAY_URL": "https://gateway.example.test",
            "ALK_CLAUDE_GATEWAY_API_KEY": "harness-virtual-key",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "AGENTCC_API_KEY": "harness-virtual-key",
        }
        withheld = {
            "FI_API_KEY": "fi-key",
            "FI_SECRET_KEY": "fi-secret",
            "FI_BASE_URL": "https://collector.example.test",
            "HARNESS_OBSERVABILITY_API_KEY": "obs-key",
            "HARNESS_OBSERVABILITY_SECRET_KEY": "obs-secret",
            "HARNESS_OBSERVABILITY_URL": "https://obs.example.test",
            "HARNESS_OBSERVABILITY_PROJECT": "hosted-harness",
            "SIP_OUTBOUND_TRUNK_ID": "trunk-1",
            "SIP_OUTBOUND_FROM_NUMBER": "+15550100",
            "SIMULATOR_STT_PROVIDER": "deepgram",
            "LIVEKIT_API_SECRET": "lk-secret",
            "HARNESS_OBSERVABILITY": "on",
        }
        monkeypatch.setattr(
            agent_reading_sandbox,
            "_platform_simulator_material",
            lambda *_args, **_kwargs: {**gateway, **withheld},
        )
        provider = _Provider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)

        with _sandbox(b"source", {"job_id": "job-1"}, {}, organization_id=ORG) as (
            _box,
            env,
            _timeout,
            _material,
        ):
            pass

        uploaded = json.loads(provider.sandbox.uploads[SIMULATOR_SECRETS_PATH])
        secret_names = set(withheld) - {"HARNESS_OBSERVABILITY"}
        assert secret_names.isdisjoint(env)
        assert secret_names.isdisjoint(uploaded)
        # The gateway's URL and key are replaced by the run's endpoint and token;
        # the temporary gateway key travels only in the secrets file, never in env.
        expected = {**gateway, **_model_route(uploaded["AGENTCC_API_KEY"])}
        assert "harness-virtual-key" not in json.dumps([env, uploaded])
        direct_key = uploaded[ALK_READING_DIRECT_GATEWAY_API_KEY]
        assert direct_key
        assert direct_key != "harness-virtual-key"
        assert ALK_READING_DIRECT_GATEWAY_URL not in env
        assert ALK_READING_DIRECT_GATEWAY_API_KEY not in env
        assert direct_key not in json.dumps(env)
        assert uploaded == {
            **expected,
            "HARNESS_OBSERVABILITY": "off",
            ALK_READING_DIRECT_GATEWAY_URL: "https://gateway.example.test",
            ALK_READING_DIRECT_GATEWAY_API_KEY: direct_key,
        }
        assert env["HARNESS_OBSERVABILITY"] == "off"
        assert {name: env[name] for name in gateway} == expected

    def test_a_reading_on_e2b_runs_with_handler_isolation(self, simulator, monkeypatch):
        # The reading passes on this weaker setting, so it reaches the adapter.
        monkeypatch.setattr(
            agent_reading_sandbox,
            "_READING_MATERIAL",
            agent_reading_sandbox._READING_MATERIAL | {"ALK_HANDLER_ISOLATION"},
        )
        monkeypatch.setattr(
            agent_reading_sandbox,
            "_platform_simulator_material",
            lambda *_args, **_kwargs: {**MATERIAL, "ALK_HANDLER_ISOLATION": "process"},
        )
        provider = _Provider()
        provider.name = "e2b"
        provider.max_egress_domains = None
        provider.sandbox = E2BBackedSandbox(_ReadingSandbox())
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: provider)

        run = agent_reading_sandbox.run_reading(
            b"source",
            {"job_id": "job-1"},
            args=agent_reading_sandbox.READ_ARGS,
            labels={},
            collect=lambda run: run,
            organization_id=ORG,
        )

        assert run.exit_code == 0
        [handed] = provider.sandbox.handed(agent_reading_sandbox.ENTRYPOINT)
        assert handed["ALK_HANDLER_ISOLATION"] == "process"
        [reading] = provider.sandbox.envs(agent_reading_sandbox.ENTRYPOINT)
        assert reading["ALK_HARNESS"] == "vertex-gemini"
        assert "ALK_READING_MAX_DURATION_SECONDS" in reading
        assert reading["ALK_HANDLER_ISOLATION"] == "namespace"
        sent = provider.sandbox.all_envs()
        assert len(sent) == 2  # the preparation, then the reading
        assert all(env["ALK_HANDLER_ISOLATION"] == "namespace" for env in sent)


class TestReadingSpend:
    @pytest.mark.parametrize(
        ("code", "warned"),
        [("reading_file_missing", False), ("reading_file_invalid", True)],
    )
    def test_an_unreadable_cost_file_is_logged_but_a_missing_one_is_not(
        self, monkeypatch, code, warned
    ):
        from simulate.services import agent_reading
        from simulate.services.agent_reading import ReadingResultInvalid

        def unreadable(_sandbox, path, _max_bytes):
            raise ReadingResultInvalid(code, path)

        monkeypatch.setattr(agent_reading, "_json_object", unreadable)
        warnings = []
        monkeypatch.setattr(
            agent_reading_sandbox.logger,
            "warning",
            lambda event, **fields: warnings.append((event, fields)),
        )

        spend = agent_reading_sandbox._spend(SimpleNamespace(id="sb-1"))

        assert spend is None
        assert [event for event, _ in warnings] == (
            ["agent_reading_spend_unreadable"] if warned else []
        )
        if warned:
            assert warnings[0][1]["code"] == code


class TestReadingBill:
    def test_a_reading_is_billed_for_its_own_run(self, agent, monkeypatch, no_evals):
        version = _connect(agent)
        spend = {"stages": [{"stage": "understanding-agent"}]}
        failure = {
            "code": "agent_unreadable",
            "message": "no agent",
            "retryable": False,
        }
        sent = _reading(monkeypatch, (failure, None, None, spend))
        billed = _billed(monkeypatch)

        outcome = read_version(version.id)

        assert outcome.code == "agent_unreadable"
        assert billed == [
            {
                "organization_id": agent.organization_id,
                "workspace_id": agent.workspace_id,
                "subject_id": version.id,
                "run_id": sent["run_id"],
                "purpose": "agent",
                "spend": spend,
                "check_id": billed[0]["check_id"],
            }
        ]

    def test_a_reading_called_outside_a_check_is_a_check_of_its_own(
        self, agent, monkeypatch, no_evals
    ):
        """An agent's reading is never charged by its version alone: each call
        without a check id takes a new one."""
        version = _connect(agent)
        failure = {
            "code": "agent_unreadable",
            "message": "no agent",
            "retryable": False,
        }
        _reading(monkeypatch, (failure, None, None, {"stages": [{"stage": "s"}]}))
        billed = _billed(monkeypatch)

        read_version(version.id)
        read_version(version.id)

        first, second = (UUID(one["check_id"]) for one in billed)
        assert first != second

    def test_a_reading_in_a_check_is_billed_for_that_check(
        self, agent, monkeypatch, no_evals
    ):
        version = _connect(agent)
        spend = {"stages": [{"stage": "understanding-agent"}]}
        _reading(monkeypatch, (None, {"agent": {}}, {}, spend))
        monkeypatch.setattr(
            agent_reading_sandbox,
            "_store_reading",
            lambda *_a, **_k: agent_reading_sandbox.ReadOutcome("stored"),
        )
        billed = _billed(monkeypatch)

        read_version(version.id, check_id="workflow-run-1")

        assert [one["check_id"] for one in billed] == ["workflow-run-1"]

    def test_a_scan_is_billed_for_its_own_run(
        self, organization, workspace, monkeypatch
    ):
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source={
                "kind": "github",
                "repository": "acme/agent",
                "commit_sha": "c" * 40,
            },
            status=AgentScan.Status.PENDING,
        )
        spend = {"stages": [{"stage": "finding-agents"}]}
        sent = _reading(monkeypatch, (None, {"status": "none", "agents": []}, spend))
        billed = _billed(monkeypatch)

        scan_source(scan.id)

        assert [
            (one["subject_id"], one["run_id"], one["purpose"]) for one in billed
        ] == [(scan.id, sent["run_id"], "scan")]

    @pytest.mark.requires_ee
    @requires_cloud_billing
    def test_a_step_retried_after_its_charge_is_charged_once(
        self, agent, monkeypatch, no_evals, ledger
    ):
        """A fault after the charge (the worker dies storing the reading) makes the
        workflow run the step again: read_version reads the same pending version
        under a new run id each time, inside the same check. The version's
        check_started_at is rewritten between attempts (asking for the same change
        again does that) and the check is still one charge, through the real
        ledger."""
        from ee.usage.models.usage import UsageEventLog

        version = _connect(agent)
        spend, check_id = _cost_file(), "workflow-run-1"
        runs = []
        _reading(monkeypatch, (None, {"agent": {}}, {}, spend))
        original_bill = agent_reading_sandbox._bill

        def bill(runtime, run_id, spend, **kwargs):
            runs.append(run_id)
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version=version
            ).update(check_started_at=timezone.now())
            return original_bill(runtime, run_id, spend, **kwargs)

        stored = iter([RuntimeError("worker lost"), RuntimeError("worker lost"), None])

        def store(*_args, **_kwargs):
            fault = next(stored)
            if fault is not None:
                raise fault
            return agent_reading_sandbox.ReadOutcome("stored")

        monkeypatch.setattr(agent_reading_sandbox, "_bill", bill)
        monkeypatch.setattr(agent_reading_sandbox, "_store_reading", store)

        for _attempt in range(2):
            with pytest.raises(RuntimeError):
                read_version(version.id, check_id=check_id)
        assert read_version(version.id, check_id=check_id).status == "stored"
        _drain()

        assert len(set(runs)) == 3
        row = UsageEventLog.objects.get(organization=agent.organization)
        assert row.properties["reading_check_id"] == check_id
        assert row.amount_raw == pytest.approx(
            _credits(_expected_usd(spend["stages"][0])), abs=Decimal("0.001")
        )

    @pytest.mark.requires_ee
    @requires_cloud_billing
    def test_try_again_after_a_failed_reading_is_a_second_charge(
        self, agent, monkeypatch, no_evals, ledger
    ):
        """A reading that died early fails its check; Try again starts a new check,
        whose full reading is charged with its own run and amounts."""
        from ee.usage.models.usage import UsageEventLog

        version = _connect(agent)
        full = _cost_file()
        early = _died_early(full)
        failure = {"code": "agent_crashed", "message": "died", "retryable": False}
        sent = _reading(monkeypatch, (failure, None, None, early))
        assert read_version(version.id, check_id="first-check").status == "failed"

        sent = _reading(monkeypatch, (None, {"agent": {}}, {}, full))
        monkeypatch.setattr(
            agent_reading_sandbox,
            "_store_reading",
            lambda *_a, **_k: agent_reading_sandbox.ReadOutcome("stored"),
        )
        assert read_version(version.id, check_id="second-check").status == "stored"
        _drain()

        rows = {
            row.properties["reading_check_id"]: row
            for row in UsageEventLog.objects.filter(organization=agent.organization)
        }
        assert set(rows) == {"first-check", "second-check"}
        second = rows["second-check"]
        assert second.properties["reading_run_id"] == sent["run_id"]
        assert second.amount_raw == pytest.approx(
            _credits(_expected_usd(full["stages"][0])), abs=Decimal("0.001")
        )

    @pytest.mark.requires_ee
    @requires_cloud_billing
    def test_a_document_reading_retried_inside_its_run_is_charged_once(
        self, agent, monkeypatch, no_evals, ledger
    ):
        """The background reading that only stores a document is keyed by its own
        workflow run, which its retry shares, and the version's check_started_at can
        be empty. The run's attempts are one charge."""
        from ee.usage.models.usage import UsageEventLog

        version = _connect(agent)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=version
        ).update(preflight_status=Status.PASSED, check_started_at=None)
        spend = _cost_file()
        _reading(monkeypatch, (None, {"agent": {}}, {}, spend))
        stored = iter([RuntimeError("worker lost"), None])

        def store(*_args, **_kwargs):
            fault = next(stored)
            if fault is not None:
                raise fault
            return agent_reading_sandbox.ReadOutcome("stored")

        monkeypatch.setattr(agent_reading_sandbox, "_store_reading", store)

        with pytest.raises(RuntimeError):
            _read_document(version, "doc-run-1")
        assert _read_document(version, "doc-run-1") == "stored"
        _drain()

        assert _runtime(version).check_started_at is None
        row = UsageEventLog.objects.get(organization=agent.organization)
        assert row.event_id == uuid5(
            version.id, "reading:agent:check:doc-run-1:understand-agent"
        )

    @pytest.mark.requires_ee
    @requires_cloud_billing
    def test_try_again_after_a_failed_document_reading_is_a_second_charge(
        self, agent, monkeypatch, no_evals, ledger
    ):
        """Each schedule of the background document reading is a new workflow run,
        and the run keys its charge: a reading that died early, its retry in the same
        run, then Try again's full reading in a new run, are two charges, the second
        at the full amount."""
        from ee.usage.models.usage import UsageEventLog

        version = _connect(agent)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=version
        ).update(preflight_status=Status.PASSED, check_started_at=None)
        full = _cost_file()
        early = _died_early(full)
        failure = {"code": "agent_crashed", "message": "died", "retryable": False}
        _reading(monkeypatch, (failure, None, None, early))
        assert _read_document(version, "doc-run-1") == "failed"
        assert _read_document(version, "doc-run-1") == "failed"

        sent = _reading(monkeypatch, (None, {"agent": {}}, {}, full))
        monkeypatch.setattr(
            agent_reading_sandbox,
            "_store_reading",
            lambda *_a, **_k: agent_reading_sandbox.ReadOutcome("stored"),
        )
        assert _read_document(version, "doc-run-2") == "stored"
        _drain()

        rows = {
            row.properties["reading_check_id"]: row
            for row in UsageEventLog.objects.filter(organization=agent.organization)
        }
        assert set(rows) == {"doc-run-1", "doc-run-2"}
        assert rows["doc-run-1"].amount_raw == pytest.approx(
            _credits(_expected_usd(early["stages"][0])), abs=Decimal("0.001")
        )
        assert rows["doc-run-2"].properties["reading_run_id"] == sent["run_id"]
        assert rows["doc-run-2"].amount_raw == pytest.approx(
            _credits(_expected_usd(full["stages"][0])), abs=Decimal("0.001")
        )


def _read_document(version, workflow_run_id):
    """Run the background document reading as one attempt of the workflow run
    ``workflow_run_id``."""
    import dataclasses

    from temporalio.testing import ActivityEnvironment

    from simulate.tasks import harness_agent_versions

    environment = ActivityEnvironment()
    environment.info = dataclasses.replace(
        environment.info, workflow_run_id=workflow_run_id
    )
    with patch.object(harness_agent_versions, "close_old_connections", lambda: None):
        return environment.run(
            harness_agent_versions.read_harness_agent_version_document._original_func,
            str(version.id),
        )


class TestReadingFolder:
    @pytest.mark.parametrize(
        "asked, echoed",
        [
            ("agents/support", None),
            ("agents/support", "agents/other"),
            ("", "agents/support"),
        ],
    )
    def test_a_reading_of_another_folder_is_refused(self, agent, asked, echoed):
        runtime = _in_folder(_runtime(_connect(agent)), asked)
        extension = {"source": {"subfolder": echoed}} if echoed else {}

        outcome = _store_reading(
            runtime,
            agent,
            _read(source_agent(extension=extension)),
            {"agent": {"name": "support"}},
            None,
        )

        assert (outcome.status, outcome.code) == ("failed", "subfolder_ignored")
        assert not AgentVersionSetup.no_workspace_objects.filter(
            agent_version_id=runtime.agent_version_id
        ).exists()

    @pytest.mark.usefixtures("storage")
    def test_a_reading_of_the_folder_asked_for_is_stored(self, agent):
        runtime = _in_folder(_runtime(_connect(agent)), "agents/support")
        document = source_agent(extension={"source": {"subfolder": "agents/support"}})

        outcome = _store_reading(
            runtime, agent, _read(document), {"agent": {"name": "support"}}, None
        )

        assert outcome.status == "stored"


class TestDocumentOnlyReading:
    def test_a_version_with_a_document_is_not_read_again(self, agent, monkeypatch):
        version = _connect(agent)
        store_agent(
            agent_version_id=version.id, agent=source_agent(), sdk_version="0.2.3"
        )
        monkeypatch.setattr(agent_reading_sandbox, "acquire_source_archive", _never)

        outcome = read_version(version.id, document_only=True)

        assert (outcome.status, outcome.code) == ("skipped", "already_stored")

    @pytest.mark.usefixtures("storage", "no_evals")
    def test_the_document_is_stored_and_an_environments_agent_left_alone(
        self, agent, monkeypatch
    ):
        version = _connect(agent)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=version
        ).update(
            preflight_status=Status.PASSED,
            agent_payload={
                **_runtime(version).agent_payload,
                "definition_owner": "environment",
            },
        )
        _reading(
            monkeypatch,
            (
                None,
                _read(source_agent(type="voice")),
                {"agent": {"name": "support"}},
                None,
            ),
        )
        assert read_version(version.id).code == "not_pending"

        outcome = read_version(version.id, document_only=True)

        assert outcome.status == "stored"
        setup = AgentVersionSetup.no_workspace_objects.get(
            agent_version_id=version.id, status=AgentVersionSetup.Status.STORED
        )
        assert setup.agent_type == "voice"
        agent.refresh_from_db()
        assert agent.agent_type == AgentDefinition.AgentTypeChoices.TEXT
        assert _runtime(version).preflight_status == Status.PASSED

    @pytest.mark.usefixtures("storage", "no_evals")
    def test_a_connected_agent_with_no_document_or_calls_takes_the_readings_type(
        self, agent, monkeypatch
    ):
        version = _connect(agent)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=version
        ).update(preflight_status=Status.PASSED)
        assert _runtime(version).agent_payload["definition_owner"] == "connected"
        _reading(
            monkeypatch,
            (
                None,
                _read(source_agent(type="voice")),
                {"agent": {"name": "support"}},
                None,
            ),
        )

        outcome = read_version(version.id, document_only=True)

        assert outcome.status == "stored"
        agent.refresh_from_db()
        assert agent.agent_type == AgentDefinition.AgentTypeChoices.VOICE
        snapshot = AgentVersion._base_manager.get(id=version.id).configuration_snapshot
        assert snapshot["agent_type"] == AgentDefinition.AgentTypeChoices.VOICE
        assert _runtime(version).preflight_status == Status.PASSED

    @pytest.mark.usefixtures("storage", "no_evals")
    def test_a_connected_agent_with_a_chat_document_keeps_its_type(
        self, agent, monkeypatch
    ):
        read = _connect(agent)
        store_agent(agent_version_id=read.id, agent=source_agent(), sdk_version="0.2.3")
        version = _connect(agent, parent=read, commit="b")
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=version
        ).update(preflight_status=Status.PASSED)
        _reading(
            monkeypatch,
            (
                None,
                _read(source_agent(type="voice")),
                {"agent": {"name": "support"}},
                None,
            ),
        )

        outcome = read_version(version.id, document_only=True)

        assert outcome.status == "stored"
        agent.refresh_from_db()
        assert agent.agent_type == AgentDefinition.AgentTypeChoices.TEXT

    def test_a_credentials_change_on_the_same_code_takes_its_parents_document(
        self, agent, monkeypatch
    ):
        from simulate.services import agent_version_steps
        from simulate.tasks.harness_agent_versions import (
            read_harness_agent_version_document,
        )

        parent = _connect(agent)
        store_agent(
            agent_version_id=parent.id, agent=source_agent(), sdk_version="0.2.3"
        )
        child = _connect(
            agent,
            parent=parent,
            trigger=HarnessAgentVersionRuntime.Trigger.CREDENTIALS,
            secret_values={"API_KEY": "fresh"},
        )
        assert child.id != parent.id
        monkeypatch.setattr(agent_reading_sandbox, "run_reading", _never)
        monkeypatch.setattr(
            agent_version_steps,
            "stored_read_contract",
            lambda version_id: (
                {
                    "agent": {"name": "support"},
                    "reading_inputs": {"commit_sha": "a" * 40},
                }
                if str(version_id) == str(parent.id)
                else None
            ),
        )
        monkeypatch.setattr(
            agent_version_steps,
            "store_version_contract",
            lambda **kwargs: True,
        )
        monkeypatch.setattr(
            "simulate.tasks.harness_agent_versions.close_old_connections", lambda: None
        )
        billed = _billed(monkeypatch)

        outcome = read_harness_agent_version_document._original_func(str(child.id))

        assert outcome == "reused"
        assert billed == []
        assert AgentVersionSetup.no_workspace_objects.filter(
            agent_version_id=child.id, status=AgentVersionSetup.Status.STORED
        ).exists()


class TestReadingStepCheck:
    def test_the_reading_step_names_its_check_by_the_workflow_run(self, monkeypatch):
        """The check's mark is the workflow run: the same on every retry of the
        reading step, new when Try again starts the workflow over."""
        import asyncio
        import dataclasses

        from temporalio.testing import ActivityEnvironment

        from simulate.services import agent_version_steps
        from simulate.temporal.activities import agent_version as activities
        from simulate.temporal.types.agent_version import AgentVersionInput

        asked = []

        def read(version_id, *, check_id=None):
            asked.append((version_id, check_id))
            return agent_version_steps.StepOutcome("done")

        monkeypatch.setattr(agent_version_steps, "read", read)
        monkeypatch.setattr(activities, "close_old_connections", lambda: None)
        environment = ActivityEnvironment()
        environment.info = dataclasses.replace(
            environment.info, workflow_run_id="workflow-run-7"
        )

        step = asyncio.run(
            environment.run(
                activities.read_agent_version, AgentVersionInput(version_id="v-1")
            )
        )

        assert step.status == "done"
        assert asked == [("v-1", "workflow-run-7")]

    def test_the_reading_step_passes_its_check_to_the_bill(
        self, agent, monkeypatch, no_evals
    ):
        """The reading step hands its check to the reading, so the charge is keyed by
        the check and not by the version alone."""
        from simulate.services import agent_version_steps

        version = _connect(agent)
        assert _runtime(version).preflight_status == Status.PENDING
        _reading(
            monkeypatch,
            (None, {"agent": {}}, {}, {"stages": [{"stage": "understanding-agent"}]}),
        )
        monkeypatch.setattr(
            agent_reading_sandbox,
            "_store_reading",
            lambda *_a, **_k: agent_reading_sandbox.ReadOutcome("stored"),
        )
        billed = _billed(monkeypatch)

        step = agent_version_steps.read(version.id, check_id="run-1")

        assert step.status == "done"
        assert [one["check_id"] for one in billed] == ["run-1"]


@pytest.mark.parametrize(
    ("raw", "limit"),
    [
        (None, 60),
        ("", 60),
        ("  ", 60),
        ("abc", 60),
        ("60.0", 60),
        ("0", 60),
        ("-5", 60),
        ("7", 7),
        (" 12 ", 12),
    ],
)
def test_the_call_limit_setting_reads_anything_but_a_positive_whole_number_as_60(
    monkeypatch, raw, limit
):
    from tfc.settings.settings import _reading_call_limit

    if raw is None:
        monkeypatch.delenv("ALK_HOSTED_READING_MAX_MODEL_CALLS", raising=False)
    else:
        monkeypatch.setenv("ALK_HOSTED_READING_MAX_MODEL_CALLS", raw)

    assert _reading_call_limit() == limit


def test_a_bad_call_limit_never_stops_settings_import():
    import os
    import subprocess
    import sys
    from pathlib import Path

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import tfc.settings.settings as s; print(s.ALK_HOSTED_READING_MAX_MODEL_CALLS)",
        ],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "ALK_HOSTED_READING_MAX_MODEL_CALLS": "abc"},
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().splitlines()[-1] == "60"
