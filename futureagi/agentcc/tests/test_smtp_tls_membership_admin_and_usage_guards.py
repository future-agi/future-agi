"""Regression tests for SMTP relay TLS reset, membership admin read-only fields,
prompt variable generation caps/billing, and single-span OTel usage metering."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory
from rest_framework import status

from accounts.admin import OrganizationMembershipAdmin
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.serializers.email_alert import (
    AgentccEmailAlertWriteSerializer,
    _merge_smtp_provider_config,
)
from model_hub.views.prompt_template import PromptTemplateViewSet
from tfc.constants.api_calls import APICallStatusChoices
from tracer.views.observation_span import ObservationSpanView


class TestSmtpRelayTlsReset:
    def test_host_change_with_unchanged_false_tls_resets_to_true(self):
        current = {"host": "smtp-a.example.com", "port": 587, "use_tls": False}
        # UI-shaped edit: changes host and resends the unchanged use_tls=False
        merged = _merge_smtp_provider_config(
            current,
            {"host": "smtp-b.example.com", "port": 587, "use_tls": False},
        )
        assert merged["host"] == "smtp-b.example.com"
        assert merged["use_tls"] is True

    def test_host_change_with_null_tls_resets_to_true(self):
        current = {"host": "smtp-a.example.com", "port": 587, "use_tls": False}
        merged = _merge_smtp_provider_config(
            current,
            {"host": "smtp-b.example.com", "use_tls": None},
        )
        assert merged["use_tls"] is True

    def test_host_change_with_explicit_tls_change_honors_caller_value(self):
        current = {"host": "smtp-a.example.com", "port": 587, "use_tls": True}
        merged = _merge_smtp_provider_config(
            current,
            {"host": "smtp-b.example.com", "use_tls": False},
        )
        assert merged["use_tls"] is False

    def test_same_host_null_tls_preserves_existing_setting(self):
        current = {"host": "smtp-a.example.com", "port": 587, "use_tls": False}
        merged = _merge_smtp_provider_config(
            current,
            {"host": "smtp-a.example.com", "use_tls": None},
        )
        assert merged["use_tls"] is False

    @pytest.mark.django_db
    def test_serializer_update_resets_tls_on_relay_host_change(self):
        from integrations.services.credentials import CredentialManager

        org = Organization.objects.create(name=f"SmtpOrg-{uuid4().hex[:8]}")
        alert = AgentccEmailAlert.no_workspace_objects.create(
            organization=org,
            name="relay-alert",
            provider="smtp",
            recipients=["ops@example.com"],
            events=["error.occurred"],
            encrypted_config=CredentialManager.encrypt(
                {
                    "host": "smtp-old.example.com",
                    "port": 587,
                    "use_tls": False,
                    "from_email": "alerts@example.com",
                }
            ),
        )
        with patch(
            "agentcc.serializers.email_alert.ensure_public_smtp_host_port",
            return_value=None,
        ):
            serializer = AgentccEmailAlertWriteSerializer(
                alert,
                data={
                    "provider_config": {
                        "host": "smtp-new.example.com",
                        "port": 587,
                        "use_tls": False,
                    }
                },
                partial=True,
            )
            assert serializer.is_valid(), serializer.errors
            updated = serializer.save()

        decrypted = CredentialManager.decrypt(bytes(updated.encrypted_config))
        assert decrypted["host"] == "smtp-new.example.com"
        assert decrypted["use_tls"] is True


class TestOrganizationMembershipAdminReadOnly:
    def test_user_and_organization_readonly_only_on_existing_rows(self):
        admin_obj = OrganizationMembershipAdmin(OrganizationMembership, AdminSite())
        req = RequestFactory().get("/admin/")

        add_fields = admin_obj.get_readonly_fields(req, obj=None)
        assert "user" not in add_fields
        assert "organization" not in add_fields

        existing_stub = SimpleNamespace(pk=uuid4())
        change_fields = admin_obj.get_readonly_fields(req, obj=existing_stub)
        assert "user" in change_fields
        assert "organization" in change_fields


class TestGenerateVariablesCapAndUsage:
    def _make_request(self, data: dict):
        org = SimpleNamespace(id=uuid4())
        ws = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4(), organization=org)
        return SimpleNamespace(data=data, user=user, organization=org, workspace=ws)

    def test_rejects_out_of_range_or_bool_variable_count(self):
        view = PromptTemplateViewSet()
        for bad_count in (0, -1, 11, 500, True, "5"):
            req = self._make_request(
                {
                    "prompt_name": "p1",
                    "variable_names": ["topic"],
                    "variable_count": bad_count,
                }
            )
            resp = view.generate_variables(req)
            assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_blocks_when_usage_limit_exceeded_without_calling_agent(self):
        view = PromptTemplateViewSet()
        req = self._make_request(
            {
                "prompt_name": "p1",
                "variable_names": ["topic"],
                "variable_count": 3,
            }
        )
        denied = SimpleNamespace(allowed=False, reason="Plan limit reached")
        with (
            patch("ee.usage.services.metering.check_usage", return_value=denied),
            patch("model_hub.views.prompt_template.SyntheticDataAgent") as mock_agent,
        ):
            resp = view.generate_variables(req)

        assert resp.status_code == status.HTTP_402_PAYMENT_REQUIRED
        mock_agent.assert_not_called()

    def test_charges_via_log_and_deduct_cost_before_generation(self):
        view = PromptTemplateViewSet()
        req = self._make_request(
            {
                "prompt_name": "p1",
                "variable_names": ["topic"],
                "variable_count": 2,
            }
        )
        allowed = SimpleNamespace(allowed=True, reason=None)
        fake_df = MagicMock()
        fake_df.columns = ["topic"]
        fake_df.__getitem__.return_value.tolist.return_value = ["a", "b"]
        fake_agent = MagicMock()
        fake_agent.generate_and_validate.return_value = fake_df
        processing_row = SimpleNamespace(status=APICallStatusChoices.PROCESSING.value)

        with (
            patch("ee.usage.services.metering.check_usage", return_value=allowed),
            patch(
                "model_hub.views.prompt_template.log_and_deduct_cost_for_api_request",
                return_value=processing_row,
            ) as mock_deduct,
            patch(
                "model_hub.views.prompt_template.SyntheticDataAgent",
                return_value=fake_agent,
            ),
        ):
            resp = view.generate_variables(req)

        assert resp.status_code == status.HTTP_200_OK
        mock_deduct.assert_called_once()
        assert mock_deduct.call_args.kwargs["source"] == "generate_variables"
        assert mock_deduct.call_args.kwargs["config"]["variable_count"] == 2


class TestCreateOtelSpanUsageGateAndEmit:
    def test_blocks_when_tracing_event_usage_limit_exceeded(self):
        org = SimpleNamespace(id=uuid4())
        ws = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4(), organization=org)
        req = SimpleNamespace(
            data=[{"name": "span-1"}],
            user=user,
            organization=org,
            workspace=ws,
            headers={},
            body=b'[{"name":"span-1"}]',
        )
        view = ObservationSpanView()
        view.request = req
        denied = SimpleNamespace(allowed=False, reason="Free tier span limit reached")

        with (
            patch("tracer.ee_boundary.check_usage", return_value=denied) as mock_check,
            patch(
                "tracer.views.observation_span.scrub_pii_in_otel_spans"
            ) as mock_scrub,
        ):
            resp = view.create_otel_span(req)

        assert resp.status_code == status.HTTP_402_PAYMENT_REQUIRED
        mock_check.assert_called_once_with(str(org.id), "tracing_event", amount=1)
        mock_scrub.assert_not_called()

    def test_emits_span_ingestion_usage_after_creation(self):
        org = SimpleNamespace(id=uuid4())
        ws = SimpleNamespace(id=uuid4())
        user = SimpleNamespace(id=uuid4(), organization=org)
        trace_id = str(uuid4())
        span_id = str(uuid4())
        req = SimpleNamespace(
            data=[{"name": "span-1"}],
            user=user,
            organization=org,
            workspace=ws,
            headers={},
            body=b'[{"name":"span-1"}]',
        )
        view = ObservationSpanView()
        view.request = req
        allowed = SimpleNamespace(allowed=True, reason=None)
        parsed = {"trace": trace_id, "project": SimpleNamespace(pk=uuid4())}
        stored_span = SimpleNamespace(id=span_id)

        with (
            patch("tracer.ee_boundary.check_usage", return_value=allowed),
            patch(
                "tracer.views.observation_span.scrub_pii_in_otel_spans",
                return_value={},
            ),
            patch(
                "tracer.views.observation_span.prepare_otel_span", return_value=parsed
            ),
            patch(
                "tracer.views.observation_span.store_otel_span",
                return_value=stored_span,
            ),
            patch("tracer.utils.usage_emit.emit_span_ingestion_usage") as mock_emit,
        ):
            resp = view.create_otel_span(req)

        assert resp.status_code == status.HTTP_201_CREATED
        mock_emit.assert_called_once_with(
            organization_id=org.id,
            num_traces=1,
            num_spans=1,
            payload_bytes=len(req.body),
            source="create_otel_span",
        )
