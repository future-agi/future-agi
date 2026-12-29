import uuid
from collections import defaultdict
from typing import Any

import structlog
from django.db import InterfaceError, OperationalError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import APIKeyAuthentication, LangfuseBasicAuthentication
from integrations.transformers.langfuse_transformer import LangfuseTransformer
from model_hub.utils.workspace_scope import request_organization
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import (
    ApiDetailErrorResponseSerializer,
    ApiTextErrorResponseSerializer,
)
from tracer.ee_boundary import check_ingestion_rate, check_usage
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.serializers.langfuse_ingestion import (
    LangfuseIngestionRequestSerializer,
    LangfuseIngestionResponseSerializer,
)
from tracer.utils.langfuse_upsert import (
    LangfuseIdCollisionError,
    langfuse_pii_redaction_enabled,
    parse_langfuse_timestamp,
    redact_langfuse_traces,
    upsert_langfuse_trace,
)
from tracer.utils.otel import get_or_create_project
from tracer.utils.parsers import LangfuseSafeJSONParser
from tracer.utils.pii_scrubber import PIIScrubError
from tracer.utils.usage_emit import emit_span_ingestion_usage, request_payload_bytes

logger = structlog.get_logger(__name__)


class LangfuseUsageLimitError(Exception):
    """The tracing quota refused the request before anything was stored."""

    def __init__(self, reason: str = "") -> None:
        super().__init__(reason)
        self.reason = reason


_transformer = LangfuseTransformer()

# Map ingestion event types to Langfuse observation types
_EVENT_TYPE_TO_OBS_TYPE = {
    "generation-create": "GENERATION",
    "generation-update": "GENERATION",
    "span-create": "SPAN",
    "span-update": "SPAN",
    "event-create": "EVENT",
}


def _compute_latency_seconds(start_time_str, end_time_str):
    """Compute latency in seconds from ISO 8601 start/end time strings."""
    start = parse_langfuse_timestamp(start_time_str)
    end = parse_langfuse_timestamp(end_time_str)
    if start and end:
        return (end - start).total_seconds()
    return 0


def _merge_observation_events(obs_list):
    """Merge create + update events that share the same observation ID.

    The Langfuse SDK sends ``generation-create`` with initial data (name,
    model, input, startTime) followed by ``generation-update`` with
    completion data (output, endTime, usage).  If we process them as
    separate observations the update overwrites the create's fields with
    empty values.  Merging preserves all non-None fields from both events.
    Across requests the same rule is owned by ``upsert_langfuse_trace``.
    """
    merged: dict[Any, dict[str, Any]] = {}  # obs_id → merged body dict
    order = []  # preserve insertion order

    for obs in obs_list:
        obs_id = obs.get("id")
        if not obs_id:
            order.append(obs)
            continue

        if obs_id in merged:
            existing = merged[obs_id]
            for key, value in obs.items():
                if value is not None:
                    existing[key] = value
        else:
            merged[obs_id] = dict(obs)  # copy to avoid mutating original
            order.append(merged[obs_id])

    # Recompute latency on merged observations (startTime and endTime
    # may have come from different events).
    for obs in order:
        obs["latency"] = _compute_latency_seconds(
            obs.get("startTime"), obs.get("endTime")
        )
        # Normalise usage → usageDetails after merge
        if obs.get("usage") and not obs.get("usageDetails"):
            obs["usageDetails"] = obs["usage"]

    return order


def _resolve_project(org, workspace, workspace_id, user):
    """Determine which project to ingest traces into.

    Resolution order:
    1. Existing "observe" project in the workspace (most recently created).
    2. Fall back to creating a "Default" observe project via the shared
       ``get_or_create_project`` helper.
    """
    if workspace:
        project = (
            Project.no_workspace_objects.filter(
                organization=org,
                workspace=workspace,
                trace_type="observe",
                deleted=False,
            )
            .order_by("-created_at")
            .first()
        )
        if project:
            return project

    return get_or_create_project(
        project_name="Langfuse Ingest",
        organization_id=str(org.id),
        project_type="observe",
        user_id=str(user.id),
        workspace_id=workspace_id,
    )


class LangfuseIngestionView(APIView):
    """Langfuse-compatible ``POST /api/public/ingestion`` endpoint.

    Accepts batch events from Langfuse SDK / compatible clients (e.g. Vapi)
    and ingests them as traces, observation spans, and scores.

    Returns ``207 Multi-Status`` with per-event success/error reporting,
    matching the Langfuse ingestion API contract.
    """

    # Use plain JSONParser — the Langfuse SDK sends camelCase keys (traceId,
    # startTime, etc.) and we must NOT convert them to snake_case.
    parser_classes = [LangfuseSafeJSONParser]
    authentication_classes = [LangfuseBasicAuthentication, APIKeyAuthentication]
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=LangfuseIngestionRequestSerializer,
        responses={
            207: LangfuseIngestionResponseSerializer,
            402: ApiTextErrorResponseSerializer,
            403: ApiDetailErrorResponseSerializer,
            429: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        batch = request.validated_data.get("batch", [])
        if not batch:
            return Response({"successes": [], "errors": []}, status=207)

        user = request.user
        org = request_organization(request)
        if org is None:
            return Response(
                build_error_envelope("User has no organization.", status_code=403),
                status=403,
            )

        rl_result = check_ingestion_rate(str(org.id))
        if rl_result is not None and not rl_result.allowed:
            limited = Response(
                build_error_envelope(
                    rl_result.reason or "Rate limit exceeded", status_code=429
                ),
                status=429,
            )
            limited["Retry-After"] = str(rl_result.retry_after)
            return limited

        workspace = getattr(request, "workspace", None)
        workspace_id = str(workspace.id) if workspace else None

        successes: list[dict[str, Any]] = []
        errors = []
        # Index by success position, not by client-supplied event id (may repeat).
        event_traces = {}

        # ---- Group events by type and trace ID ----
        trace_bodies: dict[Any, dict[str, Any]] = {}  # langfuse_trace_id → body dict
        observation_bodies = defaultdict(list)  # langfuse_trace_id → [body dicts]
        score_bodies = defaultdict(list)  # langfuse_trace_id → [body dicts]

        for event in batch:
            event_id = event.get("id", str(uuid.uuid4()))
            event_type = event.get("type", "")
            body = event.get("body") or {}

            try:
                if event_type == "trace-create":
                    trace_id = body.get("id") or str(uuid.uuid4())
                    body["id"] = trace_id
                    # Merge if we already have a stub entry for this trace
                    if trace_id in trace_bodies:
                        trace_bodies[trace_id].update(body)
                    else:
                        trace_bodies[trace_id] = body
                    event_traces[len(successes)] = trace_id
                    successes.append({"id": event_id, "status": 201})

                elif event_type in _EVENT_TYPE_TO_OBS_TYPE:
                    body["type"] = _EVENT_TYPE_TO_OBS_TYPE[event_type]
                    if not body.get("id"):
                        body["id"] = str(uuid.uuid4())

                    trace_id = body.get("traceId")
                    if not trace_id:
                        trace_id = str(uuid.uuid4())
                        body["traceId"] = trace_id

                    # Ensure a trace record will be created even without trace-create
                    if trace_id not in trace_bodies:
                        trace_bodies[trace_id] = {"id": trace_id}

                    observation_bodies[trace_id].append(body)
                    event_traces[len(successes)] = trace_id
                    successes.append({"id": event_id, "status": 201})

                elif event_type == "score-create":
                    trace_id = body.get("traceId")
                    if trace_id:
                        score_bodies[trace_id].append(body)
                        if trace_id not in trace_bodies:
                            trace_bodies[trace_id] = {"id": trace_id}
                    event_traces[len(successes)] = trace_id
                    successes.append({"id": event_id, "status": 201})

                elif event_type == "sdk-log":
                    successes.append({"id": event_id, "status": 201})

                else:
                    errors.append(
                        {
                            "id": event_id,
                            "status": 400,
                            "message": f"Unknown event type: {event_type}",
                        }
                    )

            except Exception as e:
                errors.append({"id": event_id, "status": 400, "message": str(e)})

        # ---- Process all traces ----
        failed_trace_ids: set[str] = set()
        refused: set[str] = set()
        written: dict[str, int] = {"traces": 0, "spans": 0}
        if trace_bodies:
            try:
                refused, failed_trace_ids = _process_traces(
                    trace_bodies=trace_bodies,
                    observation_bodies=observation_bodies,
                    score_bodies=score_bodies,
                    org=org,
                    workspace=workspace,
                    workspace_id=workspace_id,
                    user=user,
                    written=written,
                )
                if refused and len(refused) == len(trace_bodies):
                    raise LangfuseIdCollisionError
            except LangfuseIdCollisionError:
                return Response(
                    build_error_envelope(
                        "Observation ids must remain distinct after redaction; "
                        "nothing from this request was stored.",
                        status_code=400,
                    ),
                    status=400,
                )
            except LangfuseUsageLimitError as exc:
                return Response(
                    build_error_envelope(
                        exc.reason or "Usage limit exceeded",
                        status_code=402,
                        code="USAGE_LIMIT_EXCEEDED",
                    ),
                    status=402,
                )
            except PIIScrubError as exc:
                # Raised before the first trace is written, so nothing of this
                # request is stored. The error never carries a value; no traceback.
                logger.warning("langfuse_ingestion_pii_scrub_failed", error=str(exc))
                return Response(
                    build_error_envelope(
                        "PII redaction failed; nothing from this request was "
                        "stored. Retry later.",
                        status_code=503,
                    ),
                    status=503,
                )
            except (OperationalError, InterfaceError):
                raise
            except Exception as e:
                logger.exception("langfuse_ingestion_processing_failed", error=str(e))
                failed_trace_ids = set(trace_bodies.keys())
            finally:
                # Bill what was stored, also when a later trace re-raised.
                if written["traces"] or written["spans"]:
                    emit_span_ingestion_usage(
                        organization_id=org.id,
                        num_traces=written["traces"],
                        num_spans=written["spans"],
                        payload_bytes=request_payload_bytes(request),
                        source="langfuse_ingestion",
                    )

            if refused or failed_trace_ids:
                accepted = []
                for i, item in enumerate(successes):
                    trace_id = event_traces.get(i)
                    if trace_id in refused:
                        errors.append(
                            {
                                "id": item["id"],
                                "status": 400,
                                "message": "Observation ids must remain distinct.",
                            }
                        )
                    elif trace_id in failed_trace_ids:
                        errors.append(
                            {
                                "id": item["id"],
                                "status": 500,
                                "message": "Failed to persist trace event.",
                            }
                        )
                    else:
                        accepted.append(item)
                successes = accepted

        return Response({"successes": successes, "errors": errors}, status=207)


def _existing_trace_projects(
    external_ids: list[str], org, workspace
) -> dict[str, Project]:
    """Map already-ingested Langfuse external trace ids to their existing
    observe project within the same org/workspace so in-flight trace updates
    stay with their original project even if a newer observe project is created.
    """
    if not workspace or not external_ids:
        return {}
    projects: dict[str, Project] = {}
    existing_traces = (
        Trace.no_workspace_objects.filter(
            external_id__in=external_ids,
            project__organization=org,
            project__workspace=workspace,
            project__trace_type="observe",
            project__deleted=False,
        )
        .select_related("project")
        .order_by("created_at")
    )
    for existing in existing_traces:
        if existing.external_id is not None:
            projects.setdefault(existing.external_id, existing.project)
    return projects


def _process_traces(
    trace_bodies,
    observation_bodies,
    score_bodies,
    org,
    workspace,
    workspace_id,
    user,
    *,
    written: dict[str, int] | None = None,
) -> tuple[set[str], set[str]]:
    """Persist grouped trace events into the database.

    Returns ``(refused_trace_ids, failed_trace_ids)`` so callers report 400 for
    refused collisions and 500 for persistence failures instead of silent 201s.
    Raises ``LangfuseUsageLimitError`` before anything is stored or any project
    is created when the tracing quota refuses the request. ``written``, when
    given, accumulates the newly stored ``traces`` and ``spans`` for billing.
    """
    failed_trace_ids: set[str] = set()
    # Merge create + update events for the same observation ID so that update
    # events don't overwrite fields from create events.
    merged_by_trace: dict[Any, list[dict]] = {}
    for langfuse_trace_id in trace_bodies:
        try:
            merged_by_trace[langfuse_trace_id] = _merge_observation_events(
                observation_bodies.get(langfuse_trace_id, [])
            )
        except Exception:
            failed_trace_ids.add(langfuse_trace_id)
            logger.exception(
                "langfuse_ingestion_trace_failed",
                trace_id=langfuse_trace_id,
            )

    if merged_by_trace:
        # Upper bound: one unit per trace plus one per merged observation.
        usage_check = check_usage(
            str(org.id),
            "tracing_event",
            amount=sum(1 + len(merged) for merged in merged_by_trace.values()),
        )
        if not usage_check.allowed:
            raise LangfuseUsageLimitError(usage_check.reason)

    default_project = _resolve_project(org, workspace, workspace_id, user)
    if not default_project:
        logger.error("langfuse_ingestion_no_project", org_id=str(org.id))
        return set(), set(trace_bodies.keys())

    existing_projects = _existing_trace_projects(
        list(trace_bodies.keys()), org, workspace
    )

    logger.info(
        "langfuse_ingestion_start",
        project_id=str(default_project.id),
        project_name=default_project.name,
        trace_count=len(trace_bodies),
    )

    assembled_by_project: dict[Any, tuple[Project, list[dict]]] = {}
    for langfuse_trace_id, merged_obs in merged_by_trace.items():
        trace_body = trace_bodies[langfuse_trace_id]
        try:
            target_project = existing_projects.get(langfuse_trace_id) or default_project
            if target_project.pk not in assembled_by_project:
                assembled_by_project[target_project.pk] = (target_project, [])
            assembled_by_project[target_project.pk][1].append(
                {
                    "id": trace_body["id"],
                    "name": trace_body.get("name"),
                    "input": trace_body.get("input"),
                    "output": trace_body.get("output"),
                    "metadata": trace_body.get("metadata"),
                    "tags": trace_body.get("tags"),
                    "userId": trace_body.get("userId"),
                    "sessionId": trace_body.get("sessionId"),
                    "observations": merged_obs,
                    "scores": score_bodies.get(langfuse_trace_id, []),
                }
            )
        except Exception:
            failed_trace_ids.add(langfuse_trace_id)
            logger.exception(
                "langfuse_ingestion_trace_failed",
                trace_id=langfuse_trace_id,
            )

    # Redact every trace before the first one is stored: a scrub failure raises
    # PIIScrubError and the request stores nothing.
    refused: set[str] = set()
    redacted_pairs: list[tuple[Project, dict]] = []
    for target_project, project_traces in assembled_by_project.values():
        redacted = redact_langfuse_traces(
            project_traces,
            target_project.pk,
            redact=langfuse_pii_redaction_enabled(target_project),
            refused=refused,
        )
        for assembled in redacted:
            redacted_pairs.append((target_project, assembled))

    for target_project, assembled in redacted_pairs:
        try:
            created_span_ids: set[str] = set()
            result = upsert_langfuse_trace(
                assembled_trace=assembled,
                transformer=_transformer,
                project_id=str(target_project.id),
                org=org,
                workspace=workspace,
                org_id=org.id,
                created_span_ids=created_span_ids,
                # Events are partial: a field an event omits or sends as
                # null keeps the value an earlier request stored.
                none_keeps_stored=True,
            )
            if isinstance(result, tuple) and result[0] is None:
                is_deleted_trace = (
                    Trace.all_objects.using("default")
                    .filter(
                        project_id=target_project.id,
                        external_id=assembled["id"],
                        deleted=True,
                    )
                    .exists()
                )
                if not is_deleted_trace:
                    failed_trace_ids.add(assembled["id"])
            elif written is not None and isinstance(result, tuple):
                # Bill a trace only when this upsert created it or inserted at
                # least one of its spans; updates to stored spans and
                # score-only updates bill nothing.
                new_spans = len(created_span_ids)
                if result[0] is True or new_spans > 0:
                    written["traces"] += 1
                written["spans"] += new_spans
        except (OperationalError, InterfaceError):
            raise
        except Exception as exc:  # noqa: BLE001 - per-trace boundary, value-free log
            # A failing trace skips only itself. The error type only, no
            # traceback: the exception text can quote a value from the request.
            failed_trace_ids.add(assembled["id"])
            logger.error(
                "langfuse_ingestion_trace_failed",
                trace_id=assembled["id"],
                error_type=type(exc).__name__,
            )
    return refused, failed_trace_ids
