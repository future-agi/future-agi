"""Tests for first-build observability export planning on unscanned source agents."""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace

import pytest
from structlog.testing import capture_logs

from simulate.services import hosted_harness_gateway as gateway_module


def _stub_export_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    *,
    summary_kind: str | None,
    instrumentation: str = "none",
    observability_provider: object | None = None,
) -> None:
    agent = SimpleNamespace(
        id="agent-1",
        workspace="ws-1",
        observability_provider=observability_provider,
    )
    monkeypatch.setattr(
        gateway_module,
        "_bound_agent_definition",
        lambda _job, _payload: agent,
    )
    setup_mod = ModuleType("simulate.services.agent_setup")
    setup_mod.launched_agent_summary = lambda _id, *, agent_version_id: (  # type: ignore[attr-defined]
        SimpleNamespace(kind=summary_kind, instrumentation=instrumentation)
    )
    monkeypatch.setitem(sys.modules, "simulate.services.agent_setup", setup_mod)

    sim_proj = ModuleType("tracer.services.simulation_project")
    sim_proj.ensure_simulation_project = lambda _agent: SimpleNamespace(  # type: ignore[attr-defined]
        workspace_id="ws-1",
        name="fi-simulation-agent-1",
    )
    monkeypatch.setitem(sys.modules, "tracer.services.simulation_project", sim_proj)

    ingest = ModuleType("tracer.services.collector_ingest")
    ingest.get_or_create_export_credentials = (  # type: ignore[attr-defined]
        lambda *, organization_id, workspace_id, agent_definition_id: SimpleNamespace(
            api_key="fi-test-key",
            secret_key="fi-test-secret",
            enabled=True,
        )
    )
    monkeypatch.setitem(sys.modules, "tracer.services.collector_ingest", ingest)


def _job_stub() -> SimpleNamespace:
    return SimpleNamespace(
        id="job-1",
        organization_id="org-1",
        agent_version_id="ver-1",
    )


@pytest.mark.parametrize("source_kind", ["github", "archive"])
def test_first_build_code_agent_exports_on_measuring_snapshot_without_stored_setup(
    settings, monkeypatch, source_kind
):
    snapshot = "alk-hosted-v1"
    settings.ALK_HOSTED_OBSERVABILITY_EXPORT_SNAPSHOTS = [snapshot]
    settings.ALK_HOSTED_OBSERVABILITY_MEASURE_SNAPSHOTS = [snapshot]
    monkeypatch.setenv("ALK_HOSTED_FI_BASE_URL", "https://collector.example.com")
    _stub_export_dependencies(monkeypatch, summary_kind=None, instrumentation="none")

    plan = gateway_module._plan_observability_export(
        _job_stub(),
        {"source": {"kind": source_kind}, "metadata": {"observability_enabled": True}},
        secret_values={},
        selected_snapshot=snapshot,
        allowed_domains=["api.openai.com"],
        max_egress_domains=10,
    )

    assert plan.export == "our_keys"
    assert plan.instrumentation == "none"
    assert plan.project_name == "fi-simulation-agent-1"
    assert plan.collector_url == "https://collector.example.com"
    assert dict(plan.secrets)[gateway_module._INGEST_API_KEY_ALIAS] == "fi-test-key"
    assert plan.egress_domains is not None
    assert "collector.example.com" in plan.egress_domains


def test_first_build_code_agent_warns_setup_pending_when_snapshot_cannot_measure(
    settings, monkeypatch
):
    snapshot = "alk-hosted-v1"
    settings.ALK_HOSTED_OBSERVABILITY_EXPORT_SNAPSHOTS = [snapshot]
    settings.ALK_HOSTED_OBSERVABILITY_MEASURE_SNAPSHOTS = []
    _stub_export_dependencies(monkeypatch, summary_kind=None, instrumentation="none")

    with capture_logs() as logs:
        plan = gateway_module._plan_observability_export(
            _job_stub(),
            {"source": {"kind": "github"}, "metadata": {"observability_enabled": True}},
            secret_values={},
            selected_snapshot=snapshot,
            allowed_domains=[],
            max_egress_domains=None,
        )

    assert plan == gateway_module._ExportPlan()
    (entry,) = [
        row for row in logs if row["event"] == "observability_export_unavailable"
    ]
    assert entry["reason"] == "setup_pending"
    assert entry["log_level"] == "warning"


def test_first_build_code_agent_warns_setup_pending_when_provider_enabled_on_agent(
    settings, monkeypatch
):
    snapshot = "alk-hosted-v1"
    settings.ALK_HOSTED_OBSERVABILITY_EXPORT_SNAPSHOTS = [snapshot]
    settings.ALK_HOSTED_OBSERVABILITY_MEASURE_SNAPSHOTS = []
    provider = SimpleNamespace(enabled=True, deleted=False)
    _stub_export_dependencies(
        monkeypatch,
        summary_kind=None,
        instrumentation="none",
        observability_provider=provider,
    )

    with capture_logs() as logs:
        plan = gateway_module._plan_observability_export(
            _job_stub(),
            {"source": {"kind": "github"}, "metadata": {}},
            secret_values={},
            selected_snapshot=snapshot,
            allowed_domains=[],
            max_egress_domains=None,
        )

    assert plan == gateway_module._ExportPlan()
    (entry,) = [
        row for row in logs if row["event"] == "observability_export_unavailable"
    ]
    assert entry["reason"] == "setup_pending"
    assert entry["log_level"] == "warning"


def test_first_build_code_agent_quietly_skips_when_observability_not_requested(
    settings, monkeypatch
):
    snapshot = "alk-hosted-v1"
    settings.ALK_HOSTED_OBSERVABILITY_EXPORT_SNAPSHOTS = [snapshot]
    settings.ALK_HOSTED_OBSERVABILITY_MEASURE_SNAPSHOTS = []
    _stub_export_dependencies(monkeypatch, summary_kind=None, instrumentation="none")

    with capture_logs() as logs:
        plan = gateway_module._plan_observability_export(
            _job_stub(),
            {"source": {"kind": "github"}, "metadata": {}},
            secret_values={},
            selected_snapshot=snapshot,
            allowed_domains=[],
            max_egress_domains=None,
        )

    assert plan == gateway_module._ExportPlan()
    (entry,) = [
        row for row in logs if row["event"] == "observability_export_unavailable"
    ]
    assert entry["reason"] == "not_instrumented"
    assert entry["log_level"] == "info"


@pytest.mark.parametrize(
    ("summary_kind", "source_kind"),
    [("hosted", "github"), (None, "vapi"), (None, None)],
)
def test_non_source_agents_still_refuse_quietly_as_not_source(
    settings, monkeypatch, summary_kind, source_kind
):
    snapshot = "alk-hosted-v1"
    settings.ALK_HOSTED_OBSERVABILITY_EXPORT_SNAPSHOTS = [snapshot]
    settings.ALK_HOSTED_OBSERVABILITY_MEASURE_SNAPSHOTS = [snapshot]
    _stub_export_dependencies(
        monkeypatch, summary_kind=summary_kind, instrumentation="none"
    )
    payload = {"source": {"kind": source_kind}} if source_kind else {}

    with capture_logs() as logs:
        plan = gateway_module._plan_observability_export(
            _job_stub(),
            payload,
            secret_values={},
            selected_snapshot=snapshot,
            allowed_domains=[],
            max_egress_domains=None,
        )

    assert plan == gateway_module._ExportPlan()
    (entry,) = [
        row for row in logs if row["event"] == "observability_export_unavailable"
    ]
    assert entry["reason"] == "not_source"
    assert entry["log_level"] == "info"
