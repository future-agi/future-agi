"""Ask's split of a run's answers: by model, by prompt version, or before and
after a time.

The prompt version of each row is read and stored only while the split by
version is on (``ASK_VERSION_SPLIT`` self-hosted, the ``askVersionSplit``
PostHog flag hosted). Off, the facet read and the rows written are the same
as before, and a prompt version split says it is unavailable.
"""

import importlib
import json
import re
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.db import connection, migrations
from django.db.models import NOT_PROVIDED
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.test import APIClient
from structlog.testing import capture_logs

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.no_workspace_access import NO_WORKSPACE_ACCESS_CODE
from analytics.posthog_util import posthog_tracker
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.instant_eval import InstantEvalRow, InstantEvalRun
from tracer.models.observation_span import EvalEntryStatus, EvalLogger
from tracer.selectors.eval_tasks.row_resolver import resolve_desired_rows
from tracer.services import instant_eval_rows as rows_service
from tracer.services import instant_eval_summary as summary_service
from tracer.services import instant_eval_version_split as version_split
from tracer.services.instant_eval_answers import forget_answers, record_answer
from tracer.tests.test_instant_eval_scale import SUMMARY, _control, _start, _summary
from tracer.tests.test_instant_eval_scale import answered_run as answered_run
from tracer.tests.test_instant_eval_scale import billed as billed
from tracer.tests.test_instant_eval_scale import category as category
from tracer.tests.test_instant_eval_scale import fake_view as fake_view
from tracer.tests.test_instant_eval_scale import (
    instant_eval_enabled as instant_eval_enabled,
)
from tracer.tests.test_instant_eval_scale import started as started
from tracer.tests.test_instant_eval_scale import yes_no as yes_no
from tracer.tests.test_instant_eval_users_rollup import (
    EXPECTED_CATEGORY,
    EXPECTED_YES_NO,
    START,
)
from tracer.tests.test_instant_eval_users_rollup import category_q as category_q
from tracer.tests.test_instant_eval_users_rollup import users_run as users_run
from tracer.tests.test_instant_eval_users_rollup import yes_no_q as yes_no_q
from tracer.tests.test_session_trace_ids_prefilter import _client
from tracer.views import instant_eval_scale

NEW = str(uuid.UUID(int=7001))
OLD = str(uuid.UUID(int=7002))
W = datetime(2026, 10, 2, tzinfo=UTC)
EPOCH = datetime(1970, 1, 1)

# The facet reads without the split by version, frozen here so a change to them
# shows up as a failing test, not as a test that follows it.
BASE_FACET_SQL = {
    "sessions": (
        "WITH asked AS (SELECT arrayJoin(%(ids)s) AS rid) "
        "SELECT toString(trace_session_id) AS rid, min(start_time) AS t, min(created_at) AS source_created_at, "
        "anyIf(end_user_id, end_user_id IS NOT NULL) AS uid, "
        "uniqExactIf(trace_id, parent_span_id = '' OR parent_span_id IS NULL) AS turns, "
        "dateDiff('millisecond', min(start_time), max(coalesce(end_time, start_time))) AS dur, "
        "max(status = 'ERROR') AS err, argMinIf(model, start_time, model != '') AS m, "
        "argMinIf(substringUTF8(if(attrs_string['input.value'] != '', attrs_string['input.value'], input), 1, %(raw)s), "
        "start_time, parent_span_id = '' OR parent_span_id IS NULL) AS raw, '' AS tid, '' AS kind, '' AS name, "
        "max(coalesce(end_time, start_time)) AS t_end, "
        "groupUniqArrayIf(trace_id, parent_span_id = '' OR parent_span_id IS NULL) AS traces, "
        "minIf(start_time, model != '') AS m_at, "
        "minIf(start_time, parent_span_id = '' OR parent_span_id IS NULL) AS raw_at "
        ", groupUniqArrayIf(toString(trace_session_id), isNotNull(trace_session_id)) AS source_session_ids "
        "FROM spans WHERE project_id = %(pid)s AND is_deleted = 0 "
        "AND (observation_type, service_name, toStartOfHour(start_time), "
        "trace_id, id, _version) IN (SELECT observation_type, service_name, "
        "toStartOfHour(start_time), trace_id, id, max(_version) "
        "FROM spans WHERE project_id = %(pid)s "
        "AND trace_id IN (SELECT trace_id FROM spans WHERE project_id = %(pid)s "
        "AND toString(trace_session_id) IN (SELECT rid FROM asked) {hours}) {hours} "
        "GROUP BY observation_type, service_name, toStartOfHour(start_time), "
        "trace_id, id HAVING argMax(is_deleted, _version) = 0) "
        "AND toString(trace_session_id) IN (SELECT rid FROM asked) {window} "
        "GROUP BY trace_session_id"
    ),
    "traces": (
        "WITH asked AS (SELECT arrayJoin(%(ids)s) AS rid) "
        "SELECT trace_id AS rid, minIf(start_time, parent_span_id = '' OR parent_span_id IS NULL) AS t, min(created_at) AS source_created_at, "
        "anyIf(end_user_id, end_user_id IS NOT NULL) AS uid, toUInt64(0) AS turns, "
        "maxIf(latency_ms, parent_span_id = '' OR parent_span_id IS NULL) AS dur, "
        "max(status = 'ERROR') AS err, argMinIf(model, start_time, model != '') AS m, "
        "argMinIf(substringUTF8(if(attrs_string['input.value'] != '', attrs_string['input.value'], input), 1, %(raw)s), "
        "start_time, parent_span_id = '' OR parent_span_id IS NULL) AS raw, '' AS tid, '' AS kind, '' AS name "
        ", groupUniqArrayIf(toString(trace_session_id), isNotNull(trace_session_id)) AS source_session_ids "
        "FROM spans WHERE project_id = %(pid)s AND is_deleted = 0 "
        "AND (observation_type, service_name, toStartOfHour(start_time), "
        "trace_id, id, _version) IN (SELECT observation_type, service_name, "
        "toStartOfHour(start_time), trace_id, id, max(_version) "
        "FROM spans WHERE project_id = %(pid)s "
        "AND trace_id IN (SELECT rid FROM asked) {hours} "
        "GROUP BY observation_type, service_name, toStartOfHour(start_time), "
        "trace_id, id HAVING argMax(is_deleted, _version) = 0) "
        "AND trace_id IN (SELECT rid FROM asked) {window} GROUP BY trace_id"
    ),
    "spans": (
        "WITH asked AS (SELECT arrayJoin(%(ids)s) AS rid) "
        "SELECT id AS rid, any(start_time) AS t, min(created_at) AS source_created_at, any(end_user_id) AS uid, toUInt64(0) AS turns, "
        "any(latency_ms) AS dur, max(status = 'ERROR') AS err, any(model) AS m, "
        "any(substringUTF8(if(attrs_string['input.value'] != '', attrs_string['input.value'], input), 1, %(raw)s)) AS raw, "
        "any(trace_id) AS tid, any(observation_type) AS kind, any(name) AS name "
        ", groupUniqArrayIf(toString(trace_session_id), isNotNull(trace_session_id)) AS source_session_ids "
        "FROM spans WHERE project_id = %(pid)s AND is_deleted = 0 "
        "AND (observation_type, service_name, toStartOfHour(start_time), "
        "trace_id, id, _version) IN (SELECT observation_type, service_name, "
        "toStartOfHour(start_time), trace_id, id, max(_version) "
        "FROM spans WHERE project_id = %(pid)s "
        "AND id IN (SELECT rid FROM asked) {hours} "
        "GROUP BY observation_type, service_name, toStartOfHour(start_time), "
        "trace_id, id HAVING argMax(is_deleted, _version) = 0) "
        "AND id IN (SELECT rid FROM asked) {window} GROUP BY id"
    ),
}
# The columns a run's rows were written with before the split by version.
BASE_ROW_COLUMNS = [
    "task_id",
    "row_id",
    "unit",
    "sample_rank",
    "time",
    "source_created_at",
    "source_session_ids",
    "end_user_id",
    "user_label",
    "model",
    "turns",
    "duration_ms",
    "error",
    "excerpt",
    "excerpt_unavailable",
    "trace_id",
]


def _version(row_id: str) -> str:
    """The prompt version a fake row ran: the new one, an older one, or none."""
    return (NEW, OLD, "")[int(uuid.UUID(row_id)) % 3]


def _switch_on(settings):
    settings.CLOUD_DEPLOYMENT = ""
    settings.ASK_VERSION_SPLIT = True


@pytest.fixture
def facet_reads(monkeypatch, fake_view):
    """The fake view's facets, with each row's prompt version when the read
    asks for it; records the keyword arguments of every read."""
    calls = []

    def facets(project_id, row_type, ids, **kw):
        calls.append(kw)
        out = fake_view.facets(project_id, row_type, ids, **kw)
        if kw.get("versions"):
            for row_id, row in out.items():
                row["prompt_version"] = _version(row_id)
        return out

    monkeypatch.setattr(rows_service, "read_facets", facets)
    return calls


@pytest.fixture
def version_split_on(settings, facet_reads):
    _switch_on(settings)
    return facet_reads


@pytest.fixture
def versioned_run(version_split_on, answered_run):
    """``answered_run``, its rows stored while the split by version was on."""
    return answered_run


def _split_response(client, project, task, split):
    return client.get(
        SUMMARY,
        {
            "project_id": str(project.id),
            "eval_task_id": str(task.id),
            "tz": "UTC",
            "split": json.dumps(split),
        },
    )


def _split(auth_client, project, task, split):
    response = _split_response(auth_client, project, task, split)
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def _adds_up(s):
    """Both sides of the split together are the run: rows and every answer."""
    split = s["split"]
    assert split["available"] is True
    assert split["with"]["n"] + split["without"]["n"] == s["total"]
    for cfg, counts in s["counts"].items():
        sides = (split["with"]["answers"], split["without"]["answers"])
        labels = set(counts) | {label for side in sides for label in side.get(cfg, {})}
        for label in labels:
            together = sum(side.get(cfg, {}).get(label, 0) for side in sides)
            assert counts.get(label, 0) == together, (cfg, label)


def _unavailable(split):
    assert split["available"] is False
    assert split["with"] is None and split["without"] is None


def _entry(task, config, row_id):
    """The run's eval logger entry for one row and question."""
    return EvalLogger.objects.get(
        eval_task_id=str(task.id), custom_eval_config=config, trace_session_id=row_id
    )


# ─── The migration ───────────────────────────────────────────────────────────
def test_the_migration_only_adds_a_nullable_column():
    module = importlib.import_module(
        "tracer.migrations.0151_instantevalrow_prompt_version"
    )
    (operation,) = module.Migration.operations
    assert isinstance(operation, migrations.AddField)
    assert (operation.model_name, operation.name) == (
        "instantevalrow",
        "prompt_version",
    )
    assert operation.field.null is True
    assert not operation.field.has_default()
    assert getattr(operation.field, "db_default", NOT_PROVIDED) is NOT_PROVIDED
    field = InstantEvalRow._meta.get_field("prompt_version")
    assert field.null and not field.has_default()


# ─── The facet read ──────────────────────────────────────────────────────────
def _fake_ch(monkeypatch, rows_for):
    """ClickHouse answering each read with ``rows_for(sql, ids)``."""
    reads = []

    def ch(sql, params):
        reads.append(sql)
        return rows_for(sql, list(params["ids"]))

    monkeypatch.setattr(rows_service, "_ch", ch)
    monkeypatch.setattr(rows_service, "_user_survivors", lambda ids: {})
    return reads


def _is_version_read(sql: str) -> bool:
    return "AS pv," in sql


def _trace_rows(sql, ids):
    if _is_version_read(sql):
        return [
            {"rid": rid, "pv": _version(rid), "pv_at": W, "pv_sid": rid}
            for rid in ids
            if _version(rid)
        ]
    return [
        {
            "rid": rid,
            "t": W,
            "source_created_at": W,
            "uid": None,
            "turns": 0,
            "dur": 5,
            "err": 0,
            "m": "gpt-4.1",
            "raw": "",
            "tid": "",
            "kind": "llm",
            "name": "call",
            "source_session_ids": [],
        }
        for rid in ids
    ]


def test_the_facet_reads_are_the_ones_from_before_the_split():
    assert rows_service._FACET_SQL == BASE_FACET_SQL


@pytest.mark.parametrize("row_type", ["sessions", "traces", "spans"])
def test_the_version_read_keeps_one_state_per_row_from_each_spans_latest_revision(
    row_type,
):
    window = ((">=", "w_start"), ("<", "w_end"))
    sql = rows_service._version_sql(row_type, window)
    # One first version per row, not every version the row ran.
    assert "groupUniqArray" not in sql and "groupArray" not in sql
    assert "argMin(v, (t, sid)) AS pv," in sql
    # Only LLM spans, each at its latest revision: the revisions one replaces
    # share its type and the hour of its start, not always the start.
    latest = "argMax(tuple(start_time, prompt_version_id, is_deleted), _version)"
    assert latest in sql
    inner, outer = sql.split("GROUP BY rid, sid, toStartOfHour(start_time)", 1)
    assert "observation_type = 'llm'" in inner
    # Deleted and unlinked spans are left out only after that, so an older
    # revision never stands in for them.
    assert "is_deleted =" not in inner
    assert "tupleElement(cur, 3) = 0" in outer
    # Whole hours are read; the window applies to each span's latest start.
    assert "start_time >= %(h_w_start)s AND start_time < %(h_w_end)s" in inner
    assert "tupleElement(cur, 1) >= %(w_start)s" in outer
    assert "tupleElement(cur, 1) < %(w_end)s" in outer
    assert f"{rows_service._FACET_KEY[row_type]} IN %(ids)s" in inner
    assert "project_id = %(pid)s" in inner


def test_a_windowed_version_read_takes_whole_hours_around_the_facet_reads_window(
    monkeypatch,
):
    reads = []

    def ch(sql, params):
        reads.append((sql, params))
        return _trace_rows(sql, list(params["ids"]))

    monkeypatch.setattr(rows_service, "_ch", ch)
    monkeypatch.setattr(rows_service, "_user_survivors", lambda ids: {})
    start = datetime(2026, 10, 2, 10, 37, tzinfo=UTC)
    end = datetime(2026, 10, 3, 10, 20, tzinfo=UTC)
    ids = [str(uuid.UUID(int=i + 1)) for i in range(4)]
    rows_service.read_facets("p", "traces", ids, start=start, end=end, versions=True)
    (_, base), (sql, params) = reads
    assert sql == rows_service._version_sql(
        "traces", ((">=", "w_start"), ("<", "w_end"))
    )
    assert (params["w_start"], params["w_end"]) == (base["w_start"], base["w_end"])
    # A day either side of the run's window, out to whole hours.
    assert params["h_w_start"] == datetime(2026, 10, 1, 10)
    assert params["h_w_end"] == datetime(2026, 10, 4, 11)


def test_switched_off_read_facets_sends_only_the_base_read_and_gives_no_version(
    monkeypatch,
):
    reads = _fake_ch(monkeypatch, _trace_rows)
    ids = [str(uuid.UUID(int=i + 1)) for i in range(4)]
    got = rows_service.read_facets("p", "traces", ids)
    assert reads == [BASE_FACET_SQL["traces"].format(window="", hours="")]
    assert len(got) == 4
    assert all("prompt_version" not in facets for facets in got.values())


def test_switched_on_read_facets_adds_a_version_read_after_the_base_one(
    monkeypatch,
):
    reads = _fake_ch(monkeypatch, _trace_rows)
    ids = [str(uuid.UUID(int=i + 1)) for i in range(4)]
    got = rows_service.read_facets("p", "traces", ids, versions=True)
    assert reads == [
        BASE_FACET_SQL["traces"].format(window="", hours=""),
        rows_service._version_sql("traces"),
    ]
    assert {rid: f["prompt_version"] for rid, f in got.items()} == {
        rid: _version(rid) for rid in ids
    }


def test_a_session_read_under_two_ids_takes_its_earliest_versioned_span(monkeypatch):
    s1, a1, s2, a2, s3, a3 = (str(uuid.UUID(int=i)) for i in (11, 12, 21, 22, 31, 32))

    def resolve(kind, ids):
        # Each session was also read under a second id.
        return (
            {s1: [s1], s2: [s2], s3: [s3]},
            {s1: s1, a1: s1, s2: s2, a2: s2, s3: s3, a3: s3},
        )

    monkeypatch.setattr(rows_service, "_resolve", resolve)
    hour = timedelta(hours=1)
    first = {
        # (when its first versioned span starts, that span's id, its version)
        # The earlier part wins, though its span id and version sort last.
        s1: (W + 2 * hour, "a", NEW),
        a1: (W + hour, "z", OLD),
        # A part that ran no version leaves the other part's.
        s2: (W + hour, "a", OLD),
        # The same start: the smaller span id wins.
        s3: (W, "b", NEW),
        a3: (W, "a", OLD),
    }

    def session_rows(sql, ids):
        if _is_version_read(sql):
            return [
                {"rid": rid, "pv_at": at, "pv_sid": sid, "pv": version}
                for rid in ids
                if rid in first
                for at, sid, version in [first[rid]]
            ]
        return [
            {
                "rid": rid,
                "t": W,
                "source_created_at": W,
                "uid": None,
                "turns": 1,
                "dur": 5,
                "err": 0,
                "m": "",
                "m_at": EPOCH,
                "raw": "",
                "raw_at": EPOCH,
                "tid": "",
                "kind": "",
                "name": "",
                "t_end": W + hour,
                "traces": [],
                "source_session_ids": [],
            }
            for rid in ids
        ]

    _fake_ch(monkeypatch, session_rows)
    got = rows_service.read_facets("p", "sessions", [s1, s2, s3], versions=True)
    assert {s: got[s]["prompt_version"] for s in (s1, s2, s3)} == {
        s1: OLD,
        s2: OLD,
        s3: OLD,
    }
    plain = rows_service.read_facets("p", "sessions", [s1, s2, s3])
    assert all("prompt_version" not in facets for facets in plain.values())


@pytest.mark.integration
@pytest.mark.django_db
def test_clickhouse_gives_each_row_the_version_of_its_first_versioned_llm_span():
    """Against the configured ClickHouse (``CH25_*``). A trace's version is
    its earliest LLM span's that links one: not the smallest span id's or the
    smallest version, not a span deleted since (its tombstone is a newer
    revision, written separately), not a span at the start it was first sent
    with (a newer revision moves it later in the same hour), and the same
    with 40 more versions after it. A second project's spans under the same
    ids never count. Data lives under fresh project ids and is deleted
    afterwards."""
    client = _client()
    project, other_project, session = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    both, plain = str(uuid.uuid4()), str(uuid.uuid4())
    root, root2 = str(uuid.uuid4()), str(uuid.uuid4())
    # The earliest versioned span has the larger id; the later one the smaller.
    early = str(uuid.UUID(int=(1 << 128) - 2))
    late = str(uuid.UUID(int=2))
    deleted = str(uuid.uuid4())
    moved = str(uuid.uuid4())
    elsewhere = str(uuid.UUID(int=7004))
    ms = timedelta(milliseconds=100)
    more = [uuid.UUID(int=8000 + n) for n in range(40)]
    spans = [
        # (project, trace, id, parent, kind, start, version, deleted, revision)
        (project, both, root, "", "agent", W, uuid.UUID(int=7003), 0, 1),
        (project, both, moved, root, "llm", W + ms // 2, uuid.UUID(int=7006), 0, 1),
        (project, both, deleted, root, "llm", W + ms, uuid.UUID(int=7005), 0, 1),
        (project, both, str(uuid.uuid4()), root, "llm", W + 2 * ms, None, 0, 1),
        (project, both, early, root, "llm", W + 3 * ms, uuid.UUID(OLD), 0, 1),
        (project, both, late, root, "llm", W + 4 * ms, uuid.UUID(NEW), 0, 1),
        *(
            (project, both, str(uuid.uuid4()), root, "llm", W + (10 + n) * ms, v, 0, 1)
            for n, v in enumerate(more)
        ),
        (project, plain, root2, "", "agent", W, None, 0, 1),
        (project, plain, str(uuid.uuid4()), root2, "llm", W + ms, None, 0, 1),
        # Another project's span under the same ids, earlier than them all.
        (other_project, both, early, root, "llm", W, uuid.UUID(elsewhere), 0, 1),
    ]
    columns = [
        "project_id",
        "observation_type",
        "start_time",
        "end_time",
        "trace_id",
        "id",
        "parent_span_id",
        "name",
        "trace_session_id",
        "model",
        "status",
        "prompt_version_id",
        "is_deleted",
        "_version",
    ]

    def values(span):
        pid, trace, sid, parent, kind, start, version, gone, revision = span
        return [
            *(pid, kind, start, start + ms, trace, sid, parent, "call", session),
            *("gpt-4.1", "OK", version, gone, revision),
        ]

    client.insert("spans", [values(span) for span in spans], column_names=columns)
    # Deleted since: a newer revision of an early versioned LLM span, as its
    # own insert (its own part).
    tombstone = (project, both, deleted, root, "llm", W + ms, uuid.UUID(int=7005))
    client.insert("spans", [values((*tombstone, 1, 2))], column_names=columns)
    # The first versioned LLM span's start corrected since: a newer revision,
    # after the others but in the same hour, as its own insert.
    later = (project, both, moved, root, "llm", W + 60 * ms, uuid.UUID(int=7006))
    client.insert("spans", [values((*later, 0, 2))], column_names=columns)
    try:
        pid = str(project)
        traces = rows_service.read_facets(pid, "traces", [both, plain], versions=True)
        assert traces[both]["prompt_version"] == OLD
        assert traces[plain]["prompt_version"] == ""
        sessions = rows_service.read_facets(
            pid, "sessions", [str(session)], versions=True
        )
        assert sessions[str(session)]["prompt_version"] == OLD
        calls = rows_service.read_facets(pid, "spans", [late, early], versions=True)
        assert calls[late]["prompt_version"] == NEW
        assert calls[early]["prompt_version"] == OLD
        # Off, the same read gives what it always did.
        off = rows_service.read_facets(pid, "traces", [both])
        assert "prompt_version" not in off[both]
    finally:
        for gone in (project, other_project):
            client.command(
                "ALTER TABLE spans DELETE WHERE project_id = %(p)s "
                "SETTINGS mutations_sync=2",
                parameters={"p": str(gone)},
            )


# ─── The rows a run stores ───────────────────────────────────────────────────
def _row_insert_columns(queries) -> list[list[str]]:
    """The column lists of the INSERTs into the Instant eval row table."""
    found = []
    for query in queries:
        match = re.search(
            r'INSERT INTO "tracer_instant_eval_row" \(([^)]*)\)', query["sql"]
        )
        if match:
            found.append([c.strip().strip('"') for c in match.group(1).split(",")])
    return found


@pytest.mark.django_db
def test_switched_off_a_run_writes_only_the_base_columns(
    auth_client, observe_project, yes_no, facet_reads, started, settings
):
    """The INSERT names the columns it named before the prompt version, and
    the new column stays NULL."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.ASK_VERSION_SPLIT = False
    result = _start(auth_client, observe_project, [yes_no], sample_size=9).json()
    task_id = result["result"]["task_id"]
    with CaptureQueriesContext(connection) as queries:
        resolve_desired_rows(EvalTask.objects.get(id=task_id))
    inserts = _row_insert_columns(queries.captured_queries)
    assert inserts and all(columns == BASE_ROW_COLUMNS for columns in inserts)
    rows = InstantEvalRow.objects.filter(task_id=task_id)
    assert rows.count() == 9
    assert set(rows.values_list("prompt_version", flat=True)) == {None}
    # The facet read was asked exactly as before: no versions argument.
    assert facet_reads and all("versions" not in kw for kw in facet_reads)


@pytest.mark.django_db
def test_switched_on_a_run_stores_each_rows_version(
    auth_client, observe_project, yes_no, version_split_on, started
):
    result = _start(auth_client, observe_project, [yes_no], sample_size=9).json()
    task = EvalTask.objects.get(id=result["result"]["task_id"])
    with CaptureQueriesContext(connection) as queries:
        resolve_desired_rows(task)
    inserts = _row_insert_columns(queries.captured_queries)
    assert inserts and all(
        columns == [*BASE_ROW_COLUMNS, "prompt_version"] for columns in inserts
    )
    stored = dict(
        InstantEvalRow.objects.filter(task_id=task.id).values_list(
            "row_id", "prompt_version"
        )
    )
    assert len(stored) == 9
    # A row that ran no version stores "", not NULL: it was read for one.
    assert stored == {rid: _version(rid) for rid in stored}
    assert all(kw.get("versions") is True for kw in version_split_on)


@pytest.mark.django_db
def test_a_run_read_without_versions_reads_more_without_them(
    auth_client, observe_project, yes_no, facet_reads, started, settings
):
    settings.CLOUD_DEPLOYMENT = ""
    settings.ASK_VERSION_SPLIT = False
    result = _start(auth_client, observe_project, [yes_no], sample_size=6).json()
    task = EvalTask.objects.get(id=result["result"]["task_id"])
    resolve_desired_rows(task)
    # Switched on mid-run, then more rows are read.
    _switch_on(settings)
    InstantEvalRun.objects.filter(eval_task_id=task.id).update(rows_requested=9)
    added = rows_service.extend_run(InstantEvalRun.objects.get(eval_task_id=task.id))
    rows = InstantEvalRow.objects.filter(task_id=task.id)
    assert added == 3 and rows.count() == 9
    assert set(rows.values_list("prompt_version", flat=True)) == {None}
    assert all("versions" not in kw for kw in facet_reads)


@pytest.mark.django_db
def test_a_task_from_the_plain_eval_task_api_stores_versions_on_its_first_read(
    auth_client, observe_project, yes_no, version_split_on
):
    """A task started without a run record gets its rows on its first
    summary read, read for their versions like any run's while switched on."""
    sessions = [str(uuid.UUID(int=i)) for i in (3, 4, 5)]
    task = EvalTask.objects.create(
        project=observe_project,
        name="Instant eval · q",
        filters={"project_id": str(observe_project.id), "session_id": sessions},
        sampling_rate=100,
        spans_limit=len(sessions),
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.COMPLETED,
        row_type=RowType.SESSIONS,
    )
    task.evals.add(yes_no)
    s = _split(
        auth_client, observe_project, task, {"by": "prompt_version", "value": NEW}
    )
    stored = dict(
        InstantEvalRow.objects.filter(task_id=task.id).values_list(
            "row_id", "prompt_version"
        )
    )
    assert stored == {sid: _version(sid) for sid in sessions}
    assert all(kw.get("versions") is True for kw in version_split_on)
    split = s["split"]
    assert split["available"] is True
    assert (split["with"]["n"], split["without"]["n"]) == (1, 2)


# ─── The split ───────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_without_a_split_the_summary_is_unchanged(
    auth_client, observe_project, versioned_run
):
    task, _ = versioned_run
    plain = _summary(auth_client, observe_project, task)
    assert "split" not in plain
    split = _split(auth_client, observe_project, task, {"by": "model", "value": "x"})
    assert {k: v for k, v in split.items() if k != "split"} == plain


@pytest.mark.django_db
def test_a_model_split_counts_that_models_rows_against_the_rest(
    auth_client, observe_project, yes_no, answered_run
):
    task, ids = answered_run
    keys = [int(uuid.UUID(i)) for i in ids]
    s = _split(auth_client, observe_project, task, {"by": "model", "value": "gpt-4.1"})
    _adds_up(s)
    split = s["split"]
    assert (split["by"], split["value"], split["at"]) == ("model", "gpt-4.1", None)
    assert split["with"]["n"] == sum(1 for k in keys if k % 2 == 0)
    # The fake view's gpt-4.1 rows are never answered No.
    assert "No" not in split["with"]["answers"].get(str(yes_no.id), {})


@pytest.mark.django_db
def test_a_provider_qualified_model_split_counts_only_that_providers_rows(
    auth_client, observe_project, answered_run
):
    task, ids = answered_run
    qualified = {"by": "model", "value": "openai/gpt-4.1"}
    # Rows kept under the bare model can't say which provider ran them.
    _unavailable(_split(auth_client, observe_project, task, qualified)["split"])
    # Rows kept under the provider and model: only that provider's rows.
    for n, rid in enumerate(ids):
        InstantEvalRow.objects.filter(task_id=task.id, row_id=rid).update(
            model="openai/gpt-4.1" if n % 2 else "azure/gpt-4.1"
        )
    cache.clear()
    s = _split(auth_client, observe_project, task, qualified)
    _adds_up(s)
    assert s["split"]["with"]["n"] == len(ids) // 2


@pytest.mark.django_db
def test_a_window_split_counts_the_rows_from_its_start_on(
    auth_client, observe_project, answered_run, fake_view
):
    task, ids = answered_run
    keys = sorted(int(uuid.UUID(i)) for i in ids)
    # The fake view puts row k at k hours after its start.
    at = fake_view.start + timedelta(hours=keys[6])
    s = _split(
        auth_client, observe_project, task, {"by": "window", "at": at.isoformat()}
    )
    _adds_up(s)
    assert s["split"]["with"]["n"] == 6
    assert datetime.fromisoformat(s["split"]["at"]) == at


@pytest.mark.django_db
@pytest.mark.parametrize("action", [None, "pause", "cancel"])
def test_a_run_that_has_not_picked_its_rows_has_no_split(
    auth_client, observe_project, yes_no, fake_view, started, action
):
    """Its summary counts every row it asked for while it holds none yet:
    there is no side to put them on."""
    result = _start(auth_client, observe_project, [yes_no], sample_size=6)
    task = EvalTask.objects.get(id=result.json()["result"]["task_id"])
    if action:
        stopped = _control(auth_client, observe_project, task, action)
        assert stopped.status_code == status.HTTP_200_OK, stopped.json()
    assert not InstantEvalRow.objects.filter(task_id=task.id).exists()
    for split in (
        {"by": "model", "value": "gpt-4.1"},
        {"by": "window", "at": fake_view.start.isoformat()},
    ):
        s = _split(auth_client, observe_project, task, split)
        assert s["total"] == 6
        _unavailable(s["split"])


@pytest.mark.django_db
def test_a_skipped_answer_stays_skipped_on_its_side_of_the_split(
    auth_client, observe_project, yes_no, answered_run, fake_view
):
    task, ids = answered_run
    skipped = _entry(task, yes_no, ids[1])
    EvalLogger.objects.filter(id=skipped.id).update(
        output_str_list=[], skipped_reason="Nothing to read"
    )
    record_answer(skipped.id)
    at = fake_view.start + timedelta(hours=int(uuid.UUID(ids[1])))
    s = _split(
        auth_client, observe_project, task, {"by": "window", "at": at.isoformat()}
    )
    counts = s["counts"][str(yes_no.id)]
    # The run's own counts keep a skipped answer apart from a failed one.
    assert (counts["__skipped__"], counts["__error__"]) == (1, 1)
    _adds_up(s)
    sides = (s["split"]["with"]["answers"], s["split"]["without"]["answers"])
    assert sum(side[str(yes_no.id)].get("__skipped__", 0) for side in sides) == 1


@pytest.mark.django_db
def test_a_split_is_counted_with_the_summary_it_is_shown_with(
    auth_client, observe_project, yes_no, answered_run, fake_view
):
    """The summary is kept from before an answer changed; asked with a
    split, both are counted again together."""
    task, ids = answered_run
    before = _summary(auth_client, observe_project, task)
    k = int(uuid.UUID(ids[2]))
    changed = _entry(task, yes_no, ids[2])
    EvalLogger.objects.filter(id=changed.id).update(
        output_str_list=["Yes" if k % 2 else "No"]
    )
    record_answer(changed.id)
    at = fake_view.start + timedelta(hours=k)
    s = _split(
        auth_client, observe_project, task, {"by": "window", "at": at.isoformat()}
    )
    _adds_up(s)
    assert s["counts"] != before["counts"]


@pytest.mark.django_db
def test_a_split_of_a_pausing_run_is_counted_again_once_an_answer_lands(
    auth_client, observe_project, yes_no, answered_run, fake_view, monkeypatch
):
    task, ids = answered_run
    # Paused while one answer is being read again.
    reading = _entry(task, yes_no, ids[3])
    EvalLogger.objects.filter(id=reading.id).update(status=EvalEntryStatus.RUNNING)
    forget_answers(task.id, [reading.id])
    EvalTask.objects.filter(id=task.id).update(status=EvalTaskStatus.PAUSED)
    window = {"by": "window", "at": fake_view.start.isoformat()}
    first = _split(auth_client, observe_project, task, window)
    assert first["status"] == "pausing"
    _adds_up(first)
    # A different answer lands after the pause; a moment later the split is
    # asked again.
    landed = "Yes" if int(uuid.UUID(ids[3])) % 2 else "No"
    EvalLogger.objects.filter(id=reading.id).update(
        status=EvalEntryStatus.COMPLETED, output_str_list=[landed]
    )
    record_answer(reading.id)
    monkeypatch.setattr(instant_eval_scale, "_live_summary_age", lambda rows: 0)
    again = _split(auth_client, observe_project, task, window)
    _adds_up(again)
    assert again["status"] == "paused"


@pytest.mark.django_db
def test_one_split_of_a_run_is_counted_at_a_time(
    auth_client, observe_project, answered_run, fake_view, monkeypatch
):
    task, _ = answered_run
    counted = []
    count = summary_service.split_summary

    def counting(view, split, **kw):
        counted.append(split)
        return count(view, split, **kw)

    monkeypatch.setattr(summary_service, "split_summary", counting)
    lock = f"ie-split-lock:{task.id}"
    cache.add(lock, 1, 30)
    try:
        # Another count of this run's splits is running: new cutoffs wait.
        for hours in (1, 2, 3):
            at = fake_view.start + timedelta(hours=hours)
            response = _split_response(
                auth_client,
                observe_project,
                task,
                {"by": "window", "at": at.isoformat()},
            )
            assert response.status_code == 503, response.content
    finally:
        cache.delete(lock)
    assert counted == []


@pytest.fixture
def counted(monkeypatch):
    """Every split counted, in order."""
    out = []
    count = summary_service.split_summary

    def counting(view, split, **kw):
        out.append(split)
        return count(view, split, **kw)

    monkeypatch.setattr(summary_service, "split_summary", counting)
    return out


def _window(fake_view, hours):
    at = fake_view.start + timedelta(hours=hours)
    return {"by": "window", "at": at.isoformat()}


@pytest.mark.django_db
def test_while_a_split_is_counted_the_splits_kept_are_still_shown(
    auth_client, observe_project, answered_run, fake_view, monkeypatch, counted
):
    """Each split is kept with the summary it was counted with, so one asked
    while another is counted shows its last count."""
    task, _ = answered_run
    kept = {
        h: _split(auth_client, observe_project, task, _window(fake_view, h))
        for h in (1, 2)
    }
    # As if the run were live and neither count were fresh any more.
    monkeypatch.setattr(instant_eval_scale, "summary_finished", lambda status: False)
    monkeypatch.setattr(instant_eval_scale, "_live_summary_age", lambda rows: 0)
    lock = f"ie-split-lock:{task.id}"
    cache.add(lock, "another count", 30)
    try:
        for h, s in kept.items():
            again = _split(auth_client, observe_project, task, _window(fake_view, h))
            assert again == s
        refused = _split_response(
            auth_client, observe_project, task, _window(fake_view, 3)
        )
        assert refused.status_code == 503, refused.content
    finally:
        cache.delete(lock)
    assert len(counted) == 2


@pytest.mark.django_db
def test_a_run_counts_a_bounded_number_of_new_splits_a_minute(
    auth_client, observe_project, answered_run, fake_view, monkeypatch, counted
):
    task, _ = answered_run
    monkeypatch.setattr(instant_eval_scale, "SPLIT_COUNTS_PER_MINUTE", 2)
    first = [_window(fake_view, 1), {"by": "model", "value": "gpt-4.1"}]
    for split in first:
        _split(auth_client, observe_project, task, split)
    # Every kind of split draws on the same minute.
    for split in (_window(fake_view, 2), {"by": "model", "value": "gpt-4.1-mini"}):
        response = _split_response(auth_client, observe_project, task, split)
        assert response.status_code == 503, response.content
    # The splits already counted are still shown.
    for split in first:
        _split(auth_client, observe_project, task, split)
    assert len(counted) == 2


@pytest.mark.django_db
def test_a_run_keeps_a_bounded_number_of_splits(
    auth_client, observe_project, answered_run, fake_view, monkeypatch, counted
):
    task, _ = answered_run
    monkeypatch.setattr(instant_eval_scale, "SPLITS_KEPT_MAX", 2)

    def ask(hours):
        _split(auth_client, observe_project, task, _window(fake_view, hours))

    ask(1)
    ask(2)
    assert len(counted) == 2
    # Counting the second split leaves the first kept.
    ask(1)
    ask(2)
    assert len(counted) == 2
    # Past the bound a split is counted but not kept.
    ask(3)
    ask(3)
    assert len(counted) == 4
    run = InstantEvalRun.objects.get(eval_task_id=task.id)
    index = instant_eval_scale._split_index(task, run)
    assert len(cache.get(index)) == 2
    # A split no longer kept frees its place.
    cache.delete(cache.get(index)[0])
    ask(3)
    ask(3)
    assert len(counted) == 5
    assert len(cache.get(index)) == 2


@pytest.mark.django_db
def test_a_prompt_version_split_counts_that_versions_rows(
    auth_client, observe_project, category, versioned_run
):
    task, ids = versioned_run
    s = _split(
        auth_client, observe_project, task, {"by": "prompt_version", "value": NEW}
    )
    _adds_up(s)
    split = s["split"]
    assert split["with"]["n"] == sum(1 for i in ids if _version(i) == NEW)
    # The fake view's rows of the new version all came for an order status.
    assert split["with"]["answers"][str(category.id)] == {
        "Order status": split["with"]["n"]
    }


@pytest.mark.django_db
def test_a_run_with_any_row_read_without_versions_gives_no_prompt_version_split(
    auth_client, observe_project, versioned_run
):
    task, ids = versioned_run
    InstantEvalRow.objects.filter(task_id=task.id, row_id=ids[0]).update(
        prompt_version=None
    )
    split = _split(
        auth_client, observe_project, task, {"by": "prompt_version", "value": NEW}
    )["split"]
    _unavailable(split)


@pytest.mark.django_db
def test_a_prompt_version_split_is_unavailable_while_switched_off(
    auth_client, observe_project, versioned_run, settings
):
    task, _ = versioned_run
    settings.ASK_VERSION_SPLIT = False
    split = _split(
        auth_client, observe_project, task, {"by": "prompt_version", "value": NEW}
    )["split"]
    assert split == {
        "by": "prompt_version",
        "value": NEW,
        "at": None,
        "available": False,
        "with": None,
        "without": None,
    }
    # The model and window splits need no switch.
    model = _split(
        auth_client, observe_project, task, {"by": "model", "value": "gpt-4.1"}
    )
    _adds_up(model)


@pytest.mark.django_db
def test_rows_stored_before_the_switch_give_no_prompt_version_split(
    auth_client, observe_project, answered_run, settings
):
    task, _ = answered_run
    stored = InstantEvalRow.objects.filter(task_id=task.id)
    assert set(stored.values_list("prompt_version", flat=True)) == {None}
    _switch_on(settings)
    split = _split(
        auth_client, observe_project, task, {"by": "prompt_version", "value": NEW}
    )["split"]
    _unavailable(split)


@pytest.mark.django_db
def test_a_user_question_splits_by_model_and_window_but_not_by_version(
    auth_client, observe_project, yes_no_q, category_q, users_run, settings
):
    task, _ = users_run
    _switch_on(settings)
    # Each user sits at their latest session: only one user's starts this late.
    window = _split(
        auth_client,
        observe_project,
        task,
        {"by": "window", "at": (START + timedelta(minutes=100)).isoformat()},
    )
    _adds_up(window)
    assert window["split"]["with"]["n"] == 1
    model = _split(
        auth_client, observe_project, task, {"by": "model", "value": "gpt-4.1"}
    )
    _adds_up(model)
    split = model["split"]
    # Each user counts under their latest session's model: ben's, cy's and
    # fay's latest ran gpt-4.1, the other four users' gpt-4.1-mini.
    on = {"ben", "cy", "fay"}
    assert (split["with"]["n"], split["without"]["n"]) == (3, 4)
    rolled = ((yes_no_q, EXPECTED_YES_NO), (category_q, EXPECTED_CATEGORY))
    for cfg, expected in rolled:
        assert split["with"]["answers"][str(cfg.id)] == dict(
            Counter(label for user, label in expected.items() if user in on)
        )
        assert split["without"]["answers"][str(cfg.id)] == dict(
            Counter(label for user, label in expected.items() if user not in on)
        )
    version = _split(
        auth_client, observe_project, task, {"by": "prompt_version", "value": NEW}
    )["split"]
    _unavailable(version)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "split",
    [
        "{not json",
        "[1, 2]",
        json.dumps({"by": "agent"}),
        json.dumps({"by": "model"}),
        json.dumps({"by": "prompt_version", "value": "  "}),
        json.dumps({"by": "model", "value": "m" * 256}),
        json.dumps({"by": "window"}),
        json.dumps({"by": "window", "at": "yesterday"}),
        json.dumps({"by": "window", "at": "99999999999999999999"}),
    ],
)
def test_a_split_that_cant_be_read_is_a_bad_request(
    auth_client, observe_project, answered_run, split
):
    task, _ = answered_run
    response = auth_client.get(
        SUMMARY,
        {
            "project_id": str(observe_project.id),
            "eval_task_id": str(task.id),
            "split": split,
        },
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


# ─── Who reads it ────────────────────────────────────────────────────────────
def _member_without_a_workspace(organization):
    """A signed-in organization member who belongs to no workspace."""
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": member.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.content
    WorkspaceMembership.no_workspace_objects.filter(user=member).update(is_active=False)
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
    )
    return client


@pytest.mark.django_db
def test_a_member_outside_the_projects_workspace_reads_no_summary_or_split(
    auth_client, observe_project, answered_run, organization, monkeypatch
):
    from accounts.authentication import APIKeyAuthentication

    monkeypatch.setattr("ee.licensing.activation_client._activate", lambda: None)
    task, _ = answered_run
    model = {"by": "model", "value": "gpt-4.1"}
    # Counted and kept for someone who reads the project's workspace.
    _summary(auth_client, observe_project, task)
    _split(auth_client, observe_project, task, model)
    member = _member_without_a_workspace(organization)
    # No workspace resolves for the member's requests, so a member below Admin
    # with no seat is refused before the view runs.
    monkeypatch.setattr(
        APIKeyAuthentication,
        "_get_user_default_workspace",
        lambda self, user, organization, **_: None,
    )
    params = {
        "project_id": str(observe_project.id),
        "eval_task_id": str(task.id),
        "tz": "UTC",
    }
    for extra in ({}, {"split": json.dumps(model)}):
        response = member.get(SUMMARY, {**params, **extra})
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert response.json()["code"] == NO_WORKSPACE_ACCESS_CODE, response.content
        assert str(task.id).encode() not in response.content


def _elsewhere(organization, user):
    """Another workspace of the same organization."""
    return Workspace.no_workspace_objects.create(
        name="Elsewhere",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _member_seated_in(organization, workspace):
    """An organization Member whose only workspace seat is in ``workspace``."""
    member = User.objects.create_user(
        email=f"seated-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Seated member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.MEMBER,
        is_active=True,
        organization_membership=membership,
    )
    return member


@pytest.mark.django_db
def test_only_a_member_seated_in_the_projects_workspace_reads_its_runs(
    user, observe_project, organization
):
    """The summary's own workspace check, on its own: a member seated only in
    another workspace may not read the project's runs; one seated in the
    project's workspace may."""
    from tracer.views.instant_eval_scale import _can_read_workspace

    outside = _member_seated_in(organization, _elsewhere(organization, user))
    inside = _member_seated_in(organization, observe_project.workspace)
    assert _can_read_workspace(outside, observe_project) is False
    assert _can_read_workspace(inside, observe_project) is True


@pytest.mark.django_db
def test_a_member_seated_in_another_workspace_reads_no_summary_or_split(
    auth_client, user, observe_project, answered_run, organization, monkeypatch
):
    """A member of the same organization whose only seat is in another
    workspace gets past sign-in, and the view's own workspace check refuses
    the project's run. The project lookup is made unscoped here, so the
    request reaches that check instead of stopping at the scoped lookup."""
    from tracer.models.project import Project

    monkeypatch.setattr("ee.licensing.activation_client._activate", lambda: None)
    monkeypatch.setattr(
        "tracer.views.instant_eval_scale._project",
        lambda request, project_id: Project.no_workspace_objects.filter(
            id=project_id, organization=organization, deleted=False
        ).first(),
    )
    task, _ = answered_run
    model = {"by": "model", "value": "gpt-4.1"}
    # Counted and kept for someone who reads the project's workspace.
    _summary(auth_client, observe_project, task)
    _split(auth_client, observe_project, task, model)
    elsewhere = _elsewhere(organization, user)
    member = _member_seated_in(organization, elsewhere)
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": member.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.content
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(elsewhere.id),
    )
    params = {
        "project_id": str(observe_project.id),
        "eval_task_id": str(task.id),
        "tz": "UTC",
    }
    for extra in ({}, {"split": json.dumps(model)}):
        response = client.get(SUMMARY, {**params, **extra})
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
        assert str(task.id).encode() not in response.content


# ─── The switch ──────────────────────────────────────────────────────────────
OFF = ("self_hosted_off", "hosted_not_in_group", "hosted_posthog_off", "hosted_raises")
ON = ("self_hosted_on", "hosted_in_group")
ORG = str(uuid.UUID(int=4242))


def _deploy(mode, settings, monkeypatch):
    """Sets the deployment up for ``mode``; returns the flags asked of PostHog."""
    asked: list = []
    hosted = mode.startswith("hosted")
    settings.CLOUD_DEPLOYMENT = "DEV" if hosted else ""
    # A hosted deployment ignores the setting, so it is on where it must not
    # matter.
    settings.ASK_VERSION_SPLIT = mode != "self_hosted_off"
    if mode in ("hosted_in_group", "hosted_not_in_group"):

        def flag(name, distinct_id, groups=None):
            asked.append((name, groups))
            return mode == "hosted_in_group" and groups == {"organization": ORG}

        monkeypatch.setattr(posthog_tracker, "is_feature_enabled", flag)
    elif mode == "self_hosted_off":
        # The flag is on, so off shows a self-hosted install never asks.
        monkeypatch.setattr(
            posthog_tracker, "is_feature_enabled", lambda *_, **__: True
        )
    elif mode == "hosted_posthog_off":
        monkeypatch.setattr(posthog_tracker, "client", None)
    elif mode == "hosted_raises":

        def unreachable(*args, **kwargs):
            asked.append(("raised", None))
            raise RuntimeError("flag service unreachable")

        monkeypatch.setattr(
            posthog_tracker, "client", SimpleNamespace(feature_enabled=unreachable)
        )
    return asked


@pytest.mark.parametrize("mode", OFF)
def test_the_switch_fails_closed(mode, settings, monkeypatch):
    asked = _deploy(mode, settings, monkeypatch)
    assert version_split.enabled_for_id(ORG) is False
    if mode == "hosted_not_in_group":
        assert asked == [("askVersionSplit", {"organization": ORG})]


@pytest.mark.parametrize("mode", ON)
def test_the_switch_is_on_for_the_organization(mode, settings, monkeypatch):
    _deploy(mode, settings, monkeypatch)
    assert version_split.enabled_for_id(ORG) is True


def test_the_switch_is_off_without_an_organization(settings):
    _switch_on(settings)
    assert version_split.enabled_for(None) is False
    assert version_split.enabled_for_id(None) is False


def test_a_failing_flag_lookup_reads_as_off(settings, monkeypatch):
    settings.CLOUD_DEPLOYMENT = "DEV"

    def broken(*args, **kwargs):
        raise RuntimeError("flag service unreachable")

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", broken)
    assert version_split.enabled_for_id(ORG) is False


def test_a_failing_flag_lookup_is_logged_with_its_traceback(settings, monkeypatch):
    settings.CLOUD_DEPLOYMENT = "DEV"

    def broken(*args, **kwargs):
        raise RuntimeError("flag service unreachable")

    monkeypatch.setattr(posthog_tracker, "is_feature_enabled", broken)
    with capture_logs() as logged:
        assert version_split.enabled_for_id(ORG) is False
    [failed] = [
        row for row in logged if row["event"] == "ask_version_split_flag_unavailable"
    ]
    assert failed["log_level"] == "error"
    assert failed["exc_info"]
    assert failed["organization_id"] == ORG
