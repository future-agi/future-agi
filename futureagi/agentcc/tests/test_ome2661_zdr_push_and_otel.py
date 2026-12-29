"""OME-2661 regression tests for Gateway log storage OFF / ZDR Django leg:

1. ``config_push._build_payload`` emits ``privacy.gateway_log_storage_mode``.
2. Data retention save / entitlement updates / plan clamp push the mode to the
   Go gateway even when the organization has no active ``AgentccOrgConfig``.
3. OTel ingestion guards enforce OFF/ZDR across OTLP batch, HTTP OTLP, view
   create_otel_span, and single-span helpers while keeping non-gateway spans.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User, Workspace
from agentcc.models import AgentccOrgConfig
from agentcc.services import config_push, log_ingestion
from ee.usage.models.retention_policy import (
    GatewayLogStorageModeChoices,
    OrganizationRetentionPolicy,
    RetentionDataTypeChoices,
)
from ee.usage.models.usage import PlanEntitlement
from ee.usage.services.retention_policy import (
    PLAN_RETENTION_CONFIGS,
    apply_retention_change,
    clamp_org_retention_policies_to_plan,
)
from ee.usage.views.retention_policy import RetentionPolicyUpdateView
from model_hub.models.ai_model import AIModel
from tfc.utils.payload_storage import payload_storage
from tracer.ee_boundary import NOT_BILLED
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.utils import create_otel_span as single_span_mod
from tracer.utils import gateway_zdr, trace_ingestion
from tracer.views.http_otlp import OTLPTraceHTTPView
from tracer.views.observation_span import ObservationSpanView
from tracer.views.otlp import OTLPTraceView

pytestmark = pytest.mark.django_db


def _set_retention_mode(org: Organization, mode: str) -> OrganizationRetentionPolicy:
    row, _ = OrganizationRetentionPolicy.objects.update_or_create(
        organization=org,
        data_type=RetentionDataTypeChoices.GATEWAY_LOGS,
        defaults={
            "retention_days": 30,
            "gateway_log_storage_mode": mode,
            "deleted": False,
        },
    )
    return row


def _gateway_span(name: str = "gw-req", *, via: str = "service") -> dict:
    if via == "service":
        return {
            "name": name,
            "trace_id": "1" * 32,
            "span_id": "2" * 16,
            "resource": {"attributes": {"service.name": "agentcc-gateway"}},
            "attributes": {"openinference.span.kind": "LLM"},
            "project_name": "gw-proj",
            "project_type": "observe",
        }
    if via == "scope":
        return {
            "name": name,
            "trace_id": "1" * 32,
            "span_id": "3" * 16,
            "scope": {"name": "agentcc-gateway"},
            "attributes": {"llm.model_name": "gpt-4o-mini"},
            "project_name": "gw-proj",
            "project_type": "observe",
        }
    return {
        "name": name,
        "trace_id": "1" * 32,
        "span_id": "4" * 16,
        "resource": {"attributes": {"service.name": "custom-gw"}},
        "attributes": {"agentcc.request_id": "req-123"},
        "project_name": "gw-proj",
        "project_type": "observe",
    }


def _sdk_span(project_name: str, name: str = "sdk-span") -> dict:
    return {
        "name": name,
        "trace_id": "a" * 32,
        "span_id": "b" * 16,
        "resource": {"attributes": {"service.name": "customer-python-sdk"}},
        "attributes": {"openinference.span.kind": "CHAIN"},
        "project_name": project_name,
        "project_type": "observe",
    }


def _otlp_batch_payload(project_name: str) -> dict:
    return {
        "resource_spans": [
            {
                "resource": {
                    "attributes": [
                        {
                            "key": "service.name",
                            "value": {"string_value": "agentcc-gateway"},
                        },
                        {
                            "key": "project_name",
                            "value": {"string_value": project_name},
                        },
                        {"key": "project_type", "value": {"string_value": "observe"}},
                    ]
                },
                "scope_spans": [
                    {
                        "scope": {"name": "agentcc-gateway"},
                        "spans": [
                            {
                                "trace_id": "11" * 16,
                                "span_id": "22" * 8,
                                "name": "gateway.proxy",
                                "start_time_unix_nano": 1700000000000000000,
                                "end_time_unix_nano": 1700000001000000000,
                                "attributes": [
                                    {
                                        "key": "agentcc.request_id",
                                        "value": {"string_value": "req-zdr"},
                                    }
                                ],
                            }
                        ],
                    }
                ],
            },
            {
                "resource": {
                    "attributes": [
                        {
                            "key": "service.name",
                            "value": {"string_value": "customer-app"},
                        },
                        {
                            "key": "project_name",
                            "value": {"string_value": project_name},
                        },
                        {"key": "project_type", "value": {"string_value": "observe"}},
                    ]
                },
                "scope_spans": [
                    {
                        "scope": {"name": "fi-sdk"},
                        "spans": [
                            {
                                "trace_id": "aa" * 16,
                                "span_id": "bb" * 8,
                                "name": "sdk.operation",
                                "start_time_unix_nano": 1700000000000000000,
                                "end_time_unix_nano": 1700000001000000000,
                                "attributes": [
                                    {
                                        "key": "fi.span.kind",
                                        "value": {"string_value": "CHAIN"},
                                    }
                                ],
                            }
                        ],
                    }
                ],
            },
        ]
    }


class TestConfigPushPrivacyModeAndSignals:
    def test_build_payload_emits_gateway_log_storage_mode(
        self, organization, empty_metadata_properties
    ):
        cfg = AgentccOrgConfig(organization=organization, version=0)

        payload = config_push._build_payload(str(organization.id), cfg)
        assert payload["privacy"]["gateway_log_storage_mode"] == "raw_050"

        cfg.privacy = {"gateway_log_storage_mode": "zdr"}
        payload = config_push._build_payload(str(organization.id), cfg)
        assert payload["privacy"]["gateway_log_storage_mode"] == "off"

        PlanEntitlement.all_objects.create(
            organization=organization,
            plan="custom",
            feature="gateway_log_storage_mode",
            value_int=99,
        )
        payload = config_push._build_payload(str(organization.id), cfg)
        assert payload["privacy"]["gateway_log_storage_mode"] == "off"

        _set_retention_mode(organization, GatewayLogStorageModeChoices.OBSERVE_100)
        payload = config_push._build_payload(str(organization.id), cfg)
        assert payload["privacy"]["gateway_log_storage_mode"] == "observe_100"

    def test_retention_save_pushes_to_gateway_without_active_org_config(
        self,
        organization,
        empty_metadata_properties,
        django_capture_on_commit_callbacks,
    ):
        assert not AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization
        ).exists()
        fake_client = MagicMock()
        user = User.objects.create_user(
            email=f"zdr-admin-{uuid.uuid4().hex[:6]}@example.com",
            password="pw",
            organization=organization,
        )

        with (
            patch(
                "ee.usage.services.retention_policy.resolve_org_plan_config",
                return_value=PLAN_RETENTION_CONFIGS["team"],
            ),
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=fake_client,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            apply_retention_change(
                organization,
                {"gateway_log_storage_mode": GatewayLogStorageModeChoices.OFF},
                actor=user,
            )

        fake_client.set_org_config.assert_called_once()
        pushed_org, pushed_payload = fake_client.set_org_config.call_args.args
        assert pushed_org == str(organization.id)
        assert pushed_payload["privacy"]["gateway_log_storage_mode"] == "off"
        assert "version" not in pushed_payload  # version 0 minimal config

    def test_retention_update_view_pushes_mode_to_gateway(
        self,
        organization,
        empty_metadata_properties,
        django_capture_on_commit_callbacks,
    ):
        fake_client = MagicMock()
        user = User.objects.create_user(
            email=f"ret-view-{uuid.uuid4().hex[:6]}@example.com",
            password="pw",
            organization=organization,
        )
        factory = APIRequestFactory()
        request = factory.post(
            "/usage/v2/retention/update/",
            data={"gateway_log_storage_mode": "off"},
            format="json",
        )
        force_authenticate(request, user=user)
        request.organization = organization

        with (
            patch(
                "ee.usage.services.retention_policy.resolve_org_plan_config",
                return_value=PLAN_RETENTION_CONFIGS["team"],
            ),
            patch(
                "ee.usage.views.retention_policy._cloud_retention_active",
                return_value=False,
            ),
            patch(
                "ee.usage.views.retention_policy.IsOrgBillingAdmin.has_permission",
                return_value=True,
            ),
            patch(
                "ee.usage.views.retention_policy._resolve_caller_membership_and_org",
                return_value=(None, organization),
            ),
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=fake_client,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = RetentionPolicyUpdateView.as_view()(request)

        assert response.status_code == 200
        assert (
            response.data["result"]["gateway_log_storage_mode"]
            == GatewayLogStorageModeChoices.OFF
        )
        fake_client.set_org_config.assert_called_once()
        pushed_payload = fake_client.set_org_config.call_args.args[1]
        assert pushed_payload["privacy"]["gateway_log_storage_mode"] == "off"

    def test_clamp_to_plan_and_direct_signal_updates_push_gateway_config(
        self,
        organization,
        empty_metadata_properties,
        django_capture_on_commit_callbacks,
    ):
        fake_client = MagicMock()
        with (
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=fake_client,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            row = _set_retention_mode(
                organization, GatewayLogStorageModeChoices.OBSERVE_100
            )
        assert fake_client.set_org_config.call_count == 1
        assert (
            fake_client.set_org_config.call_args.args[1]["privacy"][
                "gateway_log_storage_mode"
            ]
            == "observe_100"
        )

        fake_client.reset_mock()
        with (
            patch(
                "ee.usage.services.retention_policy.resolve_org_plan_config",
                return_value=PLAN_RETENTION_CONFIGS["developer"],
            ),
            patch(
                "agentcc.services.config_push.get_gateway_client",
                return_value=fake_client,
            ),
            django_capture_on_commit_callbacks(execute=True),
        ):
            clamp_org_retention_policies_to_plan(organization)

        assert fake_client.set_org_config.call_count == 1
        assert (
            fake_client.set_org_config.call_args.args[1]["privacy"][
                "gateway_log_storage_mode"
            ]
            == "off"
        )
        row.refresh_from_db()
        assert row.gateway_log_storage_mode == GatewayLogStorageModeChoices.OFF


class TestOTelZDRIngestionGuard:
    @pytest.mark.parametrize("via", ["service", "scope", "attr"])
    def test_filter_drops_gateway_spans_when_off_and_keeps_sdk_spans(
        self, organization, via
    ):
        _set_retention_mode(organization, GatewayLogStorageModeChoices.OFF)
        gw = _gateway_span(via=via)
        sdk = _sdk_span("sdk-proj")

        kept, dropped = gateway_zdr.filter_gateway_otel_spans(
            [gw, sdk], organization.id
        )
        assert dropped == 1
        assert kept == [sdk]

    def test_filter_fails_closed_when_mode_lookup_errors(self, organization):
        gw = _gateway_span(via="service")
        with patch(
            "agentcc.services.config_push.resolve_org_log_storage_mode",
            side_effect=RuntimeError("db down"),
        ):
            kept, dropped = gateway_zdr.filter_gateway_otel_spans([gw], organization.id)
        assert dropped == 1
        assert kept == []

    @pytest.mark.django_db(transaction=True)
    def test_bulk_otlp_task_drops_gateway_spans_when_off_and_preserves_sdk(
        self, organization
    ):
        ws = Workspace.objects.create(organization=organization, name="zdr-ws")
        proj = Project.objects.create(
            name=f"zdr-proj-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=ws,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        _set_retention_mode(organization, GatewayLogStorageModeChoices.OFF)

        payload_key = payload_storage.store(json.dumps(_otlp_batch_payload(proj.name)))
        with patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=True):
            trace_ingestion.bulk_create_observation_span_task._original_func(
                payload_key,
                organization_id=organization.id,
                user_id=None,
                workspace_id=ws.id,
            )

        names = list(
            ObservationSpan.objects.filter(org_id=organization.id).values_list(
                "name", flat=True
            )
        )
        assert names == ["sdk.operation"]

    @pytest.mark.django_db(transaction=True)
    def test_bulk_otlp_task_keeps_gateway_spans_when_on(self, organization):
        ws = Workspace.objects.create(organization=organization, name="on-ws")
        proj = Project.objects.create(
            name=f"on-proj-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=ws,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        _set_retention_mode(organization, GatewayLogStorageModeChoices.RAW_050)

        payload_key = payload_storage.store(json.dumps(_otlp_batch_payload(proj.name)))
        with patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=True):
            trace_ingestion.bulk_create_observation_span_task._original_func(
                payload_key,
                organization_id=organization.id,
                user_id=None,
                workspace_id=ws.id,
            )

        names = set(
            ObservationSpan.objects.filter(org_id=organization.id).values_list(
                "name", flat=True
            )
        )
        assert names == {"gateway.proxy", "sdk.operation"}

    def test_single_span_create_and_view_drop_gateway_spans_when_off(
        self, organization
    ):
        ws = Workspace.objects.create(organization=organization, name="view-ws")
        user = User.objects.create_user(
            email=f"otel-zdr-{uuid.uuid4().hex[:6]}@example.com",
            password="pw",
            organization=organization,
        )
        _set_retention_mode(organization, GatewayLogStorageModeChoices.OFF)

        assert (
            single_span_mod.create_single_otel_span(
                _gateway_span(via="service"),
                organization.id,
                user.id,
                ws.id,
            )
            is None
        )
        assert not ObservationSpan.objects.filter(org_id=organization.id).exists()

        factory = APIRequestFactory()
        request = factory.post(
            "/tracer/observation-span/create_otel_span/",
            data=[_gateway_span(via="scope")],
            format="json",
        )
        force_authenticate(request, user=user)
        request.organization = organization
        request.workspace = ws
        view = ObservationSpanView.as_view({"post": "create_otel_span"})
        with patch.object(single_span_mod, "create_single_otel_span") as mock_create:
            resp = view(request)

        assert resp.status_code == 201
        assert resp.data["result"] == {"ids": []}
        mock_create.assert_not_called()

    @pytest.mark.parametrize(
        ("since_creation", "saved_off", "kept"),
        [
            (timedelta(days=1), False, True),
            (timedelta(days=-1), False, False),
            (timedelta(days=1), True, False),
        ],
        ids=["older organization", "new organization", "older, turned off"],
    )
    def test_cloud_organization_from_before_log_pricing_keeps_its_gateway_spans(
        self, organization, monkeypatch, since_creation, saved_off, kept
    ):
        monkeypatch.setattr(
            log_ingestion,
            "stored_logs_before_the_price",
            lambda org_id: (
                str(org_id) == str(organization.id)
                and organization.created_at < organization.created_at + since_creation
            ),
        )
        if saved_off:
            _set_retention_mode(organization, GatewayLogStorageModeChoices.OFF)
        gw = _gateway_span(via="attr")

        with patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True):
            spans, dropped = gateway_zdr.filter_gateway_otel_spans(
                [gw], organization.id
            )

        assert (spans, dropped) == (([gw], 0) if kept else ([], 1))

    @pytest.mark.django_db(transaction=True)
    def test_create_otel_span_stores_a_gateway_span_of_an_older_cloud_organization(
        self, auth_client, organization, monkeypatch
    ):
        monkeypatch.setattr(
            log_ingestion,
            "stored_logs_before_the_price",
            lambda org_id: str(org_id) == str(organization.id),
        )
        now = time.time_ns()
        span = {
            **_gateway_span(via="attr"),
            "start_time": now - 1_000_000_000,
            "end_time": now,
            "parent_id": None,
            "events": [],
            "status": "OK",
        }

        with (
            patch("ee.usage.deployment.DeploymentMode.is_cloud", return_value=True),
            patch("tracer.ee_boundary.check_usage", return_value=NOT_BILLED),
        ):
            resp = auth_client.post(
                "/tracer/observation-span/create_otel_span/", [span], format="json"
            )

        assert resp.status_code == 201, resp.json()
        (span_id,) = resp.json()["result"]["ids"]
        assert ObservationSpan.objects.filter(
            id=span_id, org_id=organization.id
        ).exists()

    def test_otlp_http_views_strip_gateway_spans_before_redis(self, organization):
        ws = Workspace.objects.create(organization=organization, name="http-otlp-ws")
        user = User.objects.create_user(
            email=f"http-otlp-{uuid.uuid4().hex[:6]}@example.com",
            password="pw",
            organization=organization,
        )
        _set_retention_mode(organization, GatewayLogStorageModeChoices.OFF)

        gw_only = {"resource_spans": [_otlp_batch_payload("p")["resource_spans"][0]]}
        factory = APIRequestFactory()
        for view_cls in (OTLPTraceHTTPView, OTLPTraceView):
            request = factory.post("/tracer/v1/traces", data=gw_only, format="json")
            force_authenticate(request, user=user)
            request.organization = organization
            request.workspace = ws
            with (
                override_settings(DEBUG=False),
                patch("tracer.views.http_otlp.payload_storage.store") as http_store,
                patch("tracer.views.otlp.payload_storage.store") as otlp_store,
            ):
                resp = view_cls.as_view()(request)
            assert resp.status_code == 200
            http_store.assert_not_called()
            otlp_store.assert_not_called()
