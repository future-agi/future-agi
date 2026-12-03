"""Insights reports over the calls of a simulation run, from the run page.

GET    .../insights/configs/               the run's saved reports
POST   .../insights/configs/               save a report setup without running it
GET    .../insights/configs/<id>/          one report: its setup and its runs
DELETE .../insights/configs/<id>/          delete a saved report
POST   .../insights/preview/               what a report reads from 3 calls
POST   .../insights/estimate/              how many calls a report reads, and its price
POST   .../insights/runs/                  start a report over every finished call
GET    .../insights/runs/<id>/             a report's progress, then its findings
GET    .../insights/runs/<id>/units/       the calls of a report, by category
POST   .../insights/runs/<id>/ask/         a question about a finished report

Every route finds the run first (``resolve_run_scope``) and reads configs and
reports only through ``run_configs`` and ``run_reports``. Each route carries
the licence check of Observe's Insights routes. The report reads every
finished call (at most 500, never a sample); the server sets the engine (the
built-in one), the sample size and the calls, never the request. A report has
no stop, and no cited media.
"""

from __future__ import annotations

import structlog
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import viewer_denied
from tfc.ee_gates import RetentionPolicyUnavailable, trace_retention_cutoff
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import EmptyRequestSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.insights import InsightConfig, InsightLens, InsightRun, InsightUnit
from tracer.services.analysis_retention import (
    AnalysisSourceExpired,
    require_retained_source,
)
from tracer.services.insight_lost_runs import settle_lost_runs
from tracer.services.insight_runs import active_report_run, reserve_report_run
from tracer.services.run_insights import (
    MAX_CALLS,
    RunInsightsRefused,
    population_for,
    project_for_run,
    resolve_run_scope,
    run_configs,
    run_reports,
)
from tracer.views import insights as observe
from tracer.views._license import InsightsLicenseRequired

logger = structlog.get_logger(__name__)

ERRORS = observe.ERROR_RESPONSES
# A write also answers a Viewer's 403, which the viewer_denied mark documents.
WRITE_ERRORS = {code: body for code, body in ERRORS.items() if code != 403}


class RunInsightConfigSerializer(serializers.Serializer):
    """A report's setup. The unit is always calls and the sample is every call,
    so neither is asked."""

    name = serializers.CharField(max_length=255)
    lens = serializers.ChoiceField(choices=InsightLens.choices)
    question = serializers.CharField(max_length=500)
    agent_description = serializers.CharField(
        max_length=500, required=False, allow_blank=True
    )
    instructions = serializers.CharField(
        max_length=1000, required=False, allow_blank=True
    )
    attributes = observe.InsightAttributeSerializer(
        many=True, required=False, max_length=8
    )


class RunInsightLaunchSerializer(serializers.Serializer):
    config_id = serializers.UUIDField(required=False)
    config = RunInsightConfigSerializer(required=False)
    reset_taxonomy = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        if not attrs.get("config_id") and not attrs.get("config"):
            raise serializers.ValidationError("Provide config_id or config.")
        return attrs


class RunInsightPreviewSerializer(serializers.Serializer):
    config = RunInsightConfigSerializer()
    # Calls of this run; without them, the first three finished ones.
    call_ids = serializers.ListField(
        child=serializers.CharField(max_length=64),
        min_length=1,
        max_length=3,
        required=False,
    )


class RunInsightEstimateResultSerializer(serializers.Serializer):
    calls = serializers.IntegerField()
    max_calls = serializers.IntegerField()
    credits_estimate = serializers.FloatField(allow_null=True)
    credit_limited = serializers.BooleanField()
    credits_left = serializers.FloatField(allow_null=True)
    credit_message = serializers.CharField(allow_null=True)


class RunInsightEstimateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = RunInsightEstimateResultSerializer()


class RunInsightRunDetailSerializer(observe.InsightRunDetailSerializer):
    unread_count = serializers.IntegerField()


class RunInsightRunResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = RunInsightRunDetailSerializer()


def _refused(gm, refusal: RunInsightsRefused):
    return gm.custom_error_response(refusal.status, refusal.message, code=refusal.code)


def _config_for(scope, config_id):
    return run_configs(scope).filter(id=config_id).first()


def _item(config, scope) -> dict:
    """A saved report as the list shows it: only reports that may be served
    count as its runs."""
    return observe._config_item(
        config,
        with_runs=True,
        runs_of=run_reports(scope).filter(config=config),
    )


def _spec_fields(spec: dict) -> dict:
    return {
        "name": spec["name"],
        "unit": "calls",
        "lens": spec["lens"],
        "question": spec["question"],
        "agent_description": spec.get("agent_description") or "",
        "instructions": spec.get("instructions") or "",
        "attributes": list(spec.get("attributes") or []),
    }


class RunInsightConfigsView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        responses={200: observe.InsightConfigListResponseSerializer, **ERRORS},
    )
    def get(self, request, test_execution_id):
        """The run's saved reports, newest first, with their latest report."""
        scope = resolve_run_scope(request, test_execution_id)
        configs = run_configs(scope).order_by("-created_at")
        return self._gm.success_response(
            {
                "configs": [
                    observe._config_item(
                        config, runs_of=run_reports(scope).filter(config=config)
                    )
                    for config in configs
                ]
            }
        )

    @viewer_denied("save a report on calls")
    @validated_request(
        request_serializer=RunInsightConfigSerializer,
        responses={200: observe.InsightConfigResponseSerializer, **WRITE_ERRORS},
    )
    def post(self, request, test_execution_id):
        """Save a report's setup over this run's calls, without running it."""
        scope = resolve_run_scope(request, test_execution_id)
        try:
            project = project_for_run(scope)
        except RunInsightsRefused as refusal:
            return _refused(self._gm, refusal)
        spec = request.validated_data
        config = InsightConfig.objects.create(
            project=project,
            organization=scope.organization,
            workspace_id=scope.workspace_id,
            created_by=request.user,
            test_execution=scope.execution,
            sample_size=observe.DEFAULT_SAMPLE,
            scope={"label": "Every finished call of this run"},
            **_spec_fields(spec),
        )
        return self._gm.success_response(_item(config, scope))


class RunInsightConfigDetailView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        responses={200: observe.InsightConfigResponseSerializer, **ERRORS}
    )
    def get(self, request, test_execution_id, config_id):
        scope = resolve_run_scope(request, test_execution_id)
        config = _config_for(scope, config_id)
        if config is None:
            return self._gm.not_found("Report not found")
        return self._gm.success_response(_item(config, scope))

    @viewer_denied("delete a report on calls")
    @validated_request(
        responses={200: observe.InsightConfigResponseSerializer, **WRITE_ERRORS}
    )
    def delete(self, request, test_execution_id, config_id):
        """Delete a saved report and hide its runs."""
        scope = resolve_run_scope(request, test_execution_id)
        config = _config_for(scope, config_id)
        if config is None:
            return self._gm.not_found("Report not found")
        item = _item(config, scope)
        config.delete()
        InsightRun.objects.filter(config=config).update(
            deleted=True, deleted_at=timezone.now()
        )
        return self._gm.success_response(item)


class RunInsightPreviewView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @viewer_denied("preview a report on calls")
    @validated_request(
        request_serializer=RunInsightPreviewSerializer,
        responses={200: observe.InsightPreviewResponseSerializer, **WRITE_ERRORS},
    )
    def post(self, request, test_execution_id):
        """What a report reads from up to three of the run's calls, on the
        built-in engine whether or not an agent is configured."""
        scope = resolve_run_scope(request, test_execution_id)
        modules = observe._pipeline()
        if modules is None:
            return observe._unavailable(self._gm)
        draft, _, InsightModelError = modules
        try:
            calls = population_for(scope)
        except RunInsightsRefused as refusal:
            return _refused(self._gm, refusal)
        org = scope.organization
        denied = observe._gate(self._gm, org)
        if denied:
            return denied
        if not observe._spend("draft", org.id, observe.DRAFTS_PER_HOUR):
            return observe._rate_limited(
                self._gm, "Too many previews this hour. Try again later."
            )
        engine = observe.builtin_engine()
        refused = observe._credits_refused(
            self._gm, org, "preview", unit="calls", engine=engine
        )
        if refused:
            return refused
        try:
            from ee.agenthub.insights.llm import Spend
        except ImportError:
            return observe._unavailable(self._gm)
        data = request.validated_data
        config = data["config"]
        spend = Spend()
        ids = data.get("call_ids") or [call_id for call_id, _ in calls[:3]]
        try:
            units = draft.preview(
                project_id="",
                unit="calls",
                lens_key=config["lens"],
                question=config["question"],
                agent_description=config.get("agent_description") or "",
                instructions=config.get("instructions") or "",
                attributes=config.get("attributes") or [],
                unit_ids=ids,
                spend=spend,
                engine=engine,
                read_options={"test_execution_id": str(scope.execution.id)},
            )
        except InsightModelError as exc:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                str(exc),
                code="insight_unavailable",
            )
        observe._charge(
            org,
            spend.cost_usd,
            "insights_preview",
            scope.execution.id,
            spend=spend,
            models=observe._ran_on(engine),
        )
        return self._gm.success_response({"units": units})


class RunInsightEstimateView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @viewer_denied("price a report on calls")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: RunInsightEstimateResponseSerializer, **WRITE_ERRORS},
    )
    def post(self, request, test_execution_id):
        """How many calls a report reads (all of them) and what it costs, for
        the engine a launch would use."""
        scope = resolve_run_scope(request, test_execution_id)
        try:
            calls = population_for(scope)
        except RunInsightsRefused as refusal:
            return _refused(self._gm, refusal)
        estimate = observe._credit_estimate(
            scope.organization,
            len(calls),
            "calls",
            None,
            engine=observe.builtin_engine(),
        )
        return self._gm.success_response(
            {
                "calls": len(calls),
                "max_calls": MAX_CALLS,
                "credits_estimate": estimate["credits_estimate"],
                "credit_limited": estimate["credit_limited"],
                "credits_left": estimate["credits_left"],
                "credit_message": estimate["credit_message"],
            }
        )


class RunInsightRunsView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @viewer_denied("run a report on calls")
    @validated_request(
        request_serializer=RunInsightLaunchSerializer,
        responses={200: observe.InsightRunCreatedResponseSerializer, **WRITE_ERRORS},
    )
    def post(self, request, test_execution_id):
        """Start a report over every finished call of the run."""
        scope = resolve_run_scope(request, test_execution_id)
        modules = observe._pipeline()
        if modules is None:
            return observe._unavailable(self._gm)
        _, pipeline, _ = modules
        gm = self._gm
        org = scope.organization
        data = request.validated_data
        try:
            calls = population_for(scope)
            project = project_for_run(scope)
        except RunInsightsRefused as refusal:
            return _refused(gm, refusal)
        denied = observe._gate(gm, org)
        if denied:
            return denied
        # The same check the first stage makes, before any report is made that
        # it would retire.
        try:
            cutoff = trace_retention_cutoff(org.id)
        except RetentionPolicyUnavailable as exc:
            return gm.custom_error_response(
                503, str(exc), code="retention_policy_unavailable"
            )
        try:
            require_retained_source(org.id, calls[0][1], cutoff=cutoff)
        except AnalysisSourceExpired as exc:
            return gm.custom_error_response(
                status.HTTP_409_CONFLICT, str(exc), code="source_expired"
            )
        config = None
        if data.get("config_id"):
            config = _config_for(scope, data["config_id"])
            if config is None:
                return gm.not_found("Report not found")
            active = active_report_run(config)
            if active is not None:
                settle_lost_runs([active])
            if active is not None and active.status in ("pending", "running"):
                return gm.success_response(
                    {"run_id": active.id, "config_id": config.id}
                )
        engine = observe.builtin_engine()
        refused = observe._credits_refused(
            gm,
            org,
            "run",
            sample_size=len(calls),
            unit="calls",
            project=project,
            engine=engine,
            saved_categories=config is not None
            and bool((config.taxonomy or {}).get("subs"))
            and not data.get("reset_taxonomy"),
        )
        if refused:
            return refused
        if not observe._spend("run", org.id, observe.RUNS_PER_HOUR):
            return observe._rate_limited(gm)
        if config is None:
            config = InsightConfig.objects.create(
                project=project,
                organization=org,
                workspace_id=scope.workspace_id,
                created_by=request.user,
                test_execution=scope.execution,
                sample_size=len(calls),
                scope={"label": "Every finished call of this run"},
                **_spec_fields(data["config"]),
            )

        population = [
            {"id": call_id, "time": stamp.isoformat()} for call_id, stamp in calls
        ]

        def create(locked: InsightConfig) -> InsightRun:
            # Every call is read: the size is the number of calls, never a
            # default, and the engine is the server's.
            return pipeline.create_run(
                config=locked,
                scope=locked.scope or {},
                population=population,
                sample_size=len(calls),
                user=request.user,
                discover=bool(data.get("reset_taxonomy")),
                engine=engine,
                retention_cutoff=cutoff,
            )

        try:
            reservation = reserve_report_run(config, create)
        except InsightConfig.DoesNotExist:
            return gm.not_found("Report not found")
        config, run = reservation.config, reservation.run
        if reservation.created:
            observe._start(run)
            if data.get("reset_taxonomy") and run.status != "failed":
                InsightConfig.objects.filter(
                    id=config.id, taxonomy=config.taxonomy
                ).update(taxonomy={}, updated_at=timezone.now())
        return gm.success_response({"run_id": run.id, "config_id": config.id})


class RunInsightRunDetailView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        responses={200: RunInsightRunResponseSerializer, **ERRORS},
    )
    def get(self, request, test_execution_id, run_id):
        """A report's progress while it works, and its findings once done."""
        scope = resolve_run_scope(request, test_execution_id)
        run = run_reports(scope).filter(id=run_id).select_related("config").first()
        if run is None:
            return self._gm.not_found("Report run not found")
        siblings = run_reports(scope).filter(config_id=run.config_id)
        return self._gm.success_response(
            {
                **observe.report_detail(run, siblings),
                "unread_count": InsightUnit.objects.filter(
                    run=run, status="unread"
                ).count(),
            }
        )


class RunInsightUnitsView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=observe.InsightUnitsQuerySerializer,
        responses={200: observe.InsightUnitsResponseSerializer, **ERRORS},
    )
    def get(self, request, test_execution_id, run_id):
        scope = resolve_run_scope(request, test_execution_id)
        run = run_reports(scope).filter(id=run_id).first()
        if run is None:
            return self._gm.not_found("Report run not found")
        return observe.report_units(self._gm, run, request.validated_query_data)


class RunInsightAskView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @viewer_denied("ask about a report on calls")
    @validated_request(
        request_serializer=observe.InsightAskSerializer,
        responses={200: observe.InsightAskResponseSerializer, **WRITE_ERRORS},
    )
    def post(self, request, test_execution_id, run_id):
        """A question about a finished report: the same sequence as Observe's."""
        if observe._ask_modules() is None:
            return observe._unavailable(self._gm)
        scope = resolve_run_scope(request, test_execution_id)
        run = run_reports(scope).filter(id=run_id).first()
        if run is None:
            return self._gm.not_found("Report run not found")
        return observe.answer_report_question(
            self._gm, scope.organization, run, request.validated_data
        )


__all__ = [
    "RunInsightAskView",
    "RunInsightConfigDetailView",
    "RunInsightConfigsView",
    "RunInsightEstimateView",
    "RunInsightPreviewView",
    "RunInsightRunDetailView",
    "RunInsightRunsView",
    "RunInsightUnitsView",
]
