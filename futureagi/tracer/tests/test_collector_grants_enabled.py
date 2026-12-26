"""Tests for collector_grants_enabled() resolution and backend enforcement."""

import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.test import override_settings
from rest_framework.test import APIRequestFactory

from simulate.services import agent_setup
from tfc.capabilities import service as capabilities_service
from tfc.capabilities import testing as capability_testing
from tfc.licensing.types import DeploymentFlavor, DeploymentLocation
from tracer.services import collector_ingest as ci
from tracer.services import observability_switch as obs_switch
from tracer.services.collector_ingest import collector_grants_enabled
from tracer.utils import observability_provider as op
from tracer.views.observability_provider import ObservabilityProviderViewSet

preserve_capability_service = capability_testing.preserve_capability_service


def _sample_span():
    project = SimpleNamespace(
        id=SimpleNamespace(hex="0" * 32),
        name="pull-vapi",
        trace_type="observe",
        organization_id="org-1",
        workspace_id="ws-1",
    )
    return SimpleNamespace(
        project=project,
        trace=SimpleNamespace(id=SimpleNamespace(hex="f" * 32)),
        name="Vapi Call Log",
        input=None,
        output=None,
        start_time=None,
        end_time=None,
        status="OK",
        span_attributes={"raw_log": {"id": "call_1"}, "call.status": "completed"},
    )


@pytest.mark.unit
def test_collector_grants_defaults_off_on_self_hosted(
    preserve_capability_service, monkeypatch
):
    monkeypatch.delenv("COLLECTOR_SERVICE_GRANTS_ENABLED", raising=False)
    capabilities_service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
    )
    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=None):
        assert collector_grants_enabled() is False


@pytest.mark.unit
def test_collector_grants_defaults_on_for_cloud(
    preserve_capability_service, monkeypatch
):
    monkeypatch.delenv("COLLECTOR_SERVICE_GRANTS_ENABLED", raising=False)
    capabilities_service.configure(
        flavor=DeploymentFlavor.CLOUD,
        location=DeploymentLocation.CLOUD,
    )
    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=None):
        assert collector_grants_enabled() is True


@pytest.mark.unit
@pytest.mark.parametrize(
    ("env_value", "expected"),
    [
        ("true", True),
        ("1", True),
        ("yes", True),
        ("false", False),
        ("0", False),
        ("no", False),
    ],
)
def test_collector_grants_reads_env_fallback(
    preserve_capability_service, monkeypatch, env_value, expected
):
    monkeypatch.setenv("COLLECTOR_SERVICE_GRANTS_ENABLED", env_value)
    capabilities_service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
    )
    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=None):
        assert collector_grants_enabled() is expected


@pytest.mark.unit
@pytest.mark.parametrize("setting_value", [True, False])
def test_collector_grants_settings_override_env_and_location(
    preserve_capability_service, monkeypatch, setting_value
):
    monkeypatch.setenv(
        "COLLECTOR_SERVICE_GRANTS_ENABLED", "false" if setting_value else "true"
    )
    capabilities_service.configure(
        flavor=DeploymentFlavor.CLOUD,
        location=DeploymentLocation.CLOUD,
    )
    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=setting_value):
        assert collector_grants_enabled() is setting_value


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["setting_false", "env_false"])
def test_export_provider_call_refuses_before_emit_when_grants_disabled(
    preserve_capability_service, monkeypatch, mode
):
    emit = Mock(return_value=1)
    monkeypatch.setattr(ci, "emit_spans_to_collector", emit)
    capabilities_service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
    )

    if mode == "setting_false":
        monkeypatch.setenv("COLLECTOR_SERVICE_GRANTS_ENABLED", "true")
        ctx = override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=False)
    else:
        monkeypatch.setenv("COLLECTOR_SERVICE_GRANTS_ENABLED", "false")
        ctx = override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=None)

    with ctx:
        count = op._export_provider_call_to_collector(_sample_span(), "vapi", "call_1")

    assert count == 0
    emit.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("location", "setting_value", "env_value", "expected"),
    [
        (DeploymentLocation.SELF_HOSTED, None, None, True),
        (DeploymentLocation.CLOUD, None, None, True),
        (DeploymentLocation.SELF_HOSTED, True, None, True),
        (DeploymentLocation.SELF_HOSTED, None, "true", True),
        (DeploymentLocation.SELF_HOSTED, False, None, False),
        (DeploymentLocation.SELF_HOSTED, None, "false", False),
        (DeploymentLocation.CLOUD, False, None, False),
        (DeploymentLocation.CLOUD, None, "false", False),
        (DeploymentLocation.SELF_HOSTED, False, "true", False),
    ],
)
def test_provider_import_poll_stops_only_on_explicit_false(
    preserve_capability_service,
    monkeypatch,
    location,
    setting_value,
    env_value,
    expected,
):
    if env_value is None:
        monkeypatch.delenv("COLLECTOR_SERVICE_GRANTS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("COLLECTOR_SERVICE_GRANTS_ENABLED", env_value)
    flavor = (
        DeploymentFlavor.CLOUD
        if location == DeploymentLocation.CLOUD
        else DeploymentFlavor.OSS
    )
    capabilities_service.configure(flavor=flavor, location=location)

    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=setting_value):
        assert ci.provider_import_poll_enabled() is expected


@pytest.mark.unit
def test_self_hosted_default_keeps_enabled_providers_importing(
    preserve_capability_service, monkeypatch
):
    # An install upgraded with a provider already on and the flag unset keeps
    # pulling and exporting its calls; only turning import on stays refused.
    monkeypatch.delenv("COLLECTOR_SERVICE_GRANTS_ENABLED", raising=False)
    capabilities_service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
    )
    emit = Mock(return_value=1)
    monkeypatch.setattr(ci, "emit_spans_to_collector", emit)
    dispatch = Mock(
        return_value=op.StoreOutcome(stored=1, malformed=0, export_failed=0)
    )
    monkeypatch.setattr(op, "fetch_logs_for_provider", dispatch)

    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=None):
        assert collector_grants_enabled() is False
        op.fetch_observability_logs._original_func(provider_id="prov-1")
        count = op._export_provider_call_to_collector(_sample_span(), "vapi", "call_1")

    dispatch.assert_called_once()
    assert dispatch.call_args.args == ("prov-1",)
    assert count == 1
    emit.assert_called_once()


@pytest.mark.unit
def test_self_hosted_default_fetch_logs_for_provider_reaches_the_provider(
    preserve_capability_service, monkeypatch
):
    monkeypatch.delenv("COLLECTOR_SERVICE_GRANTS_ENABLED", raising=False)
    capabilities_service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
    )
    looked_up = Mock(side_effect=op.ObservabilityProvider.DoesNotExist)
    monkeypatch.setattr(op.ObservabilityProvider.objects, "get", looked_up)

    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=None):
        result = op.fetch_logs_for_provider(
            "prov-1", scheduled=True, start_time=None, end_time=None
        )

    assert result is None
    looked_up.assert_called_once_with(id="prov-1", project__deleted=False)


@pytest.mark.unit
def test_export_provider_call_emits_when_grants_enabled(
    preserve_capability_service, monkeypatch
):
    emit = Mock(return_value=1)
    monkeypatch.setattr(ci, "emit_spans_to_collector", emit)
    capabilities_service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
    )

    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=True):
        count = op._export_provider_call_to_collector(_sample_span(), "vapi", "call_1")

    assert count == 1
    emit.assert_called_once()


@pytest.mark.unit
@pytest.mark.parametrize("enabled", [False, True])
def test_process_and_store_logs_enforces_collector_grants(
    preserve_capability_service, monkeypatch, enabled
):
    emit = Mock(return_value=1)
    monkeypatch.setattr(ci, "emit_spans_to_collector", emit)
    monkeypatch.setattr(op, "_pii_redaction_enabled", lambda _project: False)
    monkeypatch.setattr(
        op, "_lookup_simulated_call_executions", lambda _project, _logs: {}
    )
    monkeypatch.setattr(
        op,
        "normalize_vapi_data",
        lambda *_args, **_kwargs: {
            "id": "call_1",
            "span_attributes": {
                "raw_log": {"id": "call_1"},
                "call.status": "completed",
            },
        },
    )
    monkeypatch.setattr(op, "_create_observation_span", lambda *_args: _sample_span())

    provider = SimpleNamespace(
        provider=op.ProviderChoices.VAPI,
        project=_sample_span().project,
        id="provider-1",
    )

    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=enabled):
        outcome = op.process_and_store_logs([{"id": "call_1"}], provider, api_key="k")

    if enabled:
        assert outcome == op.StoreOutcome(stored=1, malformed=0, export_failed=0)
        emit.assert_called_once()
    else:
        assert outcome == op.StoreOutcome(stored=0, malformed=0, export_failed=1)
        emit.assert_not_called()


@pytest.mark.unit
def test_provider_poll_entrypoints_skip_when_grants_disabled(monkeypatch):
    dispatch = Mock()
    monkeypatch.setattr(op, "fetch_logs_for_provider", dispatch)

    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=False):
        op.fetch_observability_logs._original_func(provider_id="prov-1")

    dispatch.assert_not_called()


@pytest.mark.unit
def test_fetch_logs_for_provider_returns_none_when_grants_disabled(monkeypatch):
    def _must_not_query(*_args, **_kwargs):
        raise AssertionError("DB query should not run when collector grants are off")

    monkeypatch.setattr(op.ObservabilityProvider.objects, "get", _must_not_query)

    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=False):
        result = op.fetch_logs_for_provider(
            "prov-1", scheduled=True, start_time=None, end_time=None
        )

    assert result is None


@pytest.mark.unit
def test_observability_switch_refuses_hosted_voice_agent_when_grants_disabled(
    monkeypatch,
):
    agent = SimpleNamespace(id="11111111-1111-1111-1111-111111111111")
    summary = agent_setup.AgentSummary(
        agent_definition_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        agent_version_id=None,
        agent_stored=True,
        setup_stale=False,
        provider="vapi",
        provider_agent_id="asst_1",
        credential_id=uuid.UUID("33333333-3333-3333-3333-333333333333"),
        key_present=True,
        type="voice",
        kind="hosted",
        unit_ids=(),
        instrumentation="",
        setup_hash=None,
        provider_info_complete=True,
        missing=(),
    )
    monkeypatch.setattr(obs_switch, "_agent_summary", lambda _aid: summary)
    monkeypatch.setattr(
        obs_switch,
        "_read_provider_list",
        lambda: SimpleNamespace(providers={"vapi"}),
    )

    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=False):
        with pytest.raises(obs_switch.ObservabilityRefused) as exc_info:
            obs_switch.check_observability_prerequisites(agent)

    assert [m.code for m in exc_info.value.missing] == [
        "voice_provider_import_disabled"
    ]
    assert [m.field for m in exc_info.value.missing] == ["observability_enabled"]

    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=True):
        obs_switch.check_observability_prerequisites(agent)


@pytest.mark.unit
def test_observability_switch_still_allows_source_agent_when_grants_disabled(
    monkeypatch,
):
    agent = SimpleNamespace(id="22222222-2222-2222-2222-222222222222")
    summary = agent_setup.AgentSummary(
        agent_definition_id=uuid.UUID("22222222-2222-2222-2222-222222222222"),
        agent_version_id=None,
        agent_stored=True,
        setup_stale=False,
        provider="others",
        provider_agent_id="",
        credential_id=None,
        key_present=False,
        type="voice",
        kind="source",
        unit_ids=(),
        instrumentation="traceai",
        setup_hash=None,
        provider_info_complete=True,
        missing=(),
    )
    monkeypatch.setattr(obs_switch, "_agent_summary", lambda _aid: summary)
    monkeypatch.setattr(
        obs_switch,
        "_read_provider_list",
        lambda: SimpleNamespace(providers={"vapi"}),
    )

    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=False):
        obs_switch.check_observability_prerequisites(agent)


@pytest.mark.unit
def test_observability_provider_viewset_create_refuses_when_grants_disabled(
    monkeypatch,
):
    view = ObservabilityProviderViewSet()
    fake_serializer = Mock()
    fake_serializer.is_valid.return_value = True
    fake_serializer.validated_data = {
        "project_name": "voice-proj",
        "provider": "vapi",
        "enabled": True,
    }
    monkeypatch.setattr(view, "get_serializer", lambda *a, **k: fake_serializer)
    get_or_create = Mock()
    monkeypatch.setattr(
        "tracer.views.observability_provider.get_or_create_project",
        get_or_create,
    )

    request = APIRequestFactory().post(
        "/tracer/observability-provider/",
        {"project_name": "voice-proj", "provider": "vapi", "enabled": True},
        format="json",
    )
    request.data = {"project_name": "voice-proj", "provider": "vapi", "enabled": True}

    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=False):
        response = view.create(request)

    assert response.status_code == 400
    assert response.data["code"] == obs_switch.REFUSAL_CODE
    assert "observability_enabled" in response.data["details"]
    get_or_create.assert_not_called()
    fake_serializer.save.assert_not_called()


@pytest.mark.unit
def test_observability_provider_viewset_update_refuses_reenable_but_allows_disable(
    monkeypatch,
):
    view = ObservabilityProviderViewSet()
    monkeypatch.setattr(
        "tracer.views.observability_provider.transaction.atomic",
        nullcontext,
    )
    monkeypatch.setattr(
        "tracer.views.observability_provider._environment_managed_refusal",
        lambda _inst: None,
    )
    monkeypatch.setattr(
        "tracer.views.observability_provider._linked_agent",
        lambda *_args, **_kwargs: None,
    )

    # Turning ON (False -> True) is refused when collector grants are disabled.
    disabled_instance = SimpleNamespace(enabled=False, organization_id="org-1")
    enable_serializer = Mock()
    enable_serializer.is_valid.return_value = True
    enable_serializer.validated_data = {"enabled": True}
    monkeypatch.setattr(view, "get_object", lambda: disabled_instance)
    monkeypatch.setattr(view, "get_serializer", lambda *a, **k: enable_serializer)
    perform_update = Mock()
    monkeypatch.setattr(view, "perform_update", perform_update)

    req_on = APIRequestFactory().patch("/tracer/observability-provider/1/", {})
    req_on.data = {"enabled": True}
    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=False):
        resp_on = view.update(req_on)

    assert resp_on.status_code == 400
    assert resp_on.data["code"] == obs_switch.REFUSAL_CODE
    assert "observability_enabled" in resp_on.data["details"]
    perform_update.assert_not_called()

    # Turning OFF (True -> False) remains allowed when collector grants are disabled.
    enabled_instance = SimpleNamespace(enabled=True, organization_id="org-1")
    disable_serializer = Mock()
    disable_serializer.is_valid.return_value = True
    disable_serializer.validated_data = {"enabled": False}
    disable_serializer.data = {"enabled": False}
    monkeypatch.setattr(view, "get_object", lambda: enabled_instance)
    monkeypatch.setattr(view, "get_serializer", lambda *a, **k: disable_serializer)

    req_off = APIRequestFactory().patch("/tracer/observability-provider/1/", {})
    req_off.data = {"enabled": False}
    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=False):
        resp_off = view.update(req_off)

    assert resp_off.status_code == 200
    perform_update.assert_called_once_with(disable_serializer)


@pytest.mark.unit
def test_observability_switch_checks_missing_credentials_before_provider_import_disabled(
    monkeypatch,
):
    agent = SimpleNamespace(id="44444444-4444-4444-4444-444444444444")
    summary = agent_setup.AgentSummary(
        agent_definition_id=uuid.UUID("44444444-4444-4444-4444-444444444444"),
        agent_version_id=None,
        agent_stored=True,
        setup_stale=False,
        provider="vapi",
        provider_agent_id="",
        credential_id=None,
        key_present=False,
        type="voice",
        kind="hosted",
        unit_ids=(),
        instrumentation=None,
        setup_hash=None,
        provider_info_complete=False,
        missing=("credential", "provider_agent_id"),
    )
    monkeypatch.setattr(obs_switch, "_agent_summary", lambda _aid: summary)
    monkeypatch.setattr(
        obs_switch,
        "_read_provider_list",
        lambda: SimpleNamespace(providers={"vapi"}),
    )

    with override_settings(COLLECTOR_SERVICE_GRANTS_ENABLED=False):
        with pytest.raises(obs_switch.ObservabilityRefused) as exc_info:
            obs_switch.check_observability_prerequisites(agent)

    assert [m.code for m in exc_info.value.missing] == [
        "credential_missing",
        "provider_agent_id_missing",
    ]
