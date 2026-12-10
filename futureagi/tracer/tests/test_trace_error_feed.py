"""Unit tests for Error Feed trace list & detail annotations."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from django.utils import timezone

from tfc.ee_gating import EEFeature, FeatureUnavailable
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    FeedIssueStatus,
    Priority,
    TraceErrorGroup,
)
from tracer.models.trace_investigation import (
    TraceInvestigationAttempt,
    TraceInvestigationAttribution,
    TraceInvestigationFinding,
    TraceInvestigationGroupingStatus,
    TraceInvestigationJob,
    TraceInvestigationReport,
    TraceInvestigationSource,
)
from tracer.queries.trace_error_feed import (
    annotate_trace_detail_with_error_feed,
    is_error_feed_entitled,
    list_issues_for_traces,
)


@pytest.mark.django_db
class TestTraceErrorFeedQueries:
    def test_list_issues_and_annotate_trace_detail_with_multi_issue_focus(
        self, organization, workspace, observe_project
    ):
        trace_id = uuid.uuid4()
        now = timezone.now()

        cluster_a = TraceErrorGroup.objects.create(
            project=observe_project,
            cluster_id="ISS-A",
            error_type="tool_failure",
            source=ClusterSource.SCANNER,
            title="Tool payload truncated",
            priority=Priority.URGENT,
            status=FeedIssueStatus.ESCALATING,
            error_count=5,
            total_events=5,
            unique_traces=2,
        )
        cluster_b = TraceErrorGroup.objects.create(
            project=observe_project,
            cluster_id="ISS-B",
            error_type="hallucination",
            source=ClusterSource.SCANNER,
            title="Assistant invented balance figure",
            priority=Priority.MEDIUM,
            status=FeedIssueStatus.FOR_REVIEW,
            error_count=2,
            total_events=2,
            unique_traces=1,
        )

        job = TraceInvestigationJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            trace_id=trace_id,
            not_before=now,
        )
        attempt = TraceInvestigationAttempt.no_workspace_objects.create(
            job=job,
            generation=1,
            worker_id="worker-test-1",
            engine_version="omega-ef-v20.9",
            lease_token_digest="0" * 64,
            lease_expires_at=now,
            read_cutoff=now,
            memory_snapshot_id="mem-1",
            memory_digest="sha256:" + "0" * 64,
        )
        report = TraceInvestigationReport.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            trace_id=trace_id,
            source=TraceInvestigationSource.OMEGA,
            job=job,
            attempt=attempt,
            idempotency_key=f"inv:{trace_id}:1",
            contract_version="omega-investigation/v1",
            execution_status="completed",
            outcome="failure",
            coverage_scope="full_trace",
            observed_span_count=3,
            read_complete=True,
            future_arrivals_known=False,
            model_calls=2,
            input_tokens=100,
            output_tokens=50,
            cost_status="settled",
            grouping_status=TraceInvestigationGroupingStatus.COMPLETED,
            is_current=True,
            recorded_at=now,
            evidence_digest="sha256:" + "1" * 64,
            result_digest="sha256:" + "2" * 64,
        )
        finding_a = TraceInvestigationFinding.no_workspace_objects.create(
            id=uuid.uuid4(),
            report=report,
            finding_id="F1",
            ordinal=0,
            kind="tool_call_failure",
            statement="Tool response truncated before parsing",
            recovery="unrecovered",
            cluster=cluster_a,
        )
        TraceInvestigationAttribution.no_workspace_objects.create(
            finding=finding_a,
            role="origin",
            status="supported",
            span_id="span-origin",
            explanation="Tool response truncated at 200 chars",
        )
        TraceInvestigationAttribution.no_workspace_objects.create(
            finding=finding_a,
            role="symptom",
            status="supported",
            span_id="span-symptom",
            explanation="Final answer fabricated missing field",
        )

        finding_b = TraceInvestigationFinding.no_workspace_objects.create(
            id=uuid.uuid4(),
            report=report,
            finding_id="F2",
            ordinal=1,
            kind="hallucination",
            statement="Second issue on same trace",
            recovery="unrecovered",
            cluster=cluster_b,
        )
        TraceInvestigationAttribution.no_workspace_objects.create(
            finding=finding_b,
            role="origin",
            status="supported",
            span_id="span-symptom",
            explanation="Fabricated balance value",
        )

        ErrorClusterTraces.no_workspace_objects.create(
            trace_id=trace_id,
            cluster=cluster_a,
            finding=finding_a,
        )
        ErrorClusterTraces.no_workspace_objects.create(
            trace_id=trace_id,
            cluster=cluster_b,
            finding=finding_b,
        )

        listed = list_issues_for_traces(
            project_ids=[str(observe_project.id)],
            trace_ids=[str(trace_id)],
        )
        assert str(trace_id) in listed
        issues = listed[str(trace_id)]
        assert [item["cluster_id"] for item in issues] == ["ISS-A", "ISS-B"]
        assert issues[0]["severity"] == "critical"
        assert issues[0]["origin_span_id"] == "span-origin"
        assert issues[0]["symptom_span_id"] == "span-symptom"

        spans_tree = [
            {
                "observation_span": {
                    "id": "span-root",
                    "name": "agent.run",
                    "span_attributes": {},
                },
                "children": [
                    {
                        "observation_span": {
                            "id": "span-origin",
                            "name": "tool.fetch_account",
                            "span_attributes": {"tool.name": "fetch_account"},
                        },
                        "children": [],
                    },
                    {
                        "observation_span": {
                            "id": "span-symptom",
                            "name": "llm.respond",
                            "span_attributes": {"llm.model": "gpt-4o"},
                        },
                        "children": [],
                    },
                ],
            }
        ]

        detail_issues, active_cid = annotate_trace_detail_with_error_feed(
            project_id=str(observe_project.id),
            trace_id=str(trace_id),
            observation_spans=spans_tree,
            cluster_id="ISS-A",
        )
        assert len(detail_issues) == 2
        assert active_cid == "ISS-A"
        origin_span = spans_tree[0]["children"][0]["observation_span"]
        symptom_span = spans_tree[0]["children"][1]["observation_span"]
        assert origin_span["error_feed"] == {
            "step": 1,
            "role": "origin_span",
            "alias": "S1",
            "headline": "Tool response truncated at 200 chars",
            "clean_error_title": "Tool payload truncated",
            "clean_error_message": "Tool response truncated at 200 chars",
        }
        assert symptom_span["error_feed"]["step"] == 2
        assert symptom_span["error_feed"]["role"] == "symptom_span"
        # Captured span_attributes must never be mutated with synthetic keys.
        assert origin_span["span_attributes"] == {"tool.name": "fetch_account"}
        assert symptom_span["span_attributes"] == {"llm.model": "gpt-4o"}

        # Shared issue trace mode: restrict strictly to the shared cluster
        restricted_spans = [
            {
                "observation_span": {
                    "id": "span-root",
                    "name": "agent.run",
                    "span_attributes": {},
                },
                "children": [
                    {
                        "observation_span": {
                            "id": "span-origin",
                            "name": "tool.fetch_account",
                            "span_attributes": {"tool.name": "fetch_account"},
                        },
                        "children": [],
                    },
                    {
                        "observation_span": {
                            "id": "span-symptom",
                            "name": "llm.respond",
                            "span_attributes": {"llm.model": "gpt-4o"},
                        },
                        "children": [],
                    },
                ],
            }
        ]
        scoped_issues, scoped_active = annotate_trace_detail_with_error_feed(
            project_id=str(observe_project.id),
            trace_id=str(trace_id),
            observation_spans=restricted_spans,
            cluster_id="ISS-B",
            restrict_to_cluster=True,
        )
        assert [item["cluster_id"] for item in scoped_issues] == ["ISS-B"]
        assert scoped_active == "ISS-B"
        # ISS-B has origin on span-symptom, not ISS-A's span-origin
        restricted_origin = restricted_spans[0]["children"][0]["observation_span"]
        restricted_symptom = restricted_spans[0]["children"][1]["observation_span"]
        assert "error_feed" not in restricted_origin
        assert restricted_symptom["error_feed"]["role"] == "origin_span"
        assert restricted_origin["span_attributes"] == {"tool.name": "fetch_account"}
        assert restricted_symptom["span_attributes"] == {"llm.model": "gpt-4o"}

        # Unrelated cluster on a restricted read returns empty without mutating spans
        empty_spans = [
            {
                "observation_span": {
                    "id": "span-root",
                    "name": "agent.run",
                    "span_attributes": {},
                },
                "children": [],
            }
        ]
        none_issues, none_active = annotate_trace_detail_with_error_feed(
            project_id=str(observe_project.id),
            trace_id=str(trace_id),
            observation_spans=empty_spans,
            cluster_id="ISS-OTHER",
            restrict_to_cluster=True,
        )
        assert none_issues == []
        assert none_active is None
        assert "error_feed" not in empty_spans[0]["observation_span"]
        assert empty_spans[0]["observation_span"]["span_attributes"] == {}

    def test_list_issues_deduplicates_span_heavy_trace_without_starving_other_traces(
        self, organization, workspace, observe_project
    ):
        trace_other = uuid.uuid4()
        trace_heavy = uuid.uuid4()
        now = timezone.now()

        cluster_heavy = TraceErrorGroup.objects.create(
            project=observe_project,
            cluster_id="ISS-HEAVY",
            error_type="tool_failure",
            source=ClusterSource.SCANNER,
            title="Repeated span failure",
            priority=Priority.HIGH,
            status=FeedIssueStatus.FOR_REVIEW,
            error_count=520,
            total_events=520,
            unique_traces=1,
        )
        cluster_other = TraceErrorGroup.objects.create(
            project=observe_project,
            cluster_id="ISS-OTHER",
            error_type="hallucination",
            source=ClusterSource.SCANNER,
            title="Unrelated trace issue",
            priority=Priority.MEDIUM,
            status=FeedIssueStatus.FOR_REVIEW,
            error_count=1,
            total_events=1,
            unique_traces=1,
        )

        # Older membership on a second trace on the same page.
        ErrorClusterTraces.no_workspace_objects.create(
            trace_id=trace_other,
            cluster=cluster_other,
        )

        # Finding-backed row for the heavy trace, followed by 520 span rows
        # without findings (exceeding the legacy 500-row page cap).
        job = TraceInvestigationJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            trace_id=trace_heavy,
            not_before=now,
        )
        attempt = TraceInvestigationAttempt.no_workspace_objects.create(
            job=job,
            generation=1,
            worker_id="worker-heavy",
            engine_version="omega-ef-v20.9",
            lease_token_digest="1" * 64,
            lease_expires_at=now,
            read_cutoff=now,
            memory_snapshot_id="mem-heavy",
            memory_digest="sha256:" + "1" * 64,
        )
        report = TraceInvestigationReport.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            trace_id=trace_heavy,
            source=TraceInvestigationSource.OMEGA,
            job=job,
            attempt=attempt,
            idempotency_key=f"inv:{trace_heavy}:1",
            contract_version="omega-investigation/v1",
            execution_status="completed",
            outcome="failure",
            coverage_scope="full_trace",
            observed_span_count=521,
            read_complete=True,
            future_arrivals_known=False,
            model_calls=1,
            input_tokens=10,
            output_tokens=10,
            cost_status="settled",
            grouping_status=TraceInvestigationGroupingStatus.COMPLETED,
            is_current=True,
            recorded_at=now,
            evidence_digest="sha256:" + "3" * 64,
            result_digest="sha256:" + "4" * 64,
        )
        finding = TraceInvestigationFinding.no_workspace_objects.create(
            id=uuid.uuid4(),
            report=report,
            finding_id="F1",
            ordinal=0,
            kind="tool_call_failure",
            statement="Repeated span failure",
            recovery="unrecovered",
            cluster=cluster_heavy,
        )
        TraceInvestigationAttribution.no_workspace_objects.create(
            finding=finding,
            role="origin",
            status="supported",
            span_id="span-origin-grounded",
            explanation="Grounded origin span",
        )
        ErrorClusterTraces.no_workspace_objects.create(
            trace_id=trace_heavy,
            cluster=cluster_heavy,
            finding=finding,
        )
        ErrorClusterTraces.no_workspace_objects.bulk_create(
            [
                ErrorClusterTraces(
                    trace_id=trace_heavy,
                    span_id=uuid.uuid4(),
                    cluster=cluster_heavy,
                )
                for _ in range(520)
            ]
        )

        listed = list_issues_for_traces(
            project_ids=[str(observe_project.id)],
            trace_ids=[str(trace_heavy), str(trace_other)],
        )
        assert [item["cluster_id"] for item in listed[str(trace_heavy)]] == [
            "ISS-HEAVY"
        ]
        assert listed[str(trace_heavy)][0]["origin_span_id"] == "span-origin-grounded"
        assert [item["cluster_id"] for item in listed[str(trace_other)]] == [
            "ISS-OTHER"
        ]

    def test_is_error_feed_entitled_fails_closed(self):
        org_id = uuid.uuid4()
        with mock.patch("tfc.ee_gating.check_ee_feature", return_value=None) as gate:
            assert is_error_feed_entitled(organization_id=org_id) is True
        gate.assert_called_once_with(EEFeature.ERROR_FEED, org_id=str(org_id))

        with mock.patch(
            "tfc.ee_gating.check_ee_feature",
            side_effect=FeatureUnavailable(EEFeature.ERROR_FEED),
        ):
            assert is_error_feed_entitled(organization_id=org_id) is False

        with mock.patch(
            "tfc.ee_gating.check_ee_feature",
            side_effect=RuntimeError("entitlements unreachable"),
        ):
            assert is_error_feed_entitled(organization_id=org_id) is False

    def test_trace_detail_gates_error_feed_enrichment_on_entitlement(
        self, organization, workspace, user, observe_project
    ):
        from tracer.services.clickhouse.v2.query_builders.trace_detail import (
            retrieve_trace_detail_ch,
        )
        from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailRead

        trace_id = uuid.uuid4()
        span_id = uuid.uuid4()
        cluster = TraceErrorGroup.objects.create(
            project=observe_project,
            cluster_id="ISS-DETAIL-GATE",
            error_type="tool_failure",
            source=ClusterSource.SCANNER,
            title="Entitlement-gated detail issue",
            priority=Priority.HIGH,
            status=FeedIssueStatus.FOR_REVIEW,
            error_count=1,
            total_events=1,
            unique_traces=1,
        )
        ErrorClusterTraces.no_workspace_objects.create(
            trace_id=trace_id,
            span_id=span_id,
            cluster=cluster,
        )

        started = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        detail_read = TraceDetailRead(
            project_id=str(observe_project.id),
            spans=(
                {
                    "id": str(span_id),
                    "trace_id": str(trace_id),
                    "parent_span_id": None,
                    "name": "tool.run",
                    "observation_type": "TOOL",
                    "start_time": started,
                    "end_time": started + timedelta(seconds=1),
                    "input": '{"q": "hi"}',
                    "output": '{"a": "err"}',
                    "model": None,
                    "latency_ms": 1000,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "cost": 0.0,
                    "status": "ERROR",
                    "status_message": "boom",
                    "tags": "[]",
                    "span_events": "[]",
                    "provider": None,
                    "span_attributes": '{"tool.name": "run"}',
                    "project_version_id": None,
                    "custom_eval_config_id": None,
                    "trace_session_id": None,
                    "metadata_json": "{}",
                    "attrs_string": {},
                    "attrs_number": {},
                    "attrs_bool": {},
                },
            ),
            eval_config_ids=(),
            evals=(),
            annotations=(),
            query_count=1,
            elapsed_ms=1.0,
        )
        request = SimpleNamespace(
            organization=organization,
            workspace=workspace,
            user=user,
        )

        with (
            mock.patch(
                "tracer.services.clickhouse.v2.trace_detail_reads.read_trace_detail",
                return_value=detail_read,
            ),
            mock.patch(
                "tfc.ee_gating.check_ee_feature",
                side_effect=FeatureUnavailable(EEFeature.ERROR_FEED),
            ) as denied_gate,
        ):
            unlicensed_detail = retrieve_trace_detail_ch(
                mock.MagicMock(),
                request,
                str(trace_id),
                mock.MagicMock(),
                project_id=str(observe_project.id),
                scope_project_ids=[str(observe_project.id)],
            )

        denied_gate.assert_called_once_with(
            EEFeature.ERROR_FEED, org_id=str(organization.id)
        )
        assert "issues" not in unlicensed_detail
        assert "active_cluster_id" not in unlicensed_detail
        assert (
            "error_feed"
            not in unlicensed_detail["observation_spans"][0]["observation_span"]
        )

        with (
            mock.patch(
                "tracer.services.clickhouse.v2.trace_detail_reads.read_trace_detail",
                return_value=detail_read,
            ),
            mock.patch(
                "tfc.ee_gating.check_ee_feature",
                return_value=None,
            ) as allowed_gate,
        ):
            licensed_detail = retrieve_trace_detail_ch(
                mock.MagicMock(),
                request,
                str(trace_id),
                mock.MagicMock(),
                project_id=str(observe_project.id),
                scope_project_ids=[str(observe_project.id)],
            )

        allowed_gate.assert_called_once_with(
            EEFeature.ERROR_FEED, org_id=str(organization.id)
        )
        assert [item["cluster_id"] for item in licensed_detail["issues"]] == [
            "ISS-DETAIL-GATE"
        ]
        assert licensed_detail["active_cluster_id"] == "ISS-DETAIL-GATE"
        root_span = licensed_detail["observation_spans"][0]["observation_span"]
        assert root_span["error_feed"]["role"] == "origin_span"
        assert root_span["span_attributes"] == {"tool.name": "run"}

    def test_trace_list_gates_error_feed_enrichment_on_entitlement(
        self, organization, workspace, user, observe_project
    ):
        from tracer.selectors.trace_filter_reads import BoundedFilterPage
        from tracer.views.trace import TraceView

        trace_id = uuid.uuid4()
        project_id_str = str(observe_project.id)
        cluster = TraceErrorGroup.objects.create(
            project=observe_project,
            cluster_id="ISS-LIST-GATE",
            error_type="tool_failure",
            source=ClusterSource.SCANNER,
            title="Entitlement-gated list issue",
            priority=Priority.HIGH,
            status=FeedIssueStatus.FOR_REVIEW,
            error_count=1,
            total_events=1,
            unique_traces=1,
        )
        ErrorClusterTraces.no_workspace_objects.create(
            trace_id=trace_id,
            cluster=cluster,
        )

        start_time = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
        bounded_page = BoundedFilterPage(
            rows=[
                {
                    "project_id": project_id_str,
                    "trace_id": str(trace_id),
                    "root_span_id": f"root-{trace_id}",
                    "start_time": start_time,
                    "_root_observation_type": "SPAN",
                    "_root_service_name": "svc",
                    "_root_start_hour": start_time.replace(
                        minute=0, second=0, microsecond=0
                    ),
                    "_root_version": 1,
                }
            ],
            has_more=False,
            complete=True,
            status="complete",
            error_code=None,
            total_rows_lower_bound=1,
            elapsed_ms=1.0,
            query_count=1,
            rows_returned=1,
            result_payload_bytes=1,
            attempts=(),
        )

        def _execute_ch(query, params=None, **kwargs):
            if params and params.get("content_trace_ids"):
                content_rows = []
                for identity in params.get("content_root_identities") or ():
                    proj, tid, span, start_us, kind, svc, hour_us, version = identity
                    content_rows.append(
                        {
                            "project_id": proj,
                            "trace_id": tid,
                            "root_span_id": span,
                            "start_time": datetime.fromtimestamp(
                                start_us // 1_000_000, UTC
                            ).replace(microsecond=start_us % 1_000_000),
                            "_root_observation_type": kind,
                            "_root_service_name": svc,
                            "_root_start_hour": datetime.fromtimestamp(
                                hour_us // 1_000_000, UTC
                            ),
                            "_root_version": version,
                            "input": None,
                            "output": None,
                            "attrs_string": {},
                            "attrs_number": {},
                            "attrs_bool": {},
                            "attributes_extra": "{}",
                            "metadata": "{}",
                            "trace_tags": [],
                        }
                    )
                return SimpleNamespace(data=content_rows)
            return SimpleNamespace(data=[])

        analytics = mock.MagicMock()
        analytics.execute_ch_query.side_effect = _execute_ch

        view = TraceView.__new__(TraceView)
        view._gm = SimpleNamespace(
            success_response=lambda payload: ("ok", payload),
            bad_request=lambda msg: ("bad_request", msg),
            custom_error_response=lambda *args, **kwargs: ("error", args, kwargs),
        )
        request = SimpleNamespace(
            query_params={"page_number": "0", "page_size": "25"},
            organization=organization,
            workspace=workspace,
            user=user,
        )
        validated_data = {
            "filters": [],
            "page_number": 0,
            "page_size": 25,
            "allow_sampled": True,
        }

        with (
            mock.patch(
                "tracer.selectors.trace_filter_reads.read_bounded_filter_page",
                return_value=bounded_page,
            ),
            mock.patch(
                "tfc.ee_gating.check_ee_feature",
                side_effect=FeatureUnavailable(EEFeature.ERROR_FEED),
            ) as denied_gate,
        ):
            status_name, unlicensed_payload = view._list_traces_of_session_clickhouse(
                request,
                project_id=project_id_str,
                validated_data=validated_data,
                analytics=analytics,
                org_project_ids=None,
                org=organization,
            )

        assert status_name == "ok"
        denied_gate.assert_called_once_with(
            EEFeature.ERROR_FEED, org_id=str(organization.id)
        )
        assert "issues" not in unlicensed_payload["table"][0]

        with (
            mock.patch(
                "tracer.selectors.trace_filter_reads.read_bounded_filter_page",
                return_value=bounded_page,
            ),
            mock.patch(
                "tfc.ee_gating.check_ee_feature",
                return_value=None,
            ) as allowed_gate,
        ):
            status_name, licensed_payload = view._list_traces_of_session_clickhouse(
                request,
                project_id=project_id_str,
                validated_data=validated_data,
                analytics=analytics,
                org_project_ids=None,
                org=organization,
            )

        assert status_name == "ok"
        allowed_gate.assert_called_once_with(
            EEFeature.ERROR_FEED, org_id=str(organization.id)
        )
        assert [
            item["cluster_id"] for item in licensed_payload["table"][0]["issues"]
        ] == ["ISS-LIST-GATE"]
