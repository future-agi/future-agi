"""Exact skill evidence reads at the SQL, row and request-window boundaries."""

import json
from datetime import UTC, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.runtime_usage import read_runtime_statement
from tracer.services.read_deadlines import read_deadline as read_budget
from tracer.services.read_deadlines.read_deadline import (
    ReadDeadline,
    ReadDeadlineExceeded,
)
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.query_builders.skill_runtime import (
    RuntimeReadSession,
    SkillRuntimeQueryBuilder,
)
from tracer.tests import test_skill_filters as evidence

try:
    from tracer.tests.test_bounded_trace_filter_reads import END as PAGE_END
    from tracer.tests.test_bounded_trace_filter_reads import (
        PROJECT_ID,
        _attribute_filter,
        _call_observe_trace_list_with_bounded_page,
        _complete_empty_page,
        _render_driver_sql,
        _short_time_filter,
    )
except ModuleNotFoundError:
    PAGE_END = evidence.END
    PROJECT_ID = str(uuid4())

    def _attribute_filter(key, value, **_kwargs):
        return {"column_id": key, "filter_config": {"filter_value": value}}

    def _short_time_filter():
        return {"column_id": "created_at", "filter_config": {"filter_op": "between"}}

    def _complete_empty_page():
        return SimpleNamespace(rows=[])

    def _call_observe_trace_list_with_bounded_page(*_args, **_kwargs):
        return ("ok", {"metadata": {"skill_links_exist": False}}), None, None, None

    def _render_driver_sql(sql, _params):
        return sql


class QueryResult:
    """Small result adapter for the native transport fakes in this file."""

    def __init__(self, data, row_count):
        self.data = data
        self.row_count = row_count

    @classmethod
    def from_rows(cls, rows, columns, _elapsed):
        names = [column[0] if isinstance(column, tuple) else str(column) for column in columns]
        return cls([dict(zip(names, row, strict=True)) for row in rows], len(rows))

@pytest.fixture
def skill_query_client():
    fixture = getattr(evidence, "skill_query_client", None)
    if fixture is None:
        pytest.skip("TrajectDB integration fixture is unavailable in this checkout")
    return fixture


MAX_SQL_BYTES = 256 * 1024


def _read_clock(monkeypatch):
    """Stop the read deadline's clock; a test advances ``now[0]`` (seconds)."""
    now = [0.0]
    monkeypatch.setattr(read_budget, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


class _NativeReads:
    """Send production statements through the native transport under the SQL limit."""

    def __init__(self, native, *, per_query_settings):
        self.native = native
        self.supports_per_query_read_settings = per_query_settings
        self.calls = []

    def execute_ch_query(self, sql, params, *, settings, **kwargs):
        options = (settings or {}) if self.supports_per_query_read_settings else {}
        on_wire = (
            sql
            if options.get("server_side_params")
            else _render_driver_sql(sql, params)
        )
        assert len(on_wire.encode("utf-8")) < MAX_SQL_BYTES
        rows, columns = self.native.execute(
            sql,
            params,
            with_column_types=True,
            settings={**options, "max_query_size": MAX_SQL_BYTES},
        )
        self.calls.append(params)
        return QueryResult.from_rows(rows, columns, 0)


@pytest.mark.integration
def test_usage_replay_4000_verified_members_under_native_sql_limit(skill_query_client):
    from conftest import _ch_test_native_client

    projects = [str(uuid4()), str(uuid4())]
    loads = [evidence.span_row(projects[i % 2], f"usage-{i}") for i in range(4000)]
    # Same trace ID, another authorized project, but *not* a cohort member.
    decoy = {
        **loads[0],
        "project_id": projects[1],
        "name": "request",
        "span_attributes": {},
    }
    evidence.insert_rows(skill_query_client, [*loads, decoy])
    query = SkillRuntimeQueryBuilder(
        project_ids=projects, start=evidence.START, end=evidence.END
    )
    expected = {(row["project_id"], row["trace_id"]) for row in loads}

    with _ch_test_native_client(database=skill_query_client.database) as native:
        for per_query_settings in (True, False):
            service = _NativeReads(native, per_query_settings=per_query_settings)
            session = RuntimeReadSession(service, deadline=ReadDeadline.start(60_000))
            winners = read_runtime_statement(
                session,
                query.build_usage_loads(
                    identities=[(evidence.SKILL, evidence.VERSION, evidence.DIGEST)],
                    skill_names=["refund"],
                ),
                max_rows=20_000,
            )
            members = [(str(row["project_id"]), row["trace_id"]) for row in winners]
            assert len(members) == len(expected) and set(members) == expected
            spans = read_runtime_statement(
                session, query.build_usage_spans(members=members), max_rows=20_000
            )
            assert len(spans) == len(expected)
            assert {
                (str(row["project_id"]), row["trace_id"]) for row in spans
            } == expected


@pytest.mark.integration
@pytest.mark.parametrize("failed", [False, True])
def test_unrelated_loads_cannot_overflow_runtime_picker(
    skill_query_client, monkeypatch, failed
):
    from tracer.services.trajectdb.query_builders import filters

    project = str(uuid4())
    loads = [
        evidence.span_row(project, f"other-{i}", version=evidence.OTHER_VERSION)
        for i in range(3)
    ]
    good = evidence.span_row(project, "selected")
    evidence.insert_rows(skill_query_client, [*loads, good])
    monkeypatch.setattr(filters, "SKILL_REPLAY_BATCH_SIZE", 1)
    builder = SkillRuntimeQueryBuilder(
        project_ids=[project], start=evidence.START, end=evidence.END
    )
    sql, binds = builder.build_filter_values(
        field="skill.name" if failed else "skill.version_id",
        failed=failed,
        verified_identities=[(evidence.SKILL, evidence.VERSION, evidence.DIGEST)],
    )
    assert skill_query_client.query(sql, parameters=binds).result_rows == (
        [] if failed else [(evidence.VERSION,)]
    )


@pytest.mark.parametrize(
    "driver,code,diagnostic,overflow",
    [
        ("native", 395, "Skill load replay key budget exceeded", True),
        ("native", 395, "a different throwIf", False),
        ("http", 395, "Skill load replay key budget exceeded", True),
        ("http", None, "Skill load replay key budget exceeded", True),
        (
            "native",
            395,
            "other failure: while executing throwIf(x, 'Skill load replay key budget exceeded')",
            False,
        ),
        ("http", 395, "a different throwIf", False),
        ("http", 62, "Skill load replay key budget exceeded", False),
        ("other", None, "Skill load replay key budget exceeded", False),
    ],
)
def test_runtime_read_exposes_only_the_specific_replay_size_error(
    monkeypatch, driver, code, diagnostic, overflow
):
    from tracer.services.trajectdb.skill_replay_errors import SkillReplayBudgetExceeded

    _read_clock(monkeypatch)

    message = f"{diagnostic} (FUNCTION_THROW_IF_VALUE_IS_NON_ZERO)"
    if overflow:
        error = SkillReplayBudgetExceeded(message)
    else:
        # TrajectDB reports typed transport failures. The replay classifier
        # must leave an unrelated typed error untouched.
        error = TrajectDbError(message, code=code)

    def execute(*args, **kwargs):
        raise error

    service = SimpleNamespace(
        execute_ch_query=execute, supports_per_query_read_settings=True
    )
    session = RuntimeReadSession(service, deadline=ReadDeadline.start(1000))
    if overflow:
        with pytest.raises(SkillsHubError) as denial:
            read_runtime_statement(session, ("SELECT 1", {}))
        assert (denial.value.code, denial.value.status) == (
            "runtime_read_too_large",
            503,
        )
    else:
        with pytest.raises(type(error)) as unrelated:
            read_runtime_statement(session, ("SELECT 1", {}))
        assert unrelated.value is error


@pytest.mark.parametrize("per_query_settings", [True, False])
def test_replay_uses_one_cumulative_fact_sentinel(monkeypatch, per_query_settings):
    # The deadline only moves when a read "takes" time, so the size check is
    # reached however slowly the statement is built or the runner executes.
    now = _read_clock(monkeypatch)
    project = str(uuid4())
    query = SkillRuntimeQueryBuilder(
        project_ids=[project], start=evidence.START, end=evidence.END
    )
    members = [(project, str(uuid4())) for _ in range(4000)]
    calls = []

    class Service:
        supports_per_query_read_settings = per_query_settings

        def execute_ch_query(self, sql, params, *, server_execution_cap_ms, **kwargs):
            calls.append(server_execution_cap_ms)
            assert len(calls) <= 3  # never read beyond the rejection sentinel
            now[0] += 0.25
            rows = [{}] * (10_000 if len(calls) <= 2 else 1)
            return SimpleNamespace(data=rows, row_count=len(rows))

    session = RuntimeReadSession(Service(), deadline=ReadDeadline.start(1000))
    with pytest.raises(SkillsHubError) as error:
        read_runtime_statement(
            session, query.build_usage_spans(members=members), max_rows=20_000
        )
    assert error.value.code == "runtime_read_too_large"
    assert calls == [1000, 750, 500]  # each page capped by the one shared wall


@pytest.mark.parametrize("per_query_settings", [True, False])
def test_replay_stops_paging_once_the_shared_wall_is_spent(
    monkeypatch, per_query_settings
):
    now = _read_clock(monkeypatch)
    project = str(uuid4())
    query = SkillRuntimeQueryBuilder(
        project_ids=[project], start=evidence.START, end=evidence.END
    )
    members = [(project, str(uuid4())) for _ in range(4000)]
    calls = []

    class Service:
        supports_per_query_read_settings = per_query_settings

        def execute_ch_query(self, sql, params, *, server_execution_cap_ms, **kwargs):
            calls.append(server_execution_cap_ms)
            now[0] += 1.0  # the first page spends the whole wall
            rows = [{}] * 10_000
            return SimpleNamespace(data=rows, row_count=len(rows))

    session = RuntimeReadSession(Service(), deadline=ReadDeadline.start(1000))
    with pytest.raises(SkillsHubError) as error:
        read_runtime_statement(
            session, query.build_usage_spans(members=members), max_rows=20_000
        )
    assert (error.value.code, error.value.status) == (
        "runtime_read_budget_exceeded",
        503,
    )
    assert calls == [1000]  # no page is sent after the wall expires


class _FakeKeyPages:
    """Answer paged nomination and replay statements without ClickHouse.

    ``keys`` are (span id, identity, replay rows) in storage order. A key is
    nominated, and its winner replayed, only while its identity is in the
    catalogue bound on that statement, as the compiler's SQL does. The
    one-batch statement always overflows, as it does above 1024 keys.
    """

    supports_per_query_read_settings = True

    def __init__(self, project, keys):
        self.project = project
        self.keys = keys
        self.unpaged = 0  # one-batch statements refused
        self.nominated = []  # the catalogue bound on each key page
        self.replayed = []  # the span ids bound on each replay

    def execute_ch_query(self, sql, params, **kwargs):
        from tracer.services.trajectdb.skill_replay_errors import (
            SKILL_REPLAY_OVERFLOW_MESSAGE,
            SkillReplayBudgetExceeded,
        )

        if "skill_replay_keys" not in params and "row_number() OVER" not in sql:
            self.unpaged += 1
            raise SkillReplayBudgetExceeded(SKILL_REPLAY_OVERFLOW_MESSAGE)
        name = (
            "picker_identities"
            if "picker_identities" in params
            else "verified_identities"
        )
        catalogue = [tuple(identity) for identity in params[name]]
        if "skill_replay_keys" in params:
            spans = [key[2] for key in params["skill_replay_keys"]]
            self.replayed.append(spans)
            rows = [
                dict(row)
                for span, identity, out in self.keys
                if span in spans and identity in catalogue
                for row in out
            ]
        else:
            self.nominated.append(catalogue)
            order = [span for span, _, _ in self.keys]
            after = params.get("skill_after_id")
            start = order.index(after) + 1 if after is not None else 0
            rows = [
                {
                    "project_id": self.project,
                    "trace_id": f"trace-{span}",
                    "id": span,
                    "skill_hour": 0,
                    "observation_type": "unknown",
                    "service_name": "support",
                }
                for span, identity, _ in self.keys[start:]
                if identity in catalogue
            ][: params["skill_page_limit"]]
        return SimpleNamespace(data=rows, row_count=len(rows))


def _small_key_pages(monkeypatch, size=2):
    from tracer.services.trajectdb.query_builders import filters, skill_runtime

    monkeypatch.setattr(filters, "SKILL_REPLAY_BATCH_SIZE", size)
    monkeypatch.setattr(skill_runtime, "SKILL_REPLAY_BATCH_SIZE", size)


def test_picker_merges_every_key_page_into_one_sorted_distinct_page(monkeypatch):
    # More loads than one replay batch used to fail the picker with a 503.
    _read_clock(monkeypatch)
    _small_key_pages(monkeypatch)
    project = str(uuid4())
    identity = (evidence.SKILL, evidence.VERSION, evidence.DIGEST)
    agents = ["b", "a", "b", "d", "c"]
    service = _FakeKeyPages(
        project,
        [(f"k{i}", identity, [{"value": a}]) for i, a in enumerate(agents)],
    )
    builder = SkillRuntimeQueryBuilder(
        project_ids=[project], start=evidence.START, end=evidence.END
    )
    statement = builder.build_filter_values(
        field="skill.agent", verified_identities=[identity], limit=2
    )
    session = RuntimeReadSession(service, deadline=ReadDeadline.start(1000))
    rows = read_runtime_statement(session, statement, max_rows=3)
    # A later key page held smaller values; repeats did not spend the page.
    assert rows == [{"value": "a"}, {"value": "b"}, {"value": "c"}]
    assert [span for spans in service.replayed for span in spans] == [
        f"k{i}" for i in range(len(agents))
    ]
    assert len(service.nominated) == 3
    assert service.unpaged == 1  # refused once, then paged


@pytest.mark.parametrize("error", [None, EOFError("private connection details")])
def test_picker_pages_only_after_a_replay_overflow(monkeypatch, error):
    _read_clock(monkeypatch)
    project = str(uuid4())
    sent = []

    class Service:
        supports_per_query_read_settings = True

        def execute_ch_query(self, sql, params, **kwargs):
            sent.append(sql)
            if error is not None:
                raise error
            return SimpleNamespace(data=[{"value": "a"}], row_count=1)

    builder = SkillRuntimeQueryBuilder(
        project_ids=[project], start=evidence.START, end=evidence.END
    )
    sql, pages = builder.build_filter_values(
        field="skill.agent",
        verified_identities=[(evidence.SKILL, evidence.VERSION, evidence.DIGEST)],
    )
    session = RuntimeReadSession(Service(), deadline=ReadDeadline.start(1000))
    # The statement can page, but only sends the one-batch SQL first.
    assert pages.unpaged_first
    if error is None:
        # A quiet project is answered by the exact one-batch statement alone.
        assert read_runtime_statement(session, (sql, pages)) == [{"value": "a"}]
    else:
        # Any other failure is the read's failure, never a reason to page.
        with pytest.raises(SkillsHubError) as denial:
            read_runtime_statement(session, (sql, pages))
        assert denial.value.code == "runtime_read_unavailable"
    assert sent == [sql]


@pytest.mark.parametrize(
    "error,code",
    [
        # An untyped failure in the paged fallback (a statement over the query
        # size limit, say) answers the original refusal, as dev did: not a 500.
        (RuntimeError("max_query_size exceeded"), "runtime_read_too_large"),
        # Typed failures keep their own 503.
        (EOFError("private connection details"), "runtime_read_unavailable"),
        (ReadDeadlineExceeded("wall spent"), "runtime_read_budget_exceeded"),
    ],
)
def test_picker_paged_fallback_failure_stays_a_typed_503(monkeypatch, error, code):
    _read_clock(monkeypatch)
    project = str(uuid4())
    identity = (evidence.SKILL, evidence.VERSION, evidence.DIGEST)

    class Service(_FakeKeyPages):
        def execute_ch_query(self, sql, params, **kwargs):
            if self.unpaged:  # the one-batch read already refused
                raise error
            return super().execute_ch_query(sql, params, **kwargs)

    service = Service(project, [("k0", identity, [{"value": "a"}])])
    builder = SkillRuntimeQueryBuilder(
        project_ids=[project], start=evidence.START, end=evidence.END
    )
    statement = builder.build_filter_values(
        field="skill.agent", verified_identities=[identity]
    )
    session = RuntimeReadSession(service, deadline=ReadDeadline.start(1000))
    with pytest.raises(SkillsHubError) as denial:
        read_runtime_statement(session, statement, max_rows=101)
    assert (denial.value.code, denial.value.status) == (code, 503)
    assert service.unpaged == 1 and service.nominated == []


def test_skill_graph_replay_overflow_is_a_typed_graph_error(monkeypatch):
    # The skill-version graph is not paged: above its key limit it must reach
    # the Observe graph view as its typed 503, not an unhandled 500.
    from tracer.services.trajectdb import skill_graph
    from tracer.services.trajectdb.bounded_graph_reads import BoundedGraphReadError
    from tracer.services.trajectdb.skill_replay_errors import (
        SKILL_REPLAY_OVERFLOW_MESSAGE,
        SkillReplayBudgetExceeded,
    )

    _read_clock(monkeypatch)

    class Builder:
        def __init__(self, **kwargs):
            pass

        def build(self):
            return "SELECT 1", {}

    def execute(*args, **kwargs):
        raise SkillReplayBudgetExceeded(SKILL_REPLAY_OVERFLOW_MESSAGE)

    monkeypatch.setattr(skill_graph, "TimeSeriesQueryBuilder", Builder)
    monkeypatch.setattr(
        skill_graph,
        "cache",
        SimpleNamespace(
            get=lambda key: None,
            set=lambda *args, **kwargs: pytest.fail("cached a refused read"),
        ),
    )
    analytics = SimpleNamespace(
        execute_ch_query=execute, supports_per_query_read_settings=True
    )
    with pytest.raises(BoundedGraphReadError) as error:
        skill_graph.fetch_skill_version_graph(
            analytics=analytics,
            project_id=str(uuid4()),
            organization_id=str(uuid4()),
            workspace_id=None,
            filters=[],
            interval="hour",
            metric_id="cost",
            timeout_ms=3000,
        )
    assert error.value.error_code == "runtime_read_too_large"
    assert isinstance(error.value.__cause__, SkillsHubError)


def test_picker_stops_nominating_identities_it_has_decided(monkeypatch):
    _read_clock(monkeypatch)
    _small_key_pages(monkeypatch)
    project = str(uuid4())
    busy = (evidence.SKILL, evidence.VERSION, evidence.DIGEST)
    quiet = (evidence.SKILL, evidence.OTHER_VERSION, evidence.DIGEST)
    keys = [(f"busy-{i}", busy, [{"value": busy[1]}]) for i in range(4)]
    keys.append(("quiet", quiet, [{"value": quiet[1]}]))
    service = _FakeKeyPages(project, keys)
    builder = SkillRuntimeQueryBuilder(
        project_ids=[project], start=evidence.START, end=evidence.END
    )
    statement = builder.build_filter_values(
        field="skill.version_id", verified_identities=[busy, quiet]
    )
    session = RuntimeReadSession(service, deadline=ReadDeadline.start(1000))
    for _ in range(2):  # a second read of one statement starts afresh
        service.nominated.clear()
        service.replayed.clear()
        rows = read_runtime_statement(session, statement, max_rows=101)
        assert rows == [{"value": busy[1]}, {"value": quiet[1]}]
        # The busy version is decided by its first replay; its other loads
        # are never nominated again, and nothing is read once both are found.
        assert service.nominated == [[busy, quiet], [quiet]]
        assert service.replayed == [["busy-0", "busy-1"], ["quiet"]]

    # A cursor past a value drops that identity before the first key page.
    after = builder.build_filter_values(
        field="skill.version_id", verified_identities=[busy, quiet], after=busy[1]
    )
    service.nominated.clear()
    assert read_runtime_statement(session, after, max_rows=101) == [{"value": quiet[1]}]
    assert service.nominated == [[quiet]]


def test_picker_applies_the_context_shortlist_to_the_paged_winner(monkeypatch):
    _read_clock(monkeypatch)
    _small_key_pages(monkeypatch)
    project, wanted, other = str(uuid4()), str(uuid4()), str(uuid4())
    identity = (evidence.SKILL, evidence.VERSION, evidence.DIGEST)
    service = _FakeKeyPages(
        project,
        [
            ("moved", identity, [{"value": other}]),
            ("kept", identity, [{"value": wanted}]),
        ],
    )
    builder = SkillRuntimeQueryBuilder(
        project_ids=[project], start=evidence.START, end=evidence.END
    )
    sql, pages = builder.build_filter_values(
        field="skill.context_id", verified_identities=[identity], context_ids=[wanted]
    )
    session = RuntimeReadSession(service, deadline=ReadDeadline.start(1000))
    assert read_runtime_statement(session, (sql, pages), max_rows=101) == [
        {"value": wanted}
    ]
    # An empty shortlist can match nothing: no key page is read.
    empty = builder.build_filter_values(
        field="skill.context_id", verified_identities=[identity], context_ids=[]
    )
    service.nominated.clear()
    assert read_runtime_statement(session, empty, max_rows=101) == []
    assert service.nominated == []


@pytest.mark.parametrize(
    "limit,ordinals,replayed",
    [
        (5, [0, 1, 2, 3], [["k0"], ["k1"], ["k2"], ["k3"]]),
        # limit + 1 distinct pairs are the sentinel and end the read: k3 is unread.
        (2, [0, 1, 2], [["k0"], ["k1"], ["k2"]]),
    ],
)
def test_observed_files_count_distinct_pairs_toward_the_sentinel(
    monkeypatch, limit, ordinals, replayed
):
    _read_clock(monkeypatch)
    _small_key_pages(monkeypatch, size=1)
    project = str(uuid4())
    identity = (evidence.SKILL, evidence.VERSION, evidence.DIGEST)

    def pair(ordinal):
        return {"value": evidence.VERSION, "ordinal": ordinal}

    service = _FakeKeyPages(
        project,
        [
            ("k0", identity, [pair(0), pair(1)]),
            ("k1", identity, [pair(1)]),
            ("k2", identity, [pair(2)]),
            ("k3", identity, [pair(3)]),
        ],
    )
    builder = SkillRuntimeQueryBuilder(
        project_ids=[project], start=evidence.START, end=evidence.END
    )
    statement = builder.build_observed_files(
        verified_identities=[identity], limit=limit
    )
    session = RuntimeReadSession(service, deadline=ReadDeadline.start(1000))
    rows = read_runtime_statement(session, statement, max_rows=limit + 1)
    # A repeated pair is neither returned twice nor counted toward limit + 1.
    assert [row["ordinal"] for row in rows] == ordinals
    assert service.replayed == replayed


@pytest.mark.integration
@pytest.mark.parametrize("per_query_settings", [True, False])
def test_native_eval_replay_bounds_both_identifier_sets(
    skill_query_client, settings, per_query_settings
):
    from conftest import _ch_test_native_client

    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"
    project = str(uuid4())
    traces = sorted(str(uuid4()) for _ in range(7000))
    configs = sorted(str(uuid4()) for _ in range(2400))
    # Require cross-batch combinations in both directions. One-sided matches
    # must not leak from an unrequested trace or config.
    expected = [(configs[0], traces[-1], 0.25), (configs[-1], traces[0], 0.75)]
    decoys = [(str(uuid4()), traces[0], 1.0), (configs[0], str(uuid4()), 1.0)]
    skill_query_client.insert(
        "tracer_eval_logger_v2",
        [
            (uuid4(), cfg, trace, score, evidence.START, evidence.START)
            for cfg, trace, score in [*expected, *decoys]
        ],
        column_names=[
            "id",
            "custom_eval_config_id",
            "trace_id",
            "output_float",
            "created_at",
            "updated_at",
        ],
    )
    builder = SkillRuntimeQueryBuilder(
        project_ids=[project], start=evidence.START, end=evidence.END
    )
    with _ch_test_native_client(database=skill_query_client.database) as native:
        service = _NativeReads(native, per_query_settings=per_query_settings)
        session = RuntimeReadSession(service, deadline=ReadDeadline.start(60_000))
        rows = read_runtime_statement(
            session,
            builder.build_usage_evals(
                config_ids=configs, members=[(project, trace) for trace in traces]
            ),
            max_rows=20_000,
        )
    assert (
        sorted((r["config_id"], r["trace_id"], r["output_float"]) for r in rows)
        == expected
    )

    # Check the full Cartesian product without materializing sixteen million pairs.
    observed = [(tuple(p["config_ids"]), tuple(p["trace_ids"])) for p in service.calls]
    config_batches, trace_batches = (set(dim) for dim in zip(*observed, strict=True))
    assert sorted(v for batch in config_batches for v in batch) == configs
    assert sorted(v for batch in trace_batches for v in batch) == traces
    assert (
        len(observed) == len(set(observed)) == len(config_batches) * len(trace_batches)
    )


@pytest.mark.integration
@pytest.mark.parametrize("table", ["tracer_eval_logger", "tracer_eval_logger_v2"])
def test_eval_read_prunes_by_the_eval_table_sorting_key(
    skill_query_client, settings, table
):
    from conftest import _ch_test_native_client
    from tracer.tests._ch_seed import _ensure_ch_eval_logger_table

    # The v2 schema has no legacy table; that one is still the default source.
    _ensure_ch_eval_logger_table(skill_query_client)
    settings.CH25_EVAL_LOGGER_TABLE = table
    project = str(uuid4())
    trace, config, other_trace, other_config = (str(uuid4()) for _ in range(4))
    # The trace leads one table's key and the config the other's, so the other
    # row differs in both. It has its own month, so no merge can put both rows
    # in one granule.
    earlier = evidence.START - timedelta(days=60)
    for config_id, trace_id, when in (
        (config, trace, evidence.START),
        (other_config, other_trace, earlier),
    ):
        skill_query_client.insert(
            table,
            [(uuid4(), config_id, trace_id, 0.5, when, when)],
            column_names=[
                "id",
                "custom_eval_config_id",
                "trace_id",
                "output_float",
                "created_at",
                "updated_at",
            ],
        )
    sql, params = SkillRuntimeQueryBuilder(
        project_ids=[project], start=evidence.START, end=evidence.END
    ).build_usage_evals(config_ids=[config], members=[(project, trace)])
    with _ch_test_native_client(database=skill_query_client.database) as native:
        rows = native.execute(sql, params)
        lines = native.execute(f"EXPLAIN indexes=1, json=1 {sql}", params)
    assert rows == [(trace, None, config, 0.5, None, None)]
    plan = json.loads("\n".join(line for (line,) in lines))[0]["Plan"]
    assert any(
        index["Type"] == "PrimaryKey"
        and index["Selected Granules"] < index["Initial Granules"]
        for index in evidence._scan_indexes(plan)
    ), plan


@pytest.mark.integration
def test_page_zero_skips_excluded_winners_but_checks_the_next_key_page(
    skill_query_client, monkeypatch
):
    from tracer.tests.test_skill_probe_deadline import _record_native_probe

    when = (PAGE_END - timedelta(minutes=2)).replace(tzinfo=UTC, microsecond=123456)
    until = when + timedelta(microseconds=1)
    filters = [
        _short_time_filter(),
        {
            "column_id": "start_time",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "not_between",
                "filter_value": [when.isoformat(), until.isoformat()],
            },
        },
        _attribute_filter("final_status", "Rejected"),
    ]
    # Each old, in-window revision nominates a key, but its winner moved to
    # the excluded instant. Change the physical sort key so merges cannot
    # replace the old row and turn this into a single-page discovery test.
    rows = [
        evidence.span_row(PROJECT_ID, "probe-pages", id=f"{i:016x}", start_time=until)
        for i in range(1024)
    ]
    corrections = [
        {
            **row,
            "observation_type": "corrected",
            "start_time": when,
            "created_at": evidence.END,
        }
        for row in rows
    ]
    evidence.insert_rows(skill_query_client, [*rows, *corrections])
    replay_sizes = []

    def send_probe(sql, params, server_cap_seconds):
        assert server_cap_seconds > 0
        if "skill_replay_keys" in params:
            replay_sizes.append(len(params["skill_replay_keys"]))
        result = skill_query_client.query(
            sql,
            parameters=params,
            settings={"max_execution_time": server_cap_seconds},
        )
        return list(result.named_results())

    analytics = _record_native_probe(monkeypatch, send_probe)

    def skill_links_exist():
        # An empty root page needs no other CH enrichments. Execute the actual
        # project-wide probe, whether it is one statement or a key/winner loop.
        response, *_ = _call_observe_trace_list_with_bounded_page(
            bounded_page=_complete_empty_page(),
            validated_data={
                "filters": filters,
                "page_number": 0,
                "page_size": 1,
                "include_skill_links": True,
            },
            analytics=analytics,
        )
        assert response[0] == "ok"
        return response[1]["metadata"]["skill_links_exist"]

    assert skill_links_exist() is False
    # The upper end of not_between is allowed; its key sorts after the entire
    # excluded page. An empty winner page must not be interpreted as EOF.
    evidence.insert_rows(
        skill_query_client,
        [
            evidence.span_row(
                PROJECT_ID, "probe-pages", id=f"{1024:016x}", start_time=until
            )
        ],
    )
    assert skill_links_exist() is True
    assert sum(replay_sizes) == 2 * len(rows) + 1
    assert replay_sizes[-1] == 1
