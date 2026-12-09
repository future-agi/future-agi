"""ADD110 C4B: RED-first contracts against the pinned 1aaf8b2d readers.

No xfail: tagged cases must fail until production exclusion is implemented.
The agreement requires a visible omission count, but does not name its field.
This packet proposes ``not_assessed_count`` on each per-config rollup and on
legacy per-span count envelopes; it counts span/config targets, not attempts.
Positive controls allow absent zero-count metadata on the base, but reject any
nonzero omission count. Dedicated RED count tests require explicit keys, even
for the untagged sibling. This separates preservation from new-field exposure.
Retained late markers must name ``fi.trial.after_deadline`` as skipped_reason;
an unrelated lifecycle skip is not evidence that the late predicate was applied.

The pure-helper tests explicitly enrich rows with current canonical attributes
from real PG spans. The separate real-CH selection/handler tests must prove the
production join; passing the pure tests alone is not integration coverage.
No worker is invoked: C4 re-entry means rereading completed/retried eval logs.
R-LIT: no credential-shaped values are needed by these fixtures.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db.models import BooleanField, Case, Q, Value, When

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.trace import Trace
from tracer.serializers.trace import TraceSerializer
from tracer.services.clickhouse.query_builders.trace_detail import TraceDetailHandler
from tracer.services.clickhouse.v2 import trace_detail_reads
from tracer.services.clickhouse.v2.query_builders.trace_detail import (
    TraceDetailHandlerV2,
)
from tracer.services.clickhouse.v2.span_reader import merge_span_attributes
from tracer.services.eval_tiles import (
    NotAssessedKey,
    build_eval_rollup,
    count_column_metadata,
    count_mode_cell,
    select_latest_completed,
)
from tracer.tests._ch_seed import (
    _ensure_ch_eval_logger_table,
    seed_ch_span,
    seed_ch_spans,
)

pytestmark = pytest.mark.django_db(transaction=True)

KEY = "fi.trial.after_deadline"
LATE_CASES = ("bool-true", "string-true")
CASE_IDS = (
    "bool-true",
    "string-true",
    "absent",
    "bool-false",
    "string-True",
    "string-one",
    "number-one",
    "number-zero",
    "number-two",
    "null",
    "string-TRUE",
    "padded-true",
    "string-false",
    "empty-list",
    "true-list",
    "empty-object",
    "nested-value",
    "nested-key",
    "metadata-only",
    "resource-only",
    "event-only",
    "input-only",
    "output-only",
    "eval-only",
)
ELIGIBLE_CASES = CASE_IDS[2:]
OTHER_SKIP_REASON = "mapping_input_missing"
KINDS = ("pass_fail", "choices", "percentage")
TOPOLOGIES = ("root", "child", "orphan")
LOGGER_KINDS = ("cdc", "direct")
TARGET_KINDS = ("span", "trace")
LIFECYCLES = ("completed", "pending", "running", "skipped", "errored")
CH_IS_LATE = (
    "((mapContains(attrs_bool, %(late_key)s) AND "
    "attrs_bool[%(late_key)s] = %(late_bool_one)s) OR "
    "(mapContains(attrs_string, %(late_key)s) AND "
    "attrs_string[%(late_key)s] = %(late_string_true)s))"
)
LATE_PARAMS = {"late_key": KEY, "late_bool_one": 1, "late_string_true": "true"}


def _payload(case):
    values = {
        "bool-true": True,
        "string-true": "true",
        "bool-false": False,
        "string-True": "True",
        "string-one": "1",
        "number-one": 1,
        "number-zero": 0,
        "number-two": 2,
        "null": None,
        "string-TRUE": "TRUE",
        "padded-true": " true ",
        "string-false": "false",
        "empty-list": [],
        "true-list": [True],
        "empty-object": {},
        "nested-value": {"nested": True},
    }
    if case in values:
        return {KEY: deepcopy(values[case])}, {}
    placements = {
        "absent": ({}, {}),
        "nested-key": ({"fi": {"trial": {"after_deadline": True}}}, {}),
        "metadata-only": ({}, {"metadata": {KEY: True}}),
        "resource-only": ({}, {"resource_attributes": {KEY: True}}),
        "event-only": (
            {},
            {"span_events": [{"name": "late", "attributes": {KEY: True}}]},
        ),
        "input-only": ({}, {"input": {KEY: True}}),
        "output-only": ({}, {"output": {KEY: True}}),
        "eval-only": ({}, {"eval_attributes": {KEY: True}}),
    }
    return deepcopy(placements[case])


def _result_fields(kind, subject):
    return {
        "output_bool": (not subject) if kind == "pass_fail" else None,
        "output_float": (0.0 if subject else 0.6) if kind == "percentage" else None,
        "output_str": None,
        "output_str_list": ["late" if subject else "safe"] if kind == "choices" else [],
    }


def _config(config_id, kind):
    return {
        str(config_id): {
            "name": "C4 quality",
            "output_type": kind,
            "choices": ["safe"],
            "choices_map": {},
        }
    }


def _aggregate(kind, late):
    if kind == "pass_fail":
        return {"pass": 2, "fail": 0 if late else 1}
    if kind == "choices":
        return {"safe": 2} if late else {"safe": 2, "late": 1}
    return 60.0 if late else 40.0


def _pg_graph(project, config, case, *, kind="pass_fail", topology="child"):
    trace = Trace.objects.create(project=project, name="add110-c4")
    start = datetime.now(UTC) - timedelta(minutes=1)
    root_id = uuid4().hex[:16]
    attrs, extras = _payload(case)
    spans = {}
    for index, name in enumerate(("root", "sibling", "subject")):
        parent = None if name == "root" else root_id
        if name == "subject" and topology != "child":
            parent = None if topology == "root" else uuid4().hex[:16]
        canonical = attrs if name == "subject" else {}
        fields = {
            "resource_attributes": {},
            "metadata": {},
            "eval_attributes": deepcopy(canonical),
        }
        if name == "subject":
            fields.update(extras)
        span = ObservationSpan.objects.create(
            id=root_id if name == "root" else uuid4().hex[:16],
            project=project,
            trace=trace,
            parent_span_id=parent,
            name=name,
            observation_type="llm",
            status="OK",
            start_time=start + timedelta(seconds=index),
            end_time=start + timedelta(seconds=index + 1),
            span_attributes=deepcopy(canonical),
            **fields,
        )
        EvalLogger.objects.create(
            trace=trace,
            observation_span=span,
            custom_eval_config=config,
            target_type="span",
            status="completed",
            error=False,
            eval_explanation=f"{name} explanation",
            **_result_fields(kind, name == "subject"),
        )
        spans[name] = span
    spans["subject"].refresh_from_db()
    assert spans["subject"].span_attributes == attrs
    # The exact storage recipe is the oracle, never used to filter SUT inputs.
    late_q = Q(**{f"span_attributes__{KEY}__exact": True}) | Q(
        **{f"span_attributes__{KEY}__exact": "true"}
    )
    selected = set(
        ObservationSpan.objects.filter(trace=trace, project=project)
        .annotate(
            _late=Case(
                When(late_q, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )
        )
        .filter(_late=True)
        .values_list("id", flat=True)
    )
    assert selected == ({spans["subject"].id} if case in LATE_CASES else set())
    return SimpleNamespace(trace=trace, project=project, config=config, **spans)


def _pg_rows(graph):
    rows = []
    for log in (
        EvalLogger.objects.filter(trace=graph.trace)
        .select_related("observation_span")
        .order_by("created_at", "id")
    ):
        span = log.observation_span
        rows.append(
            {
                "span_id": str(span.id),
                "span_name": span.name,
                "eval_config_id": str(log.custom_eval_config_id),
                "log_id": str(log.id),
                "created_at": log.created_at,
                "status": log.status,
                "error": log.error,
                "output_bool": log.output_bool,
                "output_float": log.output_float,
                "output_str": log.output_str,
                "output_str_list": log.output_str_list,
                "eval_explanation": log.eval_explanation,
                "skipped_reason": log.skipped_reason,
                "target_type": log.target_type,
                "span_attributes": deepcopy(span.span_attributes),
                "metadata": span.metadata,
                "resource_attributes": span.resource_attributes,
                "span_events": span.span_events,
                "input": span.input,
                "output": span.output,
                "eval_attributes": span.eval_attributes,
            }
        )
    return rows


def _projection(rollup, config_id):
    matches = [
        item for item in rollup["evals"] if item["eval_config_id"] == str(config_id)
    ]
    assert len(matches) == 1, "Keep config metadata even when every target is omitted"
    return matches[0]


def _assessed_span_ids(projection):
    return {
        row["span_id"] for row in projection["spans"] if row.get("value") is not None
    }


def _assert_no_late_omissions(envelope):
    # Baseline-compatible zero control, NOT proof of explicit field exposure.
    # Mandatory-key assertions in the RED count tests provide that proof.
    not_assessed_count = envelope.get("not_assessed_count", 0)
    assert type(not_assessed_count) is int
    assert not_assessed_count == 0


@pytest.mark.parametrize("case", CASE_IDS)
def test_latest_completed_matrix(project, custom_eval_config, case):
    graph = _pg_graph(project, custom_eval_config, case)
    rows = [row for row in _pg_rows(graph) if row["span_id"] == graph.subject.id]
    selected = select_latest_completed(rows)
    if case in LATE_CASES:
        assert selected is None
    else:
        assert selected is not None
        assert selected["log_id"] == rows[0]["log_id"]
        assert selected["output_bool"] is False  # A legitimate fail is not missing.


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("case", CASE_IDS)
def test_count_cell_matrix(project, custom_eval_config, case, kind):
    graph = _pg_graph(project, custom_eval_config, case, kind=kind)
    result = count_mode_cell(_pg_rows(graph), kind, ["safe"], {})
    assert result == _aggregate(kind, case in LATE_CASES)
    if case not in LATE_CASES and isinstance(result, dict):
        _assert_no_late_omissions(result)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("case", LATE_CASES)
def test_all_late_count_cell_is_explicit(project, custom_eval_config, case, kind):
    graph = _pg_graph(project, custom_eval_config, case, kind=kind)
    rows = [row for row in _pg_rows(graph) if row["span_id"] == graph.subject.id]
    result = count_mode_cell(rows, kind, ["safe"], {})
    assert isinstance(result, dict)
    assert result.get("status") in {"not_assessed", "skipped"}
    assert result.get("skipped_reason") == KEY
    assert type(result["not_assessed_count"]) is int
    assert result["not_assessed_count"] == 1
    assert "pass" not in result and "fail" not in result and "late" not in result


def _subject_skip_rows(graph):
    # Existing lifecycle exclusion is deliberately an unrelated reason. A late
    # negative must prove reclassification, not merely reuse this existing skip.
    EvalLogger.objects.filter(observation_span=graph.subject).update(
        status="skipped",
        error=False,
        skipped_reason=OTHER_SKIP_REASON,
        output_bool=None,
        output_float=None,
        output_str=None,
        output_str_list=[],
    )
    return [row for row in _pg_rows(graph) if row["span_id"] == graph.subject.id]


@pytest.mark.parametrize("case", LATE_CASES)
def test_late_skip_reason_is_canonical(project, custom_eval_config, case):
    graph = _pg_graph(project, custom_eval_config, case)
    rows = _subject_skip_rows(graph)
    result = count_mode_cell(rows, "pass_fail", [], {})
    assert isinstance(result, dict)
    assert result.get("status") in {"not_assessed", "skipped"}
    # On base, status already passes but this assertion fails: the unrelated
    # skip reason survives. That is the intended RED, not a fixture failure.
    assert result.get("skipped_reason") == KEY
    assert type(result["not_assessed_count"]) is int
    assert result["not_assessed_count"] == 1
    assert "pass" not in result and "fail" not in result


@pytest.mark.parametrize("case", ELIGIBLE_CASES)
def test_eligible_skip_keeps_unrelated_reason(project, custom_eval_config, case):
    graph = _pg_graph(project, custom_eval_config, case)
    rows = _subject_skip_rows(graph)
    assert select_latest_completed(rows) is None
    result = count_mode_cell(rows, "pass_fail", [], {})
    assert isinstance(result, dict)
    assert result["status"] == "skipped"
    assert result["skipped_reason"] == OTHER_SKIP_REASON
    assert result["skipped_reason"] != KEY
    _assert_no_late_omissions(result)
    assert "pass" not in result and "fail" not in result


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("case", CASE_IDS)
def test_rollup_matrix(project, custom_eval_config, case, kind):
    graph = _pg_graph(project, custom_eval_config, case, kind=kind)
    rollups = build_eval_rollup(
        _pg_rows(graph), _config(graph.config.id, kind), graph.root.id
    )
    root = _projection(rollups[graph.root.id], graph.config.id)
    assert root["aggregate"] == _aggregate(kind, case in LATE_CASES)
    expected = {graph.root.id, graph.sibling.id}
    if case not in LATE_CASES:
        expected.add(graph.subject.id)
    assert _assessed_span_ids(root) == expected
    own = _projection(rollups[graph.subject.id], graph.config.id)
    assert _assessed_span_ids(own) == (
        set() if case in LATE_CASES else {graph.subject.id}
    )
    assert graph.sibling.id not in {row["span_id"] for row in own["spans"]}
    sibling = _projection(rollups[graph.sibling.id], graph.config.id)
    _assert_no_late_omissions(sibling)
    if case not in LATE_CASES:
        _assert_no_late_omissions(root)
        _assert_no_late_omissions(own)


@pytest.mark.parametrize("case", LATE_CASES)
def test_rollup_not_assessed_count(project, custom_eval_config, case):
    graph = _pg_graph(project, custom_eval_config, case)
    # Completed retry, same span/config: one unassessed target, not two attempts.
    EvalLogger.objects.create(
        trace=graph.trace,
        observation_span=graph.subject,
        custom_eval_config=graph.config,
        target_type="span",
        status="completed",
        output_bool=False,
        eval_explanation="retry explanation",
    )
    rollups = build_eval_rollup(
        _pg_rows(graph), _config(graph.config.id, "pass_fail"), graph.root.id
    )
    for span, count in ((graph.root, 1), (graph.subject, 1), (graph.sibling, 0)):
        projection = _projection(rollups[span.id], graph.config.id)
        assert isinstance(projection["not_assessed_count"], int)
        assert not isinstance(projection["not_assessed_count"], bool)
        assert projection["not_assessed_count"] == count


@pytest.mark.parametrize("lifecycle", LIFECYCLES)
@pytest.mark.parametrize("case", LATE_CASES)
def test_late_lifecycle_fallback_not_reintroduced(
    project, custom_eval_config, case, lifecycle
):
    graph = _pg_graph(project, custom_eval_config, case)
    EvalLogger.objects.filter(observation_span=graph.subject).update(
        status=lifecycle, error=lifecycle == "errored", skipped_reason=OTHER_SKIP_REASON
    )
    rollups = build_eval_rollup(
        _pg_rows(graph), _config(graph.config.id, "pass_fail"), graph.root.id
    )
    root = _projection(rollups[graph.root.id], graph.config.id)
    assert graph.subject.id not in {row["span_id"] for row in root["spans"]}
    assert root["aggregate"] == {"pass": 2, "fail": 0}
    assert root["not_assessed_count"] == 1


@pytest.mark.parametrize("case", CASE_IDS)
def test_column_target_metadata_matrix(project, custom_eval_config, case):
    graph = _pg_graph(project, custom_eval_config, case)
    rows = [row for row in _pg_rows(graph) if row["span_id"] == graph.subject.id]
    targets, _ = count_column_metadata(rows, {}, {})
    assert targets == ({} if case in LATE_CASES else {str(graph.config.id): "span"})


def test_not_assessed_marker_is_not_choice_label():
    # The marker is a typed key; a plain string with the same text is a label.
    _, labels = count_column_metadata(
        [],
        {
            "trace": {
                "quality": {"safe": 2, NotAssessedKey("not_assessed_count"): 1}
            }
        },
        {"quality": "choices"},
    )
    assert labels == {"quality": ["safe"]}


class _ScopedView:
    """Small view adapter; production handler, ORM and serializers stay real."""

    def __init__(self, project):
        self.project = project

    def get_queryset(self):
        return Trace.objects.filter(project=self.project)

    def get_serializer(self, trace):
        return TraceSerializer(trace)


def _entries(response):
    pending = list(response["observation_spans"])
    result = {}
    while pending:
        entry = pending.pop()
        result[str(entry["observation_span"]["id"])] = entry
        pending.extend(entry.get("children") or [])
    return result


def _pg_detail(graph):
    return TraceDetailHandler(
        view=_ScopedView(graph.project),
        request=SimpleNamespace(),
        pk=str(graph.trace.id),
    ).fetch()


@pytest.mark.parametrize("topology", TOPOLOGIES)
@pytest.mark.parametrize("case", CASE_IDS)
def test_pg_detail_matrix(project, custom_eval_config, case, topology):
    graph = _pg_graph(project, custom_eval_config, case, topology=topology)
    entries = _entries(_pg_detail(graph))
    assert {graph.root.id, graph.subject.id, graph.sibling.id} <= set(entries)
    subject = entries[graph.subject.id]["observation_span"]
    assert subject["total_evals_count"] == (0 if case in LATE_CASES else 1)
    assert entries[graph.sibling.id]["observation_span"]["total_evals_count"] == 1
    assert entries[graph.root.id]["observation_span"]["total_evals_count"] == 1
    for span in (graph.root, graph.sibling):
        _assert_no_late_omissions(entries[span.id]["observation_span"])
    if case not in LATE_CASES:
        _assert_no_late_omissions(subject)


@pytest.mark.parametrize("topology", TOPOLOGIES)
@pytest.mark.parametrize("case", LATE_CASES)
def test_pg_detail_not_assessed_count(project, custom_eval_config, case, topology):
    graph = _pg_graph(project, custom_eval_config, case, topology=topology)
    entries = _entries(_pg_detail(graph))
    assert entries[graph.subject.id]["observation_span"]["not_assessed_count"] == 1
    assert entries[graph.sibling.id]["observation_span"]["not_assessed_count"] == 0


@pytest.fixture(scope="module")
def c4_ch_client():
    # All DDL/inserts are confined to this owned final-schema test database.
    with _ch_test_owned_database("test_add110_c4_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            _ensure_ch_eval_logger_table(client)
            client.command("""
                CREATE TABLE _add110_scores (
                    id UUID, tracer_project_id UUID, trace_id Nullable(UUID),
                    observation_span_id Nullable(String), label_id UUID,
                    value String, deleted UInt8, _peerdb_is_deleted UInt8,
                    _peerdb_version Int64
                ) ENGINE = MergeTree ORDER BY (id, _peerdb_version)
            """)
            yield client
        finally:
            client.close()


class _Analytics:
    def __init__(self, client):
        self.client = client
        self.calls = []

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        self.calls.append((query, deepcopy(params)))
        result = self.client.query(
            query,
            parameters=params,
            settings={**settings, "max_execution_time": max(timeout_ms / 1000, 0.1)},
        )
        return SimpleNamespace(data=list(result.named_results()))


def _insert_eval(client, table, graph, span, *, subject, target="span", attempt=0):
    fields = {
        "id": str(uuid4()),
        "trace_id": graph.trace_id,
        "observation_span_id": span["id"],
        "custom_eval_config_id": str(graph.config.id),
        "target_type": target,
        "output_bool": 0 if subject else 1,
        "output_float": None,
        "output_str": None,
        "output_str_list": "[]",
        "error": 0,
        "eval_explanation": f"{span['name']} attempt {attempt}",
        "created_at": graph.start + timedelta(seconds=10 + attempt),
    }
    if table.endswith("_v2"):
        fields.update(is_deleted=0, _version=attempt + 1)
    else:
        fields.update(
            status="completed",
            deleted=0,
            _peerdb_is_deleted=0,
            _peerdb_version=attempt + 1,
        )
    client.insert(table, [list(fields.values())], column_names=list(fields))


def _ch_graph(
    client, monkeypatch, project, config, case, logger_kind, *, target="span"
):
    table = "tracer_eval_logger_v2" if logger_kind == "direct" else "tracer_eval_logger"
    monkeypatch.setattr(trace_detail_reads, "eval_logger_source", lambda: (table, ""))
    monkeypatch.setattr(
        trace_detail_reads.TraceDetailReadBuilder, "SCORE_TABLE", "_add110_scores"
    )
    # Use a real template so the handler derives pass_fail, not the fixture's
    # default percentage. No label/config lookup or detail reader is mocked.
    template = config.eval_template
    template.config = {"output": "Pass/Fail"}
    template.save()
    graph = SimpleNamespace(
        project=project,
        config=config,
        trace_id=str(uuid4()),
        start=datetime.now(UTC) - timedelta(minutes=1),
        analytics=_Analytics(client),
        table=table,
    )
    attrs, extras = _payload(case)
    root_id = uuid4().hex[:16]
    for index, name in enumerate(("root", "sibling", "subject")):
        span = {
            "id": root_id if name == "root" else uuid4().hex[:16],
            "project_id": str(project.id),
            "org_id": str(project.organization_id),
            "trace_id": graph.trace_id,
            "name": name,
            "parent_span_id": None if name == "root" else root_id,
            "observation_type": "llm",
            "status": "OK",
            "start_time": graph.start + timedelta(seconds=index),
            "end_time": graph.start + timedelta(seconds=index + 1),
            "created_at": graph.start,
            "updated_at": graph.start,
            "span_attributes": deepcopy(attrs) if name == "subject" else {},
            "eval_attributes": {},
            "resource_attributes": {},
            "metadata": {},
        }
        if name == "subject":
            span.update(extras)
        seed_ch_span(span, client=client)
        _insert_eval(
            client,
            table,
            graph,
            span,
            subject=name == "subject",
            target=target if name == "subject" else "span",
        )
        setattr(graph, name, span)
    assert not Trace.objects.filter(id=graph.trace_id).exists()
    assert not ObservationSpan.objects.filter(trace_id=graph.trace_id).exists()
    stored = client.query(
        "SELECT attrs_bool, attrs_string, attrs_number, attributes_extra, "
        f"{CH_IS_LATE} AS is_late FROM spans "
        "WHERE project_id = %(project)s AND trace_id = %(trace)s AND id = %(span)s",
        parameters={
            **LATE_PARAMS,
            "project": str(project.id),
            "trace": graph.trace_id,
            "span": graph.subject["id"],
        },
    ).named_results()
    stored = list(stored)
    assert len(stored) == 1
    assert bool(stored[0]["is_late"]) is (case in LATE_CASES)
    hydrated = merge_span_attributes(
        stored[0]["attrs_string"],
        stored[0]["attrs_number"],
        stored[0]["attrs_bool"],
        stored[0]["attributes_extra"],
    )
    if case == "bool-true":
        assert stored[0]["attrs_bool"][KEY] == 1
        assert (
            KEY not in stored[0]["attrs_string"]
            and KEY not in stored[0]["attrs_number"]
        )
        assert hydrated[KEY] is True
    elif case == "string-true":
        assert stored[0]["attrs_string"][KEY] == "true"
        assert KEY not in stored[0]["attrs_bool"]
        assert isinstance(hydrated[KEY], str)
    return graph


def _ch_detail(graph):
    request = SimpleNamespace(
        organization=graph.project.organization, workspace=graph.project.workspace
    )
    return TraceDetailHandlerV2(
        view=_ScopedView(graph.project),
        request=request,
        pk=graph.trace_id,
        analytics=graph.analytics,
        project_id=str(graph.project.id),
    ).fetch()


def _assert_ch_rollup(response, graph, late):
    entries = _entries(response)
    assert set(entries) == {graph.root["id"], graph.subject["id"], graph.sibling["id"]}
    assert response["summary"]["total_spans"] == 3
    root = _projection(entries[graph.root["id"]]["eval_rollup"], graph.config.id)
    assert root["aggregate"] == _aggregate("pass_fail", late)
    expected = {graph.root["id"], graph.sibling["id"]}
    if not late:
        expected.add(graph.subject["id"])
    assert _assessed_span_ids(root) == expected
    subject = entries[graph.subject["id"]]
    own = _projection(subject["eval_rollup"], graph.config.id)
    assert _assessed_span_ids(own) == (set() if late else {graph.subject["id"]})
    assert graph.sibling["id"] not in {row["span_id"] for row in own["spans"]}
    if late:
        for score in subject["eval_scores"]:
            assert score.get("status") in {"not_assessed", "skipped"}
            assert score.get("skipped_reason") == KEY
            assert score.get("score") is None and score.get("result") is None
            assert not score.get("score_items") and not score.get("score_label")
    else:
        assert len(subject["eval_scores"]) == 1
        assert subject["eval_scores"][0]["score"] == 0
        # Nullable(UInt8) is returned as integer 0 by the real CH driver.
        assert subject["eval_scores"][0]["result"] == 0
        assert subject["eval_scores"][0].get("skipped_reason") != KEY
        _assert_no_late_omissions(root)
        _assert_no_late_omissions(own)
    sibling = _projection(entries[graph.sibling["id"]]["eval_rollup"], graph.config.id)
    _assert_no_late_omissions(sibling)
    return entries


@pytest.mark.integration
@pytest.mark.parametrize("logger_kind", LOGGER_KINDS)
@pytest.mark.parametrize("case", CASE_IDS)
def test_ch_selection_matrix(
    c4_ch_client, monkeypatch, project, custom_eval_config, case, logger_kind
):
    graph = _ch_graph(
        c4_ch_client, monkeypatch, project, custom_eval_config, case, logger_kind
    )
    read = trace_detail_reads.read_trace_detail(
        analytics=graph.analytics,
        project_ids=[str(project.id)],
        trace_id=graph.trace_id,
        eval_config_ids_resolver=lambda selected: [str(graph.config.id)],
    )
    assert {row["id"] for row in read.spans} == {
        graph.root["id"],
        graph.sibling["id"],
        graph.subject["id"],
    }
    subject_rows = [row for row in read.evals if row["span_id"] == graph.subject["id"]]
    if case in LATE_CASES:
        for row in subject_rows:
            assert row.get("status") in {"not_assessed", "skipped"}
            assert row.get("skipped_reason") == KEY
            assert row.get("output_bool") is None and row.get("output_float") is None
            assert not row.get("output_str")
            assert row.get("output_str_list") in (None, [], "[]")
    else:
        assert len(subject_rows) == 1
        assert subject_rows[0]["output_bool"] == 0
        assert subject_rows[0].get("skipped_reason") != KEY
    assert {row["span_id"] for row in read.evals} >= {
        graph.root["id"],
        graph.sibling["id"],
    }


@pytest.mark.integration
@pytest.mark.parametrize("target", TARGET_KINDS)
@pytest.mark.parametrize("logger_kind", LOGGER_KINDS)
@pytest.mark.parametrize("case", CASE_IDS)
def test_ch_detail_matrix(
    c4_ch_client, monkeypatch, project, custom_eval_config, case, logger_kind, target
):
    graph = _ch_graph(
        c4_ch_client,
        monkeypatch,
        project,
        custom_eval_config,
        case,
        logger_kind,
        target=target,
    )
    _assert_ch_rollup(_ch_detail(graph), graph, case in LATE_CASES)


@pytest.mark.integration
@pytest.mark.parametrize("logger_kind", LOGGER_KINDS)
@pytest.mark.parametrize("case", LATE_CASES)
def test_ch_detail_not_assessed_count(
    c4_ch_client, monkeypatch, project, custom_eval_config, case, logger_kind
):
    graph = _ch_graph(
        c4_ch_client, monkeypatch, project, custom_eval_config, case, logger_kind
    )
    _insert_eval(
        c4_ch_client, graph.table, graph, graph.subject, subject=True, attempt=1
    )
    entries = _entries(_ch_detail(graph))
    for span, count in ((graph.root, 1), (graph.subject, 1), (graph.sibling, 0)):
        projection = _projection(entries[span["id"]]["eval_rollup"], graph.config.id)
        assert isinstance(projection["not_assessed_count"], int)
        assert not isinstance(projection["not_assessed_count"], bool)
        assert projection["not_assessed_count"] == count


@pytest.mark.integration
@pytest.mark.parametrize("direction", ("becomes-late", "becomes-eligible"))
@pytest.mark.parametrize("logger_kind", LOGGER_KINDS)
@pytest.mark.parametrize("case", LATE_CASES)
def test_ch_latest_span_version_matrix(
    c4_ch_client, monkeypatch, project, custom_eval_config, case, logger_kind, direction
):
    initial = "absent" if direction == "becomes-late" else case
    graph = _ch_graph(
        c4_ch_client, monkeypatch, project, custom_eval_config, initial, logger_kind
    )
    # Read once to exercise request re-entry, but do not use that response as
    # the verdict. The same physical identity is corrected before the next read.
    _ch_detail(graph)
    updated = deepcopy(graph.subject)
    updated["span_attributes"] = (
        _payload(case)[0] if direction == "becomes-late" else {}
    )
    updated["created_at"] = datetime.now(UTC) + timedelta(seconds=30)
    updated["updated_at"] = updated["created_at"]
    # Explicit later version; preserve project/trace/id/start_time and sort keys.
    seed_ch_spans([updated], client=c4_ch_client, version_from_created_at=True)
    expected = direction == "becomes-late"
    result = _ch_detail(graph)
    entry = _entries(result)[graph.subject["id"]]
    value = entry["observation_span"]["span_attributes"].get(KEY)
    assert (value is True or (isinstance(value, str) and value == "true")) is expected
    _assert_ch_rollup(result, graph, expected)
