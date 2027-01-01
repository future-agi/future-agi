"""Trace-detail dispatch handler — V2 (ClickHouse).

Under a V2 routing mode (`CH25_QUERY_TYPES_*` lists TRACE_DETAIL as v2_primary /
v2_only) the dispatch returns this class instead of the V1 (PostgreSQL)
``TraceDetailHandler``. It serves the trace detail from the ClickHouse ``spans``
table — which works for CH-only traces (collector ingest, no PG ``Trace`` row)
that the PG path 404s.

It mixes ``V2RewriteMixin`` for parity with the other v2 builders (the
ch25 builder-contract test requires it); the mixin only auto-rewrites ``build*``
SQL methods, of which this handler has none — the ClickHouse query is hand-written
in ``retrieve_trace_detail_ch`` below (the v2 data source), so there is nothing to
rewrite and ``_v2_rewrite_exclude`` stays empty.
"""

from __future__ import annotations

import math
from collections import Counter
from typing import TYPE_CHECKING, Any, cast

import structlog

from agentic_eval.core_evals.fi_utils.code_sandbox_cause import (
    code_sandbox_error_code,
)
from tracer.services.clickhouse.query_builders.trace_detail import (
    TraceDetail,
    TraceDetailHandler,
    compute_trace_capture_coverage,
    compute_trace_summary_and_graph,
)
from tracer.services.clickhouse.v2.query_builders._rewrite import V2RewriteMixin
from tracer.services.clickhouse.v2.span_reader import merge_span_attributes
from tracer.services.eval_tiles import build_eval_rollup, latest_row_per_eval
from tracer.utils.helper import _normalize_eval_output_type
from tracer.utils.semantic_conventions import AttributeAliases
from tracer.utils.skill_files_read import nonspan_attributes, stored_events

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from uuid import UUID

    from rest_framework.request import Request

    from tracer.services.clickhouse.query_service import AnalyticsQueryService
    from tracer.services.clickhouse.read_budget import ReadDeadline
    from tracer.services.clickhouse.v2.span_reader import CHSpan, SpanScalarMetrics
    from tracer.views.trace import TraceView

logger = structlog.get_logger(__name__)

# Marks an exhausted iterator in the explicit-stack tree walk below.
_EXHAUSTED = object()

# Usage keys ingest reads into the token columns. The collector also accepts
# the deprecated GenAI prompt/completion names.
_TOKEN_USAGE_KEYS = (
    *AttributeAliases.INPUT_TOKENS,
    *AttributeAliases.OUTPUT_TOKENS,
    *AttributeAliases.TOTAL_TOKENS,
    "gen_ai.usage.prompt_tokens",
    "gen_ai.usage.completion_tokens",
)


def _is_reported_count(value: Any) -> bool:
    """True for a finite number or numeric string, the values ingest reads."""
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return False
    return isinstance(value, int | float) and math.isfinite(value)


def _span_total_tokens(row: dict[str, Any], span_attrs: dict[str, Any]) -> Any:
    """Return the stored total, or None for an llm span that reported no usage.

    ``total_tokens`` is a non-null column that defaults to 0, so a span sent
    without usage reads back like a measured zero. Only the usage keys kept in
    the span attributes tell them apart. A span whose usage was moved aside
    (``fi.usage.contribution`` = none) keeps its 0.
    """
    total = row.get("total_tokens")
    if (
        total != 0
        or row.get("prompt_tokens")
        or row.get("completion_tokens")
        or str(row.get("observation_type") or "").lower() != "llm"
        or span_attrs.get("fi.usage.contribution") == "none"
    ):
        return total
    if any(_is_reported_count(span_attrs.get(key)) for key in _TOKEN_USAGE_KEYS):
        return total
    return None


def _eval_error_fields(row, explanation, *, is_errored: bool) -> dict:
    """An errored eval's stored error message, and the code of the code
    sandbox's sentence when the message (or, without one, the explanation)
    carries one, so the Evals tab names that cause. None for both otherwise."""
    if not is_errored:
        return {"error_code": None, "error_message": None}
    message = row.get("error_message") or None
    return {
        "error_code": code_sandbox_error_code(message)
        or code_sandbox_error_code(explanation),
        "error_message": message,
    }


def _parse_output_str_list(raw) -> list[str]:
    """Parse a CHOICES eval's ``output_str_list`` (CH JSON string or native list)."""
    import json

    if isinstance(raw, list):
        return [str(x) for x in raw if x not in (None, "")]
    if isinstance(raw, str) and raw.startswith("["):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if isinstance(parsed, list):
            return [str(x) for x in parsed if x not in (None, "")]
    return []


def _cycle_cut_span_ids(parents: dict[str, str | None]) -> set[str]:
    """Return one span id from each loop of stored parent links.

    ``parents`` maps each span id to its stored parent id. A span whose parent
    chain returns to itself (a self-parent or a longer ring) is reachable from
    no root. Placing each returned span at the top level instead of under its
    parent breaks every loop once, so each stored span appears exactly once.
    """
    cuts: set[str] = set()
    done: set[str] = set()
    for start in parents:
        path: set[str] = set()
        span_id: str | None = start
        while (
            span_id is not None
            and span_id in parents
            and span_id not in done
            and span_id not in path
        ):
            path.add(span_id)
            span_id = parents[span_id]
        if span_id is not None and span_id in path:
            cuts.add(span_id)
        done |= path
    return cuts


def link_span_entries(
    span_map: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], set[str]]:
    """Link flat span entries into ``(roots, orphans, cycle_cuts)``.

    A span in a loop of parent links (its own parent, or a ring of spans)
    would hang under no root and drop out of the tree; one span per loop is
    cut and placed in ``orphans``.
    """
    cycle_cuts = _cycle_cut_span_ids(
        {sid: entry["_parent_id"] for sid, entry in span_map.items()}
    )
    roots: list[dict[str, Any]] = []
    orphans: list[dict[str, Any]] = []
    for sid, entry in span_map.items():
        parent_id = entry["_parent_id"]
        if parent_id is None:
            roots.append(entry)
        elif parent_id in span_map and sid not in cycle_cuts:
            span_map[parent_id]["children"].append(entry)
        else:
            orphans.append(entry)
    return roots, orphans, cycle_cuts


def trace_summary_from_span_dicts(
    spans: Sequence[dict[str, Any]],
) -> dict[str, Any] | None:
    """Compute the trace drawer's summary from flat span dicts.

    The dicts are shaped like ``CHSpanReader.to_django_dict`` output. Returns
    ``None`` when any span id appears more than once, matching the drawer's
    fail-closed behavior (``ambiguous_span_identity``).
    """
    if any(n > 1 for n in Counter(s.get("id") for s in spans).values()):
        return None
    span_map: dict[str, dict[str, Any]] = {
        s["id"]: {
            "observation_span": s,
            "children": [],
            "_parent_id": s.get("parent_span_id") or None,
        }
        for s in spans
    }
    roots, orphans, _ = link_span_entries(span_map)
    summary, _ = compute_trace_summary_and_graph(roots + orphans)
    return summary


def trace_summary_from_spans(
    spans: Sequence[CHSpan | SpanScalarMetrics],
) -> dict[str, Any] | None:
    """Compute the trace drawer's summary from flat spans.

    Returns ``None`` when any span id appears more than once, matching the
    drawer's fail-closed behavior (``ambiguous_span_identity``).
    """
    return trace_summary_from_span_dicts(
        [
            {**vars(s), "span_attributes": getattr(s, "attrs_string", None) or {}}
            for s in spans
        ]
    )


# The keys of a span entry that are not a part attached to the span: the span
# itself and the entry's links in the tree.
_ENTRY_TREE_KEYS = frozenset({"observation_span", "children", "_parent_id"})


def _without_quoted_recordings(value: Any, urls: frozenset) -> Any:
    """A copy of ``value`` with every one of ``urls`` (recording URL keys)
    cut out of each string in it (``text_without_recordings``), so a
    recording quoted in free text, an eval explanation or an annotation
    note, is left out too. Walked with an explicit stack; key and list order
    are kept."""
    from simulate.utils.recording_visibility import text_without_recordings

    if isinstance(value, str):
        return text_without_recordings(value, urls)
    if not isinstance(value, (dict, list, tuple)):
        return value
    root: Any = {} if isinstance(value, dict) else []
    stack = [(value, root)]
    while stack:
        source, target = stack.pop()
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, child in items:
            if isinstance(child, (dict, list, tuple)):
                copy: Any = {} if isinstance(child, dict) else []
                stack.append((child, copy))
            elif isinstance(child, str):
                copy = text_without_recordings(child, urls)
            else:
                copy = child
            if isinstance(target, dict):
                target[key] = copy
            else:
                target.append(copy)
    return root


def _names_a_provider_call_id(
    span_attributes: list[Any], span_metadata: list[Any]
) -> bool:
    """Whether any ``(attributes, metadata)`` pair the recording gate reads,
    each span of the trace and its Postgres trace row, names a provider call
    id, read as the gate reads it (``span_call_links``)."""
    from tracer.services.simulation_recordings import span_call_links

    for attributes, metadata in zip(span_attributes, span_metadata, strict=True):
        _, provider_call_id = span_call_links(attributes, metadata=metadata)
        if provider_call_id is not None and str(provider_call_id).strip():
            return True
    return False


def _withhold_trace_recordings(
    request: Request,
    span_map: dict[str, dict[str, Any]],
    trace_data: dict[str, Any] | None,
    *,
    resource_json_by_span: dict[str, str],
    project_id: str,
    trace_id: str,
    read_deadline: ReadDeadline,
    analytics: AnalyticsQueryService,
    unserved_rows: bool = False,
    test_execution_id: UUID | None = None,
    call_execution_id: UUID | None = None,
    header_tags: list[Any] | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Serve the trace without recordings where its run keeps none.

    Ingestion marks only the span of the pulled call, so where any span of
    the trace, or the metadata of its Postgres trace row, is linked to a
    simulation call whose run keeps no recordings, every span of the trace
    is served without them. The gate also checks the runs named by each
    origin-marked span, including marks and run references held only in its
    resource attributes. Where the trace has a stored row that is not served
    (``unserved_rows``: a superseded or deleted version), what every stored
    version of the trace's spans names is read too, those not served included
    (the trace lists read the same rows), under what is left of
    ``read_deadline``. Where neither the rows served nor the organization
    start that read, one probe of every stored row, older and deleted
    versions included, sent through ``analytics`` as the detail's other
    statements are, asks first: the read runs only where a stored row is a
    candidate of it, the trace has more rows than it takes, the probe ran
    under an overflow mode other than ``throw``, it ran with ``final`` on or
    with a table filter, or the probe overruns its caps
    (``read_detail_trace_evidence``). The probe reads every
    column the read's statement reads, under that statement's caps at half
    its memory cap, except on a client that keeps its server's read-only
    mode, which sends it with none of them. The trace is served in strict
    mode where the read found it over its bounds.
    A run or call the request names (``test_execution_id`` /
    ``call_execution_id``) is asked too, in the caller's organization: it can
    only withhold more, never serve a trace another link withholds. Where the
    organization is unknown, a provider call id is matched to no call, so a
    trace any span of which (or its trace row) names one is withheld too, in
    strict mode (``_names_a_provider_call_id``), as the trace lists withhold
    it.

    Each span entry is served without them whole: the span, and the parts
    attached to it (its eval scores, annotations and eval rollup). The
    recording URLs of every span and part are read once, with those the
    linked calls hold themselves, so the same URL held anywhere else under
    any key is left out too, and cut out of the parts' free text where it
    is quoted (``_without_quoted_recordings``). Every other URL is left out
    too, under any key (``without_urls``), whether or not the organization
    is known and the links resolve: a withheld trace is served with no URL
    at all, as a withheld call is on the simulate reads.

    Changes the entries in place and returns the trace header as served, and
    whether the trace is withheld, so what is attached to the trace later
    (its Error Feed annotation) is served as the trace is. The Postgres trace
    row, when there is one, is served without them, and with no URL at all,
    as the shared trace link serves its header. For a trace with no Postgres
    row, ``header_tags`` (the tags its header will show, read outside the span
    entries) are passed through the same cleaning as the trace row, in place:
    each tag name is cut as a span's tag is, an object keeps its colour, and an
    item whose name is cut to empty stays, with the empty name, as it does on
    the span. A trace of a run that keeps its recordings is returned as it is,
    not withheld. A lookup that fails or runs out of time raises
    ``RecordingLookupUnavailable``, and an evidence read or a candidate probe
    that fails or runs out of time raises ``TraceDetailReadUnavailable``: the
    trace is not served either way.
    """
    from simulate.utils.recording_visibility import (
        execution_recordings_kept,
        recording_urls_in,
        withhold_every_url,
        withhold_span_payload,
    )
    from tracer.services.simulation_recordings import (
        PageRecordingGate,
        read_detail_trace_evidence,
        recording_lookups,
        request_organization,
        request_recording_memo,
        withhold_trace_spans,
    )

    organization = request_organization(request)
    entries = list(span_map.values())
    spans = [entry["observation_span"] for entry in entries]
    span_attributes = [span.get("span_attributes") for span in spans]
    span_metadata = [span.get("metadata") for span in spans]
    # The gate decodes each resource as a JSON object when reading the mark.
    span_resources = [resource_json_by_span.get(str(span.get("id"))) for span in spans]
    if trace_data is not None:
        # The Postgres trace row's own metadata may link the call too, as
        # the trace list reads it: one more row with no attributes.
        span_attributes.append({})
        span_metadata.append(trace_data.get("metadata"))
        span_resources.append(None)
    # A superseded or deleted stored row can still decide the recording
    # verdict the trace lists reach. Read its evidence, not its content,
    # where the rows served, the organization or one probe of every stored
    # row start the read, as the span detail and the voice call detail do.
    trace_evidence = read_detail_trace_evidence(
        organization,
        list(zip(span_attributes, span_metadata, span_resources, strict=True)),
        project_id,
        trace_id,
        unserved_rows=unserved_rows,
        deadline=read_deadline,
        analytics=analytics,
        memo=request_recording_memo(request),
    )
    evidence_strict = trace_evidence.strict
    span_evidence = trace_evidence.elements
    recording_gate = PageRecordingGate(
        organization,
        span_attributes,
        extra_call_ids=(call_execution_id,),
        span_metadata=span_metadata,
        span_resources=span_resources,
        span_evidence=span_evidence,
    )
    with recording_lookups():
        named_run_kept = execution_recordings_kept(test_execution_id, organization)
    # Where the organization is unknown, a provider call id is matched to no
    # call (``resolve_provider_call_ids`` answers none), so the gate cannot
    # decide a trace that names one: it is served in strict mode, as the
    # trace lists serve it.
    # An unknown organization also withholds a trace with any evidence, as the
    # trace lists do.
    strict_mode = evidence_strict or (
        organization is None
        and (
            bool(span_evidence)
            or _names_a_provider_call_id(span_attributes, span_metadata)
        )
    )
    if named_run_kept and not recording_gate.withholds_any and not strict_mode:
        return trace_data, False
    parts = [
        {key: value for key, value in entry.items() if key not in _ENTRY_TREE_KEYS}
        for entry in entries
    ]
    trace_urls = withhold_trace_spans(
        [*spans, *parts], recording_gate.call_urls(), every_url=True
    )
    for entry, served in zip(entries, parts, strict=True):
        # The parts hold free text; a recording quoted in it is cut out too.
        entry.update(
            {
                key: _without_quoted_recordings(value, trace_urls)
                for key, value in served.items()
            }
        )
    if trace_data is None:
        # A trace with no Postgres row is built from the root span, which is
        # already served without them. Its header tags are read apart from the
        # span entries, so they are cleaned here, as the trace row's are.
        if header_tags is not None:
            payload: dict[str, Any] = {"tags": list(header_tags)}
            withhold_span_payload(payload, urls=trace_urls | recording_urls_in(payload))
            withhold_every_url(payload)
            header_tags[:] = payload["tags"]
        return None, True
    trace_data = dict(trace_data)
    withhold_span_payload(trace_data, urls=trace_urls | recording_urls_in(trace_data))
    withhold_every_url(trace_data)
    return trace_data, True


class TraceDetailHandlerV2(V2RewriteMixin, TraceDetailHandler):
    """V2 / ClickHouse trace-detail handler."""

    # The handler has no ``build*`` SQL methods for the mixin to rewrite (the
    # ClickHouse query is hand-written in ``retrieve_trace_detail_ch``); the
    # mixin is inherited solely because ``test_ch25_builder_contract`` requires
    # every v2 builder to carry it, so the exclude set is empty.
    _v2_rewrite_exclude = frozenset()

    def __init__(
        self,
        *,
        project_id: str | None = None,
        test_execution_id: UUID | None = None,
        call_execution_id: UUID | None = None,
        cluster_id: str | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.project_id = project_id
        self.test_execution_id = test_execution_id
        self.call_execution_id = call_execution_id
        self.cluster_id = cluster_id

    def fetch(self) -> TraceDetail:
        """Return the assembled trace-detail dict from ClickHouse."""
        return retrieve_trace_detail_ch(
            self.view,
            self.request,
            self.pk,
            self.analytics,
            project_id=self.project_id,
            test_execution_id=self.test_execution_id,
            call_execution_id=self.call_execution_id,
            cluster_id=self.cluster_id,
        )


def retrieve_trace_detail_ch(
    view: TraceView,
    request: Request,
    trace_id: str,
    analytics: AnalyticsQueryService,
    *,
    project_id: str | None = None,
    test_execution_id: UUID | None = None,
    call_execution_id: UUID | None = None,
    cluster_id: str | None = None,
    restrict_to_cluster: bool = False,
    scope_project_ids: Sequence[str] | None = None,
) -> TraceDetail:
    """V2 trace detail from ClickHouse.

    The trace's project is resolved from the CH ``spans`` table (the trace
    may have no PG ``Trace`` row — collector ingest writes spans to CH only)
    and tenant-gated against PG ``Project`` (Project stays in PG). Trace
    metadata is taken from the PG ``Trace`` row when present and otherwise
    synthesized from the root span. Returns the response dict.

    ``project_id`` pins the read to the project the trace was opened from; a
    project outside the caller's scope resolves like a missing trace. With a
    run the caller can read, the hidden project of that run's agent replaces
    the caller's set.

    ``scope_project_ids``, when given, is the complete set of projects the
    read may search (a shared link's projects); it replaces the request's
    workspace scope, and ``project_id`` still pins the read within it.
    """
    from uuid import UUID as _UUID

    from django.db.utils import ProgrammingError

    from tracer.constants.provider_logos import PROVIDER_LOGOS
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.project import Project
    from tracer.models.trace import Trace
    from tracer.models.why import NOT_A_RESCORE_COPY
    from tracer.services.clickhouse.read_budget import (
        ReadDeadline,
        is_clickhouse_query_error,
        is_read_budget_error,
    )
    from tracer.services.clickhouse.v2.saved_tags_flag import saved_tags_enabled
    from tracer.services.clickhouse.v2.saved_tags_overlay import parse_ingested_tags
    from tracer.services.clickhouse.v2.saved_tags_writer import (
        ENTITY_SPAN,
        ENTITY_TRACE,
    )
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        MAX_TRACE_DETAIL_ANNOTATION_LABELS,
        MAX_TRACE_DETAIL_EVAL_CONFIGS,
        TRACE_DETAIL_DEADLINE_MS,
        TraceDetailNotFound,
        TraceDetailReadUnavailable,
        read_saved_tags,
        read_trace_detail,
        read_trace_row_tags,
    )
    from tracer.views.trace import _project_workspace_scope_q

    run_scope = None
    run_denied = False
    if test_execution_id is not None or call_execution_id is not None:
        from tracer.services.simulation_project import (
            run_read_denied,
            run_scope_project_ids,
            simulation_scope_for_run,
        )

        run_scope = simulation_scope_for_run(
            request,
            test_execution_id=test_execution_id,
            call_execution_id=call_execution_id,
        )
        run_denied = run_scope is None and run_read_denied(
            request,
            test_execution_id=test_execution_id,
            call_execution_id=call_execution_id,
        )

    if run_denied:
        # A run the caller may not read reads like a missing trace; it never
        # falls back to the caller's own projects.
        authorized_project_ids = []
    elif run_scope is not None:
        authorized_project_ids = run_scope_project_ids(run_scope, project_id)
    elif scope_project_ids is not None:
        authorized_project_ids = [
            str(value)
            for value in scope_project_ids
            if not project_id or str(value) == str(project_id)
        ][:4097]
    else:
        # Resolve the caller's authorized project scope *before* touching CH.
        # The old first query searched trace_id across every tenant and only
        # checked the selected project afterward; at scale that was both slow
        # and an avoidable cross-tenant probe. Project remains a small PG
        # dimension.
        project_manager = getattr(Project, "no_workspace_objects", Project.objects)
        project_scope = project_manager.filter(
            _project_workspace_scope_q(request, project_prefix="")
        )
        if project_id:
            project_scope = project_scope.filter(id=project_id)
        authorized_project_ids = [
            str(value) for value in project_scope.values_list("id", flat=True)[:4097]
        ]

    # The eval logger has no project column. Resolve the selected project's
    # authorized config IDs only after ``read_trace_detail`` proves the trace's
    # project identity, and retain the same scoped objects for response labels.
    authorized_eval_configs = {}

    def _resolve_eval_config_ids(selected_project_id: str) -> tuple[str, ...]:
        configs = list(
            CustomEvalConfig.objects.filter(
                NOT_A_RESCORE_COPY,
                project_id=selected_project_id,
                deleted=False,
            ).select_related("eval_template")[: MAX_TRACE_DETAIL_EVAL_CONFIGS + 1]
        )
        authorized_eval_configs.update({str(config.id): config for config in configs})
        return tuple(authorized_eval_configs)

    raw_request_org_id = (
        getattr(getattr(request, "organization", None), "id", None)
        if run_scope is None and scope_project_ids is None
        else None
    )
    request_org_id: str | _UUID | None = (
        raw_request_org_id
        if isinstance(raw_request_org_id, (str, _UUID)) and str(raw_request_org_id)
        else None
    )

    def _resolve_annotation_label_ids(
        _selected_project_id: str,
    ) -> tuple[str, ...] | None:
        if request_org_id is None:
            return None
        from model_hub.models.develop_annotations import AnnotationsLabels

        # Resolve by organization only. _base_manager skips the request
        # workspace filter and the soft-delete filter, so scores on labels
        # with workspace NULL, in another workspace of the org, or soft
        # deleted keep reaching the response as before (label_name None).
        raw_label_ids = list(
            AnnotationsLabels._base_manager.filter(
                organization_id=request_org_id
            ).values_list("id", flat=True)[: MAX_TRACE_DETAIL_ANNOTATION_LABELS + 1]
        )
        if len(raw_label_ids) > MAX_TRACE_DETAIL_ANNOTATION_LABELS:
            return None
        return tuple(str(value) for value in raw_label_ids if value)

    annotation_label_ids_resolver = (
        _resolve_annotation_label_ids if request_org_id is not None else None
    )
    project_pinned = bool(project_id)

    read_deadline = ReadDeadline.start(TRACE_DETAIL_DEADLINE_MS)
    try:
        read_kwargs: dict[str, Any] = {
            "analytics": analytics,
            "project_ids": authorized_project_ids,
            "trace_id": str(trace_id),
            "eval_config_ids_resolver": _resolve_eval_config_ids,
            "allow_truncated": True,
        }
        if annotation_label_ids_resolver is not None:
            read_kwargs["annotation_label_ids_resolver"] = annotation_label_ids_resolver
        detail_read = read_trace_detail(**read_kwargs)
    except TraceDetailNotFound:
        # A fixed hint for the caller's outcome log: no readable project, or
        # readable projects without this trace. A missing trace and one in an
        # unreadable project stay indistinguishable here by design.
        raise Trace.DoesNotExist(
            "scope_searched" if any(authorized_project_ids) else "scope_empty"
        ) from None
    logger.info(
        "trace_detail_read_completed",
        query_count=detail_read.query_count,
        elapsed_ms=round(detail_read.elapsed_ms, 2),
        span_count=len(detail_read.spans),
        authorized_project_count=len(authorized_project_ids),
        project_pinned=project_pinned,
        has_unserved_span_rows=getattr(detail_read, "has_unserved_span_rows", False),
    )
    project_id = detail_read.project_id
    span_rows = list(detail_read.spans)
    truncated_span_count = getattr(detail_read, "truncated_span_count", None)
    authorized_eval_config_ids = set(detail_read.eval_config_ids)

    # Trace metadata: PG row when present (full fidelity), else synthesized
    # from the root span below (CH-only trace, or `tracer_trace` dropped
    # post-cutover — the query then raises, treated the same as "no PG row").
    try:
        trace = Trace.objects.filter(id=trace_id, project_id=project_id).first()
    except ProgrammingError:
        trace = None  # tracer_trace dropped post-cutover — expected on CH25
    except Exception:
        logger.exception("trace_detail: PG Trace lookup failed")
        raise
    trace_data = view.get_serializer(trace).data if trace is not None else None

    # Tags saved through Observe replace the ingested tags, for a trace with a
    # Postgres row and for a collector-only one alike. An explicit empty saved
    # list shows no tags.
    try:
        saved_trace_tags = read_saved_tags(
            analytics=analytics,
            project_id=project_id,
            entity_type=ENTITY_TRACE,
            entity_ids=[str(trace_id)],
        ).get(str(trace_id))
        saved_span_tags = read_saved_tags(
            analytics=analytics,
            project_id=project_id,
            entity_type=ENTITY_SPAN,
            entity_ids=[str(row.get("id", "")) for row in span_rows],
        )
    except Exception as exc:
        if is_read_budget_error(exc):
            raise TraceDetailReadUnavailable("read_budget_exceeded") from None
        if is_clickhouse_query_error(exc):
            raise TraceDetailReadUnavailable("clickhouse_query_failed") from None
        raise
    if trace_data is not None and saved_trace_tags is not None:
        trace_data["tags"] = saved_trace_tags
    ingested_span_tags: dict[str, Any] = {}

    # Build span tree
    span_map = {}  # id -> span data

    import json as _json

    def _parse_json(val, default=None):
        if default is None:
            default = {}
        if not val or not isinstance(val, str):
            return val if val is not None else default
        try:
            return _json.loads(val)
        except (ValueError, TypeError):
            return default

    def _parse_content(val):
        if not isinstance(val, str) or not val:
            return _parse_json(val)
        try:
            return _json.loads(val)
        except (ValueError, TypeError):
            return val

    for row in span_rows:
        span_id = str(row.get("id", ""))
        parent_id = row.get("parent_span_id")
        parent_id_str = str(parent_id) if parent_id else None

        provider = row.get("provider")

        span_attrs = merge_span_attributes(
            row.get("attrs_string"),
            row.get("attrs_number"),
            row.get("attrs_bool"),
            row.get("span_attributes"),
        )
        # Build metadata from CH JSON column
        metadata = nonspan_attributes(row.get("metadata_json"))

        raw_custom_eval_config_id = (
            str(row["custom_eval_config_id"])
            if row.get("custom_eval_config_id")
            else None
        )
        ingested_span_tags[span_id] = _parse_json(row.get("tags"), default=[])
        span_data = {
            "id": span_id,
            "project": project_id,
            "project_version": (
                str(row["project_version_id"])
                if row.get("project_version_id")
                else None
            ),
            "trace": str(row.get("trace_id", "")),
            "parent_span_id": parent_id_str,
            "name": row.get("name"),
            "observation_type": row.get("observation_type"),
            "start_time": row.get("start_time"),
            "end_time": row.get("end_time"),
            "input": _parse_content(row.get("input")),
            "output": _parse_content(row.get("output")),
            "model": row.get("model"),
            "model_parameters": _parse_json(row.get("model_parameters")),
            "latency_ms": row.get("latency_ms"),
            "org_id": None,
            "org_user_id": None,
            "prompt_tokens": row.get("prompt_tokens"),
            "completion_tokens": row.get("completion_tokens"),
            "total_tokens": _span_total_tokens(row, span_attrs),
            "response_time": None,
            "eval_id": None,
            "cost": (
                None
                if span_attrs.get("fi.cost.kind") == "unknown"
                and span_attrs.get("fi.usage.contribution") != "none"
                else row.get("cost")
            ),
            "status": row.get("status"),
            "status_message": row.get("status_message"),
            "tags": saved_span_tags.get(span_id, ingested_span_tags[span_id]),
            "metadata": metadata,
            "span_events": stored_events(row.get("span_events")),
            "provider": provider,
            "provider_logo": (
                PROVIDER_LOGOS.get(provider.lower()) if provider else None
            ),
            "span_attributes": span_attrs,
            "custom_eval_config": (
                raw_custom_eval_config_id
                if raw_custom_eval_config_id in authorized_eval_config_ids
                else None
            ),
            "eval_status": None,
            "prompt_version": None,
        }

        span_map[span_id] = {
            "observation_span": span_data,
            "children": [],
            "_parent_id": parent_id_str,
        }

    # ----- Phase 8: Batch fetch eval scores from CH -----
    eval_map = {}
    rollup_rows = []
    try:
        from model_hub.utils.eval_list import derive_output_type

        eval_rows = list(detail_read.evals)
        # Reuse only the project-scoped config objects resolved before the CH
        # eval query. Never label or return a row whose config was not proven
        # to belong to the selected project.
        config_lookup = {
            config_id: {
                # Prefer the CustomEvalConfig's user-given name (e.g.
                # "voice_sentence_count"), fall back to the template
                # name only if unset. This keeps the drawer labels in
                # sync with the trace list column headers.
                "name": config.name
                or (config.eval_template.name if config.eval_template else config_id),
                "output_type": (
                    derive_output_type(config.eval_template)
                    if config.eval_template
                    else None
                ),
                "template_type": (
                    getattr(config.eval_template, "template_type", None)
                    if config.eval_template
                    else None
                ),
                "choices": (
                    list(getattr(config.eval_template, "choices", None) or [])
                    if config.eval_template
                    else []
                ),
                "choices_map": (
                    dict(
                        getattr(config.eval_template, "config", {}).get(
                            "choices_map", {}
                        )
                        or {}
                    )
                    if config.eval_template
                    else {}
                ),
            }
            for config_id, config in authorized_eval_configs.items()
            if config_id in authorized_eval_config_ids
        }
        for row in eval_rows:
            sid = str(row.get("span_id") or "")
            cid = str(row.get("eval_config_id") or "")
            if not sid or sid not in span_map or cid not in config_lookup:
                continue
            rollup_rows.append(
                {
                    **row,
                    "span_id": sid,
                    "span_name": span_map[sid]["observation_span"].get("name") or sid,
                }
            )
        # Pivot into per-span map: one shown row per eval, as the rollup does.
        for display_row in latest_row_per_eval(rollup_rows):
            sid = display_row["span_id"]
            cid = str(display_row.get("eval_config_id") or "")
            info = config_lookup[cid]
            eval_map.setdefault(sid, [])
            # Score is type-dependent; the CH mirror coerces unused typed
            # columns to 0, so route by type (choices → str_list, Pass/Fail →
            # bool, percentage → float) instead of trusting a populated column.
            output_float = display_row.get("output_float")
            output_bool = display_row.get("output_bool")
            output_str = display_row.get("output_str")
            str_list = _parse_output_str_list(display_row.get("output_str_list"))

            is_pass_fail = (
                _normalize_eval_output_type(info.get("output_type")) == "PASS_FAIL"
            )
            score_label = None
            if str_list:
                # Choices: no numeric score — surface the option(s), score None.
                score = None
                score_label = ", ".join(str_list)
            elif is_pass_fail and output_bool is not None:
                score = 100 if output_bool else 0
            elif output_float is not None:
                score = round(output_float * 100, 2)
            elif output_bool is not None:
                score = 100 if output_bool else 0
            else:
                score = None

            explanation = display_row.get("eval_explanation", "")
            # Lifecycle status (pending/running/completed/errored/skipped) so the
            # drawer can render a loading / pending / skipped state per eval.
            status = (display_row.get("status") or "").lower()
            skipped_reason = display_row.get("skipped_reason")

            # An errored or non-terminal row can carry stale/coerced output (the
            # CH mirror stores 0 for a NULL bool), so drop the fabricated
            # score/result — the drawer renders the error / lifecycle state
            # instead. ``status == 'errored'`` is treated as an error even when
            # the legacy ``error`` flag/``output_str`` weren't set. (Named
            # ``result_value`` — ``result`` is the CH query result in the outer
            # scope and must not be shadowed by this loop.)
            is_errored = (
                bool(display_row.get("error"))
                or output_str == "ERROR"
                or status == "errored"
            )
            is_non_terminal = status in ("pending", "running", "skipped")
            drop_derived = is_errored or is_non_terminal
            eval_score = None if drop_derived else score
            eval_score_label = None if drop_derived else score_label
            # Choices: per-option list the drawer renders as separate chips.
            eval_score_items = None if drop_derived else (str_list or None)

            # ``result`` = the raw verdict, by type: choices → the option list,
            # Pass/Fail → the bool, free-text → output_str, numeric → None.
            if drop_derived:
                result_value = None
            elif str_list:
                result_value = str_list
            elif output_str:
                result_value = output_str
            elif is_pass_fail and output_bool is not None:
                result_value = output_bool
            else:
                result_value = None

            eval_map[sid].append(
                {
                    "eval_config_id": cid,
                    "eval_name": info.get("name", cid),
                    "output_type": info.get("output_type"),
                    "template_type": info.get("template_type"),
                    "score": eval_score,
                    "score_label": eval_score_label,
                    "score_items": eval_score_items,
                    "result": result_value,
                    "explanation": (
                        explanation
                        or (skipped_reason if status == "skipped" else None)
                        or None
                    ),
                    "status": status or None,
                    "error": is_errored,
                    **_eval_error_fields(
                        display_row, explanation, is_errored=is_errored
                    ),
                    "skipped": status == "skipped",
                    "skipped_reason": skipped_reason,
                    "target_type": display_row.get("target_type"),
                }
            )
    except Exception:
        logger.exception("Failed to fetch trace eval scores")
        raise

    # ----- Phase 8: Candidate-scoped latest annotations from ClickHouse -----
    annotation_map = {}
    try:
        from model_hub.models.develop_annotations import AnnotationsLabels

        annotation_rows = list(detail_read.annotations)
        label_ids = {
            str(row.get("label_id")) for row in annotation_rows if row.get("label_id")
        }
        label_lookup = (
            {
                str(label.id): label
                for label in AnnotationsLabels.objects.filter(id__in=label_ids)
            }
            if label_ids
            else {}
        )
        for row in annotation_rows:
            sid = str(row.get("span_id") or "")
            if not sid:
                continue
            label_id = str(row.get("label_id") or "")
            label = label_lookup.get(label_id)
            if sid not in annotation_map:
                annotation_map[sid] = []
            annotation_map[sid].append(
                {
                    "label_id": label_id or None,
                    "label_name": getattr(label, "name", None),
                    "label_type": getattr(label, "type", None),
                    "value": _parse_json(row.get("value"), default={}),
                }
            )
    except Exception:
        logger.exception("Failed to fetch trace annotations")
        raise

    # ----- Attach evals + annotations to each span -----
    for sid, entry in span_map.items():
        entry["eval_scores"] = eval_map.get(sid, [])
        entry["annotations"] = annotation_map.get(sid, [])
        if detail_read.annotation_unavailable:
            entry["annotation_unavailable"] = True

    # Build tree: link children to parents. A span in a loop of parent links
    # (its own parent, or a ring of spans) would hang under no root and drop
    # out of the response; one span per loop is listed with the orphans.
    root_spans, orphan_spans, cycle_cuts = link_span_entries(span_map)
    if cycle_cuts:
        logger.warning(
            "trace_detail: parent-link loop listed as orphan",
            cut_spans=len(cycle_cuts),
        )

    root_span_id = (
        str(root_spans[0]["observation_span"].get("id") or "") if root_spans else None
    )
    if detail_read.eval_unavailable:
        for sid, entry in span_map.items():
            entry["eval_rollup"] = {
                "scope": "trace" if sid == root_span_id else "span",
                "evals": [],
                "error": True,
            }
    else:
        rollups = build_eval_rollup(rollup_rows, config_lookup, root_span_id)
        for sid, entry in span_map.items():
            entry["eval_rollup"] = rollups.get(
                sid,
                {
                    "scope": "trace" if sid == root_span_id else "span",
                    "evals": [],
                },
            )

    # ----- Recordings of a simulation call -----
    # Run once every part of each span entry is attached (its eval scores,
    # annotations and eval rollup), so none of them serves a recording the
    # span itself is served without.
    # With FI_SAVED_TAGS_ENABLED on, a collector-only trace shows saved trace
    # tags, else the root span's ingested tags (never the span's saved tags).
    # Both are read outside the span entries the step below cleans, so they go
    # through it as ``header_tags`` and are served cleaned where the trace is
    # withheld. With it off the header shows the tags of the trace's own row
    # and, for a trace nobody tagged, the root span's tags.
    header_tags: list[Any] | None = None
    if trace_data is None and saved_tags_enabled():
        header_tags = list(
            saved_trace_tags
            if saved_trace_tags is not None
            else parse_ingested_tags(ingested_span_tags.get(root_span_id or ""))
        )
    elif trace_data is None:
        # Tagged in Observe: the tags the trace list shows for it.
        header_tags = (
            read_trace_row_tags(
                analytics=analytics, project_id=project_id, trace_id=str(trace_id)
            )
            or None
        )
    trace_data, trace_withheld = _withhold_trace_recordings(
        request,
        span_map,
        trace_data,
        resource_json_by_span=getattr(detail_read, "resource_json_by_span", None) or {},
        project_id=project_id,
        trace_id=trace_id,
        read_deadline=read_deadline,
        analytics=analytics,
        unserved_rows=bool(getattr(detail_read, "has_unserved_span_rows", False)),
        test_execution_id=test_execution_id,
        call_execution_id=call_execution_id,
        header_tags=header_tags,
    )

    # Clean up internal fields. A stack of child iterators visits the entries
    # in the recursive walk's order (each root's subtree, then each orphan's)
    # without one Python frame per tree level, so a parent chain as long as
    # the span cap cannot reach the interpreter recursion limit.
    clean_pending: list[Iterator[dict[str, Any]]] = [
        iter(orphan_spans),
        iter(root_spans),
    ]
    while clean_pending:
        item = next(clean_pending[-1], _EXHAUSTED)
        if item is _EXHAUSTED:
            clean_pending.pop()
            continue
        entry = cast("dict[str, Any]", item)
        del entry["_parent_id"]
        clean_pending.append(iter(entry["children"]))

    observation_spans_response = root_spans + orphan_spans

    # Summary + agent graph from the shared compute over the assembled span
    # tree — the same helper the V1 (PG) handler uses, so the two paths cannot
    # drift in the totals or graph shape.
    summary, graph = compute_trace_summary_and_graph(observation_spans_response)

    # CH-only trace (no PG row): synthesize the trace metadata from the root
    # span so the response shape matches the PG serializer.
    if trace_data is None:
        root_obs = (root_spans[0].get("observation_span") if root_spans else {}) or {}
        # The trace's session is the root span's session; when the root has
        # none, the first span (in read order) that carries one.
        session_id = None
        for _row in [r for r in span_rows if not r.get("parent_span_id")] + span_rows:
            _sid = _row.get("trace_session_id")
            if _sid and str(_sid) != "00000000-0000-0000-0000-000000000000":
                session_id = str(_sid)
                break
        trace_data = {
            "id": str(trace_id),
            "project": str(project_id),
            "project_version": root_obs.get("project_version"),
            "name": root_obs.get("name"),
            "metadata": root_obs.get("metadata") or {},
            "input": root_obs.get("input"),
            "output": root_obs.get("output"),
            "error": summary["error_count"] > 0,
            "session": session_id,
            "external_id": None,
            "tags": (
                header_tags if header_tags is not None else (root_obs.get("tags") or [])
            ),
        }

    result: TraceDetail = {
        "trace": trace_data,
        "observation_spans": observation_spans_response,
        "summary": summary,
        "graph": graph,
    }
    capture = compute_trace_capture_coverage(observation_spans_response)
    if capture is not None:
        result["capture_coverage"] = capture
    if truncated_span_count is not None:
        result["spans_truncated"] = True
        result["trace_span_count"] = truncated_span_count
    if run_scope is None:
        from django.db import DatabaseError

        try:
            from tracer.queries.trace_error_feed import (
                annotate_trace_detail_with_error_feed,
                is_error_feed_entitled,
            )

            entitlement_org = getattr(request, "organization", None)
            entitlement_org_id = getattr(entitlement_org, "id", None)
            if is_error_feed_entitled(organization_id=entitlement_org_id):
                # The annotation quotes the investigation of this trace (its
                # statement and explanations), so it is served as the trace
                # is: in strict mode where the trace is withheld.
                issues, active_cluster_id = annotate_trace_detail_with_error_feed(
                    project_id=str(project_id),
                    trace_id=str(trace_id),
                    observation_spans=observation_spans_response,
                    cluster_id=cluster_id or None,
                    restrict_to_cluster=restrict_to_cluster,
                    strict_mode=trace_withheld,
                )
                if issues:
                    result["issues"] = issues
                    if active_cluster_id:
                        result["active_cluster_id"] = active_cluster_id
        except (DatabaseError, LookupError, ValueError, TypeError, RuntimeError) as exc:
            logger.warning(
                "trace_detail_error_feed_enrichment_failed",
                trace_id=str(trace_id),
                project_id=str(project_id),
                error=str(exc),
            )
    return result
