"""
Tests for the call-log Logs reader endpoint and core/EE dispatch boundary.

Covers TH-4335:
- `CallExecutionLogsView` returns HTTP 200 with an empty paginated page
  when the call has no logs (previously returned 400).
- Lazy backfill dispatches the EE ingestion task only when EE voice is present.
"""

import builtins
import gzip
import inspect
from datetime import timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models import Organization, Workspace
from model_hub.models.choices import DatasetSourceChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    AgentVersionSetup,
    CallLogEntry,
    ProviderCredentials,
    Scenarios,
)
from simulate.models.run_test import RunTest
from simulate.models.simulator_agent import SimulatorAgent
from simulate.models.test_execution import CallExecution, TestExecution
from simulate.serializers.test_execution import CallExecutionDetailSerializer

try:
    from ee.voice.tasks.call_log_tasks import _ingest_call_logs, ingest_call_logs_task
except ImportError:
    pytest.skip(
        "EE voice call-log ingestion task is not available in OSS",
        allow_module_level=True,
    )

requires_ee_voice = pytest.mark.skipif(
    ingest_call_logs_task is None,
    reason="EE voice call-log ingestion task is not available in OSS",
)


# ============================================================================
# Fixtures — minimal call_execution with full ancestry
# ============================================================================


@pytest.fixture
def keep_test_db_connection_open():
    """The helper closes stale worker connections in production; keep pytest's
    transaction connection open while exercising the helper directly."""
    with (
        patch("ee.voice.tasks.call_log_tasks.close_old_connections", return_value=None),
        patch(
            "tfc.temporal.drop_in.decorator.close_old_connections", return_value=None
        ),
    ):
        yield


@pytest.fixture(autouse=True)
def _keep_test_db_connection_open(keep_test_db_connection_open):
    yield


@pytest.fixture
def agent_definition(db, organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Test Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+1234567890",
        inbound=True,
        description="Test agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )


@pytest.fixture
def simulator_agent(db, organization, workspace):
    return SimulatorAgent.objects.create(
        name="Test Simulator",
        prompt="You are a simulator.",
        voice_provider="elevenlabs",
        voice_name="marissa",
        model="gpt-4",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def dataset_for_scenario(db, organization, user, workspace):
    dataset = Dataset.no_workspace_objects.create(
        name="Test Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.SCENARIO.value,
    )
    col = Column.objects.create(
        dataset=dataset,
        name="situation",
        data_type="text",
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(col.id)]
    dataset.save()

    row = Row.objects.create(dataset=dataset, order=0)
    Cell.objects.create(dataset=dataset, column=col, row=row, value="Test situation")
    return dataset


@pytest.fixture
def scenario(db, organization, workspace, dataset_for_scenario, agent_definition):
    return Scenarios.objects.create(
        name="Test Scenario",
        description="desc",
        source="src",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        dataset=dataset_for_scenario,
        agent_definition=agent_definition,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def run_test(db, organization, workspace, agent_definition, scenario, simulator_agent):
    rt = RunTest.objects.create(
        name="Test Run",
        description="desc",
        agent_definition=agent_definition,
        simulator_agent=simulator_agent,
        organization=organization,
        workspace=workspace,
    )
    rt.scenarios.add(scenario)
    return rt


@pytest.fixture
def test_execution(db, run_test, simulator_agent, agent_definition):
    return TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        simulator_agent=simulator_agent,
        agent_definition=agent_definition,
    )


@pytest.fixture
def call_execution(db, test_execution, scenario):
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        phone_number="+1234567890",
        status=CallExecution.CallStatus.COMPLETED,
        service_provider_call_id="vapi-test-123",
        call_metadata={"call_direction": "outbound"},
    )


def test_call_execution_serializer_ignores_missing_scenario_row(call_execution):
    call_execution.call_metadata = {"row_id": str(uuid4())}

    serializer = CallExecutionDetailSerializer(
        call_execution,
        context={
            "rows_map": {},
            "columns_by_dataset": {},
            "cells_by_row": {},
            "snapshots_by_call": {},
        },
    )

    assert serializer.data["scenario_columns"] == {}


def test_call_execution_serializer_exposes_raw_simulation_metrics(call_execution):
    call_execution.duration_seconds = 42
    call_execution.response_time_ms = 1234
    call_execution.avg_agent_latency_ms = 567
    call_execution.cost_cents = 89
    call_execution.customer_cost_cents = 123
    call_execution.save(
        update_fields=[
            "duration_seconds",
            "response_time_ms",
            "avg_agent_latency_ms",
            "cost_cents",
            "customer_cost_cents",
        ]
    )

    data = CallExecutionDetailSerializer(call_execution).data

    assert data["duration"] == 42
    assert data["duration_seconds"] == 42
    assert data["response_time"] == 1.234
    assert data["response_time_ms"] == 1234
    assert data["avg_agent_latency"] == 567
    assert data["avg_agent_latency_ms"] == 567
    assert data["cost_cents"] == 89
    assert data["customer_cost_cents"] == 123


def _fake_log_payload(body, severity="INFO", category="llm", ts_ms=1_700_000_000_000):
    """Build a VAPI-shaped log payload dict."""
    return {
        "time": ts_ms,
        "level": 30,
        "severityText": severity,
        "body": body,
        "attributes": {"category": category},
    }


@pytest.mark.django_db
@requires_ee_voice
class TestIngestCallLogsHelper:
    """_ingest_call_logs — plain-Python helper extracted from the Temporal
    task so activities can run ingestion inline without chaining a second
    Temporal activity."""

    def test_persists_rows_and_summary_for_customer_source(self, call_execution):
        payloads = [
            _fake_log_payload("first line"),
            _fake_log_payload("second line", severity="WARN", category="model"),
        ]
        with patch("ee.voice.tasks.call_log_tasks.VoiceServiceManager") as MockVSM:
            MockVSM.return_value.iter_call_logs.return_value = iter(payloads)

            ok = _ingest_call_logs(
                str(call_execution.id),
                "https://example.com/log",
                source=CallLogEntry.LogSource.CUSTOMER,
            )

        assert ok is True
        rows = CallLogEntry.objects.filter(call_execution=call_execution)
        assert rows.count() == 2
        assert set(rows.values_list("source", flat=True)) == {
            CallLogEntry.LogSource.CUSTOMER
        }

        call_execution.refresh_from_db()
        assert call_execution.customer_logs_summary["total_entries"] == 2

    def test_customer_vs_agent_summary_field(self, call_execution):
        with patch("ee.voice.tasks.call_log_tasks.VoiceServiceManager") as MockVSM:
            MockVSM.return_value.iter_call_logs.return_value = iter(
                [_fake_log_payload("x")]
            )
            _ingest_call_logs(
                str(call_execution.id),
                "https://example.com/log",
                source=CallLogEntry.LogSource.AGENT,
            )

        call_execution.refresh_from_db()
        # AGENT source populates logs_summary (not customer_logs_summary)
        assert call_execution.logs_summary == {
            "total_entries": 1,
            "level_counts": {"30": 1},
            "category_counts": {"llm": 1},
            "last_logged_at": call_execution.logs_summary["last_logged_at"],
        }
        assert not call_execution.customer_logs_summary

    def test_missing_call_execution_returns_false_without_raising(self, db):
        # Non-existent call id should be handled gracefully (False return)
        # so the caller's own persistence doesn't get rolled back.
        ok = _ingest_call_logs(
            "00000000-0000-0000-0000-000000000000",
            "https://example.com/log",
            source=CallLogEntry.LogSource.CUSTOMER,
        )
        assert ok is False

    def test_helper_takes_no_payload_key(self, call_execution):
        # The helper resolves the key itself; no caller can pass a bearer.
        assert "api_key" not in inspect.signature(_ingest_call_logs).parameters
        with pytest.raises(TypeError):
            _ingest_call_logs(
                str(call_execution.id),
                "https://example.com/log",
                call_id="c",
                api_key="x",
            )


# ============================================================================
# ingest_call_logs_task — legacy wrapper forwards to helper
# ============================================================================


@pytest.mark.django_db
@requires_ee_voice
def test_ingest_call_logs_task_delegates_to_helper(call_execution):
    """The Temporal-decorated wrapper must remain a thin pass-through so the
    legacy TestExecutor code path continues working. Run it on an empty
    iterator — the wrapper's only job is to forward args to the helper."""
    with patch("ee.voice.tasks.call_log_tasks.VoiceServiceManager") as MockVSM:
        MockVSM.return_value.iter_call_logs.return_value = iter([])
        ok = ingest_call_logs_task(
            str(call_execution.id),
            "https://example.com/log",
            verify_ssl=False,
            source=CallLogEntry.LogSource.CUSTOMER,
        )

    assert ok is True
    MockVSM.return_value.iter_call_logs.assert_called_once()
    call_kwargs = MockVSM.return_value.iter_call_logs.call_args.kwargs
    assert call_kwargs["url"] == "https://example.com/log"
    assert call_kwargs["verify_ssl"] is False


def _log_version(agent, provider):
    return AgentVersion.objects.create(
        agent_definition=agent,
        organization=agent.organization,
        workspace=agent.workspace,
        configuration_snapshot={"provider": provider, "assistant_id": "log-assistant"},
    )


@pytest.fixture
def log_version(call_execution, agent_definition):
    version = _log_version(agent_definition, "vapi")
    execution = call_execution.test_execution
    execution.agent_version = version
    execution.save(update_fields=["agent_version"])
    return version


def _assert_log_download(call_execution, expected_key, *, call_id="call-1", **kwargs):
    url = "https://example.com/call.log.gz"
    with patch("ee.voice.tasks.call_log_tasks.VoiceServiceManager") as manager:
        download = manager.return_value.iter_call_logs
        download.return_value = iter(())
        assert ingest_call_logs_task(
            str(call_execution.pk),
            url,
            verify_ssl=True,
            source=CallLogEntry.LogSource.CUSTOMER,
            call_id=call_id,
            **kwargs,
        )
        download.assert_called_once_with(
            url=url,
            verify_ssl=True,
            call_id=call_id,
            api_key=expected_key,
            raise_on_error=True,
        )


def _bind_log_key(version, key):
    """Bind a key to the version. The marker embeds the row's revision and the
    version's scope, so call this after the last change to either."""
    from simulate.services.voice_binding import MARKER, marker

    row = ProviderCredentials.objects.create(
        agent_version=version,
        provider_type="vapi",
        assistant_id="log-assistant",
        api_key=key,
    )
    row.refresh_from_db()
    version.refresh_from_db()
    snapshot = {
        **version.configuration_snapshot,
        MARKER: marker(version, row, "vapi", "log-assistant", ""),
    }
    AgentVersion.objects.filter(pk=version.pk).update(configuration_snapshot=snapshot)
    version.refresh_from_db()
    return row


@pytest.mark.django_db
@requires_ee_voice
class TestCallLogProviderRouting:
    """The log format is chosen from the agent under test, not only from which
    provider entries happen to exist in the call data."""

    _VAPI_URL = "https://storage.vapi.ai/platform-call.log.gz"
    _RETELL_URL = "https://retell-logs.example.com/customer-call.log"

    def _retell_agent_run(self, call_execution, agent_definition):
        version = _log_version(agent_definition, "retell")
        execution = call_execution.test_execution
        execution.agent_version = version
        execution.save(update_fields=["agent_version"])
        call_execution.provider_call_data = {
            "vapi": {"id": "vapi-call", "artifact": {"logUrl": self._VAPI_URL}},
            "retell": {"call_id": "retell-call", "public_log_url": self._RETELL_URL},
        }
        call_execution.save(update_fields=["provider_call_data"])
        return version

    def test_retell_agent_log_is_read_as_retell_and_stored_as_retell(
        self, call_execution, agent_definition
    ):
        from tracer.models.observability_provider import ProviderChoices

        self._retell_agent_run(call_execution, agent_definition)
        with patch("ee.voice.tasks.call_log_tasks.VoiceServiceManager") as manager:
            manager.return_value.iter_call_logs.return_value = iter(
                [_fake_log_payload("retell line")]
            )
            # The customer-artifact dispatch passes neither provider nor call id.
            assert ingest_call_logs_task(
                str(call_execution.pk),
                self._RETELL_URL,
                source=CallLogEntry.LogSource.CUSTOMER,
            )

        manager.assert_called_once_with(system_voice_provider=ProviderChoices.RETELL)
        manager.return_value.iter_call_logs.assert_called_once_with(
            url=self._RETELL_URL,
            verify_ssl=False,
            call_id=None,
            api_key=None,
            raise_on_error=True,
        )
        rows = CallLogEntry.objects.filter(call_execution=call_execution)
        assert list(rows.values_list("provider", flat=True)) == [
            CallLogEntry.Provider.RETELL
        ]

    def test_vapi_url_in_call_data_is_still_read_as_vapi(
        self, call_execution, agent_definition
    ):
        from tracer.models.observability_provider import ProviderChoices

        self._retell_agent_run(call_execution, agent_definition)
        with patch("ee.voice.tasks.call_log_tasks.VoiceServiceManager") as manager:
            manager.return_value.iter_call_logs.return_value = iter(
                [_fake_log_payload("vapi line")]
            )
            assert ingest_call_logs_task(
                str(call_execution.pk),
                self._VAPI_URL,
                source=CallLogEntry.LogSource.CUSTOMER,
            )

        manager.assert_called_once_with(system_voice_provider=ProviderChoices.VAPI)
        rows = CallLogEntry.objects.filter(call_execution=call_execution)
        assert list(rows.values_list("provider", flat=True)) == [
            CallLogEntry.Provider.VAPI
        ]

    def test_retell_call_id_never_resolves_a_vapi_key(
        self, call_execution, agent_definition
    ):
        self._retell_agent_run(call_execution, agent_definition)
        with (
            patch("ee.voice.tasks.call_log_tasks._call_log_key") as key,
            patch("ee.voice.tasks.call_log_tasks.VoiceServiceManager") as manager,
        ):
            manager.return_value.iter_call_logs.return_value = iter(())
            assert ingest_call_logs_task(
                str(call_execution.pk),
                self._RETELL_URL,
                source=CallLogEntry.LogSource.CUSTOMER,
                call_id="retell-call",
            )
        key.assert_not_called()
        assert manager.return_value.iter_call_logs.call_args.kwargs["api_key"] is None

    def test_malformed_provider_log_is_persisted_as_ingestion_error(
        self, call_execution, agent_definition
    ):
        self._retell_agent_run(call_execution, agent_definition)
        full = gzip.compress(b"INFO line\n" * 200)
        truncated = Mock(status_code=200, content=full[: len(full) // 2])
        with (
            patch("tfc.utils.ssrf_httpx.refuse_internal_name"),
            patch("tfc.utils.ssrf_guard.safe_fetch", return_value=truncated),
        ):
            assert (
                ingest_call_logs_task(
                    str(call_execution.pk),
                    self._RETELL_URL,
                    source=CallLogEntry.LogSource.CUSTOMER,
                )
                is False
            )

        call_execution.refresh_from_db()
        summary = call_execution.customer_logs_summary
        assert summary["total_entries"] == 0
        assert summary["error"] == "Provider returned a malformed compressed call log."
        assert not CallLogEntry.objects.filter(call_execution=call_execution).exists()


@pytest.mark.django_db
@requires_ee_voice
class TestCallLogCredentials:
    def test_default_task_verifies_authenticated_download(
        self, call_execution, log_version, monkeypatch
    ):
        monkeypatch.setenv("VAPI_API_KEY", "service-key")
        agent = log_version.agent_definition
        agent.provider = "vapi"
        agent.api_key = "definition"
        agent.save(update_fields=["provider", "api_key"])
        _bind_log_key(log_version, "bound-key")
        legacy_url = "https://example.com/call.log.gz"
        responses = [
            Mock(status_code=401),
            Mock(status_code=200, content=gzip.compress(b"{}\n")),
        ]
        with patch(
            "tracer.utils.vapi_recording.safe_fetch", side_effect=responses
        ) as fetch:
            assert ingest_call_logs_task(
                str(call_execution.pk), legacy_url, call_id="call-1"
            )

        authenticated, legacy = fetch.call_args_list
        assert authenticated.args == ("https://api.vapi.ai/call/call-1/call-logs",)
        assert authenticated.kwargs["method"] == "GET"
        assert authenticated.kwargs["headers"] == {"Authorization": "Bearer bound-key"}
        assert "verify" not in authenticated.kwargs
        assert legacy.args == (legacy_url,)
        assert legacy.kwargs["method"] == "GET"
        assert "headers" not in legacy.kwargs
        assert "verify" not in legacy.kwargs

    def test_keyless_task_reads_execution_pin(self, call_execution, log_version):
        agent = log_version.agent_definition
        agent.provider = "retell"
        agent.save(update_fields=["provider"])
        ProviderCredentials.objects.create(
            agent_version=_log_version(agent, "retell"),
            provider_type="retell",
            api_key="newer",
        )
        ProviderCredentials.objects.create(
            agent_version=log_version, provider_type="vapi", api_key="pinned"
        )
        _assert_log_download(call_execution, "pinned")
        _assert_log_download(call_execution, None, call_id=None)

    @pytest.mark.parametrize(
        "stored, enforced, expected",
        [
            ("bound", True, "rotated"),
            ("bound", False, "rotated"),
            ("unstamped", True, None),
            (None, False, None),
        ],
    )
    def test_queued_payload_key_is_ignored(
        self, call_execution, log_version, settings, stored, enforced, expected
    ):
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
        if stored == "bound":
            _bind_log_key(log_version, "rotated")
        elif stored == "unstamped":
            ProviderCredentials.objects.create(
                agent_version=log_version, provider_type="vapi", api_key="rotated"
            )
        _assert_log_download(call_execution, expected, api_key="queued")

    @pytest.mark.parametrize("enforced", [False, True])
    def test_definition_key_is_never_a_bearer(
        self, call_execution, log_version, settings, monkeypatch, enforced
    ):
        monkeypatch.setenv("VAPI_API_KEY", "service-key")
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
        agent = log_version.agent_definition
        agent.provider = "vapi"
        agent.api_key = "definition"
        agent.save(update_fields=["provider", "api_key"])
        legacy_url = "https://example.com/call.log.gz"
        with patch(
            "tracer.utils.vapi_recording.safe_fetch",
            return_value=Mock(status_code=200, content=gzip.compress(b"{}\n")),
        ) as fetch:
            assert ingest_call_logs_task(
                str(call_execution.pk), legacy_url, call_id="call-1"
            )

        (only,) = fetch.call_args_list
        assert only.args == (legacy_url,)
        assert only.kwargs["method"] == "GET"
        assert "headers" not in only.kwargs

    def test_bound_key_follows_the_exact_pin(
        self, call_execution, log_version, settings
    ):
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = True
        _bind_log_key(log_version, "pinned")
        newer = _log_version(log_version.agent_definition, "vapi")
        _bind_log_key(newer, "newer")
        _assert_log_download(call_execution, "pinned")

    @pytest.mark.parametrize("enforced, expected", [(False, "pinned"), (True, None)])
    def test_unstamped_key_is_refused_when_enforced(
        self, call_execution, log_version, settings, enforced, expected
    ):
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = enforced
        ProviderCredentials.objects.create(
            agent_version=log_version, provider_type="vapi", api_key="pinned"
        )
        _assert_log_download(call_execution, expected)

    def test_owner_refusal_never_reads_the_legacy_key(
        self, call_execution, log_version, workspace, settings
    ):
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
        _bind_log_key(log_version, "bound-key")
        other = Workspace.objects.create(
            name="Other workspace",
            organization=workspace.organization,
            created_by=workspace.created_by,
        )
        AgentVersion.objects.filter(pk=log_version.pk).update(workspace=other)
        with patch("ee.voice.tasks.call_log_tasks._vapi_log_key") as legacy:
            _assert_log_download(call_execution, None)
            legacy.assert_not_called()

    def test_keyless_version_has_no_bearer(self, call_execution, log_version, settings):
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
        AgentVersionSetup.objects.create(
            agent_version=log_version, agent_kind="source", status="stored"
        )
        with patch("ee.voice.tasks.call_log_tasks._vapi_log_key") as legacy:
            _assert_log_download(call_execution, None)
            legacy.assert_not_called()

    @pytest.mark.parametrize(
        "test_pin, call_pin, expected",
        [(None, "v", "pinned"), ("v", "other", None)],
    )
    def test_call_pin_is_used_when_the_execution_has_none(
        self, call_execution, log_version, test_pin, call_pin, expected
    ):
        execution = call_execution.test_execution
        execution.agent_version = log_version if test_pin == "v" else None
        execution.save(update_fields=["agent_version"])
        call_execution.agent_version = (
            log_version
            if call_pin == "v"
            else _log_version(log_version.agent_definition, "vapi")
        )
        call_execution.save(update_fields=["agent_version"])
        _bind_log_key(log_version, "pinned")
        _assert_log_download(call_execution, expected)

    def test_no_execution_pin_uses_legacy_url(self, call_execution):
        _assert_log_download(call_execution, None)

    @pytest.mark.parametrize("target", ["definition", "version"])
    def test_other_organization_is_refused_before_decryption(
        self, call_execution, log_version, target
    ):
        record = log_version if target == "version" else log_version.agent_definition
        record.organization = Organization.objects.create(name="Other organization")
        record.workspace = None
        record.save(update_fields=["organization", "workspace"])
        ProviderCredentials.objects.create(
            agent_version=log_version, provider_type="vapi", api_key="pinned"
        )
        with patch.object(ProviderCredentials, "get_api_key") as decrypt:
            _assert_log_download(call_execution, None)
            decrypt.assert_not_called()

    @pytest.mark.parametrize(
        "run_ws, definition_ws, version_ws, expected",
        [
            ("default", None, "default", "pinned"),
            (None, "default", None, "pinned"),
            ("named", "named", "named", "pinned"),
            ("default", "default", "named", None),
            (None, "named", None, None),
            ("named", None, "named", None),
            ("named", "named", None, None),
            ("named", "other", "named", None),
        ],
    )
    def test_pin_workspace_scope(
        self,
        call_execution,
        log_version,
        workspace,
        run_ws,
        definition_ws,
        version_ws,
        expected,
    ):
        scopes = {None: None, "default": workspace}
        for name in ("named", "other"):
            scopes[name] = Workspace.objects.create(
                name=name,
                organization=workspace.organization,
                created_by=workspace.created_by,
            )
        run = call_execution.test_execution.run_test
        agent = log_version.agent_definition
        for record, scope in (
            (run, run_ws),
            (agent, definition_ws),
            (log_version, version_ws),
        ):
            record.workspace = scopes[scope]
            record.save(update_fields=["workspace"])
        ProviderCredentials.objects.create(
            agent_version=log_version, provider_type="vapi", api_key="pinned"
        )
        _assert_log_download(call_execution, expected)

    @pytest.mark.parametrize(
        "provider, stored_key, expected",
        [
            ("vapi", "", None),
            ("vapi", "enc::not-ciphertext", None),
            ("retell", "other-provider", None),
        ],
    )
    def test_definition_key_is_never_read_for_vapi_row(
        self, call_execution, log_version, provider, stored_key, expected
    ):
        agent = log_version.agent_definition
        agent.provider = "vapi"
        agent.api_key = "definition"
        agent.save(update_fields=["provider", "api_key"])
        row = ProviderCredentials.objects.create(
            agent_version=log_version,
            provider_type=provider,
            api_key="" if stored_key.startswith("enc::") else stored_key,
        )
        if stored_key.startswith("enc::"):
            ProviderCredentials.no_workspace_objects.filter(pk=row.pk).update(
                api_key=stored_key
            )
        _assert_log_download(call_execution, expected)

    @pytest.mark.parametrize("snapshot_provider", ["bland", ""])
    def test_storage_label_does_not_prove_provider(
        self, call_execution, log_version, snapshot_provider
    ):
        agent = log_version.agent_definition
        agent.provider = "vapi"
        agent.save(update_fields=["provider"])
        log_version.configuration_snapshot = {"provider": snapshot_provider}
        log_version.save(update_fields=["configuration_snapshot"])
        ProviderCredentials.objects.create(
            agent_version=log_version, provider_type="vapi", api_key="bland-key"
        )
        _assert_log_download(call_execution, None)

    @pytest.mark.parametrize(
        "assistant, expected", [("log-assistant", "legacy"), ("other-assistant", None)]
    )
    def test_unversioned_row_must_match_pin(
        self, call_execution, log_version, assistant, expected
    ):
        ProviderCredentials.objects.create(
            agent_definition=log_version.agent_definition,
            provider_type="vapi",
            assistant_id=assistant,
            api_key="legacy",
        )
        _assert_log_download(call_execution, expected)

    @pytest.mark.parametrize(
        "provider, expected", [("vapi", "migrated"), ("bland", None)]
    )
    def test_migrated_row_checks_its_owning_version(
        self, call_execution, log_version, provider, expected
    ):
        agent = log_version.agent_definition
        ProviderCredentials.objects.create(
            agent_definition=agent,
            agent_version=_log_version(agent, provider),
            provider_type="vapi",
            api_key="migrated",
        )
        _assert_log_download(call_execution, expected)

    def test_migrated_owner_in_other_workspace_is_not_decrypted(
        self, call_execution, log_version, workspace
    ):
        agent = log_version.agent_definition
        owner = _log_version(agent, "vapi")
        owner.workspace = Workspace.objects.create(
            name="Other workspace",
            organization=workspace.organization,
            created_by=workspace.created_by,
        )
        owner.save(update_fields=["workspace"])
        ProviderCredentials.objects.create(
            agent_definition=agent,
            agent_version=owner,
            provider_type="vapi",
            api_key="migrated",
        )
        with patch.object(
            ProviderCredentials, "get_api_key", return_value=""
        ) as decrypt:
            _assert_log_download(call_execution, None)
            decrypt.assert_not_called()

    def test_row_bound_to_a_sibling_version_is_never_read(
        self, call_execution, log_version, settings
    ):
        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
        agent = log_version.agent_definition
        row = _bind_log_key(_log_version(agent, "vapi"), "sibling-key")
        # The sibling's row keeps the definition link 0076 left on it.
        ProviderCredentials.objects.filter(pk=row.pk).update(agent_definition=agent)
        _assert_log_download(call_execution, None)

    def test_stamped_pin_with_a_drifted_binding_has_no_bearer(
        self, call_execution, log_version, settings
    ):
        from simulate.services.voice_binding import Reason, Refused

        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
        _bind_log_key(log_version, "pinned")
        with patch(
            "simulate.services.voice_binding.resolve_voice_binding",
            return_value=Refused(Reason.AMBIGUOUS),
        ):
            _assert_log_download(call_execution, None)

    @pytest.mark.parametrize(
        "reason",
        ["SOURCE", "OWNER", "UNREADABLE", "MOVED", "TARGET", "MASK"],
    )
    def test_other_refusals_never_reach_the_legacy_reader(
        self, call_execution, log_version, settings, reason
    ):
        from simulate.services.voice_binding import Reason, Refused

        settings.VOICE_CREDENTIAL_REENTRY_ENFORCED = False
        ProviderCredentials.objects.create(
            agent_version=log_version, provider_type="vapi", api_key="pinned"
        )
        with (
            patch(
                "simulate.services.voice_binding.resolve_voice_binding",
                return_value=Refused(Reason[reason]),
            ),
            patch("ee.voice.tasks.call_log_tasks._vapi_log_key") as legacy,
        ):
            _assert_log_download(call_execution, None)
            legacy.assert_not_called()

    def test_definition_must_come_from_the_execution_or_its_run(
        self, call_execution, log_version
    ):
        _bind_log_key(log_version, "pinned")
        execution = call_execution.test_execution
        TestExecution.objects.filter(pk=execution.pk).update(agent_definition=None)
        RunTest.objects.filter(pk=execution.run_test_id).update(agent_definition=None)
        with patch("simulate.services.voice_binding.resolve_voice_binding") as resolve:
            _assert_log_download(call_execution, None)
            resolve.assert_not_called()

    def test_run_definition_is_used_when_the_execution_has_none(
        self, call_execution, log_version
    ):
        _bind_log_key(log_version, "pinned")
        execution = call_execution.test_execution
        TestExecution.objects.filter(pk=execution.pk).update(agent_definition=None)
        _assert_log_download(call_execution, "pinned")

    def test_ignored_payload_key_is_logged_without_its_value(
        self, call_execution, log_version
    ):
        with patch("ee.voice.tasks.call_log_tasks.logger") as log:
            _assert_log_download(call_execution, None, api_key="queued-secret")
        log.warning.assert_any_call("call_log_payload_key_ignored")
        assert "queued-secret" not in repr(log.mock_calls)


@requires_ee_voice
def test_temporal_worker_imports_call_log_activity_module():
    from tfc.temporal.common.registry import (
        TEMPORAL_ACTIVITY_MODULES,
        _import_temporal_activity_modules,
    )
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY

    assert "ee.voice.tasks.call_log_tasks" in TEMPORAL_ACTIVITY_MODULES

    _import_temporal_activity_modules()

    assert _ACTIVITY_REGISTRY["ingest_call_logs_task"]["queue"] == "tasks_l"


# ============================================================================
# CallExecutionLogsView — empty result returns 200, not 400
# ============================================================================


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestCallExecutionLogsViewEmpty:
    """Regression guard for TH-4335: the reader used to return HTTP 400
    ("No logs found") on an empty queryset, which the frontend can't tell
    apart from a real error. Empty now returns 200 with an empty page."""

    URL_TEMPLATE = "/simulate/call-executions/{}/logs/"

    def test_returns_200_with_empty_results_when_no_logs(
        self, auth_client, call_execution
    ):
        url = self.URL_TEMPLATE.format(call_execution.id)
        response = auth_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        # Paginated response shape: {count, next, previous, results: {...}}
        assert payload.get("count", 0) == 0
        # The inner `results` dict carries the logs array + source marker
        inner = payload.get("results") or {}
        assert inner.get("results") == []
        assert inner.get("ingestion_pending") is False

    def test_returns_persisted_customer_logs(self, auth_client, call_execution):
        CallLogEntry.objects.create(
            call_execution=call_execution,
            source=CallLogEntry.LogSource.CUSTOMER,
            provider=CallLogEntry.Provider.VAPI,
            logged_at=timezone.now(),
            level=30,
            severity_text="INFO",
            category="model",
            body="first line",
            attributes={"category": "model"},
            payload={"body": "first line", "attributes": {"category": "model"}},
        )

        response = auth_client.get(self.URL_TEMPLATE.format(call_execution.id))

        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        inner = payload.get("results") or {}
        assert payload.get("count") == 1
        assert inner.get("source") == CallLogEntry.LogSource.CUSTOMER
        assert inner.get("ingestion_pending") is False
        assert inner.get("results")[0]["body"] == "first line"

    def test_lazy_backfill_without_ee_returns_empty_completed(
        self, auth_client, call_execution, monkeypatch
    ):
        call_execution.provider_call_data = {
            "vapi": {"artifact": {"logUrl": "https://example.com/call.log.gz"}}
        }
        call_execution.save(update_fields=["provider_call_data"])

        original_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "ee.voice.tasks.call_log_tasks":
                raise ImportError("No module named 'ee'")
            return original_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)

        response = auth_client.get(self.URL_TEMPLATE.format(call_execution.id))

        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        inner = payload.get("results") or {}
        assert payload.get("count", 0) == 0
        assert inner.get("results") == []
        assert inner.get("ingestion_pending") is False

        call_execution.refresh_from_db()
        assert call_execution.customer_log_url == "https://example.com/call.log.gz"
        assert call_execution.customer_logs_summary["total_entries"] == 0
        assert (
            call_execution.customer_logs_summary["skipped_reason"]
            == "ee_voice_not_available"
        )

    @requires_ee_voice
    @pytest.mark.parametrize("call_id", ["customer-call-123", None])
    def test_lazy_backfill_dispatches_when_provider_log_url_exists(
        self, auth_client, call_execution, agent_definition, call_id
    ):
        execution = call_execution.test_execution
        execution.agent_version = agent_definition.versions.create(
            organization=agent_definition.organization,
            workspace=agent_definition.workspace,
            configuration_snapshot={"provider": "vapi"},
        )
        execution.save(update_fields=["agent_version"])
        vapi = {"artifact": {"logUrl": "https://example.com/call.log.gz"}}
        if call_id:
            vapi["id"] = call_id
        call_execution.provider_call_data = {"vapi": vapi}
        call_execution.save(update_fields=["provider_call_data"])

        with (
            patch(
                "ee.voice.tasks.call_log_tasks.ingest_call_logs_task.apply_async"
            ) as apply_async,
            patch(
                "simulate.views.run_test.resolve_api_key_for_version",
                return_value="fixture-provider-key",
            ) as resolve_key,
        ):
            response = auth_client.get(self.URL_TEMPLATE.format(call_execution.id))

        assert response.status_code == status.HTTP_200_OK
        resolve_key.assert_not_called()
        apply_async.assert_called_once_with(
            args=(str(call_execution.id), "https://example.com/call.log.gz"),
            kwargs={
                "verify_ssl": False,
                "source": CallLogEntry.LogSource.CUSTOMER,
                "call_id": call_id,
            },
        )
        call_execution.refresh_from_db()
        assert call_execution.customer_log_url == "https://example.com/call.log.gz"
        assert call_execution.logs_ingested_at is not None

        payload = response.json()
        assert payload.get("count", 0) == 0
        inner = payload.get("results") or {}
        assert inner.get("results") == []
        assert inner.get("ingestion_pending") is True

    @requires_ee_voice
    def test_lazy_backfill_reads_retell_log_for_a_retell_agent(
        self, auth_client, call_execution, agent_definition
    ):
        version = _log_version(agent_definition, "retell")
        execution = call_execution.test_execution
        execution.agent_version = version
        execution.save(update_fields=["agent_version"])
        retell_url = "https://retell-logs.example.com/customer-call.log"
        call_execution.provider_call_data = {
            "vapi": {
                "id": "vapi-call",
                "artifact": {"logUrl": "https://storage.vapi.ai/platform.log.gz"},
            },
            "retell": {"call_id": "retell-call", "public_log_url": retell_url},
        }
        call_execution.save(update_fields=["provider_call_data"])

        with patch(
            "ee.voice.tasks.call_log_tasks.ingest_call_logs_task.apply_async"
        ) as apply_async:
            response = auth_client.get(self.URL_TEMPLATE.format(call_execution.id))

        assert response.status_code == status.HTTP_200_OK
        apply_async.assert_called_once_with(
            args=(str(call_execution.id), retell_url),
            kwargs={
                "verify_ssl": False,
                "source": CallLogEntry.LogSource.CUSTOMER,
                "call_id": "retell-call",
            },
        )
        call_execution.refresh_from_db()
        assert call_execution.customer_log_url == retell_url

    @requires_ee_voice
    def test_stale_ingestion_attempt_is_not_pending_forever(
        self, auth_client, call_execution
    ):
        call_execution.customer_log_url = "https://example.com/call.log.gz"
        call_execution.logs_ingested_at = timezone.now() - timedelta(minutes=10)
        call_execution.save(update_fields=["customer_log_url", "logs_ingested_at"])

        with patch(
            "ee.voice.tasks.call_log_tasks.ingest_call_logs_task.apply_async"
        ) as apply_async:
            response = auth_client.get(self.URL_TEMPLATE.format(call_execution.id))

        assert response.status_code == status.HTTP_200_OK
        apply_async.assert_not_called()
        payload = response.json()
        assert payload.get("count", 0) == 0
        inner = payload.get("results") or {}
        assert inner.get("results") == []
        assert inner.get("ingestion_pending") is False

    @pytest.mark.e2e
    @requires_ee_voice
    def test_e2e_first_open_pending_then_ingested_rows_are_returned(
        self, auth_client, call_execution
    ):
        """E2E-style API flow: first drawer open starts ingestion, second open
        returns persisted logs after the ingestion task has completed."""

        call_execution.provider_call_data = {
            "vapi": {"artifact": {"logUrl": "https://example.com/call.log.gz"}}
        }
        call_execution.save(update_fields=["provider_call_data"])

        with patch(
            "ee.voice.tasks.call_log_tasks.ingest_call_logs_task.apply_async"
        ) as apply_async:
            first_response = auth_client.get(
                self.URL_TEMPLATE.format(call_execution.id)
            )

        assert first_response.status_code == status.HTTP_200_OK
        apply_async.assert_called_once()
        assert first_response.json()["results"]["ingestion_pending"] is True

        CallLogEntry.objects.create(
            call_execution=call_execution,
            source=CallLogEntry.LogSource.CUSTOMER,
            provider=CallLogEntry.Provider.VAPI,
            logged_at=timezone.now(),
            level=40,
            severity_text="ERROR",
            category="webhook",
            body="provider webhook failed",
            attributes={"category": "webhook"},
            payload={"body": "provider webhook failed"},
        )
        call_execution.refresh_from_db()
        call_execution.customer_logs_summary = {
            "total_entries": 1,
            "level_counts": {"40": 1},
            "category_counts": {"webhook": 1},
        }
        call_execution.save(update_fields=["customer_logs_summary"])

        second_response = auth_client.get(self.URL_TEMPLATE.format(call_execution.id))

        assert second_response.status_code == status.HTTP_200_OK
        payload = second_response.json()
        assert payload["count"] == 1
        assert payload["results"]["ingestion_pending"] is False
        assert payload["results"]["results"][0]["body"] == "provider webhook failed"


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestCallExecutionDetailView:
    URL_TEMPLATE = "/simulate/call-executions/{}/"

    @pytest.mark.parametrize("provider", ["vapi", "livekit", None])
    def test_returns_target_provider_without_relabeling_transport_artifacts(
        self, auth_client, call_execution, agent_definition, provider
    ):
        agent_definition.provider = provider
        agent_definition.save(update_fields=["provider"])
        call_execution.provider_call_data = {
            "livekit": {
                "room_sid": "RM_test",
                "recording": {"stereo": "https://example.com/stereo.wav"},
            }
        }
        call_execution.save(update_fields=["provider_call_data"])

        response = auth_client.get(self.URL_TEMPLATE.format(call_execution.id))

        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        assert payload["provider"] == (provider or "livekit")
        assert payload["attributes"]["raw_log"]["room_sid"] == "RM_test"

    def test_reads_livekit_call_without_recording_or_vapi_key(
        self, auth_client, call_execution, monkeypatch
    ):
        monkeypatch.delenv("VAPI_API_KEY", raising=False)
        call_execution.provider_call_data = {"livekit": {"room_sid": "RM_test"}}
        call_execution.save(update_fields=["provider_call_data"])

        response = auth_client.get(self.URL_TEMPLATE.format(call_execution.id))

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["recordings"] == {}

    def test_reads_stored_vapi_recordings_without_vapi_key(
        self, auth_client, call_execution, monkeypatch
    ):
        monkeypatch.delenv("VAPI_API_KEY", raising=False)
        call_execution.provider_call_data = {
            "vapi": {
                "artifact": {
                    "recording": {
                        "stereoUrl": "https://example.com/stereo.wav",
                        "mono": {"combinedUrl": "https://example.com/combined.wav"},
                    }
                }
            }
        }
        call_execution.save(update_fields=["provider_call_data"])

        response = auth_client.get(self.URL_TEMPLATE.format(call_execution.id))

        assert response.status_code == status.HTTP_200_OK
        assert (
            response.json()["recordings"]["stereo"] == "https://example.com/stereo.wav"
        )
        assert (
            response.json()["recordings"]["combined"]
            == "https://example.com/combined.wav"
        )
