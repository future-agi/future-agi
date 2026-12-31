"""What a change explanation's verdict can do from the page.

POST /tracer/why/actions/revert-eval/  pin the eval that changed back to the
                                       version before the change (E49)
POST /tracer/why/actions/guard/        save the runs that failed after a
                                       prompt or model change as a dataset,
                                       plus a Simulate scenario when the
                                       project has an agent (E50)

Both need the Insights entitlement and answer 404 while the explainer is off
for the organization (``why_gated``). They write, so Viewers get the
workspace write check's 403, and they take signed-in sessions only. They read
only explanations in the caller's scope, and only completed ones.

Reverting needs eval configs that can be pinned to a version
(``explain.eval_pin_supported``). Until the model has that pin, E49 answers
409 ``eval_pin_unavailable`` and the page shows the action disabled.
"""

from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import is_browser_session
from accounts.services.simulate_access import restrict_simulate_to_environments
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplateVersion
from model_hub.views.utils.dataset_limit import (
    DatasetLimitCheckFailed,
    DatasetLimitReached,
    dataset_limit_check_failed_response,
    dataset_limit_reached_response,
)
from simulate.models import AgentDefinition, Scenarios
from simulate.services import scenario_service
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.why import COMPLETED, RESCORE_CONFIG_KEY
from tracer.serializers.why_actions import (
    WhyGuardRequestSerializer,
    WhyGuardResponseSerializer,
    WhyRevertEvalRequestSerializer,
    WhyRevertEvalResponseSerializer,
)
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.clickhouse.v2 import get_reader
from tracer.services.clickhouse.v2.query_builders import why_behaviour
from tracer.services.dataset_export_scope import export_scope, workspace_scope_q
from tracer.services.why import (
    behaviour,
    compare,
    events,
    explain,
    explanations,
    lanes,
    pairs,
    topic_pairs,
    topic_series,
)
from tracer.tasks import CHUNK_SIZE, process_spans_chunk_task
from tracer.views._license import InsightsLicenseRequired
from tracer.views.dataset import (
    _request_workspace,
    create_new_cells,
    create_new_columns,
    create_new_dataset,
    send_dataset_limit_alert,
)
from tracer.views.why import (
    ERROR_RESPONSES,
    SESSION_ONLY,
    _project,
    _scoped_explanations,
    _take,
    why_gated,
)

logger = structlog.get_logger(__name__)

# What one organization can do in an hour: each revert writes an eval's pin,
# each guard reads ClickHouse and writes a dataset.
REVERTS_PER_HOUR = 30
GUARDS_PER_HOUR = 20
ACTION_RESPONSES = {
    **ERROR_RESPONSES,
    409: ApiErrorResponseSerializer,
    429: ApiErrorResponseSerializer,
}
# The dataset a guard writes has the Close the loop dataset's columns.
GUARD_COLUMNS = [
    {"col_name": "input", "data_type": "json", "span_field": "input"},
    {"col_name": "output", "data_type": "json", "span_field": "output"},
    {"col_name": "model", "data_type": "text", "span_field": "model"},
    {"col_name": "latency_ms", "data_type": "integer", "span_field": "latency_ms"},
    {"col_name": "total_tokens", "data_type": "integer", "span_field": "total_tokens"},
    {"col_name": "id", "data_type": "text", "span_field": "id"},
]
# A Simulate scenario reads at most this many rows from the dataset.
SCENARIO_ROWS = 20

NOT_COMPLETED = "This explanation hasn't finished yet."
NOT_AN_EVAL_CHANGE = "This answer names no eval change to revert."
EVAL_GONE = "This eval is no longer in the project."
TOO_MANY_REVERTS = "Too many reverts this hour. Try again later."
GUARD_SCOPED = "Not available for answers inside filters or a saved report yet."
NO_GUARD_LEAD = (
    "This answer names no prompt, model or release change to test the next version on."
)
NO_PROMPT = "This prompt version can't be found in Prompts."
NOTHING_TO_GUARD = "No failing runs to save for this change."
READ_UNAVAILABLE = "Could not read the runs. Try again."
TOO_MANY_SAVES = "Too many saves this hour. Try again later."


class _Refusal(Exception):
    """Ends the revert's transaction with an answer, so nothing is kept."""

    def __init__(self, status_code: int, message: str, code: str):
        super().__init__(message)
        self.status_code, self.message, self.code = status_code, message, code


def _when(value) -> datetime | None:
    """A kept time (ISO text in UTC, or a datetime) as aware UTC."""
    if isinstance(value, datetime):
        return cast(datetime, lanes.utc(value))
    if not isinstance(value, str):
        return None
    try:
        return cast(datetime, lanes.utc(datetime.fromisoformat(value)))
    except ValueError:
        return None


def _uuid(value) -> str | None:
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError):
        return None


def _event(result: dict, event_id) -> dict | None:
    if not event_id:
        return None
    for event in result.get("events") or []:
        if isinstance(event, dict) and event.get("id") == event_id:
            return event
    return None


def _lead(result: dict) -> dict | None:
    """The change that leads: the cause, or else the largest measured part."""
    lead_id = result.get("cause_event_id")
    if not lead_id:
        steps = [
            step
            for step in result.get("waterfall") or []
            if isinstance(step, dict) and step.get("kind") == "step"
        ]
        lead_id = steps[0].get("event_id") if steps else None
    return _event(result, lead_id)


def _scoped(asked: dict) -> bool:
    """Whether a kept request reads less than the whole project: scope
    filters, or one topic (kept flat in the scope, or nested in an older
    shape). The same-days and behaviour reads skip such answers."""
    if explanations.scope_filters(asked or {}):
        return True
    scope = (asked or {}).get("scope") or {}
    if not isinstance(scope, dict):
        return False
    nested = scope.get("topic")
    topic = nested if isinstance(nested, dict) else scope
    # Every topic of a lens (All topics) reads Topics' sessions, not spans.
    return bool(topic.get("topic_id") or topic.get("lens"))


def _explanation(request, explanation_id):
    """The explanation when it is in the caller's scope and the caller may
    read its project; else None."""
    explanation = (
        _scoped_explanations(request)
        .filter(id=explanation_id)
        .select_related("project", "project__organization")
        .first()
    )
    if explanation is None or _project(request, explanation.project_id) is None:
        return None
    return explanation


def pin_eval_version(config: Any, version: Any) -> bool:
    """Pins ``config`` to ``version`` and reads the live pin back; True when
    it reads ``version``. Reached only once ``explain.eval_pin_supported()``
    says the model has the pin."""
    config.pinned_version = version
    config.save(update_fields=["pinned_version", "updated_at"])
    pinned = config.live_pinned_version()
    return pinned is not None and getattr(pinned, "pk", None) == version.pk


# Not read-only: reverting writes the eval's pin, so Viewers get the
# workspace write check's 403.
class WhyRevertEvalView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _refused(self, status_code, message, code):
        return self._gm.custom_error_response(status_code, message, code=code)

    @why_gated
    @validated_request(
        request_serializer=WhyRevertEvalRequestSerializer,
        responses={200: WhyRevertEvalResponseSerializer, **ACTION_RESPONSES},
    )
    @primary_required
    def post(self, request):
        """Scoring of the eval that changed goes back to the version before
        the change, from now on. Past scores stay as they are. Signed-in
        sessions only."""
        if not is_browser_session(request):
            return self._gm.forbidden_response(SESSION_ONLY)
        data = request.validated_data
        explanation = _explanation(request, data["explanation_id"])
        if explanation is None:
            return self._gm.not_found("Explanation not found")
        if explanation.status != COMPLETED:
            return self._refused(
                status.HTTP_409_CONFLICT, NOT_COMPLETED, "not_completed"
            )
        result = explanation.result or {}
        cause = _event(result, result.get("cause_event_id"))
        if result.get("family") != explain.MEASUREMENT or (
            (cause or {}).get("kind") != explain.EVAL
        ):
            return self._refused(
                status.HTTP_409_CONFLICT, NOT_AN_EVAL_CHANGE, "not_an_eval_change"
            )
        if not hasattr(CustomEvalConfig, "live_pinned_version"):
            return self._refused(
                status.HTTP_409_CONFLICT,
                "This eval cannot be pinned.",
                "eval_pin_unavailable",
            )
        organization_id = explanation.project.organization_id
        if not _take(f"why-revert-eval:{organization_id}", REVERTS_PER_HOUR):
            return self._refused(
                status.HTTP_429_TOO_MANY_REQUESTS, TOO_MANY_REVERTS, "rate_limited"
            )
        diff = (cause or {}).get("diff") or {}
        config_id = _uuid(diff.get("config_id"))
        old_id = _uuid(diff.get("old_version_id"))
        try:
            with transaction.atomic():
                config = (
                    CustomEvalConfig.objects.select_for_update(of=("self",))
                    .filter(
                        id=config_id,
                        project_id=explanation.project_id,
                        deleted=False,
                    )
                    # A re-score's own eval config is not one of the project's.
                    .exclude(config__has_key=RESCORE_CONFIG_KEY)
                    .select_related("eval_template")
                    .first()
                    if config_id
                    else None
                )
                if config is None:
                    raise _Refusal(status.HTTP_404_NOT_FOUND, EVAL_GONE, "not_found")
                old = (
                    EvalTemplateVersion.objects.filter(
                        id=old_id, eval_template_id=config.eval_template_id
                    ).first()
                    if old_id
                    else None
                )
                if old is None:
                    raise _Refusal(
                        status.HTTP_409_CONFLICT,
                        "There is no earlier version.",
                        "no_earlier_version",
                    )
                new_id = _uuid(diff.get("new_version_id"))
                current = config.live_pinned_version()
                current_id = (
                    str(current.pk)
                    if current
                    else str(
                        EvalTemplateVersion.objects.filter(
                            eval_template_id=config.eval_template_id,
                            is_default=True,
                            deleted=False,
                        )
                        .values_list("pk", flat=True)
                        .first()
                        or ""
                    )
                )
                if not new_id or current_id not in (new_id, str(old.pk)):
                    raise _Refusal(
                        status.HTTP_409_CONFLICT,
                        "The active version has changed. Refresh the explanation.",
                        "version_changed",
                    )
                if not pin_eval_version(config, old):
                    raise _Refusal(
                        status.HTTP_409_CONFLICT,
                        "This eval cannot be pinned.",
                        "eval_pin_unavailable",
                    )
        except _Refusal as refusal:
            return self._refused(refusal.status_code, refusal.message, refusal.code)
        logger.info(
            "why_eval_reverted",
            explanation_id=str(explanation.id),
            eval_config_id=str(config.id),
            version_id=str(old.id),
        )
        name = config.name or config.eval_template.name
        return self._gm.success_response(
            {
                "eval_config_id": str(config.id),
                "version": f"v{old.version_number}",
                "lands": f"Evals › {name}",
            }
        )


def _read_window(explanation, result: dict, lead: dict):
    """``(since, until, days)``: the runs the page's flip bar counts, from
    the change's fit window to a week after the onset, inside the
    explanation's window; None when the snapshot lacks a time."""
    window = (explanation.request or {}).get("window") or {}
    start, end = _when(window.get("start")), _when(window.get("end"))
    onset = _when(((result.get("change") or {}).get("onset") or {}).get("t"))
    landed = _when(lead.get("at"))
    if start is None or end is None or onset is None or landed is None:
        return None
    since = max(start, landed - explain.FIT_BEFORE)
    until = min(end, onset + explanations.COMPARE_AFTER)
    if until <= since:
        return None
    first, last = since.date(), (until - timedelta(microseconds=1)).date()
    days = [str(first + timedelta(days=n)) for n in range((last - first).days + 1)]
    return since, until, days


def _failing(rows, limit: int) -> list[str]:
    """The runs with the change that failed where their matched run without
    it did not, in the pairs' own order, each once, at most ``limit``."""
    ordered = sorted(rows, key=lambda row: (int(row["pair_hash"]), str(row["b_trace"])))
    found: list[str] = []
    seen: set[str] = set()
    for row in ordered:
        trace = str(row["b_trace"])
        if row.get("b_failed") and not row.get("a_failed") and trace not in seen:
            seen.add(trace)
            found.append(trace)
    return found[:limit]


def _root_span_ids(project, trace_ids: list[str]) -> list[str]:
    """One retained root span per run, in ``trace_ids`` order; the earliest
    root wins (``roots_by_trace_ids`` orders by start time, then id)."""
    from tracer.services import analysis_retention

    with get_reader() as reader:
        roots = reader.roots_by_trace_ids(trace_ids, project_id=str(project.id))
    roots = analysis_retention.retained_spans(project.id, roots)
    first: dict[str, str] = {}
    for root in roots:
        first.setdefault(str(root.trace_id), str(root.id))
    return [first[trace] for trace in trace_ids if trace in first]


def _closed_until(result: dict, until: datetime) -> datetime:
    """``until``, no later than the last closed bucket the series read, as
    the topic's matched pairs read it."""
    as_of = _when((result.get("series") or {}).get("as_of"))
    return min(until, as_of) if as_of is not None else until


def _unit_root_span_ids(project, unit: str, failing: list[dict], window) -> list[str]:
    """One retained root span per failing unit of a topic, in ``failing``
    order: a run's own root, or for a session the root of the exchange it
    broke on (its ``broke_turn``), else of its last. ``roots_for_units``
    leaves out the deleted ones."""
    from tracer.services.topics import unit_data

    since, until = window
    ids = [str(item["unit_id"]) for item in failing]
    found = unit_data.roots_for_units(
        str(project.id), unit, ids, (since, until + pairs.TRANSCRIPT_SPAN)
    )
    picked: list[str] = []
    for item in failing:
        # A later stored copy of a trace's root wins, as the transcript reads.
        latest: dict[str, Any] = {}
        for root in found.get(str(item["unit_id"])) or []:
            latest[str(root.trace_id)] = root
        roots = sorted(latest.values(), key=lambda root: root.start_time)
        if not roots:
            continue
        turn = item.get("broke_turn")
        at = len(roots) - 1
        if isinstance(turn, int) and 1 <= turn <= len(roots):
            at = turn - 1
        picked.append(str(roots[at].id))
    return picked


def _agent_for(project):
    """The newest agent whose production traces land in the project; None for
    an organization that sees only Simulate's environments, which could not
    open the scenario a guard makes for it."""
    if restrict_simulate_to_environments(project.organization):
        return None
    return (
        AgentDefinition.no_workspace_objects.filter(
            Q(production_project_id=project.id)
            | Q(observability_provider__project_id=project.id),
            organization_id=project.organization_id,
            workspace_id=project.workspace_id,
            deleted=False,
        )
        .order_by("-created_at")
        .first()
    )


def _scenario_for(name: str, organization, workspace):
    if restrict_simulate_to_environments(organization):
        return None
    return (
        Scenarios.no_workspace_objects.filter(
            workspace_scope_q("workspace", workspace, organization),
            name=name,
            organization=organization,
            deleted=False,
        )
        .order_by("-created_at")
        .first()
    )


def _guard_result(dataset, saved: int, existing: bool, scenario_id) -> dict:
    scenario = str(scenario_id) if scenario_id else None
    simulate_url = f"/dashboard/simulate/scenarios/{scenario}" if scenario else None
    return {
        "dataset_id": str(dataset.id),
        "dataset_name": dataset.name,
        "dataset_url": f"/dashboard/develop/{dataset.id}?tab=data",
        "saved": saved,
        "existing": existing,
        "scenario_id": scenario,
        "simulate_url": simulate_url,
    }


def _write_cells_now(dataset, mapping, span_ids, project, organization, scope) -> None:
    """Fills the dataset before a scenario copies it: the scenario workflow
    copies the source rows when it runs, so cells written later would miss
    the scenario."""
    mapping_data = [
        {
            "column_id": str(item["column"].id),
            "column_name": item["column"].name,
            "span_field": item["span_field"],
        }
        for item in mapping
    ]
    for start in range(0, len(span_ids), CHUNK_SIZE):
        process_spans_chunk_task(
            span_ids[start : start + CHUNK_SIZE],
            str(dataset.id),
            mapping_data,
            str(project.id),
            str(organization.id),
            scope=scope,
        )


# Not read-only: a guard writes a dataset and may add a scenario, so Viewers
# get the workspace write check's 403. Cell tasks are dispatched as it runs,
# so it is not one transaction.
class WhyGuardView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _refused(self, status_code, message, code):
        return self._gm.custom_error_response(status_code, message, code=code)

    @why_gated
    @validated_request(
        request_serializer=WhyGuardRequestSerializer,
        responses={200: WhyGuardResponseSerializer, **ACTION_RESPONSES},
    )
    @primary_required
    def post(self, request):
        """Saves the runs that failed with the leading prompt or model change
        while their matched run without it did not, as a dataset, so the
        next version is tested on them before release. With an agent whose
        traces land in the project, a Simulate scenario is added on that
        dataset. Saving the same change again returns the same dataset.
        Signed-in sessions only."""
        if not is_browser_session(request):
            return self._gm.forbidden_response(SESSION_ONLY)
        data = request.validated_data
        explanation = _explanation(request, data["explanation_id"])
        if explanation is None:
            return self._gm.not_found("Explanation not found")
        if explanation.status != COMPLETED:
            return self._refused(
                status.HTTP_409_CONFLICT, NOT_COMPLETED, "not_completed"
            )
        conflict = status.HTTP_409_CONFLICT
        asked = explanation.request or {}
        metric = asked.get("metric") or {}
        in_topic = metric.get("type") == topic_series.TYPE
        # Behaviour is not read for answers inside filters or a report's
        # sample, and neither are the runs a guard would save. A topic's
        # answer saves the topic's own sessions (``topic_pairs``).
        if explanations.scope_filters(asked) or (
            metric.get("run_id") if in_topic else _scoped(asked)
        ):
            return self._refused(conflict, GUARD_SCOPED, "guard_unavailable")
        result = explanation.result or {}
        lead = _lead(result)
        usable = explanations._topic_lead if in_topic else explanations._comparable
        if lead is None or not usable(lead):
            return self._refused(conflict, NO_GUARD_LEAD, "guard_unavailable")
        read = _read_window(explanation, result, lead)
        if read is None:
            return self._refused(conflict, NOTHING_TO_GUARD, "nothing_to_guard")
        since, until, days = read
        project = explanation.project
        unavailable = status.HTTP_503_SERVICE_UNAVAILABLE
        topic_failing: list[dict] = []
        if in_topic:
            peers: list[str] | None = []
            if lead["kind"] == "prompt":
                peers = compare.prompt_peers(project, str(lead["ref"]))
            if peers is None:
                return self._refused(conflict, NO_PROMPT, "guard_unavailable")
            until = _closed_until(result, until)
            try:
                # Only the failing sessions whose spans are still there can
                # be saved as runs.
                topic_failing = topic_pairs.failing_units(
                    project,
                    explanations._topic_metric(explanation, metric),
                    since,
                    until,
                    lead,
                    peers,
                    data["max_sessions"],
                    run=events.connected_rows,
                )
            except (ValueError, events.NotConnected):
                # A filtered topic whose sessions could not all be resolved,
                # or no cluster to read the runs from.
                return self._refused(unavailable, READ_UNAVAILABLE, "read_unavailable")
            except Exception as exc:
                if not is_clickhouse_api_read_unavailable_error(exc):
                    raise
                return self._refused(unavailable, READ_UNAVAILABLE, "read_unavailable")
            failing = [unit["unit_id"] for unit in topic_failing]
        else:
            ref = str(lead["ref"])
            if lead["kind"] == "prompt":
                candidate = behaviour.prompt_candidate(project, ref)
            else:
                candidate = behaviour.model_candidate(ref)
            if candidate is None:
                return self._refused(conflict, NO_PROMPT, "guard_unavailable")
            try:
                rows = events.connected_rows(
                    *why_behaviour.pairs_query(
                        project.id, since, until, candidate, days
                    )
                )
            except events.NotConnected:
                return self._refused(unavailable, READ_UNAVAILABLE, "read_unavailable")
            except Exception as exc:
                if not is_clickhouse_api_read_unavailable_error(exc):
                    raise
                return self._refused(unavailable, READ_UNAVAILABLE, "read_unavailable")
            failing = _failing(rows, data["max_sessions"])
        if not failing:
            return self._refused(conflict, NOTHING_TO_GUARD, "nothing_to_guard")
        organization = project.organization
        workspace = _request_workspace(request)
        scope = export_scope(organization, workspace, request.user)
        label = " ".join(str(lead.get("label") or lead["kind"]).split())
        name = f"Guard · {label} · {str(explanation.id)[:8]}"[:255]
        found = self._existing(name, organization, workspace, len(failing))
        if found is not None:
            return found
        if not _take(f"why-guard:{organization.id}", GUARDS_PER_HOUR):
            return self._refused(
                status.HTTP_429_TOO_MANY_REQUESTS, TOO_MANY_SAVES, "rate_limited"
            )
        try:
            if in_topic:
                unit = str(metric.get("unit") or "sessions")
                span_ids = _unit_root_span_ids(
                    project, unit, topic_failing, (since, until)
                )
            else:
                span_ids = _root_span_ids(project, failing)
        except Exception as exc:
            if not is_clickhouse_api_read_unavailable_error(exc):
                raise
            return self._refused(unavailable, READ_UNAVAILABLE, "read_unavailable")
        if not span_ids:
            return self._refused(conflict, NOTHING_TO_GUARD, "nothing_to_guard")
        try:
            dataset = create_new_dataset(
                name, organization, workspace, str(request.user.id)
            )
        except DatasetLimitCheckFailed:
            return dataset_limit_check_failed_response()
        except DatasetLimitReached as reached:
            if send_dataset_limit_alert is not None:
                send_dataset_limit_alert(organization, reached.limit)
            return dataset_limit_reached_response()
        except ValueError:
            # Saved by a click that landed first.
            found = self._existing(name, organization, workspace, len(span_ids))
            if found is not None:
                return found
            raise
        try:
            mapping = create_new_columns(dataset, GUARD_COLUMNS)
            agent = (
                None
                if restrict_simulate_to_environments(organization)
                else _agent_for(project)
            )
            if agent is not None:
                _write_cells_now(
                    dataset, mapping, span_ids, project, organization, scope
                )
            else:
                create_new_cells(
                    span_ids,
                    dataset,
                    mapping,
                    project_id=str(project.id),
                    org_id=organization.id,
                    scope=scope,
                )
        except Exception:
            # An empty dataset would read as "already saved" on the retry.
            Dataset.no_workspace_objects.filter(id=dataset.id).update(
                deleted=True, deleted_at=timezone.now()
            )
            raise
        scenario_id = None
        if agent is not None:
            made = scenario_service.create_scenario(
                name=name,
                description=(
                    f"Runs that failed after {label}. Test the next version on "
                    "them before release."
                ),
                scenario_type="dataset",
                source_type="agent_definition",
                agent_definition_id=agent.id,
                dataset_id=dataset.id,
                organization=organization,
                workspace=workspace,
                user=request.user,
                no_of_rows=min(len(span_ids), SCENARIO_ROWS),
            )
            if isinstance(made, scenario_service.ServiceError):
                logger.warning(
                    "why_guard_scenario_not_created",
                    explanation_id=str(explanation.id),
                    dataset_id=str(dataset.id),
                    code=made.code,
                )
            else:
                scenario_id = made.get("id")
        logger.info(
            "why_guard_saved",
            explanation_id=str(explanation.id),
            dataset_id=str(dataset.id),
            saved=len(span_ids),
            scenario=bool(scenario_id),
        )
        return self._gm.success_response(
            _guard_result(dataset, len(span_ids), False, scenario_id)
        )

    def _existing(self, name, organization, workspace, saved):
        """The answer for runs saved before: the same dataset, and the
        scenario made with it."""
        dataset = Dataset.no_workspace_objects.filter(
            workspace_scope_q("workspace", workspace, organization),
            name=name,
            organization=organization,
            deleted=False,
        ).first()
        if dataset is None:
            return None
        scenario = (
            None
            if restrict_simulate_to_environments(organization)
            else _scenario_for(name, organization, workspace)
        )
        return self._gm.success_response(
            _guard_result(dataset, saved, True, scenario.id if scenario else None)
        )
