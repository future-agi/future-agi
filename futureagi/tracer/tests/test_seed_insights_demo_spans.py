"""The demo seed's ClickHouse rows, without a ClickHouse: which units get
spans, what each span holds, how they are published, and how a rerun with
``--reset`` replaces them. ``FakeClickHouse`` keeps what it is sent and
answers the publication's reads as ReplacingMergeTree ``FINAL`` would; the
app's tombstone helper and the Ask sampler are replaced at their seams.
``test_seed_insights_demo_ch25`` runs the same seed on a real ClickHouse."""

from __future__ import annotations

import hashlib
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

from tracer.management.commands import _insights_demo_spans as demo_spans
from tracer.management.commands import seed_insights_demo as seed
from tracer.models.topics import Topic, TopicAssignment
from tracer.tests.test_seed_insights_demo import _end
from tracer.views.topics.sessions import pick_examples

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
    """Each seeded project's newest copy."""
    return {
        spec.key: str(seed.newest_copy(spec, organization, workspace).pk)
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


def _live_ids(fake: FakeClickHouse, table: str, project_id: str) -> set[str]:
    keys, _, _ = TABLES[table]
    return {str(row[keys[-1]]) for row in fake.project_rows(table, project_id)}


def _rows_of(fake: FakeClickHouse, project_id: str) -> dict[str, list[dict]]:
    """Every row a project was ever sent, by table, live or not."""
    return {
        table: [row for row in fake.tables[table] if row_project(row) == project_id]
        for table in TABLES
    }


def row_project(row: dict) -> str:
    return str(row["project_id"])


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
            "failed": broke is not None,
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


def _label(fact) -> str:
    return fact.lens_readings["want"]["label"]


# ── Publication ─────────────────────────────────────────────────────────────


def _ask(fact) -> str:
    return fact.lens_readings["want"]["answer"]


# ── Reruns ──────────────────────────────────────────────────────────────────


def _seeded_rows(fake: FakeClickHouse, project_ids) -> dict[str, list[dict]]:
    """The live rows of these projects, by table."""
    wanted = {str(project_id) for project_id in project_ids}
    return {
        table: [row for row in fake.live(table) if str(row["project_id"]) in wanted]
        for table in TABLES
    }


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
