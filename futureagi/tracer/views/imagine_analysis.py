"""
API endpoints for Imagine dynamic analysis.

POST /tracer/imagine-analysis/  — trigger analysis for widgets
GET  /tracer/imagine-analysis/  — poll for results
"""

import uuid

import structlog
from django.db.models import Q
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from tfc.constants.roles import RolePermissions
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.imagine_analysis import ImagineAnalysis
from tracer.models.saved_view import SavedView
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2 import collector_tombstones
from tracer.utils.workspace_scope import (
    project_queryset_for_request,
    project_workspace_scope_q,
)

logger = structlog.get_logger(__name__)

ERROR_RESPONSES = {
    400: ApiErrorResponseSerializer,
    402: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    500: ApiErrorResponseSerializer,
}


class WidgetAnalysisSerializer(serializers.Serializer):
    widget_id = serializers.CharField(max_length=100)
    prompt = serializers.CharField(max_length=8000)


class TriggerAnalysisSerializer(serializers.Serializer):
    saved_view_id = serializers.UUIDField()
    trace_id = serializers.CharField(max_length=255)
    project_id = serializers.UUIDField()
    widgets = WidgetAnalysisSerializer(many=True)
    rerun = serializers.BooleanField(required=False, default=False)


class ImagineAnalysisQuerySerializer(serializers.Serializer):
    saved_view_id = serializers.UUIDField()
    trace_id = serializers.CharField(max_length=255)


class ImagineAnalysisItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    widget_id = serializers.CharField(max_length=100)
    status = serializers.ChoiceField(choices=ImagineAnalysis.STATUS_CHOICES)
    content = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    error = serializers.CharField(required=False, allow_null=True, allow_blank=True)


class ImagineAnalysisResultSerializer(serializers.Serializer):
    analyses = ImagineAnalysisItemSerializer(many=True)


class ImagineAnalysisResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ImagineAnalysisResultSerializer()


def _check_imagine_analysis_admission(org_id: str):
    """Verify Falcon AI entitlement and usage allowance before starting analysis."""
    from tfc.ee_gating import EEFeature, check_ee_feature

    check_ee_feature(EEFeature.FALCON_AI, org_id=org_id)
    try:
        from ee.usage.exceptions import UsageLimitExceeded
        from ee.usage.schemas.event_types import BillingEventType
        from ee.usage.services.metering import check_usage
    except ImportError:
        return None

    usage_check = check_usage(org_id, BillingEventType.FALCON_AI_CHAT)
    if not usage_check.allowed:
        return UsageLimitExceeded(usage_check)
    return None


def _user_can_write(user, organization, workspace) -> bool:
    """Return True when the caller has write access in the view's workspace."""
    if workspace is not None:
        return bool(user.can_write_to_workspace(workspace))
    return bool(
        user.get_organization_role(organization) in RolePermissions.WRITE_ACCESS_ROLES
    )


def _configured_widget_prompts(saved_view: SavedView) -> dict[str, str]:
    """Return widget_id -> prompt mappings stored on a saved view's config."""
    config = saved_view.config if isinstance(saved_view.config, dict) else {}
    widgets = config.get("widgets")
    if not isinstance(widgets, list):
        return {}
    prompts: dict[str, str] = {}
    for widget in widgets:
        if not isinstance(widget, dict):
            continue
        widget_id = widget.get("id")
        dynamic = widget.get("dynamicAnalysis")
        if not isinstance(widget_id, str) or not isinstance(dynamic, dict):
            continue
        prompt = dynamic.get("prompt")
        if isinstance(prompt, str) and prompt.strip():
            prompts[widget_id] = prompt
    return prompts


class ImagineAnalysisView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _get_scoped_saved_view(self, request, saved_view_id, project_id=None):
        queryset = SavedView.objects.select_related("project", "workspace").filter(
            id=saved_view_id,
            project__deleted=False,
        )
        if project_id:
            queryset = queryset.filter(project_id=project_id)
        # Personal views, and the widget results stored under them, are
        # visible only to their creator; project views stay shared.
        queryset = queryset.filter(
            Q(created_by=request.user, visibility="personal") | Q(visibility="project")
        )
        return queryset.get()

    def _trace_in_saved_view(self, request, saved_view: SavedView, trace_id) -> bool:
        """Whether the trace sits in the saved view's project and the caller's scope.

        The scope is the one the trace pages use: the caller's organization
        and, within it, the caller's workspace. Checks Postgres first and falls
        back to ClickHouse for collector-ingested traces that have no Postgres
        Trace row.
        """
        try:
            trace_uuid = uuid.UUID(str(trace_id))
        except ValueError:
            return False
        if saved_view.project_id is None:
            return False
        traces = Trace.no_workspace_objects.filter(
            project_workspace_scope_q(request),
            id=trace_uuid,
            project_id=saved_view.project_id,
            project__deleted=False,
        )
        if traces.exists():
            return True
        project_in_scope = (
            project_queryset_for_request(request)
            .filter(id=saved_view.project_id)
            .exists()
        )
        if not project_in_scope or not collector_tombstones.clickhouse_reads_enabled():
            return False
        canonical_trace_id = str(trace_uuid)
        try:
            live = collector_tombstones.live_span_counts(
                saved_view.project_id,
                [canonical_trace_id],
                server_execution_cap_ms=collector_tombstones._READ_TIMEOUT_MS,
            )
        except Exception as exc:  # noqa: BLE001 - fail closed on ClickHouse read
            logger.warning(
                "imagine_collector_trace_lookup_failed",
                trace_id=canonical_trace_id,
                project_id=str(saved_view.project_id),
                error=str(exc),
            )
            return False
        return bool(live.get(canonical_trace_id))

    @validated_request(
        request_serializer=TriggerAnalysisSerializer,
        responses={200: ImagineAnalysisResponseSerializer, **ERROR_RESPONSES},
    )
    def post(self, request):
        """Trigger analysis for widgets. Creates DB records + starts Temporal workflows."""
        data = request.validated_data
        org = getattr(request, "organization", None) or request.user.organization

        # Validate saved view exists
        try:
            saved_view = self._get_scoped_saved_view(
                request,
                data["saved_view_id"],
                project_id=data["project_id"],
            )
        except SavedView.DoesNotExist:
            return self._gm.not_found("Saved view not found")

        # The analysis reads the trace's spans, so the trace must belong to the
        # saved view's project; any other trace is answered as unknown.
        if not self._trace_in_saved_view(request, saved_view, data["trace_id"]):
            return self._gm.not_found("Trace not found")

        if not _user_can_write(request.user, org, saved_view.workspace):
            return self._gm.forbidden_response(
                "Write access is required to run Imagine analysis."
            )

        is_owner = (
            saved_view.created_by_id is not None
            and saved_view.created_by_id == request.user.id
        )
        configured_prompts = _configured_widget_prompts(saved_view)
        requested_ids = [w["widget_id"] for w in data["widgets"]]
        existing_by_widget = {
            row.widget_id: row
            for row in ImagineAnalysis.objects.filter(
                saved_view=saved_view,
                trace_id=data["trace_id"],
                widget_id__in=requested_ids,
            )
        }

        resolved_widgets: list[tuple[str, str, str | None]] = []
        for widget in data["widgets"]:
            widget_id = widget["widget_id"]
            requested_prompt = widget["prompt"]
            stored_prompt = configured_prompts.get(widget_id)
            if not is_owner:
                if stored_prompt is not None:
                    if requested_prompt.strip() != stored_prompt.strip():
                        return self._gm.forbidden_response(
                            "Only the view owner can change a widget analysis prompt."
                        )
                    effective_prompt = stored_prompt
                else:
                    existing = existing_by_widget.get(widget_id)
                    if (
                        existing is not None
                        and existing.status == "completed"
                        and existing.content
                    ):
                        effective_prompt = existing.prompt
                    else:
                        return self._gm.forbidden_response(
                            "Only the view owner can set a custom widget prompt."
                        )
            else:
                effective_prompt = requested_prompt
            resolved_widgets.append((widget_id, effective_prompt, stored_prompt))

        denial = _check_imagine_analysis_admission(str(org.id))
        if denial is not None:
            return denial.response(self._gm)

        rerun = data["rerun"]
        results = []
        for widget_id, effective_prompt, stored_prompt in resolved_widgets:
            # Check if analysis already exists for this trace+widget
            analysis, created = ImagineAnalysis.objects.get_or_create(
                saved_view=saved_view,
                widget_id=widget_id,
                trace_id=data["trace_id"],
                defaults={
                    "project_id": data["project_id"],
                    "organization": org,
                    "prompt": effective_prompt,
                    "status": "pending",
                },
            )

            if not created:
                prompt_matches = (
                    stored_prompt is None or analysis.prompt == effective_prompt
                )
                if (
                    analysis.status == "completed"
                    and analysis.content
                    and not rerun
                    and prompt_matches
                ):
                    results.append(
                        {
                            "id": str(analysis.id),
                            "widget_id": widget_id,
                            "status": analysis.status,
                            "content": analysis.content,
                        }
                    )
                    continue

                # Check if "running" is stale (>2 min old)
                from django.utils import timezone

                is_stale = (
                    analysis.status == "running"
                    and analysis.updated_at
                    and (timezone.now() - analysis.updated_at).total_seconds() > 120
                )

                if analysis.status == "running" and not is_stale and prompt_matches:
                    results.append(
                        {
                            "id": str(analysis.id),
                            "widget_id": widget_id,
                            "status": "running",
                        }
                    )
                    continue

                # Failed, stale, pending, prompt changed, or rerun — reset and re-run
                analysis.prompt = effective_prompt
                analysis.status = "pending"
                analysis.content = None
                analysis.error = None
                analysis.save(
                    update_fields=["prompt", "status", "content", "error", "updated_at"]
                )

            from tfc.temporal.imagine.client import start_imagine_analysis

            try:
                workflow_id = start_imagine_analysis(
                    analysis_id=str(analysis.id),
                    trace_id=data["trace_id"],
                    org_id=str(org.id),
                    prompt=effective_prompt,
                    project_id=str(saved_view.project_id),
                )
                ImagineAnalysis.objects.filter(id=analysis.id).update(
                    status="running", workflow_id=workflow_id
                )
                result_status = "running"
            except Exception as e:
                logger.error(
                    "imagine_analysis_start_failed",
                    error=str(e),
                    analysis_id=str(analysis.id),
                )
                ImagineAnalysis.objects.filter(id=analysis.id).update(
                    status="failed", error=str(e)[:500]
                )
                result_status = "failed"

            results.append(
                {
                    "id": str(analysis.id),
                    "widget_id": widget_id,
                    "status": result_status,
                }
            )

        return Response({"status": True, "result": {"analyses": results}})

    @validated_request(
        query_serializer=ImagineAnalysisQuerySerializer,
        responses={200: ImagineAnalysisResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        """Poll for analysis results."""
        saved_view_id = request.validated_query_data["saved_view_id"]
        trace_id = request.validated_query_data["trace_id"]
        org = getattr(request, "organization", None) or request.user.organization

        try:
            saved_view = self._get_scoped_saved_view(request, saved_view_id)
        except SavedView.DoesNotExist:
            return self._gm.not_found("Saved view not found")

        if not self._trace_in_saved_view(request, saved_view, trace_id):
            return self._gm.not_found("Trace not found")

        analyses = ImagineAnalysis.no_workspace_objects.filter(
            saved_view=saved_view,
            trace_id=trace_id,
            project=saved_view.project,
            organization=org,
            deleted=False,
        ).values("id", "widget_id", "status", "content", "error")

        return Response(
            {
                "status": True,
                "result": {
                    "analyses": [
                        {
                            "id": str(a["id"]),
                            "widget_id": a["widget_id"],
                            "status": a["status"],
                            "content": a["content"],
                            "error": a["error"],
                        }
                        for a in analyses
                    ]
                },
            }
        )
