"""Per-call simulated vs production provenance for voice-provider Observe imports."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from accounts.models import Organization, User
from model_hub.models.ai_model import AIModel
from simulate.models import (
    CallExecution,
    EvidenceImport,
    EvidenceImportCase,
    HostedHarnessJob,
    RunTest,
    TestExecution,
)
from simulate.selectors.evidence_import import evidence_document, import_bundle
from simulate.selectors.evidence_review import import_review
from tracer.models.project import Project
from tracer.services.clickhouse.v2.span_reader import CHSpan
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_ORIGIN_VALUE,
)


def _call_span(trace_id: str, *, attrs_string: dict[str, str]) -> CHSpan:
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    return CHSpan(
        id=str(uuid.uuid4()),
        project_id=str(uuid.uuid4()),
        trace_id=trace_id,
        parent_span_id="",
        name="voice-call",
        observation_type="conversation",
        operation_name="",
        start_time=now,
        end_time=now,
        latency_ms=100,
        model="",
        provider="",
        prompt_tokens=0,
        completion_tokens=0,
        total_tokens=0,
        cost=None,
        status="OK",
        status_message="",
        org_id=None,
        project_version_id=None,
        end_user_id=None,
        trace_session_id=None,
        prompt_version_id=None,
        prompt_label_id=None,
        custom_eval_config_id=None,
        input="",
        output="",
        tags="",
        span_events="",
        metadata="",
        resource_attrs="",
        attributes_extra="",
        attrs_string=attrs_string,
        attrs_number={},
        attrs_bool={},
    )


def _transcript_json(user_text: str, assistant_text: str) -> str:
    return json.dumps(
        [
            {"role": "user", "content": user_text},
            {"role": "assistant", "content": assistant_text},
        ]
    )


@pytest.mark.django_db
class TestVoiceProviderCallProvenance:
    def test_mixed_provider_project_marks_simulated_and_production_calls_separately(
        self,
    ):
        org = Organization.objects.create(name="VoiceProvOrg")
        user = User.objects.create(
            email="voice-prov@example.com",
            username="voice-prov@example.com",
            organization=org,
        )
        # Voice provider Observe project (no simulation_agent_id).
        project = Project.objects.create(
            name="VapiObserve",
            organization=org,
            trace_type="observe",
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        )
        env = HostedHarnessJob.objects.create(
            organization=org,
            created_by=user,
            status=HostedHarnessJob.Status.READY,
        )
        run_test = RunTest.objects.create(
            name="VoiceSimRunTest",
            organization=org,
            created_by=user,
        )
        test_exec = TestExecution.objects.create(run_test=run_test)
        sim_vapi_call_id = f"vapi-sim-{uuid.uuid4().hex[:12]}"
        prod_vapi_call_id = f"vapi-prod-{uuid.uuid4().hex[:12]}"
        CallExecution.objects.create(
            test_execution=test_exec,
            service_provider_call_id=sim_vapi_call_id,
        )

        sim_trace_id = str(uuid.uuid4())
        prod_trace_id = str(uuid.uuid4())
        imp = EvidenceImport.objects.create(
            environment=env,
            project=project,
            source_kind=EvidenceImport.SourceKind.CALL,
            created_by=user,
        )
        sim_case = EvidenceImportCase.objects.create(
            evidence_import=imp,
            source_id=sim_trace_id,
            position=0,
        )
        prod_case = EvidenceImportCase.objects.create(
            evidence_import=imp,
            source_id=prod_trace_id,
            position=1,
        )

        sim_span = _call_span(
            sim_trace_id,
            attrs_string={
                "vapi.call_id": sim_vapi_call_id,
                "provider_transcript": _transcript_json(
                    "Simulated caller question", "Agent reply"
                ),
            },
        )
        prod_span = _call_span(
            prod_trace_id,
            attrs_string={
                "vapi.call_id": prod_vapi_call_id,
                "provider_transcript": _transcript_json(
                    "Real customer question", "Agent reply"
                ),
            },
        )
        reader = MagicMock()
        reader.__enter__.return_value = reader
        reader.roots_by_trace_ids.return_value = [sim_span, prod_span]
        reader.activity_by_trace_ids.return_value = []
        reader.trace_ids_for_span_ids.return_value = {}

        with (
            patch(
                "tracer.services.clickhouse.v2.get_reader",
                return_value=reader,
            ),
            patch(
                "tracer.selectors.observe_evidence.retained_spans",
                side_effect=lambda _pid, spans: spans,
            ),
        ):
            bundle = import_bundle(imp)
            doc = evidence_document(imp, [sim_case.id, prod_case.id])

        # import_review stays strictly database-only with no Observe read.
        with patch(
            "tracer.services.clickhouse.v2.get_reader",
            side_effect=AssertionError("import_review must not read Observe"),
        ):
            review = import_review(imp, epoch_blocker=None)

        # Bundle marks each call individually.
        bundle_by_id = {c.source_id: c for c in bundle.cases}
        assert bundle_by_id[sim_trace_id].simulated is True
        assert bundle_by_id[prod_trace_id].simulated is False
        assert bundle.simulated is False
        assert bundle.production is True

        # Review stays DB-only and keeps import-level provenance.
        assert review["simulated"] is False
        assert review["production"] is True
        # Per-call provenance is only on reads that load evidence.
        assert all("simulated" not in c for c in review["cases"])

        # Builder brief distinguishes simulated vs production calls per case.
        assert "Some of these calls are simulated and some are production" in doc
        assert f"== case {sim_case.id} (call {sim_trace_id}, simulated," in doc
        assert f"== case {prod_case.id} (call {prod_trace_id}, production," in doc

    def test_all_simulated_provider_project_import_reports_simulated(self):
        org = Organization.objects.create(name="VoiceProvAllSimOrg")
        user = User.objects.create(
            email="voice-all-sim@example.com",
            username="voice-all-sim@example.com",
            organization=org,
        )
        project = Project.objects.create(
            name="RetellObserve",
            organization=org,
            trace_type="observe",
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        )
        env = HostedHarnessJob.objects.create(
            organization=org,
            created_by=user,
            status=HostedHarnessJob.Status.READY,
        )
        sim_trace_id = str(uuid.uuid4())
        imp = EvidenceImport.objects.create(
            environment=env,
            project=project,
            source_kind=EvidenceImport.SourceKind.CALL,
            created_by=user,
        )
        sim_case = EvidenceImportCase.objects.create(
            evidence_import=imp,
            source_id=sim_trace_id,
            position=0,
        )
        marked_span = _call_span(
            sim_trace_id,
            attrs_string={
                RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE,
                "provider_transcript": _transcript_json("Hello", "Hi there"),
            },
        )
        reader = MagicMock()
        reader.__enter__.return_value = reader
        reader.roots_by_trace_ids.return_value = [marked_span]
        reader.activity_by_trace_ids.return_value = []
        reader.trace_ids_for_span_ids.return_value = {}

        with (
            patch(
                "tracer.services.clickhouse.v2.get_reader",
                return_value=reader,
            ),
            patch(
                "tracer.selectors.observe_evidence.retained_spans",
                side_effect=lambda _pid, spans: spans,
            ),
        ):
            bundle = import_bundle(imp)
            doc = evidence_document(imp, [sim_case.id])

        assert bundle.simulated is True
        assert bundle.production is False
        assert bundle.cases[0].simulated is True
        assert "These calls are simulated runs, not production." in doc
