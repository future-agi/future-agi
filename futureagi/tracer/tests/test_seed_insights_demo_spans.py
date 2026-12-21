"""The demo seed's ClickHouse rows, without a ClickHouse: which units get
spans, what each span holds, how they are published, and how a rerun with
``--reset`` replaces them. ``FakeClickHouse`` keeps what it is sent and
answers the publication's reads as ReplacingMergeTree ``FINAL`` would; the
app's tombstone helper and the Ask sampler are replaced at their seams.
``test_seed_insights_demo_ch25`` runs the same seed on a real ClickHouse."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from tracer.management.commands import _insights_demo_attrs as typed_attrs
from tracer.management.commands import _insights_demo_spans as demo_spans
from tracer.management.commands import seed_insights_demo as seed
from tracer.models.eval_task import EvalTask
from tracer.models.insights import InsightRun
from tracer.models.instant_eval import InstantEvalRow
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project
from tracer.models.topics import Topic, TopicAssignment, TopicConfig, TopicSessionFact
from tracer.services.clickhouse.v2.adapter import CH_INSERT_COLUMNS, adapt
from tracer.services.topics import transcript
from tracer.tests.test_seed_insights_demo import _end
from tracer.views.topics.sessions import EXAMPLE_POOL, pick_examples

pytestmark = pytest.mark.django_db

SCALE = 0.01
SPAN_UNITS = 150
SUPPORT_ATTRS = {
    "channel",
    "plan_tier",
    "country",
    "language",
    "model",
    "prompt_version",
}
# Each table's key, version column and the time its window is read by.
TABLES = {
    "spans": (("trace_id", "id"), "_version", "start_time"),
    "traces": (("id",), "_version", "created_at"),
    "trace_sessions": (("trace_session_id",), "version", "first_seen"),
    "end_users": (("end_user_id",), "version", "first_seen"),
}
SELECTED = re.compile(r"^SELECT (.*?) FROM (\w+) FINAL", re.S)
HOUR = timedelta(hours=1)


def _micros(value: datetime) -> int:
    return round(value.astimezone(UTC).timestamp() * 1_000_000)


class FakeClickHouse:
    """Keeps every row it is sent, by table, and answers the publication's
    reads from the newest live version of each key."""

    def __init__(self):
        self.tables: dict[str, list[dict]] = defaultdict(list)
        self.inserts: list[SimpleNamespace] = []
        self.queries: list[tuple[str, dict]] = []
        self.tombstoned: list[tuple[str, list[str]]] = []
        self.refuse: Exception | None = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass

    def insert(self, table, rows, column_names, **kwargs):
        if self.refuse is not None:
            raise self.refuse
        rows = [dict(zip(column_names, row, strict=True)) for row in rows]
        self.inserts.append(
            SimpleNamespace(
                table=table, rows=rows, columns=list(column_names), kwargs=kwargs
            )
        )
        self.tables[table].extend(rows)

    def live(self, table: str) -> list[dict]:
        keys, version, _ = TABLES[table]
        newest: dict[tuple, dict] = {}
        for row in self.tables[table]:
            key = tuple(str(row[name]) for name in keys)
            if key not in newest or row[version] >= newest[key][version]:
                newest[key] = row
        return [row for row in newest.values() if not row.get("is_deleted")]

    def query(self, sql, parameters=None):
        params = dict(parameters or {})
        self.queries.append((sql, params))
        if sql.startswith("DESCRIBE TABLE spans"):
            names = [*CH_INSERT_COLUMNS, "trace_name", "_version"]
            columns = [{"name": name, "type": "String"} for name in names]
            return SimpleNamespace(named_results=lambda: columns)
        found = SELECTED.match(sql)
        assert found, sql
        selected, table = found.group(1), found.group(2)
        keys, _, since = TABLES[table]
        mine = [
            row
            for row in self.live(table)
            if str(row["project_id"]) == params["project"]
        ]
        if "ids" in params:
            wanted = set(params["ids"])
            columns = [column.strip() for column in selected.split(",")]
            rows = [
                tuple(row[column] for column in columns)
                for row in mine
                if str(row[keys[-1]]) in wanted
            ]
            return SimpleNamespace(result_rows=rows)
        inside = [
            row for row in mine if params["lo"] <= _micros(row[since]) < params["hi"]
        ]
        if table == "spans":
            rows = [
                (
                    row["trace_id"],
                    row["id"],
                    row["observation_type"],
                    row["service_name"],
                    demo_spans._hour(row["start_time"]),
                    row["_version"],
                )
                for row in inside
            ]
        else:
            rows = [(str(row[keys[-1]]),) for row in inside]
        return SimpleNamespace(result_rows=rows)

    def tombstone(self, project_id, trace_ids, live):
        """Stands in for ``collector_tombstones.tombstone_spans``: a newer
        deleted version of every live span of these traces."""
        self.tombstoned.append((project_id, list(trace_ids)))
        wanted = set(trace_ids)
        written = 0
        for row in self.live("spans"):
            if str(row["project_id"]) == project_id and row["trace_id"] in wanted:
                self.tables["spans"].append(
                    {**row, "is_deleted": 1, "_version": row["_version"] + 1}
                )
                written += 1
        return written

    def written(self, table: str) -> list[dict]:
        return [
            row for done in self.inserts if done.table == table for row in done.rows
        ]

    def project_rows(self, table: str, project_id: str) -> list[dict]:
        return [row for row in self.live(table) if row["project_id"] == project_id]


def _hash(row_id: str) -> int:
    return int(hashlib.sha256(row_id.encode()).hexdigest()[:15], 16)


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _jev_allowed():
    """Jev runs on every self-hosted install; the seed's questions are saved
    as one there saves them."""
    with patch("tfc.ee_gates._jev_denied_off_cloud", return_value=False):
        yield


@pytest.fixture
def clickhouse():
    fake = FakeClickHouse()
    with (
        patch("clickhouse_connect.get_client", return_value=fake) as connect,
        patch.object(demo_spans, "_tombstone", side_effect=fake.tombstone),
    ):
        fake.connect = connect
        yield fake


@pytest.fixture
def sampler(clickhouse):
    """The Ask runs' sampler over the fake's spans, in hash order, as the
    session (or trace) list's pick reads it, the facets of what it picked,
    and the hash order of rows handed over by id (a topic's units)."""

    def units(project_id, unit):
        """Each session's (or each trace's) root spans in the project."""
        key = "trace_id" if unit == "traces" else "trace_session_id"
        roots: dict[str, list[dict]] = defaultdict(list)
        for row in clickhouse.live("spans"):
            if (
                str(row["project_id"]) == str(project_id)
                and row[key]
                and not row["parent_span_id"]
            ):
                roots[str(row[key])].append(row)
        return roots

    def pick_rows(project_id, unit, filters, *, n, after, **_):
        ranked = sorted((_hash(uid), uid) for uid in units(project_id, unit))
        if after is not None:
            ranked = [pair for pair in ranked if pair[0] > after]
        return [(uid, h) for h, uid in ranked[:n]]

    def read_facets(project_id, row_type, ids, **_):
        roots = units(project_id, row_type)
        traces = row_type == "traces"
        out = {}
        for uid in ids:
            if uid not in roots:
                continue
            first = min(roots[uid], key=lambda row: row["start_time"])
            out[uid] = {
                "time": first["start_time"],
                "source_created_at": first["created_at"],
                "source_session_ids": [] if traces else [uid],
                "end_user_id": first["end_user_id"],
                "user_label": "",
                "model": first["model"],
                "turns": None if traces else len(roots[uid]),
                "duration_ms": None,
                "error": any(row["status"] == "ERROR" for row in roots[uid]),
                "excerpt": first["input"][:280],
                "trace_id": uid if traces else None,
            }
        return out

    def row_hashes(ids):
        return {str(uid): _hash(str(uid)) for uid in ids if uid}

    with (
        patch(
            "tracer.services.instant_eval_rows.pick_rows", side_effect=pick_rows
        ) as picked,
        patch("tracer.services.instant_eval_rows.read_facets", side_effect=read_facets),
        patch("tracer.services.instant_eval_rows.row_hashes", side_effect=row_hashes),
    ):
        yield picked


def _seed(organization, workspace, **options) -> str:
    out = StringIO()
    options.setdefault("scale", SCALE)
    options.setdefault("end", _end())
    options.setdefault("span_units", SPAN_UNITS)
    # The map's vectors and layout are covered in test_seed_insights_demo.
    options.setdefault("map_units", 0)
    call_command(
        "seed_insights_demo",
        org_id=str(organization.id),
        workspace_id=str(workspace.id),
        stdout=out,
        **options,
    )
    return out.getvalue()


def _project_ids(organization, workspace) -> dict[str, str]:
    return {
        spec.key: str(seed.project_id(organization.id, workspace.id, spec.key))
        for spec in seed.PROJECTS
    }


def _roots(fake: FakeClickHouse, project_id: str) -> list[dict]:
    return [
        row
        for row in fake.live("spans")
        if row["project_id"] == project_id and not row["parent_span_id"]
    ]


# ── The report's text and the turns the spans are built from ───────────────
def _entry(**changes) -> dict:
    entry = {
        "ask": "Where is my order?",
        "reply": "",
        "failed": False,
        "bucket": "resolved",
        "outcome": "resolved",
        "broke_turn": None,
        "pushback": "",
        "answer": "It arrives Thursday.",
        "metrics": {"turns": 3},
    }
    entry.update(changes)
    return entry


def test_the_report_transcript_is_unchanged_by_the_turns_it_now_reads():
    # Written out from the transcript as it was before the turns were
    # factored out of it, byte for byte.
    assert seed._transcript(_entry()) == (
        "[Turn 1] Customer: Where is my order?\n"
        "Agent: Happy to help. Let me look into that.\n\n"
        "[Turn 2] Customer: Thanks.\n"
        "Agent: It arrives Thursday.\n\n"
        "[Turn 3] Customer: That's what I needed, thanks.\n"
        "Agent: Happy to help. Anything else?"
    )
    failed = _entry(
        failed=True,
        bucket="unresolved",
        outcome="unresolved",
        reply="Done, it's refunded.",
        broke_turn=2,
        pushback="It still shows as pending.",
        metrics={"turns": 5},
    )
    assert seed._transcript(failed) == (
        "[Turn 1] Customer: Where is my order?\n"
        "Agent: Happy to help. Let me look into that.\n\n"
        "[Turn 2] Customer: Thanks.\n"
        "Agent: Done, it's refunded.\n\n"
        "[Turn 3] Customer: It still shows as pending.\n"
        "Agent: Done, it's refunded.\n\n"
        "[Turn 4] Customer: That doesn't help.\n"
        "Agent: I understand. Let me check that again.\n\n"
        "[Turn 5] Customer: Forget it, I'll sort it out myself.\n"
        "Agent: Sorry I couldn't help with that."
    )
    assert len(seed._conversation(failed)) == 5


# ── What one session's spans hold ───────────────────────────────────────────
END = datetime(2026, 12, 1, 15, 30, tzinfo=UTC)
RELEASE = seed.SUPPORT.release


def _release_unit() -> tuple[demo_spans.Plan, demo_spans.SpanUnit, dict]:
    project = SimpleNamespace(
        id=uuid.uuid4(), organization_id=uuid.uuid4(), workspace_id=uuid.uuid4()
    )
    started = END - timedelta(hours=3)
    entry = {
        "unit_id": str(uuid.uuid4()),
        "index": 7,
        "user_id": "customer-000042",
        "time": started,
        "last_seen": started + timedelta(minutes=3),
        "topic": "refund-status",
        "topic_name": "Refund status",
        "sub": 0,
        "bucket": "unresolved",
        "outcome": "unresolved",
        "on_release": True,
        "release_failure": True,
        "sentiment": 2,
        "failed": True,
        "attrs": {
            "channel": "web",
            "plan_tier": "plus",
            "country": "US",
            "language": "English",
            "model": "gpt-5.1-mini",
            "prompt_version": "v2.4",
        },
        "metrics": {
            "cost_usd": 0.07123,
            "latency_ms": 2400,
            "tokens": 5321,
            "error_count": 2,
            "traces": 5,
            "turns": 5,
            "duration_ms": 150_000,
        },
        "ask": "Has my refund for RO-57318 been issued?",
        "reply": RELEASE.broke,
        "summary": RELEASE.failure_summary,
        "broke_turn": 2,
        "pushback": RELEASE.pushback,
        "answer": "",
        "error_count": 2,
        "handoff": False,
        "short_key": "tool-failed",
        "no_tool": False,
    }
    unit = demo_spans.SpanUnit(entry, project, seed.SUPPORT)
    plan = demo_spans.Plan(project, seed.SUPPORT, [unit])
    prompt = {"template": uuid.uuid4(), "v2.3": uuid.uuid4(), "v2.4": uuid.uuid4()}
    demo_spans.build(plan, unit, prompt, END)
    return plan, unit, prompt


def test_a_release_failure_session_is_built_from_its_own_reading():
    plan, unit, prompt = _release_unit()
    entry = unit.entry
    roots = [span for span in plan.spans if not span["parent_span_id"]]
    llms = [span for span in plan.spans if span["observation_type"] == "llm"]
    tools = [span for span in plan.spans if span["observation_type"] == "tool"]

    # One trace per turn, in order, each in the unit's session.
    assert len(roots) == entry["metrics"]["turns"] == len(plan.traces)
    assert [root["start_time"] for root in roots] == sorted(
        root["start_time"] for root in roots
    )
    assert {root["trace_session_id"] for root in roots} == {entry["unit_id"]}
    assert [str(session.id) for session in plan.sessions] == [entry["unit_id"]]
    assert roots[0]["input"] == entry["ask"]
    assert roots[entry["broke_turn"] - 1]["output"] == RELEASE.broke
    assert [root["output"] for root in roots] == [
        agent for _, agent in seed._conversation(entry)
    ]

    # The root carries the fact's attributes; the prompt version is a string
    # under the fact's own key (the adapters keep llm.prompt* keys whole in
    # the overflow JSON).
    for root in roots:
        row = adapt(root)
        for key, value in entry["attrs"].items():
            assert row.attrs_string[key] == value
        assert demo_spans.PROMPT_TEMPLATE_VERSION not in row.attrs_string
        extra = json.loads(row.attributes_extra)
        assert extra[demo_spans.PROMPT_TEMPLATE_VERSION] == "v2.4"
        assert row.model == "gpt-5.1-mini" and row.provider == "openai"
        assert row.trace_session_id == entry["unit_id"]
        assert row.end_user_id == str(plan.end_users["customer-000042"].id)
        assert row.service_name == "support-agent"

    # Cost and tokens sit on the LLM spans and add up to the fact's.
    assert len(llms) == len(roots)
    assert {span["prompt_version_id"] for span in llms} == {prompt["v2.4"]}
    assert all(span["span_attributes"]["prompt_version"] == "v2.4" for span in llms)
    assert sum(span["total_tokens"] for span in llms) == entry["metrics"]["tokens"]
    assert sum(span["cost"] for span in llms) == pytest.approx(
        entry["metrics"]["cost_usd"]
    )
    assert all(not root["cost"] and not root["total_tokens"] for root in roots)

    # The fact's errors are turns whose lookup timed out; the turn it broke on
    # called the refund tool, which still says pending.
    failed = [root for root in roots if root["status"] == "ERROR"]
    assert len(failed) == entry["error_count"]
    assert all(root["status_message"] == demo_spans.TIMED_OUT for root in failed)
    broke_trace = roots[entry["broke_turn"] - 1]["trace_id"]
    assert roots[entry["broke_turn"] - 1]["status"] == "OK"
    refund = next(span for span in tools if span["name"] == "refund.create")
    assert refund["trace_id"] == broke_trace
    assert json.loads(refund["output"]) == {"status": "pending_settlement"}
    assert sum(span["status"] == "ERROR" for span in tools) == entry["error_count"]

    for span in plan.spans:
        assert span["start_time"] < END
        assert span["created_at"] == span["updated_at"] == span["start_time"]
        assert len(span["id"]) == 16
    for trace in plan.traces:
        assert trace.metadata["seeded_by"] == seed.SEED_MARK


def test_span_ids_are_the_same_for_the_same_unit():
    first, _, _ = _release_unit()
    project = first.project
    unit = first.units[0]
    again = demo_spans.Plan(project, seed.SUPPORT, [unit])
    demo_spans.build(again, unit, {"v2.4": None}, END)
    assert [span["id"] for span in again.spans] == [span["id"] for span in first.spans]
    assert [demo_spans.span_key(span) for span in again.spans] == [
        demo_spans.span_key(span) for span in first.spans
    ]


def test_a_session_cut_short_at_the_end_is_never_shorter_than_its_turns():
    # A session that began a moment before --end: every turn is cut short
    # there, and each span says the time it had.
    plan, unit, _ = _release_unit()
    entry = {
        **unit.entry,
        "time": END - timedelta(seconds=2),
        "last_seen": END,
    }
    late = demo_spans.SpanUnit(entry, plan.project, seed.SUPPORT)
    cut = demo_spans.Plan(plan.project, seed.SUPPORT, [late])
    demo_spans.build(cut, late, {}, END)
    roots = [span for span in cut.spans if not span["parent_span_id"]]
    first = min(span["start_time"] for span in cut.spans)
    last = max(span["end_time"] for span in cut.spans)
    session_ms = (last - first).total_seconds() * 1000
    for span in cut.spans:
        took = (span["end_time"] - span["start_time"]).total_seconds() * 1000
        assert span["latency_ms"] <= round(took) + 1
        assert span["end_time"] <= END
    for root in roots:
        assert root["latency_ms"] <= session_ms + 1


# ── Every unit ──────────────────────────────────────────────────────────────
INSERT_INTO = re.compile(r"^INSERT INTO (\w+) ")
BUCKETS_OF_TIME = re.compile(
    r"^SELECT toUnixTimestamp\(toStartOfTenMinutes\((\w+)\)\) AS bucket, "
    r"count\(\) FROM (\w+) "
)


class EveryClickHouse(FakeClickHouse):
    """The fake, answering what writing every unit asks of it too: how many
    spans of a project are live, and its burials (INSERT ... SELECT), done
    as ClickHouse would do them. Its ``remover`` is the retention remover's
    client over the same tables."""

    def __init__(self):
        super().__init__()
        self.commands: list[tuple[str, dict]] = []
        self.remover = FakeRemover(self)

    def _mine(self, table: str, project: str, live: bool = True) -> list[dict]:
        rows = self.live(table) if live else self.tables[table]
        return [row for row in rows if str(row["project_id"]) == project]

    def query(self, sql, parameters=None):
        params = dict(parameters or {})
        if sql.startswith("SELECT count() FROM spans WHERE"):
            self.queries.append((sql, params))
            return SimpleNamespace(
                result_rows=[(len(self._mine("spans", params["project"])),)]
            )
        found = BUCKETS_OF_TIME.match(sql)
        if found:
            self.queries.append((sql, params))
            column, table = found.group(1), found.group(2)
            buckets: dict[int, int] = defaultdict(int)
            for row in self._mine(table, params["project"], live=False):
                if row.get("is_deleted"):
                    continue
                at = row[column].astimezone(UTC)
                start = at.replace(minute=at.minute - at.minute % 10, second=0)
                buckets[int(start.replace(microsecond=0).timestamp())] += 1
            return SimpleNamespace(result_rows=sorted(buckets.items()))
        return super().query(sql, parameters)

    def command(self, sql, parameters=None, settings=None):
        params = dict(parameters or {})
        self.commands.append((sql, params))
        table = INSERT_INTO.match(sql).group(1)
        _, version, since = TABLES[table]
        for row in self._mine(table, params["project"]):
            if not params["lo"] <= _micros(row[since]) < params["hi"]:
                continue
            newer = (
                row[version] + 1
                if version == "_version"
                else row[version] + timedelta(microseconds=1)
            )
            self.tables[table].append({**row, "is_deleted": 1, version: newer})


# The partition a row of each table the retention remover covers sits in, by
# that table's own partition key (a day of spans, a month of the rest).
PARTITION_BY = {
    "spans": ("start_time", "%Y%m%d"),
    "traces": ("created_at", "%Y%m"),
}
PARTITIONS_OF = re.compile(r"^SELECT DISTINCT _partition_id FROM (\w+) WHERE ")
REMOVAL = re.compile(r"^ALTER TABLE (\w+) DELETE IN PARTITION ID %\(pid\)s WHERE ")


def _partition(table: str, row: dict) -> str:
    column, shape = PARTITION_BY[table]
    return row[column].astimezone(UTC).strftime(shape)


class FakeRemover:
    """The native client the retention remover is handed
    (``demo_spans._remover``), over a fake's tables. It answers which tables
    there are, the partitions holding a project's rows and their sizes, and
    the remover's own guards (``retention.execute``), and its removal takes
    the project's rows of one partition out of the fake. ``pending`` makes
    the guard see another mutation of the table still running."""

    def __init__(self, fake: FakeClickHouse, present=None):
        self.fake = fake
        self.present = set(present or (*TABLES, *demo_spans.ROLLUPS))
        self.statements: list[tuple[str, dict]] = []
        self.pending = False
        self.closed = 0

    def disconnect(self):
        self.closed += 1

    def _rows(self, table: str, projects) -> list[dict]:
        wanted = {str(project) for project in projects}
        return [
            row
            for row in self.fake.tables.get(table, [])
            if str(row["project_id"]) in wanted
        ]

    def execute(self, sql, params=None, settings=None):
        params = dict(params or {})
        self.statements.append((sql, params))
        if sql.startswith("SELECT name FROM system.tables"):
            return [(name,) for name in params["names"] if name in self.present]
        found = PARTITIONS_OF.match(sql)
        if found:
            table = found.group(1)
            rows = self._rows(table, params["projects"])
            return [(part,) for part in sorted({_partition(table, r) for r in rows})]
        if sql.startswith("SELECT partition_id, sum(bytes_on_disk)"):
            table = params["table"]
            rows = self.fake.tables.get(table, [])
            return [(part, 1_000) for part in {_partition(table, r) for r in rows}]
        if sql == "SELECT currentDatabase()":
            return [("default",)]
        if sql.startswith("SELECT engine FROM system.tables"):
            return [("ReplacingMergeTree",)]
        if "FROM system.mutations" in sql:
            return [(1, 0)] if self.pending else [(0, 0)]
        if sql.startswith("SELECT DISTINCT disk_name FROM system.parts"):
            return [("default",)]
        if sql.startswith("SELECT min(free_space)"):
            return [(10**12,)]
        found = REMOVAL.match(sql)
        assert found, sql
        table = found.group(1)
        assert sql.endswith("WHERE " + demo_spans.PROJECT_PREDICATE), sql
        gone = {id(row) for row in self._rows(table, params["projects"])}
        self.fake.tables[table] = [
            row
            for row in self.fake.tables[table]
            if id(row) not in gone or _partition(table, row) != params["pid"]
        ]
        return []

    def removals(self, project_id: str) -> list[tuple[str, str]]:
        """``[(table, partition)]`` each removal of the project took out."""
        return [
            (REMOVAL.match(sql).group(1), params["pid"])
            for sql, params in self.statements
            if REMOVAL.match(sql) and params["projects"] == (project_id,)
        ]


@pytest.fixture
def every_clickhouse():
    fake = EveryClickHouse()
    with (
        patch("clickhouse_connect.get_client", return_value=fake),
        patch.object(demo_spans, "_remover", return_value=fake.remover),
        patch.object(demo_spans, "REMOVE_POLL", 0.0),
        patch.object(demo_spans, "_tombstone", side_effect=fake.tombstone),
        # The Ask runs read a 7-day view the fake's sampler does not narrow;
        # they have their own tests.
        patch(
            "tracer.management.commands._insights_demo_ask.seed_asks",
            return_value=[],
        ),
    ):
        yield fake


def _live_ids(fake: EveryClickHouse, table: str, project_id: str) -> set[str]:
    keys, _, _ = TABLES[table]
    return {str(row[keys[-1]]) for row in fake.project_rows(table, project_id)}


def test_every_unit_gets_its_rows(organization, workspace, every_clickhouse):
    end = _end()
    out = _seed(organization, workspace, end=end, every_unit=True)
    ids = _project_ids(organization, workspace)
    facts = TopicSessionFact._base_manager.filter(project_id=ids["support"])
    units = set(facts.values_list("unit_id", flat=True))
    # Each support unit of both weeks is a session with its traces.
    assert _live_ids(every_clickhouse, "trace_sessions", ids["support"]) == units
    roots = _roots(every_clickhouse, ids["support"])
    assert {root["trace_session_id"] for root in roots} == units
    week = seed.Timeline(end).day_start(seed.WEEK)
    assert min(root["start_time"] for root in roots) < week
    # Each coding unit is a trace.
    coding = set(
        TopicSessionFact._base_manager.filter(project_id=ids["coding"]).values_list(
            "unit_id", flat=True
        )
    )
    assert _live_ids(every_clickhouse, "traces", ids["coding"]) == coding
    assert "support-agent: ClickHouse got" in out
    assert "fi-observed-catalog-backfill --source spans" in out
    # Recorded as the one run whose rows are live, all of them.
    support = Project._base_manager.get(pk=ids["support"])
    assert support.metadata[demo_spans.RUNS_KEY] == [end.isoformat()]
    assert support.metadata[demo_spans.EVERY_KEY] is True
    # The evals' results land on a share of the units of both weeks, so an
    # eval's chart and its explanation read every day.
    logged = EvalLogger._base_manager.filter(
        custom_eval_config__project_id=ids["support"], deleted=False
    )
    this_week = facts.filter(started_at__gte=week).count()
    assert 0 < logged.values("trace_id").distinct().count() < this_week
    assert logged.filter(created_at__lt=week).exists()
    assert logged.filter(created_at__gte=week).exists()


def test_every_unit_is_the_default(organization, workspace, every_clickhouse):
    """With no --span-units the seed writes every unit; asking for a number
    of the newest units is what writes fewer."""
    end = _end()
    _seed(organization, workspace, end=end, span_units=None)
    ids = _project_ids(organization, workspace)
    units = set(
        TopicSessionFact._base_manager.filter(project_id=ids["support"]).values_list(
            "unit_id", flat=True
        )
    )
    assert _live_ids(every_clickhouse, "trace_sessions", ids["support"]) == units
    support = Project._base_manager.get(pk=ids["support"])
    assert support.metadata[demo_spans.EVERY_KEY] is True


def _bury_client(project: str, live_spans: int):
    """A client for ``bury_project`` alone: it counts ``live_spans`` live
    spans, one ten-minute bucket of rows in every table, and keeps the
    statements it is sent."""
    commands: list[tuple[str, dict]] = []

    def query(sql, parameters=None):
        assert dict(parameters or {})["project"] == project
        if sql.startswith("SELECT count() FROM spans"):
            return SimpleNamespace(result_rows=[(live_spans,)])
        assert BUCKETS_OF_TIME.match(sql), sql
        bucket = int(_end().timestamp()) // 600 * 600
        return SimpleNamespace(result_rows=[(bucket, 3)])

    def command(sql, parameters=None, settings=None):
        commands.append((sql, dict(parameters or {})))

    return SimpleNamespace(query=query, command=command, commands=commands)


def test_a_roomy_server_removes_an_earlier_runs_spans_outright():
    """A buried span keeps its tombstone for good, so on a roomy server an
    earlier run's spans are removed instead, with its traces and its rows of
    the rollups, through the retention remover; its sessions and end users
    are buried. A small server buries the spans too."""
    project = str(uuid.uuid4())
    roomy = dataclasses.replace(demo_spans.SMALL_BUDGET, purge=True)
    for budget, spans_buried in ((roomy, False), (demo_spans.SMALL_BUDGET, True)):
        client = _bury_client(project, 42)
        with patch.object(demo_spans, "remove_project_rows") as removed:
            assert demo_spans.bury_project(client, project, budget) == 42
        buried = [INSERT_INTO.match(sql).group(1) for sql, _ in client.commands]
        expected = ["trace_sessions", "end_users"]
        assert buried == (["spans", *expected] if spans_buried else expected)
        assert all(params["project"] == project for _, params in client.commands)
        outright = () if spans_buried else ("spans",)
        removed.assert_called_once_with(project, (*outright, *demo_spans.REMOVED))
    assert demo_spans.REMOVED == ("traces", *demo_spans.ROLLUPS)


def _remover_fake(project: str, other: str) -> EveryClickHouse:
    """A fake holding spans of ``project`` over two days and its traces in
    one month, and the same of ``other``."""
    fake = EveryClickHouse()
    day = _end().astimezone(UTC).replace(hour=12)
    for owner in (project, other):
        for at in (day - timedelta(days=1), day):
            fake.tables["spans"].append(
                {"project_id": owner, "start_time": at, "is_deleted": 0}
            )
            fake.tables["traces"].append(
                {"project_id": owner, "created_at": day, "is_deleted": 0}
            )
    return fake


def test_rows_are_removed_by_the_retention_remover_alone():
    """Each partition holding the project's rows gets one removal from the
    app's own retention remover (``retention.execute``), scoped to the
    project and passed its guards; a table the stack lacks is skipped, and
    no other project's row goes."""
    from tracer.services.clickhouse.v2 import retention

    project, other = str(uuid.uuid4()), str(uuid.uuid4())
    fake = _remover_fake(project, other)
    present = {"spans", "traces", "spans_hourly_rollup"}
    remover = FakeRemover(fake, present=present)
    with (
        patch.object(demo_spans, "_remover", return_value=remover),
        patch.object(demo_spans, "REMOVE_POLL", 0.0),
        patch.object(retention, "execute", wraps=retention.execute) as execute,
    ):
        done = demo_spans.remove_project_rows(project, ("spans", *demo_spans.REMOVED))
    day = _end().astimezone(UTC).replace(hour=12)
    before = day - timedelta(days=1)
    assert remover.removals(project) == [
        ("spans", before.strftime("%Y%m%d")),
        ("spans", day.strftime("%Y%m%d")),
        ("traces", day.strftime("%Y%m")),
    ]
    assert done == 3
    for call in execute.call_args_list:
        action = call.args[1]
        assert action.table is retention.TABLES_BY_NAME[action.table.name]
        assert action.kind == "delete"
        assert action.predicate == demo_spans.PROJECT_PREDICATE
        assert dict(action.params) == {"projects": (project,)}
        assert call.kwargs["poll_seconds"] == 0.0
        assert call.kwargs["timeout_seconds"] == demo_spans.REMOVE_WAIT
    for table in ("spans", "traces"):
        owners = {str(row["project_id"]) for row in fake.tables[table]}
        assert owners == {other}
    # The rollup the stack lacks was never read; the one it has held none
    # of the project's rows, so nothing was removed from it.
    read = [sql for sql, _ in remover.statements if PARTITIONS_OF.match(sql)]
    assert [PARTITIONS_OF.match(sql).group(1) for sql in read] == [
        "spans",
        "traces",
        "spans_hourly_rollup",
    ]
    assert remover.closed == 1


def test_a_refused_removal_is_refused_and_removes_nothing():
    """While another mutation of the table runs, the remover's guard refuses
    and nothing is removed; the client is still closed."""
    from tracer.services.clickhouse.v2 import retention

    project, other = str(uuid.uuid4()), str(uuid.uuid4())
    fake = _remover_fake(project, other)
    remover = FakeRemover(fake)
    remover.pending = True
    with (
        patch.object(demo_spans, "_remover", return_value=remover),
        pytest.raises(retention.RetentionRefused, match="pending mutation"),
    ):
        demo_spans.remove_project_rows(project, demo_spans.REMOVED)
    assert not remover.removals(project)
    assert len(fake.tables["traces"]) == 4
    assert remover.closed == 1


def test_a_refused_removal_keeps_the_topics_rows_and_says_how_to_finish(
    organization, workspace, every_clickhouse
):
    end = _end()
    _seed(organization, workspace, end=end, every_unit=True)
    ids = _project_ids(organization, workspace)
    every_clickhouse.remover.pending = True
    later = end + timedelta(minutes=5)
    with pytest.raises(CommandError, match="Topics rows are saved"):
        _seed(organization, workspace, end=later, reset=True, every_unit=True)
    facts = TopicSessionFact._base_manager.filter(project_id=ids["support"])
    assert facts.exists()
    assert not every_clickhouse.remover.removals(ids["support"])


def test_the_budget_follows_the_servers_memory():
    """A ClickHouse allowed 8 GiB or more takes larger, unpaused statements,
    each capped at an eighth of its memory (4 GiB at most); a smaller one,
    or one whose limit can't be read, keeps the small paused ones."""

    def client(value=None, fails=False):
        def query(sql, parameters=None):
            assert sql == demo_spans.SERVER_MEMORY
            if fails:
                raise RuntimeError("no settings")
            return SimpleNamespace(result_rows=[(value,)])

        return SimpleNamespace(query=query)

    roomy = demo_spans.budget_for(client(30 * 2**30))
    assert (roomy.insert, roomy.bury, roomy.pause) == (
        demo_spans.ROOMY_INSERT,
        demo_spans.ROOMY_BURY,
        0.0,
    )
    assert roomy.memory == 30 * 2**30 // demo_spans.STATEMENT_SHARE
    # Several processes build and write at once, and an earlier run's rows
    # are removed outright; a small server gets one process and burials.
    assert 1 <= roomy.workers <= demo_spans.ROOMY_WORKERS
    assert roomy.purge and not demo_spans.SMALL_BUDGET.purge
    assert demo_spans.SMALL_BUDGET.workers == 1
    huge = demo_spans.budget_for(client(200 * 2**30))
    assert huge.memory == demo_spans.STATEMENT_MEMORY
    for small in (client(3 * 2**30), client(0), client(fails=True)):
        assert demo_spans.budget_for(small) == demo_spans.SMALL_BUDGET


def test_a_rerun_buries_the_whole_earlier_run_in_clickhouse(
    organization, workspace, every_clickhouse
):
    end = _end()
    _seed(organization, workspace, end=end, every_unit=True)
    ids = _project_ids(organization, workspace)
    before = _live_ids(every_clickhouse, "trace_sessions", ids["support"])
    later = end + timedelta(minutes=5)
    _seed(organization, workspace, end=later, reset=True, every_unit=True)
    after = _live_ids(every_clickhouse, "trace_sessions", ids["support"])
    units = set(
        TopicSessionFact._base_manager.filter(project_id=ids["support"]).values_list(
            "unit_id", flat=True
        )
    )
    assert after == units
    assert not before & after
    # INSERT ... SELECTs, each scoped to the project and a slice of its time;
    # the first run found nothing to bury.
    support = [
        sql
        for sql, params in every_clickhouse.commands
        if params["project"] == ids["support"]
    ]
    inserts = [INSERT_INTO.match(sql) for sql in support]
    buried = {found.group(1) for found in inserts if found}
    assert buried == {"spans", "trace_sessions", "end_users"}
    for sql, params in every_clickhouse.commands:
        assert "WHERE project_id = {project:UUID}" in sql
        if sql.startswith("INSERT INTO"):
            assert params["lo"] < params["hi"]
    # The project's rows of the spans' rollups go too, so a buried run's
    # spans are no longer counted there: each run looked for them, through
    # the retention remover (the fake keeps no rollup rows).
    remover = every_clickhouse.remover
    looked = [
        PARTITIONS_OF.match(sql).group(1)
        for sql, params in remover.statements
        if PARTITIONS_OF.match(sql) and params["projects"] == (ids["support"],)
    ]
    assert looked == [*demo_spans.REMOVED, *demo_spans.REMOVED]
    # The earlier run's traces are gone, not buried: the trace dictionary
    # would hold buried ones in memory for good. The first run found none.
    removals = remover.removals(ids["support"])
    assert removals and {table for table, _ in removals} == {"traces"}
    traces = [
        row
        for row in every_clickhouse.tables["traces"]
        if str(row["project_id"]) == ids["support"]
    ]
    assert traces and not any(row.get("is_deleted") for row in traces)
    assert {str(row["session_id"]) for row in traces} == units


def test_every_unit_is_written_once_a_run(organization, workspace, every_clickhouse):
    end = _end()
    _seed(organization, workspace, end=end, every_unit=True)
    ids = _project_ids(organization, workspace)
    facts = TopicSessionFact._base_manager.filter(project_id=ids["support"])
    kept = set(facts.values_list("unit_id", flat=True))
    with pytest.raises(CommandError, match="once a --end"):
        _seed(organization, workspace, end=end, reset=True, every_unit=True)
    # Refused before anything changed: the run before stands.
    assert set(facts.values_list("unit_id", flat=True)) == kept
    assert _live_ids(every_clickhouse, "trace_sessions", ids["support"]) == kept


def test_a_newest_run_after_every_unit_buries_them_first(
    organization, workspace, every_clickhouse
):
    end = _end()
    _seed(organization, workspace, end=end, every_unit=True)
    ids = _project_ids(organization, workspace)
    later = end + timedelta(minutes=5)
    _seed(organization, workspace, end=later, reset=True)
    live = _live_ids(every_clickhouse, "trace_sessions", ids["support"])
    facts = TopicSessionFact._base_manager.filter(project_id=ids["support"])
    # Only this run's newest units, none of the run before.
    assert live <= set(facts.values_list("unit_id", flat=True))
    assert len(live) < facts.count()
    support = Project._base_manager.get(pk=ids["support"])
    assert demo_spans.EVERY_KEY not in support.metadata


def test_a_reviewer_scores_a_share_of_the_sessions(
    organization, workspace, clickhouse, sampler
):
    from model_hub.models.develop_annotations import AnnotationsLabels
    from model_hub.models.score import Score

    end = _end()
    out = _seed(organization, workspace, end=end)
    ids = _project_ids(organization, workspace)
    labels = AnnotationsLabels._base_manager.filter(project_id=ids["support"])
    assert {label.name: label.type for label in labels} == {
        "Resolution quality": "categorical",
        "Helpful": "thumbs_up_down",
        "Rating": "star",
    }
    # Each score sits on its session's last trace, and follows how it ended.
    sessions = {
        row["trace_id"]: row["trace_session_id"]
        for row in _roots(clickhouse, ids["support"])
    }
    facts = {
        fact.unit_id: fact
        for fact in TopicSessionFact._base_manager.filter(project_id=ids["support"])
    }
    quality = Score._base_manager.filter(
        tracer_project_id=ids["support"], label__name="Resolution quality"
    )
    assert quality.exists()
    for score in quality:
        fact = facts[sessions[str(score.trace_id)]]
        resolved = fact.outcome == "resolved"
        assert (score.value["selected"] == ["Resolved"]) == resolved
    assert "annotation labels, scored on" in out
    # A reset takes the labels and their scores out before writing them again.
    _seed(organization, workspace, end=end + timedelta(minutes=5), reset=True)
    assert labels.count() == 3


def test_no_tool_units_carry_the_flag(organization, workspace):
    _seed(organization, workspace, span_units=0)
    ids = _project_ids(organization, workspace)
    short = Topic._base_manager.get(
        project_id=ids["support"], lens="short", name="Can't do this (no tool)"
    )
    flagged = TopicAssignment._base_manager.filter(topic=short).values_list(
        "fact__no_tool", flat=True
    )
    assert flagged and all(flagged)


# ── Which units get spans ───────────────────────────────────────────────────
def test_quotas_add_up_and_every_topic_gets_its_floor():
    volumes = seed.daily_volumes(seed.SUPPORT, 1.0)
    week = {key: sum(days[seed.WEEK :]) for key, days in volumes.items()}
    found = demo_spans.quotas(seed.SUPPORT, volumes, 2000)
    assert sum(found.values()) == 2000
    assert set(found) == {topic.key for topic in seed.SUPPORT.want}
    for key, quota in found.items():
        assert min(demo_spans.FLOOR, week[key]) <= quota <= week[key]
    # Larger topics get more.
    assert found["track-order"] > found["gift-cards"]

    small = seed.daily_volumes(seed.SUPPORT, SCALE)
    small_week = {key: sum(days[seed.WEEK :]) for key, days in small.items()}
    few = demo_spans.quotas(seed.SUPPORT, small, SPAN_UNITS)
    assert sum(few.values()) == SPAN_UNITS
    assert all(few[key] <= small_week[key] for key in few)
    # More than the week holds is the whole week.
    everything = demo_spans.quotas(seed.SUPPORT, small, 10**6)
    assert everything == small_week


def test_the_picker_keeps_each_topics_newest_units():
    picker = demo_spans.Picker({"a": 2, "b": 1})
    base = datetime(2026, 12, 1, tzinfo=UTC)
    offered = [("a", 1), ("a", 5), ("a", 3), ("b", 2), ("b", 4), ("c", 9)]
    entries = [
        {"unit_id": f"u{i}", "index": i, "topic": topic, "time": base + hours * HOUR}
        for i, (topic, hours) in enumerate(offered)
    ]
    for entry in entries:
        picker.offer(entry)
    kept = [entry["unit_id"] for entry in picker.chosen()]
    assert kept == ["u2", "u4", "u1"]
    # Cited units are added once, in time order.
    cited = picker.chosen([entries[0], entries[1]])
    assert [entry["unit_id"] for entry in cited] == ["u0", "u2", "u4", "u1"]


def test_the_picker_adds_the_cards_the_topic_page_picks():
    # A pool of three, as the topic page reads its newest EXAMPLE_POOL.
    picker = demo_spans.Picker({"a": 1}, pool=3)
    base = datetime(2026, 12, 1, tzinfo=UTC)
    readings = [
        ("unresolved", 2, {"channel": "web"}),
        ("resolved", None, {"channel": "web"}),
        ("escalated", 2, {"prompt_version": "v2.4"}),
        ("resolved", None, {"channel": "iOS"}),
        ("unresolved", 3, {"prompt_version": "v2.4"}),
    ]
    entries = [
        {
            "unit_id": f"u{i}",
            "index": i,
            "topic": "a",
            "time": base + i * HOUR,
            "outcome": outcome,
            "broke_turn": broke,
            "attrs": attrs,
        }
        for i, (outcome, broke, attrs) in enumerate(readings)
    ]
    for entry in entries:
        picker.offer(entry)
    # The newest failing unit that broke at a known turn, a failing one
    # unlike it, then the newest resolved one, all from the newest three:
    # the older failing u0 is never a card.
    examples = picker.examples()
    assert [entry["unit_id"] for entry in examples] == ["u4", "u2", "u3"]
    assert [entry["unit_id"] for entry in picker.chosen()] == ["u4"]
    chosen = picker.chosen(examples)
    assert [entry["unit_id"] for entry in chosen] == ["u2", "u3", "u4"]
    # The rule is the topic page's own, over the same pool.
    newest = picker.newest("a", 3)
    assert [entry["unit_id"] for entry in newest] == ["u4", "u3", "u2"]
    picked = pick_examples([demo_spans._Card(entry) for entry in newest])
    assert [card.entry for card in picked] == examples


def test_no_spans_for_voice_and_none_at_zero():
    project = SimpleNamespace(id=uuid.uuid4())
    line = seed.Timeline(END)
    voice = seed.ProjectSeed(
        seed.VOICE, project, line, scale=SCALE, batch=seed.DEFAULT_BATCH, user=None
    )
    support = seed.ProjectSeed(
        seed.SUPPORT, project, line, scale=SCALE, batch=seed.DEFAULT_BATCH, user=None
    )
    coding = seed.ProjectSeed(
        seed.CODING, project, line, scale=SCALE, batch=seed.DEFAULT_BATCH, user=None
    )
    assert demo_spans.picker_for(voice, 2000) is None
    assert demo_spans.picker_for(support, 0) is None
    support_quotas = demo_spans.picker_for(support, 2000).quotas
    coding_quotas = demo_spans.picker_for(coding, 2000).quotas
    assert sum(support_quotas.values()) == min(2000, support.week_total)
    assert sum(coding_quotas.values()) == min(500, coding.week_total)


def test_spans_change_no_fact_and_cite_what_the_report_cites(
    organization, workspace, clickhouse, sampler
):
    end = _end()
    _seed(organization, workspace, end=end, span_units=0)
    ids = _project_ids(organization, workspace)
    facts = TopicSessionFact._base_manager.filter(project_id__in=list(ids.values()))

    def snapshot():
        return {
            str(fact.pk): (
                fact.unit_id,
                fact.started_at,
                fact.outcome,
                fact.attrs,
                fact.metrics,
                fact.quotes,
                fact.broke_turn,
                fact.signals,
            )
            for fact in facts.order_by("pk")
        }

    before = snapshot()
    assert not clickhouse.inserts
    _seed(organization, workspace, end=end, reset=True)
    assert snapshot() == before

    support = ids["support"]
    spanned = {row["trace_session_id"] for row in _roots(clickhouse, support)}
    facts_spanned = facts.filter(project_id=support, unit_id__in=spanned)
    assert facts_spanned.count() == len(spanned)
    # Every topic with units this week has its cards open real conversations
    # (at this scale "Other" can have none left over).
    volumes = seed.daily_volumes(seed.SUPPORT, SCALE)
    with_units = {
        topic.name
        for topic in seed.SUPPORT.want
        if sum(volumes[topic.key][seed.WEEK :])
    }
    assert len(with_units) >= len(seed.SUPPORT.want) - 1
    assert {_label(fact) for fact in facts_spanned} == with_units
    # The root causes' evidence and the report's picks are among them.
    causes = Topic._base_manager.filter(project_id=support, root_cause__has_key="text")
    assert causes.exists()
    for topic in causes:
        assert topic.root_cause["evidence"]
        for evidence in topic.root_cause["evidence"]:
            assert evidence["unit_id"] in spanned
    run = InsightRun._base_manager.get(pk=seed.report_run_id(support))
    for highlight in run.result["summary"]["highlights"]:
        assert highlight["unit_id"] in spanned


def _label(fact) -> str:
    return fact.lens_readings["want"]["label"]


def test_every_topics_example_cards_open_units_with_spans(
    organization, workspace, clickhouse, sampler
):
    end = _end()
    _seed(organization, workspace, end=end)
    ids = _project_ids(organization, workspace)
    for spec, column in (
        (seed.SUPPORT, "trace_session_id"),
        (seed.CODING, "trace_id"),
    ):
        project_id = ids[spec.key]
        spanned = {row[column] for row in _roots(clickhouse, project_id)}
        volumes = seed.daily_volumes(spec, SCALE)
        checked = 0
        for topic in spec.want:
            # The cards' pool as the topic page reads it: the topic's newest
            # units this week, newest first.
            rows = TopicAssignment._base_manager.filter(
                project_id=project_id,
                lens="want",
                topic_id=seed.seed_id(project_id, "topic", "want", topic.key),
                started_at__gte=end - timedelta(days=7),
            ).select_related("fact")
            pool = rows.order_by("-started_at", "-id")[:EXAMPLE_POOL]
            picks = pick_examples([row.fact for row in pool])
            # Every topic with units this week has cards.
            assert bool(picks) == bool(sum(volumes[topic.key][seed.WEEK :]))
            assert {fact.unit_id for fact in picks} <= spanned, topic.key
            checked += len(picks)
        assert checked


# ── Publication ─────────────────────────────────────────────────────────────
def test_publication_writes_matching_rows_as_the_onboarding_publisher_does(
    organization, workspace, clickhouse, sampler
):
    out = _seed(organization, workspace)
    ids = _project_ids(organization, workspace)
    assert {done.table for done in clickhouse.inserts} >= {
        "traces",
        "trace_sessions",
        "end_users",
        "spans",
    }
    spans = clickhouse.written("spans")
    traces = {row["id"] for row in clickhouse.written("traces")}
    sessions = {row["trace_session_id"] for row in clickhouse.written("trace_sessions")}
    users = {row["end_user_id"] for row in clickhouse.written("end_users")}
    assert {row["trace_id"] for row in spans} == traces
    assert {row["end_user_id"] for row in spans} == users
    assert {
        row["trace_session_id"] for row in spans if row["project_id"] == ids["support"]
    } == sessions
    # Coding runs are traces: no session.
    assert not any(
        row["trace_session_id"] for row in spans if row["project_id"] == ids["coding"]
    )
    # Every span names its trace, as the onboarding publisher sends it.
    names = {row["trace_id"]: row["trace_name"] for row in spans}
    assert set(names.values()) == {"support_agent", "coding_agent"}
    for done in clickhouse.inserts:
        if done.table == "spans":
            assert done.kwargs["settings"] == {
                "insert_allow_materialized_columns": 1,
                "async_insert": 0,
            }
            assert not {"environment", "release"} & set(done.columns)
            assert len(done.kwargs["column_type_names"]) == len(done.columns)
            assert len(done.rows) <= demo_spans.INSERT_BATCH
        else:
            assert done.kwargs["settings"] == {"async_insert": 0}
    # Every span starts before --end, so the Topics sweep never reads one.
    end = _end()
    assert all(row["start_time"] < end for row in spans)
    assert "ClickHouse got" in out
    assert out.count("fi-observed-catalog-backfill --source spans") == 2
    assert f"--project {ids['support']}" in out
    assert "Jev key" in out


def test_support_roots_carry_the_fact_attributes_and_chip_labels(
    organization, workspace, clickhouse, sampler
):
    _seed(organization, workspace)
    support = _project_ids(organization, workspace)["support"]
    facts = {
        fact.unit_id: fact
        for fact in TopicSessionFact._base_manager.filter(project_id=support)
    }
    roots = _roots(clickhouse, support)
    assert roots
    typed_keys = set(typed_attrs.FACT_KEYS)
    for root in roots:
        fact = facts[root["trace_session_id"]]
        # The seed's own strings, then the typed attributes (coupon_code on
        # some units only), each in the span's map of its type.
        assert SUPPORT_ATTRS <= set(fact.attrs) <= SUPPORT_ATTRS | typed_keys
        assert {key: root["attrs_string"][key] for key in SUPPORT_ATTRS} == {
            key: fact.attrs[key] for key in SUPPORT_ATTRS
        }
        assert root["attrs_number"][typed_attrs.ORDER] == fact.attrs[typed_attrs.ORDER]
        assert root["attrs_bool"][typed_attrs.RETURNING] == int(
            fact.attrs[typed_attrs.RETURNING]
        )
        assert root["attrs_string"][typed_attrs.STORE] == fact.attrs[typed_attrs.STORE]
        extra = json.loads(root["attributes_extra"])
        assert set(extra["customer"]) == {"segment", "region"}
        assert isinstance(extra["tags"], list)
    # Some units have no coupon: Split's "Not set".
    coupons = {typed_attrs.COUPON in fact.attrs for fact in facts.values()}
    assert coupons == {True, False}
    # The drawer's chips name the plan as designed.
    first = facts[roots[0]["trace_session_id"]]
    labels = [chip["label"] for chip in transcript.chips_for(first.attrs)]
    assert "Plan tier" in labels


def test_trace_units_read_as_one_exchange(organization, workspace, clickhouse, sampler):
    _seed(organization, workspace)
    ids = _project_ids(organization, workspace)
    for key in ("coding", "voice"):
        facts = TopicSessionFact._base_manager.filter(project_id=ids[key])
        assert facts.exists()
        for fact in facts:
            assert fact.broke_turn in (None, 1)
            assert {quote["turn"] for quote in fact.quotes} == {1}
            assert fact.metrics["turns"] == fact.metrics["traces"] == 1
            assert 2 <= fact.metrics["steps"] <= 9
            # Each error counted is a tool call, and a run's first step is a
            # model call.
            errors = fact.metrics["error_count"]
            assert 0 <= errors <= min(2, fact.metrics["steps"] - 1)
    coding = {
        fact.unit_id: fact
        for fact in TopicSessionFact._base_manager.filter(project_id=ids["coding"])
    }
    roots = _roots(clickhouse, ids["coding"])
    assert roots
    for root in roots:
        fact = coding[root["trace_id"]]
        children = [
            row
            for row in clickhouse.live("spans")
            if row["trace_id"] == root["trace_id"] and row["parent_span_id"]
        ]
        assert len(children) == fact.metrics["steps"]
        # Every error the fact counts is a tool call that timed out.
        timed_out = [row for row in children if row["status"] == "ERROR"]
        assert len(timed_out) == fact.metrics["error_count"]
        assert {row["observation_type"] for row in timed_out} <= {"tool"}
        assert (root["status"] == "ERROR") == bool(timed_out)
        assert root["input"] == _ask(fact)
        if fact.broke_turn == 1:
            # Its final reply is the quote it broke on, on its only turn.
            assert root["output"] == fact.quotes[1]["quote"]
            turns = transcript.parse_turns(
                f"User: {root['input']}\nAssistant: {root['output']}",
                unit="traces",
                broke_turn=fact.broke_turn,
            )
            assert [m["role"] for m in turns if m["broke"]] == ["agent"]
        else:
            assert root["output"] == demo_spans.CODING_DONE
    # voice-concierge gets no ClickHouse row at all.
    assert not any(
        row["project_id"] == ids["voice"]
        for done in clickhouse.inserts
        for row in done.rows
    )


def _ask(fact) -> str:
    return fact.lens_readings["want"]["answer"]


def test_a_clickhouse_refusal_keeps_the_topics_rows_and_says_how_to_finish(
    organization, workspace, clickhouse, sampler
):
    clickhouse.refuse = RuntimeError("Code: 60. Table spans does not exist")
    end = _end()
    with pytest.raises(CommandError, match="--reset --end") as refused:
        _seed(organization, workspace, end=end)
    assert "Topics rows are saved" in str(refused.value)
    assert end.isoformat() in str(refused.value)
    support = _project_ids(organization, workspace)["support"]
    assert TopicSessionFact._base_manager.filter(project_id=support).exists()
    # No Ask run is seeded over spans that were never written.
    assert not EvalTask._base_manager.filter(project_id=support).exists()
    # The run is recorded with the Topics rows, so the rerun the message asks
    # for finds whatever it left in ClickHouse.
    project = Project._base_manager.get(pk=support)
    assert demo_spans.live_runs(project) == [end]


def test_no_span_units_never_opens_a_client(organization, workspace, clickhouse):
    out = _seed(organization, workspace, span_units=0)
    clickhouse.connect.assert_not_called()
    assert "nothing written (--span-units 0)" in out
    with pytest.raises(CommandError, match="--span-units"):
        _seed(organization, workspace, reset=True, span_units=seed.MAX_SPAN_UNITS + 1)


# ── Reruns ──────────────────────────────────────────────────────────────────
def test_a_rerun_with_the_same_end_writes_nothing_twice(
    organization, workspace, clickhouse, sampler
):
    end = _end()
    _seed(organization, workspace, end=end)
    first = len(clickhouse.inserts)
    spans = len(clickhouse.written("spans"))
    assert spans
    again = _seed(organization, workspace, end=end, reset=True)
    assert len(clickhouse.inserts) == first
    assert not clickhouse.tombstoned
    assert "ClickHouse got 0 spans" in again


def test_a_new_end_replaces_every_trace_of_the_run_before(
    organization, workspace, clickhouse, sampler
):
    end = _end()
    _seed(organization, workspace, end=end)
    ids = _project_ids(organization, workspace)
    old = {
        key: {row["trace_id"] for row in clickhouse.project_rows("spans", ids[key])}
        for key in ("support", "coding")
    }
    old_sessions = {
        row["trace_session_id"] for row in clickhouse.live("trace_sessions")
    }
    first = len(clickhouse.inserts)

    _seed(organization, workspace, end=end - timedelta(days=1), reset=True)
    tombstoned: dict[str, set[str]] = defaultdict(set)
    for project_id, trace_ids in clickhouse.tombstoned:
        tombstoned[project_id].update(trace_ids)
    for key, trace_ids in old.items():
        assert trace_ids and tombstoned[ids[key]] == trace_ids
    # The new run's ids are its own, every one of its spans was inserted, and
    # nothing of the run before is live.
    written = {
        row["trace_id"]
        for done in clickhouse.inserts[first:]
        if done.table == "spans"
        for row in done.rows
    }
    live = {row["trace_id"] for row in clickhouse.live("spans")}
    assert live == written
    assert not live & set().union(*old.values())
    live_sessions = {
        row["trace_session_id"] for row in clickhouse.live("trace_sessions")
    }
    assert live_sessions and not live_sessions & old_sessions
    live_traces = {row["id"] for row in clickhouse.live("traces")}
    assert live_traces == written
    # Each project now records only the run that is live.
    for key in ("support", "coding"):
        project = Project._base_manager.get(pk=ids[key])
        assert demo_spans.live_runs(project) == [end - timedelta(days=1)]
        assert project.metadata["seeded_by"] == seed.SEED_MARK
    voice = Project._base_manager.get(pk=ids["voice"])
    assert demo_spans.RUNS_KEY not in (voice.metadata or {})


def _seeded_rows(fake: FakeClickHouse, project_ids) -> dict[str, list[dict]]:
    """The live rows of these projects, by table."""
    wanted = {str(project_id) for project_id in project_ids}
    return {
        table: [row for row in fake.live(table) if str(row["project_id"]) in wanted]
        for table in TABLES
    }


def test_a_reset_to_no_spans_takes_the_earlier_rows_out(
    organization, workspace, clickhouse, sampler
):
    end = _end()
    _seed(organization, workspace, end=end)
    ids = _project_ids(organization, workspace)
    spanned = (ids["support"], ids["coding"])
    assert all(_seeded_rows(clickhouse, spanned).values())

    out = _seed(
        organization,
        workspace,
        end=end - timedelta(days=1),
        reset=True,
        span_units=0,
    )
    assert "nothing written (--span-units 0)" in out
    assert "tombstoned" in out
    # No span, trace, session or end user outlives the facts it was built
    # from, and nothing is recorded as live any more.
    assert not any(_seeded_rows(clickhouse, spanned).values())
    for key in spanned:
        project = Project._base_manager.get(pk=key)
        assert demo_spans.RUNS_KEY not in project.metadata
        assert project.metadata["seeded_by"] == seed.SEED_MARK
    # So the next reset to no spans has nothing to take out and opens no
    # client.
    opened = clickhouse.connect.call_count
    out = _seed(organization, workspace, end=end, reset=True, span_units=0)
    assert clickhouse.connect.call_count == opened
    assert "nothing written (--span-units 0)." in out


def test_a_project_left_without_spans_loses_its_earlier_rows(
    organization, workspace, clickhouse, sampler
):
    end = _end()
    _seed(organization, workspace, end=end)
    ids = _project_ids(organization, workspace)
    old = {row["trace_id"] for row in clickhouse.project_rows("spans", ids["support"])}
    before = _seeded_rows(clickhouse, [ids["coding"]])
    assert before["spans"] and before["traces"] and before["end_users"]

    # Two sessions: coding-agent's quarter of them is none.
    out = _seed(
        organization,
        workspace,
        end=end - timedelta(days=1),
        reset=True,
        span_units=2,
    )
    assert not any(_seeded_rows(clickhouse, [ids["coding"]]).values())
    assert "coding-agent: no spans, so no observed-catalog backfill." in out
    coding = Project._base_manager.get(pk=ids["coding"])
    assert demo_spans.RUNS_KEY not in coding.metadata
    support = {
        row["trace_id"] for row in clickhouse.project_rows("spans", ids["support"])
    }
    assert support and not support & old


def test_a_reset_finds_the_run_before_after_the_sweep_moved_on(
    organization, workspace, clickhouse, sampler
):
    first = _end() - timedelta(days=10)
    _seed(organization, workspace, end=first)
    ids = _project_ids(organization, workspace)
    spanned = (ids["support"], ids["coding"])
    old = _seeded_rows(clickhouse, spanned)
    old_traces = {row["trace_id"] for row in old["spans"]}
    assert old_traces
    # The live Topics sweep moves each config's last sweep on to its own
    # time; the run before is still found where it was written.
    TopicConfig._base_manager.filter(project_id__in=list(ids.values())).update(
        last_swept_at=timezone.now()
    )

    _seed(organization, workspace, end=_end(), reset=True)
    live = _seeded_rows(clickhouse, spanned)
    assert live["spans"]
    assert not {row["trace_id"] for row in live["spans"]} & old_traces
    assert not {row["id"] for row in live["traces"]} & old_traces
    old_sessions = {row["trace_session_id"] for row in old["trace_sessions"]}
    new_sessions = {row["trace_session_id"] for row in live["trace_sessions"]}
    assert new_sessions and not new_sessions & old_sessions


def test_the_rerun_after_a_refusal_finds_the_run_before(
    organization, workspace, clickhouse, sampler
):
    # Ten days apart: further than the look-back of the new run alone reaches.
    first = _end() - timedelta(days=10)
    _seed(organization, workspace, end=first)
    ids = _project_ids(organization, workspace)
    spanned = (ids["support"], ids["coding"])
    old = _seeded_rows(clickhouse, spanned)
    old_traces = {row["trace_id"] for row in old["spans"]}
    assert old_traces

    end = _end()
    clickhouse.refuse = RuntimeError("Code: 241. Memory limit exceeded")
    with pytest.raises(CommandError, match="--reset --end"):
        _seed(organization, workspace, end=end, reset=True)
    # The facts are this run's now, and both runs may have rows live.
    for key in spanned:
        project = Project._base_manager.get(pk=key)
        assert demo_spans.live_runs(project) == [first, end]

    # The rerun the message asks for takes out everything of the run before.
    clickhouse.refuse = None
    _seed(organization, workspace, end=end, reset=True)
    live = _seeded_rows(clickhouse, spanned)
    assert live["spans"]
    assert not {row["trace_id"] for row in live["spans"]} & old_traces
    assert not {row["id"] for row in live["traces"]} & old_traces
    old_sessions = {row["trace_session_id"] for row in old["trace_sessions"]}
    new_sessions = {row["trace_session_id"] for row in live["trace_sessions"]}
    assert new_sessions and not new_sessions & old_sessions
    for key in spanned:
        project = Project._base_manager.get(pk=key)
        assert demo_spans.live_runs(project) == [end]


def test_reset_rebuilds_the_ask_runs_once(organization, workspace, clickhouse, sampler):
    end = _end()
    _seed(organization, workspace, end=end)
    support = _project_ids(organization, workspace)["support"]
    tasks = [seed.ask_id(support, key, "task") for key in seed.ASK_KEYS]

    def counts():
        return (
            EvalTask._base_manager.filter(pk__in=tasks).count(),
            InstantEvalRow.objects.filter(task_id__in=tasks).count(),
            EvalLogger._base_manager.filter(
                eval_task_id__in=[str(task) for task in tasks]
            ).count(),
        )

    first = counts()
    assert first[0] == 2 and first[1] > 0 and first[2] == first[1]
    _seed(organization, workspace, end=end, reset=True)
    assert counts() == first


def test_only_the_seeded_projects_are_read(
    organization, workspace, clickhouse, sampler
):
    from model_hub.models.ai_model import AIModel

    other = Project.no_workspace_objects.create(
        name="My own agent",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    end = _end()
    _seed(organization, workspace, end=end)
    _seed(organization, workspace, end=end - timedelta(days=1), reset=True)
    seeded = set(_project_ids(organization, workspace).values())
    read = {
        params["project"] for _, params in clickhouse.queries if "project" in params
    }
    assert read and read <= seeded
    assert str(other.pk) not in read
    assert {project for project, _ in clickhouse.tombstoned} <= seeded


def test_a_user_names_the_order_the_tool_then_looks_up():
    """A demo viewer reads the user's order number and the tool call's side
    by side: in each support topic whose lookup takes an order, every order
    the user names is the one looked up."""
    for spec in seed.SUPPORT.want:
        lookup = demo_spans.LOOKUPS.get(spec.key)
        order = (lookup[1] if lookup else {}).get("order_id")
        if not order:
            continue
        named = {o for ask in spec.asks for o in re.findall(r"RO-\d+", ask)}
        assert named <= {order}, (spec.key, named, order)
