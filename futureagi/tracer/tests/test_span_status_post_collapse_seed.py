"""TH-8459: native status equality/IN joins the ordinary CH25 span seed.

A status-only Observe span list used to seed ``1 = 1``: the case-folded status
comparison names no deployed index, so ``_plan_uses_indexed_anchor`` refused
it and a sparse ERROR page replayed every live span, 26 at a time. The
ordinary CH25 seed already reads ``argMax(tuple(...), _version)`` winners and
applies deletion, the slice, the keyset and LIMIT to them in its outer WHERE,
so the classifier's own comparison may join that WHERE as well.

* Compiler pins: only native ``status`` with ``equals``/``in`` is admitted;
  every negative, null, substring and other-column shape is not.
* Builder pins: the comparison appears only after the collapse; the collapse
  scope, population and discovery SQL never carry it; every non-ordinary lane
  and the legacy raw seed are byte-identical to the pre-change gate.
* Width pins: only a lane whose seed the admission changed is budgeted;
  status beside an indexed anchor keeps its SQL and its schedule.
* Discovery pins: the status lane offers no population discovery (that proof
  is status-blind); every other lane keeps the gate it ships with.
* Resumable pins: the lane is taken only by a read built with
  ``bounded_resumable_read`` (callers whose client gets the cursor back).
  Without it - legacy numbered lists, the project-version list, navigation,
  bounded exports, automation-rule selection and the dataset select-all loop
  (continuation pages inside one capped request) - the read is the pre-change
  gate, and a status-only read over a window far longer than the lane's budget
  completes with the old gate's rows (engine proof below); forcing the lane on
  there stops short instead.
* Engine proofs (isolated chdb session, never a server): latest-state
  exactness on the deployed ``LowCardinality(String) DEFAULT ''`` status
  column, empty status included (the shared fixture's nullable column is a
  schema-hypothetical extra case), with equal ``_version`` rows checked for
  same-read-order consistency only; a sparse cursor page that completes in
  fewer seed statements than before with the same rows; a long page whose
  walk crosses an OK-only gap with no population discovery, widens past the
  unprobed cap only after a density probe and publishes the old gate's rows;
  and a cursor hop whose newest slice is matchless that widens by the row
  budget instead of a status-blind discovery resetting it to one hour.
* Sidecar proof (the CI test ClickHouse, an owned database carrying the v2
  schema; skipped when that server is unreachable): on the real deployed
  table the seed keeps exactly the spans whose LATEST status matches.
"""

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest

from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    POST_COLLAPSE_SEED_COLUMNS,
    POST_COLLAPSE_SEED_OPS,
    UnsupportedFilterShapeError,
    compile_span_filter_plans,
    compile_trace_filter_plans,
)
from tracer.services.clickhouse.query_builders.span_list import (
    SpanListQueryBuilder,
    _unix_microseconds,
)
from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)
from tracer.tests._ch_seed import seed_ch_spans
from tracer.tests.test_span_physical_identity_latest import (
    OTHER_PROJECT,
    PROJECT,
    SPANS_DDL,
    START,
    attr_filter,
    open_engine,
    row,
    time_filter,
)
from tracer.tests.test_span_population_time_discovery import _engine_population_page


@pytest.fixture(autouse=True, scope="session")
def _drop_legacy_ch_spans_mvs():
    yield


@pytest.fixture(autouse=True, scope="session")
def _ensure_test_score_tenant_column():
    yield


_DEPLOYED_STATUS = "LowCardinality(String)"
_FIXTURE_STATUS = "Nullable(String)"

# ``test_span_physical_identity_latest.SPANS_DDL`` with ONE change: ``status``
# takes its deployed CH25 type, ``LowCardinality(String) DEFAULT ''``
# (v2/schema/002_spans_v2.sql). Derived from the shared constant so every
# other column follows it; the count check fails loudly if the shared
# ``status`` declaration ever changes shape.
_FIXTURE_STATUS_DECL = f"status {_FIXTURE_STATUS}"
_DEPLOYED_STATUS_DECL = f"status {_DEPLOYED_STATUS} DEFAULT ''"
assert SPANS_DDL.count(_FIXTURE_STATUS_DECL) == 1, (
    "shared SPANS_DDL must declare `status Nullable(String)` exactly once"
)
_DEPLOYED_STATUS_SPANS_DDL = SPANS_DDL.replace(
    _FIXTURE_STATUS_DECL, _DEPLOYED_STATUS_DECL
)


@pytest.fixture
def status_engine(request, tmp_path):
    """The shared chdb ``spans`` session, with the DEPLOYED status column.

    The shared table declares ``status Nullable(String)``; production's
    column is ``LowCardinality(String) DEFAULT ''``, where an omitted status
    is ``''`` and NULL cannot occur. A fresh session is opened with the
    deployed type unless a test asks for the shared nullable shape via
    indirect parametrization; the table is never dropped and recreated
    inside a session.
    """

    if getattr(request, "param", _DEPLOYED_STATUS) == _DEPLOYED_STATUS:
        spans_ddl = _DEPLOYED_STATUS_SPANS_DDL
    else:
        spans_ddl = SPANS_DDL
    yield from open_engine(tmp_path, spans_ddl)


def native(key="status", op="equals", value="ERROR", *, kind="text", **config):
    return {
        "column_id": key,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": kind,
            "filter_op": op,
            "filter_value": value,
            **config,
        },
    }


STATUS = native()
# ``latency_ms > x`` is a raw indexed native anchor; ``model`` equality and the
# JSON ``call_type`` leaf are unindexed and never admitted.
LATENCY = native("latency", "greater_than", 100, kind="number")
MODEL = native("model", "equals", "gpt-x")
CALL_TYPE = native("call_type", "equals", "inbound")


class OldGate(SpanListQueryBuilderV2):
    """The pre-TH-8459 contract: no unindexed leaf joins the ordinary seed.

    Overriding the one hook restores both halves of the old behaviour - the
    ``1 = 1`` status seed and the absence of a seed width policy.
    """

    def _filter_post_collapse_seed_plans(self, plans, *, ordinary_seed):
        return []


def builder(*items, cls=SpanListQueryBuilderV2, end=None, resumable=True, **kwargs):
    # ``resumable`` defaults on here because most pins below are about the
    # lane itself, which only a cursor/keyset read takes. Production builders
    # default it off; see ``test_non_resumable_status_read_is_the_pre_change_gate``.
    return cls(
        project_id=PROJECT,
        filters=[
            time_filter(START, end or START + timedelta(hours=2)),
            *(items or (STATUS,)),
        ],
        bounded_internal_scan=True,
        bounded_resumable_read=resumable,
        **kwargs,
    )


def seed(target, **kwargs):
    return target.build_filter_seed_page(
        **{
            "slice_start": START,
            "slice_end": START + timedelta(hours=1),
            "limit": 50,
        }
        | kwargs
    )


def _flat(sql):
    return " ".join(sql.split())


# ---------------------------------------------------------------------------
# Compiler admission
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_admission_is_pinned_to_status_equality_and_membership():
    assert POST_COLLAPSE_SEED_COLUMNS == frozenset({"status"})
    assert POST_COLLAPSE_SEED_OPS == frozenset({"equals", "in"})


@pytest.mark.unit
@pytest.mark.parametrize(
    "op,value,operator,bound",
    [
        ("equals", "ERROR", "=", "error"),
        ("is", "ERROR", "=", "error"),  # legacy alias of equals
        ("in", ["ERROR", "Timeout"], "IN", ("error", "timeout")),
        ("equals", "ÉCHEC", "=", "échec"),
    ],
)
def test_status_equality_and_membership_are_admitted(op, value, operator, bound):
    (plan,) = compile_span_filter_plans([native(op=op, value=value)])
    assert plan.post_collapse_seed_admissible is True
    # Admission is a marker only: the exact comparison is the compiler's own,
    # still case-folded, and no other acquisition metadata changes.
    expected = f"lowerUTF8(toString(status)) {operator} %(latest_filter_param_0)s"
    assert plan.seed_predicate == expected
    assert plan.raw_witness_predicate == expected
    assert plan.params == {"latest_filter_param_0": bound}
    assert plan.post_final_scalar_seed_predicate is None
    assert plan.raw_key_witness_predicate is None
    assert plan.raw_population_witness_predicate is None
    grouped = compile_span_filter_plans(
        [native(op=op, value=value)], group_attribute_nulls=True
    )[0]
    assert grouped.post_collapse_seed_admissible is False
    assert replace(plan, post_collapse_seed_admissible=False) == grouped


@pytest.mark.unit
@pytest.mark.parametrize(
    "op,value",
    [
        ("not_equals", "ERROR"),
        ("is_not", "ERROR"),
        ("not_in", ["ERROR"]),
        ("is_null", None),
        ("is_not_null", None),
        ("contains", "ERR"),
        ("not_contains", "ERR"),
        ("starts_with", "ERR"),
        ("ends_with", "OR"),
    ],
)
def test_every_other_status_operation_stays_out_of_the_seed(op, value):
    (plan,) = compile_span_filter_plans([native(op=op, value=value)])
    assert plan.post_collapse_seed_admissible is False
    target = builder(native(op=op, value=value))
    plans = compile_span_filter_plans([native(op=op, value=value)])
    assert target._filter_post_collapse_seed_plans(plans, ordinary_seed=True) == []


@pytest.mark.unit
@pytest.mark.parametrize(
    "item",
    [
        native("model"),
        native("provider"),
        native("observation_type", value="llm"),
        native("span_kind", value="llm"),
        native("service_name", value="svc"),
        native("name", value="root"),
        native("trace_id", value="00000000-0000-4000-8000-000000000001"),
        native("latency", "equals", 5, kind="number"),
        # A custom attribute that happens to be called status is a typed-Map
        # plan with its own acquisition contract.
        native(col_type="SPAN_ATTRIBUTE"),
    ],
)
def test_other_columns_are_never_admitted(item):
    (plan,) = compile_span_filter_plans([item])
    assert plan.post_collapse_seed_admissible is False


@pytest.mark.unit
def test_trace_plans_never_carry_the_marker():
    for item in (STATUS, native(op="in", value=["ERROR"])):
        (plan,) = compile_trace_filter_plans([item])
        assert plan.post_collapse_seed_admissible is False


@pytest.mark.unit
@pytest.mark.parametrize("value", ["   ", ["ERROR", " "]])
def test_blank_operands_fall_back_to_the_unadmitted_seed(value):
    """An operand that could be read as empty never relies on the
    ``DEFAULT ''``/nullable argument: it keeps the pre-change seed."""

    op = "in" if isinstance(value, list) else "equals"
    (plan,) = compile_span_filter_plans([native(op=op, value=value)])
    assert plan.post_collapse_seed_admissible is False
    sql, params = seed(builder(native(op=op, value=value)))
    assert "1 = 1" in sql
    assert "latest_filter_param_0" not in params


@pytest.mark.unit
@pytest.mark.parametrize(
    "op,value", [("equals", ""), ("equals", None), ("in", ["ERROR", ""]), ("in", [])]
)
def test_empty_or_null_operands_are_refused_before_admission(op, value):
    """Equality/IN can never reach the ``''`` sentinel or NULL: the shared
    value normalizer refuses those operands for every compiler."""

    with pytest.raises(UnsupportedFilterShapeError):
        compile_span_filter_plans([native(op=op, value=value)])


# ---------------------------------------------------------------------------
# Builder SQL
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "op,value,operator,bound",
    [
        ("equals", "ERROR", "=", "error"),
        ("in", ["ERROR", "TIMEOUT"], "IN", ("error", "timeout")),
    ],
)
def test_status_only_seed_compares_after_the_collapse(op, value, operator, bound):
    item = native(op=op, value=value)
    sql, params = seed(builder(item))
    assert "1 = 1" not in sql
    before, after = sql.split(") AS latest_seed_spans", 1)
    # The collapse packs the status column of the winner and nothing else
    # about the filter: no comparison, no bound value, no population scope.
    assert "argMax(tuple(" in before and "FINAL" not in before
    assert re.search(r"\bstatus\b", before)
    assert "lowerUTF8(" not in before
    assert "latest_filter_param_" not in before
    assert "SELECT DISTINCT project_id" not in before
    flat_after = _flat(after)
    assert (
        f"AND lowerUTF8(toString(status)) {operator} %(latest_filter_param_0)s"
        in flat_after
    )
    assert "is_deleted = 0" in flat_after
    assert flat_after.index("is_deleted = 0") < flat_after.index("lowerUTF8(")
    assert params["latest_filter_param_0"] == bound
    for setting in (
        "optimize_move_to_prewhere = 0",
        "query_plan_merge_expressions = 0",
    ):
        assert setting in sql

    old_sql, old_params = seed(builder(item, cls=OldGate))
    assert "1 = 1" in old_sql
    assert "lowerUTF8(" not in old_sql
    assert "latest_filter_param_0" not in old_params
    old_before = old_sql.split(") AS latest_seed_spans", 1)[0]
    assert not re.search(r"\bstatus\b", old_before)


@pytest.mark.unit
def test_legacy_raw_seed_admits_nothing():
    target = builder(cls=SpanListQueryBuilder)
    plans = compile_span_filter_plans([STATUS])
    assert target._filter_post_collapse_seed_plans(plans, ordinary_seed=True) == []
    sql, params = seed(target)
    assert "1 = 1" in sql
    assert "lowerUTF8(" not in sql
    assert "latest_filter_param_0" not in params


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["anchor", "sample-zero", "sample-full", "newer"])
@pytest.mark.parametrize("op,value", [("equals", "ERROR"), ("in", ["ERROR"])])
def test_nonordinary_status_seeds_are_byte_identical(mode, op, value):
    """Graph reads (``bounded_anchor_probe``), the eval-task resolver
    (``bounded_sampling_rate``) and newer-direction seeds keep the statement
    they ship with. (A custom sort with a row filter never reaches a seed:
    ``bounded_filter_degraded_error_code`` refuses it.)"""

    kwargs = {
        "anchor": {"bounded_anchor_probe": True},
        "sample-zero": {"bounded_sampling_rate": 0, "bounded_sampling_salt": "s"},
        "sample-full": {"bounded_sampling_rate": 100, "bounded_sampling_salt": "s"},
    }.get(mode, {})
    options = {"direction": "newer"} if mode == "newer" else {}
    item = native(op=op, value=value)
    target = builder(item, **kwargs)
    sql, params = seed(target, **options)
    assert (sql, params) == seed(builder(item, cls=OldGate, **kwargs), **options)
    assert "lowerUTF8(" not in sql


@pytest.mark.unit
@pytest.mark.parametrize("direction", ["older", "newer"])
def test_navigation_seed_is_byte_identical(direction):
    target = builder()
    kwargs = {
        "direction": direction,
        "slice_start": START,
        "slice_end": START + timedelta(hours=1),
        "limit": 5,
        "cursor_start_time": row()["start_time"],
        "cursor_order_token": target.bounded_filter_row_order_token(row()),
    }
    sql, params = target.build_filter_navigation_seed_page(**kwargs)
    assert (sql, params) == builder(cls=OldGate).build_filter_navigation_seed_page(
        **kwargs
    )
    assert "lowerUTF8(" not in sql
    # The opt-out is per statement; the next ordinary seed still admits.
    assert "latest_filter_param_0" in seed(target)[1]


@pytest.mark.unit
def test_annotation_candidate_seed_is_byte_identical():
    class Relation:
        QUERY_MODE_SPAN = "span"

        def __init__(self, **kwargs):
            pass

        def translate(self, filters):
            return "1 = 1", {}

    class AnnotationCandidate(SpanListQueryBuilderV2):
        _FILTER_BUILDER_CLS = Relation

        def supports_filter_candidate_seed_page(self):
            return True

        def _positive_annotation_seed_filter(self):
            return {"column_id": "fixture-label"}

    class OldAnnotationCandidate(AnnotationCandidate):
        def _filter_post_collapse_seed_plans(self, plans, *, ordinary_seed):
            return []

    window = {"slice_start": START, "slice_end": START + timedelta(hours=1)}
    target = builder(cls=AnnotationCandidate)
    old = builder(cls=OldAnnotationCandidate)
    sql, params = target.build_filter_candidate_seed_page(**window, limit=5)
    assert (sql, params) == old.build_filter_candidate_seed_page(**window, limit=5)
    assert "lowerUTF8(" not in sql
    # A Score candidate lane is not the status lane and takes no seed budget.
    assert target.filter_seed_width_policy() is None


@pytest.mark.unit
def test_micro_seed_is_byte_identical():
    target = builder(STATUS, CALL_TYPE)
    old = builder(STATUS, CALL_TYPE, cls=OldGate)
    assert target._unindexed_positive_micro_seed_plan() is not None
    window = {"slice_start": START, "slice_end": START + timedelta(minutes=5)}
    sql, params = target.build_filter_unindexed_micro_seed_page(**window, limit=5)
    assert (sql, params) == old.build_filter_unindexed_micro_seed_page(
        **window, limit=5
    )
    assert "JSONExtract" in sql
    assert "lowerUTF8(toString(status))" not in sql


@pytest.mark.unit
@pytest.mark.parametrize("items", [(STATUS,), (STATUS, LATENCY), (STATUS, MODEL)])
def test_discovery_and_population_never_carry_status(items):
    target = builder(*items)
    old = builder(*items, cls=OldGate)
    assert target._filter_population_plans() == old._filter_population_plans() == []
    window = {"slice_start": START, "slice_end": START + timedelta(hours=2)}
    probe = old.build_filter_population_time_discovery_query(**window)
    assert "status" not in probe[0]
    assert not any(key.startswith("latest_filter_param_") for key in probe[1])
    if target._post_collapse_status_seed_lane():
        # The status lane issues no status-blind proof at all.
        with pytest.raises(ValueError, match="unavailable"):
            target.build_filter_population_time_discovery_query(**window)
    else:
        assert target.build_filter_population_time_discovery_query(**window) == probe


@pytest.mark.unit
@pytest.mark.parametrize(
    "op,value", [("equals", "ERROR"), ("in", ["ERROR", "TIMEOUT"])]
)
def test_status_lane_offers_no_population_discovery(op, value):
    """An empty exact status slice must not arm a status-blind proof: it would
    land on the nearest span of any status, cost an unbudgeted statement and
    reset the row-budgeted width to one hour on every hop."""

    item = native(op=op, value=value)
    target = builder(item)
    assert target._post_collapse_status_seed_lane() is True
    assert target.supports_filter_population_time_discovery() is False
    # The refusal is the status lane's alone: the pre-change gate offered it.
    old = builder(item, cls=OldGate)
    assert old._post_collapse_status_seed_lane() is False
    assert old.supports_filter_population_time_discovery() is True
    # The seed budget is what crosses a status-free stretch instead.
    assert target.filter_seed_width_policy() is not None
    with pytest.raises(ValueError, match="unavailable"):
        target.build_filter_population_time_discovery_query(
            slice_start=START, slice_end=START + timedelta(hours=2)
        )


@pytest.mark.unit
@pytest.mark.parametrize(
    "items",
    [(STATUS, LATENCY), (attr_filter(),), (STATUS, attr_filter())],
    ids=["status-indexed-anchor", "typed-map", "status-typed-map"],
)
def test_other_lanes_keep_their_population_discovery_gate(items):
    """Status beside an indexed anchor and the typed-Map lanes are not the
    status lane, so they still offer population discovery. The absolute
    ``is True`` checks pin that; the SQL comparison only shows the status
    seed hook does not reach the discovery query."""

    target = builder(*items)
    assert target._post_collapse_status_seed_lane() is False
    old = builder(*items, cls=OldGate)
    assert target.supports_filter_population_time_discovery() is True
    assert old.supports_filter_population_time_discovery() is True
    window = {"slice_start": START, "slice_end": START + timedelta(hours=2)}
    probe = target.build_filter_population_time_discovery_query(**window)
    assert probe == old.build_filter_population_time_discovery_query(**window)


@pytest.mark.unit
def test_status_with_an_indexed_anchor_is_byte_identical():
    """Status already joined the seed through the raw-witness conjunction
    whenever an indexed native leaf accompanied it; the admission adds no
    duplicate and does not reorder it. The lane's slice schedule is unchanged
    as well: it is not the status lane, so it declares no seed budget."""

    target = builder(STATUS, LATENCY)
    sql, params = seed(target)
    assert (sql, params) == seed(builder(STATUS, LATENCY, cls=OldGate))
    flat = _flat(sql)
    assert flat.count("lowerUTF8(toString(status))") == 1
    assert flat.index("lowerUTF8(toString(status))") < flat.index("latency_ms >")
    assert target._post_collapse_status_seed_lane() is False
    assert target.filter_seed_width_policy() is None
    assert target.supports_filter_seed_density_probe() is False


@pytest.mark.unit
def test_status_with_an_unadmitted_unindexed_leaf_seeds_on_status_alone():
    target = builder(STATUS, MODEL)
    sql, params = seed(target)
    flat = _flat(sql.split(") AS latest_seed_spans", 1)[1])
    assert "lowerUTF8(toString(status)) = %(latest_filter_param_0)s" in flat
    assert "latest_filter_param_1" not in sql
    assert "latest_filter_param_1" not in params
    assert "1 = 1" in seed(builder(STATUS, MODEL, cls=OldGate))[0]
    # Status replaced ``1 = 1`` here, so this IS the status lane.
    assert target._post_collapse_status_seed_lane() is True
    assert target.filter_seed_width_policy() is not None


@pytest.mark.unit
def test_model_equality_alone_still_seeds_without_a_predicate():
    sql, params = seed(builder(MODEL))
    assert (sql, params) == seed(builder(MODEL, cls=OldGate))
    assert "1 = 1" in sql


@pytest.mark.unit
@pytest.mark.parametrize(
    "op,value", [("equals", "ERROR"), ("in", ["ERROR", "TIMEOUT"])]
)
def test_non_resumable_status_read_is_the_pre_change_gate(op, value):
    """No ``bounded_resumable_read``, no status lane.

    Every caller whose client gets no cursor back - legacy numbered and
    project-version lists, span navigation, bounded exports, automation rules
    and the dataset select-all loop - builds without the flag, and its status
    read is exactly the pre-TH-8459 one: the ``1 = 1`` seed, no width policy,
    no density probe, the selector's own opening width and the population
    discovery gate it shipped with. The flag alone switches the lane on.
    """

    item = native(op=op, value=value)
    # The constructor default, as every production non-cursor caller builds.
    target = SpanListQueryBuilderV2(
        project_id=PROJECT,
        filters=[time_filter(START, START + timedelta(hours=2)), item],
        bounded_internal_scan=True,
    )
    assert target._bounded_resumable_read is False
    # The old gate with the flag ON: only its hook override turns the lane off,
    # so this compares the flag-off path with the pre-change contract.
    old = builder(item, cls=OldGate)
    sql, params = seed(target)
    assert (sql, params) == seed(old)
    assert "1 = 1" in sql
    assert "lowerUTF8(" not in sql
    plans = compile_span_filter_plans([item])
    assert target._filter_post_collapse_seed_plans(plans, ordinary_seed=True) == []
    assert target._post_collapse_status_seed_lane() is False
    assert target.filter_seed_width_policy() is None
    assert target.supports_filter_seed_density_probe() is False
    assert target.recommended_filter_initial_slice_width() is None
    assert old.recommended_filter_initial_slice_width() is None
    assert target.supports_filter_population_time_discovery() is True
    assert old.supports_filter_population_time_discovery() is True
    window = {"slice_start": START, "slice_end": START + timedelta(hours=2)}
    probe = target.build_filter_population_time_discovery_query(**window)
    assert probe == old.build_filter_population_time_discovery_query(**window)

    resumable = builder(item)
    assert resumable._bounded_resumable_read is True
    assert resumable._post_collapse_status_seed_lane() is True
    assert resumable.filter_seed_width_policy() is not None
    assert resumable.supports_filter_population_time_discovery() is False
    assert "lowerUTF8(toString(status))" in seed(resumable)[0]


# ---------------------------------------------------------------------------
# Engine proofs (isolated chdb session)
# ---------------------------------------------------------------------------


def _require_lowerutf8(execute):
    # These proofs must FAIL, not skip, on an engine without the function the
    # production comparison uses; there is no ASCII substitution.
    assert execute(
        "SELECT count() AS n FROM system.functions WHERE name = 'lowerUTF8'"
    ) == [{"n": 1}]


_TIES = ("tie-error-first", "tie-ok-first")


@pytest.mark.parametrize(
    "status_engine,status_type",
    [
        (_DEPLOYED_STATUS, _DEPLOYED_STATUS),
        # SCHEMA-HYPOTHETICAL: the shared fixture's ``Nullable(String)``.
        # Deployed CH25 status is never NULL; this case only shows that a
        # NULL would not match either.
        (_FIXTURE_STATUS, _FIXTURE_STATUS),
    ],
    indirect=["status_engine"],
)
@pytest.mark.parametrize(
    "item,extra",
    [
        (STATUS, set()),
        (native(op="in", value=["error", "TIMEOUT"]), {"timeout"}),
    ],
)
def test_engine_status_seed_matches_latest_state_exactly(
    status_engine, status_type, item, extra
):
    execute, insert = status_engine
    _require_lowerutf8(execute)
    # EQUAL ``_version`` ROWS: A SAME-READ-ORDER CONSISTENCY CHECK, NOT A
    # PRODUCTION GUARANTEE. Which tied row ``argMax(tuple(...), _version)``
    # elects depends on read order, and the seed and the classifier collapse
    # different column sets in different statements. One thread pins one read
    # order, so the tie assertions below show only that the seed, the
    # classifier and the truth statement agree under that order. Under
    # parallel production reads the two statements can elect different tied
    # rows: the seed could elect OK where the classifier would elect ERROR and
    # silently leave that span off the page; before TH-8459 a status-only seed
    # was ``1 = 1`` and the classifier alone decided. Whether the CDC writer
    # can ever give one physical key two rows with the same ``_version`` is an
    # OPEN question. Closing the gap would need a deterministic tie-break in
    # the latest-state source and is out of scope here.
    execute("SET max_threads = 1")

    def at(minute):
        return START + timedelta(minutes=minute)

    # A newer version decides; an older one never matches by itself.
    insert(id="error-now", status="OK")
    insert(id="error-now", status="ERROR", _version=2, start_time=at(25))
    insert(id="ok-now", status="ERROR")
    insert(id="ok-now", status="OK", _version=2)
    insert(id="deleted", status="ERROR")
    insert(id="deleted", status="ERROR", _version=2, is_deleted=1)
    # Case folding is the classifier's.
    insert(id="upper", status="ERROR", start_time=at(30))
    insert(id="mixed", status="Error", start_time=at(31))
    insert(id="lower", status="error", start_time=at(32))
    # Empty and omitted status never match equality/IN. An omitted status is
    # the deployed column's DEFAULT ''; NULL exists only on the fixture's
    # nullable column and is schema-hypothetical for production.
    insert(id="empty", status="", start_time=at(33))
    insert(id="omitted", start_time=at(34))
    stored = execute(
        "SELECT toTypeName(status) AS type, isNull(status) AS is_null,"
        " ifNull(toString(status), '') AS value FROM spans WHERE id = 'omitted'"
    )
    is_null = int(status_type == _FIXTURE_STATUS)
    assert stored == [{"type": status_type, "is_null": is_null, "value": ""}]
    insert(id="timeout", status="TIMEOUT", start_time=at(35))
    # Same id under another service is its own physical identity.
    insert(id="error-now", status="OK", service_name="service-b")
    insert(id="upper", status="ERROR", project_id=OTHER_PROJECT)
    # Equal ``_version``: two physical rows, two parts, one identity.
    insert(id="tie-error-first", status="ERROR", start_time=at(40))
    insert(id="tie-error-first", status="OK", start_time=at(40))
    insert(id="tie-ok-first", status="OK", start_time=at(45))
    insert(id="tie-ok-first", status="ERROR", start_time=at(45))
    for tie in _TIES:
        assert execute(
            "SELECT count() AS n FROM spans WHERE id = %(id)s", {"id": tie}
        ) == [{"n": 2}]

    target = builder(item)
    # The classifier's own latest-state truth for each tied identity.
    tie_truth = {
        tie
        for tie in _TIES
        if execute(*target.build_filter_match_query_from_seed_rows([row(id=tie)]))
    }
    expected = {"error-now", "upper", "mixed", "lower", *extra, *tie_truth}

    candidates = execute(*seed(target))
    # The seed itself is exact: no stale, deleted, empty, omitted or foreign
    # row.
    assert {
        (r["id"], r["observation_type"], r["service_name"]) for r in candidates
    } == {(identity, "span", "service-a") for identity in expected}
    assert all(r["project_id"] == PROJECT for r in candidates)
    assert int(next(r for r in candidates if r["id"] == "error-now")["_version"]) == 2
    published = execute(*target.build_filter_match_query_from_seed_rows(candidates))
    assert {r["id"] for r in published} == expected
    for tie in _TIES:
        in_seed = any(r["id"] == tie for r in candidates)
        in_page = any(r["id"] == tie for r in published)
        assert in_seed is in_page is (tie in tie_truth)

    # The pre-change acquisition replays everything and publishes the same set.
    old = builder(item, cls=OldGate)
    old_candidates = execute(*seed(old))
    assert {r["id"] for r in old_candidates} > {r["id"] for r in candidates}
    old_published = execute(
        *old.build_filter_match_query_from_seed_rows(old_candidates)
    )
    assert {r["id"] for r in old_published} == expected


def test_engine_status_seed_is_not_starved_by_newer_non_matching_rows(status_engine):
    execute, insert = status_engine
    _require_lowerutf8(execute)
    execute(
        """INSERT INTO spans
        (project_id, observation_type, service_name, start_time, trace_id, id,
         status, _version)
        SELECT toUUID(%(project)s), 'span', 'service-a',
               fromUnixTimestamp64Micro(%(start)s), 'trace',
               concat('ok-', toString(number)), 'OK', 1 FROM numbers(2048)""",
        {
            "project": PROJECT,
            "start": _unix_microseconds(START + timedelta(minutes=30)),
        },
    )
    for identity in ("a", "b", "c"):
        insert(
            id=identity,
            status="ERROR",
            start_time=START + timedelta(minutes=10, microseconds=123),
        )
    target = builder()
    first = execute(*seed(target, limit=2))
    assert [r["id"] for r in first] == ["c", "b"]
    second = execute(
        *seed(
            target,
            limit=2,
            before_start_time=first[-1]["start_time"],
            before_id=target.bounded_filter_row_order_token(first[-1]),
        )
    )
    assert [r["id"] for r in second] == ["a"]
    old = builder(cls=OldGate)
    old_first = execute(*seed(old, limit=2))
    assert all(r["id"].startswith("ok-") for r in old_first)
    assert execute(*old.build_filter_match_query_from_seed_rows(old_first)) == []


# A sparse status page: six hours, 240 completed spans (one every 90 s) and
# three errors. Deterministic: one INSERT for the completed spans, merges
# stopped, no anchor probe (production executors do not enforce speculative
# read caps, so the error-status anchor never runs).
_SPARSE_HOURS = 6
_SPARSE_ERRORS = {
    "err-c": timedelta(hours=5, minutes=40, seconds=3),
    "err-b": timedelta(hours=3, seconds=11),
    "err-a": timedelta(minutes=30, seconds=7),
}


def _sparse_fixture(execute, insert):
    execute(
        """INSERT INTO spans
        (project_id, observation_type, service_name, start_time, trace_id, id,
         status, attrs_number, _version)
        SELECT toUUID(%(project)s), 'span', 'service-a',
               fromUnixTimestamp64Micro(toInt64(%(start)s + number * 90000000)),
               'trace', concat('ok-', leftPad(toString(number), 4, '0')), 'OK',
               map('tag', toFloat64(1)), toUInt64(1)
          FROM numbers(240)""",
        {"project": PROJECT, "start": _unix_microseconds(START)},
    )
    for identity, offset in _SPARSE_ERRORS.items():
        insert(id=identity, status="ERROR", start_time=START + offset)


def _recorded_page(execute, target, **overrides):
    seeds = []

    def record(sql, params, **kwargs):
        if "filter_seed_limit" in params:
            seeds.append(sql)
        return execute(sql, params, **kwargs)

    page = _engine_population_page(record, target, target.filters, **overrides)
    return page, seeds


def test_engine_sparse_status_page_completes_in_fewer_seed_statements(status_engine):
    execute, insert = status_engine
    _require_lowerutf8(execute)
    _sparse_fixture(execute, insert)
    end = START + timedelta(hours=_SPARSE_HOURS)

    new_page, new_seed_sql = _recorded_page(execute, builder(STATUS, end=end))
    old_page, old_seed_sql = _recorded_page(
        execute, builder(STATUS, end=end, cls=OldGate)
    )

    for page in (new_page, old_page):
        assert page.complete, page.error_code
        assert page.has_more is False
    expected = ["err-c", "err-b", "err-a"]
    assert [r["id"] for r in new_page.rows] == expected
    assert [r["id"] for r in old_page.rows] == expected

    new_seeds = [a for a in new_page.attempts if a.kind == "seed"]
    old_seeds = [a for a in old_page.attempts if a.kind == "seed"]
    assert new_seeds and old_seeds
    assert len(new_seeds) < len(old_seeds)
    # Seeds returned candidates the classifier then rejected only on the
    # old gate: every new seed row is a published match.
    assert sum(a.rows_returned for a in new_seeds) == len(expected)
    assert sum(a.rows_returned for a in old_seeds) > len(expected)
    # The statements really differ in the way this change intends.
    assert new_seed_sql and all(
        "lowerUTF8(toString(status))" in sql for sql in new_seed_sql
    )
    assert old_seed_sql and all("1 = 1" in sql for sql in old_seed_sql)
    # The status lane opens at the row budget's one-hour floor. Six hours
    # never let it propose more than the four-hour unprobed cap (1h, 2h, then
    # the 3h remainder), so this page issues no density probe; the probe-gated
    # widening is pinned by the long-window test below.
    assert new_seeds[0].slice_end - new_seeds[0].slice_start == timedelta(hours=1)
    assert max(a.slice_end - a.slice_start for a in new_seeds) <= timedelta(hours=4)
    assert not any(a.kind == "seed_density_probe" for a in new_page.attempts)


# A long status page with an OK-only gap: one completed span every six minutes
# for a day (240 spans) and three errors. The newest hour holds an error and the
# twelve hours below it hold none, so an exact seed over that OK-only history
# comes back EMPTY - the old ``1 = 1`` seed never is where spans exist. The
# status lane issues no population discovery for it (that proof carries no
# status witness, so it would only land on the nearest OK span's hour and
# reset the width to the one-hour floor); the row budget crosses the gap
# instead. The walk doubles 1h, 2h, 4h and must then buy a density probe
# before any slice wider than the four-hour unprobed cap. Exact seed counts
# and slice boundaries are deliberately not pinned.
_GAP_HOURS = 24
_GAP_ERRORS = {
    "err-c": timedelta(hours=23, minutes=40, seconds=3),
    "err-b": timedelta(hours=10, seconds=11),
    "err-a": timedelta(minutes=30, seconds=7),
}


def _gap_fixture(execute, insert, errors=_GAP_ERRORS):
    execute(
        """INSERT INTO spans
        (project_id, observation_type, service_name, start_time, trace_id, id,
         status, attrs_number, _version)
        SELECT toUUID(%(project)s), 'span', 'service-a',
               fromUnixTimestamp64Micro(toInt64(%(start)s + number * 360000000)),
               'trace', concat('ok-', leftPad(toString(number), 4, '0')), 'OK',
               map('tag', toFloat64(1)), toUInt64(1)
          FROM numbers(240)""",
        {"project": PROJECT, "start": _unix_microseconds(START)},
    )
    for identity, offset in errors.items():
        insert(id=identity, status="ERROR", start_time=START + offset)


def _width(attempt):
    return attempt.slice_end - attempt.slice_start


def test_engine_status_page_crosses_a_gap_and_probes_before_widening(status_engine):
    execute, insert = status_engine
    _require_lowerutf8(execute)
    _gap_fixture(execute, insert)
    end = START + timedelta(hours=_GAP_HOURS)

    page, seed_sql = _recorded_page(execute, builder(STATUS, end=end))
    old_page, _ = _recorded_page(execute, builder(STATUS, end=end, cls=OldGate))

    for result in (page, old_page):
        assert result.complete, result.error_code
        assert result.has_more is False
    assert [r["id"] for r in page.rows] == ["err-c", "err-b", "err-a"]
    # The pre-change ``1 = 1`` walk publishes exactly the same rows.
    assert [r["id"] for r in page.rows] == [r["id"] for r in old_page.rows]
    assert seed_sql and all("lowerUTF8(toString(status))" in sql for sql in seed_sql)
    attempts = page.attempts
    seeds = [i for i, a in enumerate(attempts) if a.kind == "seed"]
    assert _width(attempts[seeds[0]]) == timedelta(hours=1)

    # THE EMPTY SLICE AND NO DISCOVERY. The exact seed is empty over the
    # OK-only gap, which the old ``1 = 1`` seed never is where spans exist, and
    # the status lane answers it with its row budget, never with a status-blind
    # population discovery.
    empty = [i for i in seeds if attempts[i].rows_returned == 0]
    assert empty
    assert [a for a in attempts if a.kind == "population_time_discovery"] == []

    # THE PROBE-GATED WIDENING. Every seed wider than the four-hour unprobed
    # cap comes after a density probe that costed the slice ending at the same
    # boundary, and the probe's estimate was readable.
    probes = [i for i, a in enumerate(attempts) if a.kind == "seed_density_probe"]
    assert probes
    assert all(attempts[i].probe_rows is not None for i in probes)
    wide = [i for i in seeds if _width(attempts[i]) > timedelta(hours=4)]
    assert wide
    assert probes[0] < wide[0]
    for i in wide:
        assert any(
            p < i and attempts[p].slice_end == attempts[i].slice_end for p in probes
        )


# A cursor hop whose newest slice is populated but matchless: the gap fixture's
# OK spans, with the newest error ten minutes below the top of the window. The
# first hop publishes that error; the next hop resumes below it, and the hour
# under the cursor holds OK spans only.
_HOP_ERRORS = {
    "err-new": timedelta(hours=23, minutes=50, seconds=7),
    "err-b": timedelta(hours=10, seconds=11),
    "err-a": timedelta(minutes=30, seconds=7),
}


class StatusBlindDiscovery(SpanListQueryBuilderV2):
    """The pre-fix discovery gate: the status lane still offered the
    status-blind population proof. A control only."""

    def supports_filter_population_time_discovery(self):
        start, end = self._bounded_request_window
        return bool(
            end - start > timedelta(hours=1)
            and not self._bounded_anchor_probe
            and not self.sort_params
            and not self.supports_filter_candidate_seed_page()
        )


def test_engine_status_cursor_hop_widens_by_budget_without_discovery(status_engine):
    execute, insert = status_engine
    _require_lowerutf8(execute)
    _gap_fixture(execute, insert, errors=_HOP_ERRORS)
    end = START + timedelta(hours=_GAP_HOURS)
    cursor_time = START + _HOP_ERRORS["err-new"]

    target = builder(STATUS, end=end)
    first = _engine_population_page(execute, target, target.filters, page_size=1)
    assert first.complete, first.error_code
    assert first.has_more is True
    assert [r["id"] for r in first.rows] == ["err-new"]
    cursor = {
        "cursor_start_time": first.rows[-1]["start_time"],
        "cursor_order_token": target.bounded_filter_row_order_token(first.rows[-1]),
    }
    hop = _engine_population_page(execute, target, target.filters, **cursor)
    assert hop.complete, hop.error_code
    assert hop.has_more is False
    assert [r["id"] for r in hop.rows] == ["err-b", "err-a"]
    for page in (first, hop):
        assert "population_time_discovery" not in {a.kind for a in page.attempts}

    # The hop opens at the policy's one-hour width just below the cursor, and
    # that slice holds spans but no match.
    seeds = [a for a in hop.attempts if a.kind == "seed"]
    newest, after = seeds[0], seeds[1]
    assert _width(newest) == timedelta(hours=1)
    assert newest.slice_start < cursor_time < newest.slice_end
    assert newest.rows_returned == 0
    (populated,) = execute(
        """SELECT count() AS n FROM spans
        WHERE project_id = toUUID(%(project)s)
          AND start_time >= fromUnixTimestamp64Micro(%(start)s)
          AND start_time < fromUnixTimestamp64Micro(%(end)s)
          AND start_time < fromUnixTimestamp64Micro(%(cursor)s)""",
        {
            "project": PROJECT,
            "start": _unix_microseconds(newest.slice_start),
            "end": _unix_microseconds(newest.slice_end),
            "cursor": _unix_microseconds(cursor_time),
        },
    )
    assert populated["n"] > 0

    # The next slice is the seed budget's answer to what the empty statement
    # read - it doubles - not a status-blind proof resetting it to one hour.
    policy = target.filter_seed_width_policy()
    expected = policy.next_width(
        _width(newest), newest.read_rows, request_width=end - START
    )
    assert expected == timedelta(hours=2)
    assert after.slice_end == newest.slice_start
    assert _width(after) == expected

    # CONTROL: the pre-fix gate on the same hop. The empty slice armed the
    # proof, it landed on an OK span's hour, and the next seed fell back to
    # at most the one-hour floor. Same published rows either way.
    blind = builder(STATUS, end=end, cls=StatusBlindDiscovery)
    blind_hop = _engine_population_page(execute, blind, blind.filters, **cursor)
    assert [r["id"] for r in blind_hop.rows] == ["err-b", "err-a"]
    kinds = [a.kind for a in blind_hop.attempts]
    assert "population_time_discovery" in kinds
    discovery = kinds.index("population_time_discovery")
    blind_after = next(a for a in blind_hop.attempts[discovery:] if a.kind == "seed")
    assert _width(blind_after) <= timedelta(hours=1)


# A long, sparse status history for reads that cannot resume. Ninety days with
# three errors - near the top, in the middle and eighty days down - each beside
# a small cluster of OK spans, and nothing else. On the status lane's budget a
# legacy numbered list (24 seed attempts) covers at most ~42.5 days, and a
# bulk/automation selection (64 seeds under the 128-statement contract, so no
# density probe can be bought) at most 64 x 4h = 256 hours. The old ``1 = 1``
# walk schedules the whole window inside its attempts and reaches all three.
_LONG_DAYS = 90
_LONG_ERRORS = {
    "err-c": timedelta(days=89, hours=20, seconds=3),
    "err-b": timedelta(days=45, seconds=11),
    "err-a": timedelta(days=10, minutes=30, seconds=7),
}
# The two non-resumable bounded budgets: the selector defaults a numbered list
# reads with (observation_span.py legacy numbered and project-version lists),
# and bulk selection's seed/statement budget (automation rules).
_NON_RESUMABLE_BUDGETS = {
    "numbered-list": {"max_seed_attempts": 24, "max_query_count": None},
    "bulk-selection": {"max_seed_attempts": 64, "max_query_count": 128},
}


def _long_fixture(execute, insert):
    for identity, offset in _LONG_ERRORS.items():
        execute(
            """INSERT INTO spans
            (project_id, observation_type, service_name, start_time, trace_id, id,
             status, _version)
            SELECT toUUID(%(project)s), 'span', 'service-a',
                   fromUnixTimestamp64Micro(toInt64(%(start)s + number * 60000000)),
                   'trace', concat(%(prefix)s, toString(number)), 'OK', toUInt64(1)
              FROM numbers(8)""",
            {
                "project": PROJECT,
                "start": _unix_microseconds(START + offset - timedelta(minutes=30)),
                "prefix": f"ok-{identity}-",
            },
        )
        insert(id=identity, status="ERROR", start_time=START + offset)


@pytest.mark.parametrize("budget", sorted(_NON_RESUMABLE_BUDGETS))
def test_engine_non_resumable_status_read_completes_like_the_old_gate(
    status_engine, budget
):
    """The gate's regression: a status read with no cursor to resume from.

    Built the way every non-resumable caller builds it (no
    ``bounded_resumable_read``), a status-only read over a window far longer
    than the lane's budget completes with exactly the old gate's rows, on
    ``1 = 1`` seeds and without a density probe. The control forces the lane
    on under the same budget: it stops short of the oldest error.
    """

    execute, insert = status_engine
    _require_lowerutf8(execute)
    _long_fixture(execute, insert)
    end = START + timedelta(days=_LONG_DAYS)
    options = {
        **_NON_RESUMABLE_BUDGETS[budget],
        "include_incomplete_rows": False,
        "bounded_continuation": False,
    }

    target = builder(STATUS, end=end, resumable=False)
    page, seed_sql = _recorded_page(execute, target, **options)
    old_page, old_seed_sql = _recorded_page(
        execute, builder(STATUS, end=end, cls=OldGate), **options
    )

    for result in (page, old_page):
        assert result.complete, result.error_code
        assert result.has_more is False
    expected = ["err-c", "err-b", "err-a"]
    assert [r["id"] for r in page.rows] == expected
    assert [r["id"] for r in old_page.rows] == expected
    assert seed_sql == old_seed_sql
    assert seed_sql and all("1 = 1" in sql for sql in seed_sql)
    assert not any("lowerUTF8(toString(status))" in sql for sql in seed_sql)
    assert not any(a.kind == "seed_density_probe" for a in page.attempts)

    # CONTROL: the status lane forced on under the same non-resumable budget.
    forced, forced_seed_sql = _recorded_page(
        execute, builder(STATUS, end=end), **options
    )
    assert forced_seed_sql and all(
        "lowerUTF8(toString(status))" in sql for sql in forced_seed_sql
    )
    assert not forced.complete


def test_engine_dataset_select_all_page_is_the_old_gate(status_engine):
    """A continuation page whose client cannot resume it.

    The dataset select-all loop reads with ``bounded_continuation`` and
    incomplete rows under bulk selection's 64/128 budget, but chains its pages
    inside one request under a page and wall cap. Built the way it builds (no
    ``bounded_resumable_read``), each page is exactly the old gate's page:
    same rows, same completion, same ``1 = 1`` seed statements, no density
    probe. On the lane the same page would stay at the four-hour unprobed
    cap, about 256 hours a page.
    """

    execute, insert = status_engine
    _require_lowerutf8(execute)
    _long_fixture(execute, insert)
    end = START + timedelta(days=_LONG_DAYS)
    options = {
        "max_seed_attempts": 64,
        "max_query_count": 128,
        "include_incomplete_rows": True,
        "bounded_continuation": True,
    }

    target = builder(STATUS, end=end, resumable=False)
    assert target.filter_seed_width_policy() is None
    page, seed_sql = _recorded_page(execute, target, **options)
    old_page, old_seed_sql = _recorded_page(
        execute, builder(STATUS, end=end, cls=OldGate), **options
    )

    # Absolute, not only against the twin: the 1h-doubling walk to the
    # two-day ceiling covers the 90-day window well inside 64 seeds.
    for result in (page, old_page):
        assert result.complete, result.error_code
        assert result.has_more is False
    expected = ["err-c", "err-b", "err-a"]
    assert [r["id"] for r in page.rows] == expected
    assert [r["id"] for r in old_page.rows] == expected
    assert seed_sql == old_seed_sql
    assert seed_sql and all("1 = 1" in sql for sql in seed_sql)
    assert not any("lowerUTF8(toString(status))" in sql for sql in seed_sql)
    assert not any(a.kind == "seed_density_probe" for a in page.attempts)


def test_engine_cursor_status_read_still_takes_the_lane(status_engine):
    """A cursor read (``bounded_resumable_read`` + ``bounded_continuation``)
    keeps the status lane on the same long history: exact status seeds that
    open at the row budget's one-hour floor, and only matches published."""

    execute, insert = status_engine
    _require_lowerutf8(execute)
    _long_fixture(execute, insert)
    end = START + timedelta(days=_LONG_DAYS)
    target = builder(STATUS, end=end)
    assert target.filter_seed_width_policy() is not None

    page, seed_sql = _recorded_page(execute, target)

    assert seed_sql and all("lowerUTF8(toString(status))" in sql for sql in seed_sql)
    assert not any("1 = 1" in sql for sql in seed_sql)
    seeds = [a for a in page.attempts if a.kind == "seed"]
    assert _width(seeds[0]) == timedelta(hours=1)
    ids = [r["id"] for r in page.rows]
    assert ids == ["err-c", "err-b", "err-a"][: len(ids)]


# ---------------------------------------------------------------------------
# Sidecar proof (the CI test ClickHouse, deployed v2 schema)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def status_sidecar():
    from conftest import (
        _ch_test_apply_v2_schema,
        _ch_test_owned_database,
        _open_ch_test_http_client,
    )

    with _ch_test_owned_database("test_span_status_seed_") as database:
        _ch_test_apply_v2_schema(database)
        client = _open_ch_test_http_client(database=database)
        try:
            yield client
        finally:
            client.close()


@pytest.mark.integration
def test_sidecar_status_seed_keeps_only_latest_matches(status_sidecar):
    """The status seed on the DEPLOYED ``spans`` table, not a fixture copy.

    Rows go through the production adapter (``seed_ch_spans``) with
    ``_version`` taken from ``created_at``. Each version is its own INSERT, so
    its own part: one block could collapse the pair on insert and leave
    nothing to elect. Only the seed runs here, and it must already be exact:
    the classifier never sees a span the seed leaves out. Timestamps are
    recent so the table's TTL cannot drop them.
    """

    now = datetime.now(UTC).replace(tzinfo=None)
    hour = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
    stamp = hour + timedelta(minutes=20)
    project = str(uuid4())

    def span(identity, status, version):
        return {
            "id": identity,
            "trace_id": str(uuid5(NAMESPACE_URL, "status-seed:" + identity)),
            "project_id": project,
            "observation_type": "llm",
            "name": identity,
            "status": status,
            "start_time": stamp,
            "end_time": stamp + timedelta(seconds=1),
            "created_at": stamp + timedelta(seconds=version),
            "updated_at": stamp + timedelta(seconds=version),
        }

    # Older ERROR then newer OK: no match. Older OK then newer ERROR: match.
    # The deployed column's empty default: no match.
    older = [span("error-then-ok", "ERROR", 1), span("ok-then-error", "OK", 1)]
    newer = [span("error-then-ok", "OK", 2), span("ok-then-error", "ERROR", 2)]
    for rows in (older, newer, [span("empty", "", 1)]):
        seed_ch_spans(rows, client=status_sidecar, version_from_created_at=True)

    for item in (STATUS, native(op="in", value=["ERROR", "TIMEOUT"])):
        target = SpanListQueryBuilderV2(
            project_id=project,
            filters=[time_filter(hour, hour + timedelta(hours=2)), item],
            bounded_internal_scan=True,
            bounded_resumable_read=True,
        )
        sql, params = target.build_filter_seed_page(
            slice_start=hour, slice_end=hour + timedelta(hours=1), limit=50
        )
        assert "lowerUTF8(toString(status))" in sql and "1 = 1" not in sql
        result = status_sidecar.query(sql, parameters=params)
        column = result.column_names.index("id")
        assert {r[column] for r in result.result_rows} == {"ok-then-error"}
