"""ClickHouse rows for the Insights demo seed (``seed_insights_demo``).

The seed's Topics rows are read straight from Postgres, but everything behind
the transcript drawer, the hub filters, Split by, Ask and Observe reads
ClickHouse. This module writes a bounded, deterministic set of rows there:
spans, traces, trace sessions and end users, shaped as collector ingest
writes them. No Postgres trace or span row is written, as the collector
writes none either, so nothing reaches ClickHouse twice through CDC.

With ``--every-unit`` (``Every``), every unit the Topics rows count gets its
rows instead, both weeks, so every view reads the population Topics counts.
The units are kept while the Topics rows are made and written after the
commit, the project's earlier rows buried first in ClickHouse itself, in
small statements (its earlier traces removed: ``remove_project_rows``): a span
costs ClickHouse about 50 KB while it goes in, and each trace about 1.3 KB
of the trace dictionary it then holds in memory, twice that while the
dictionary reloads, so pick ``--scale`` for the ClickHouse at hand.

Which units otherwise: for each want topic, this week's newest, as many as
its share of ``--span-units`` (at least ``FLOOR``, or the topic's whole week
when that is fewer), so a topic's list opens real conversations from the
top. On top come
the units the root causes and the report cite, and the three each topic's
example cards show, picked by the topic page's own rule from the same newest
units it reads (``views.topics.sessions.pick_examples``). support-agent writes
a session per unit and a trace per turn; coding-agent a trace per unit, a
quarter as many. voice-concierge gets none: its call list needs call logs and
recordings a seed cannot make.

Each unit's rows come from its own reading. The session id is the unit id;
each turn's root carries the turn's customer line as input and the agent line
as output (``seed_insights_demo._conversation``), so the reply the unit broke
on is the output of the turn it broke on. The root carries the fact's
attributes, so filters, Topics dims and Split agree. The fact's cost and
tokens are split over its LLM spans, and each error it counts is a tool call
that timed out. Picking and building draw nothing from the seed's random
generator, so the Topics rows are the same with or without spans.

Publication runs after the Topics rows are committed, through the adapter the
app's own demo publisher uses (``accounts.user_onboard``). Each seeded project
records the ``--end`` of every run whose rows may still be live (``RUNS_KEY``
in its metadata, which a reset keeps): this run's goes in with the commit,
and once publication succeeds only the run now live is left. Publication
first reads what is live for the project around every recorded run. A trace
with live spans that the new rows do not have is tombstoned with the app's
insert-only helper (``collector_tombstones.tombstone_spans``) and written
again; trace, session and end-user rows no longer seeded are written again
deleted; and only rows not already live are inserted. A project that gets no
spans this run, but has a recorded run, is published empty, so its earlier
rows go. A rerun with the same ``--end`` therefore writes nothing twice (the
per-session rollups add every insert up), and another ``--end``, or
``--span-units 0``, replaces every run before. With no recorded run and no
spans to write, no client is opened.
"""

from __future__ import annotations

import functools
import heapq
import json
import os
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from django.core.management.base import CommandError
from django.utils.dateparse import parse_datetime

from tracer.management.commands import _insights_demo_attrs as typed_attrs
from tracer.management.commands import seed_insights_demo as seed
from tracer.models.observation_span import EndUser
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession

SESSIONS = "sessions"
TRACES = "traces"
# The projects that get spans, by spec key, and the unit each writes.
SPANNED = {"support": SESSIONS, "coding": TRACES}
# coding-agent writes this fraction of --span-units, as traces.
CODING_SHARE = 4
# The fewest units a topic gets, or its whole week when that is fewer.
FLOOR = 60
# The release topic's sessions spanned on each day of the week, about, on top
# of its newest (``picker_for``).
SPREAD_PER_DAY = 40
INSERT_BATCH = 5000
# Ids per tombstone call and per read of rows by id: a statement binds each
# id, and ClickHouse parses at most 256 KiB of one.
ID_BATCH = 500
# Where an earlier run's spans are looked for: its 14 days and a day over.
LOOK_BACK = timedelta(days=15)
# The seeded project's metadata key that holds, as ISO times, the --end of
# every run whose ClickHouse rows may still be live.
RUNS_KEY = "seed_span_runs"
# A fact's cost has five decimals; it is split over its LLM spans in these.
COST_UNITS = 100_000
TIMED_OUT = "timed out after 10 s"
ENVIRONMENT = "production"
SUPPORT_AGENT = "support_agent"
CODING_AGENT = "coding_agent"
PROVIDERS = {
    "gpt-5.1-mini": "openai",
    "gpt-5.1-codex": "openai",
    "claude-haiku-5-5": "anthropic",
    "claude-sonnet-5-5": "anthropic",
}
# The key traceAI sends a prompt version under. Both adapters keep every
# ``llm.prompt*`` attribute whole in the overflow JSON, so it is sent as
# traceAI sends it, and the fact's own ``prompt_version`` key, kept as a
# string, is the one the Topics dims, Split and filters read.
PROMPT_TEMPLATE_VERSION = "llm.prompt_template.version"
# Each support topic's lookup on its first turn: (tool, arguments, result).
LOOKUPS: dict[str, tuple[str, dict, dict]] = {
    "track-order": (
        "carrier.track",
        {"order_id": "RO-44789"},
        {"status": "in_transit", "eta": "Thursday 8 pm"},
    ),
    "refund-status": (
        "refund.status",
        {"order_id": "RO-58985"},
        {"status": "issued", "amount": "49.90"},
    ),
    "return-item": (
        "returns.label",
        {"order_id": "RO-31207"},
        {"label": "sent", "window_days": 30},
    ),
    "cancel-sub": (
        "subscription.get",
        {"plan": "plus"},
        {"status": "active", "renews_in_days": 3},
    ),
    "change-address": (
        "order.get",
        {"order_id": "RO-24914"},
        {"status": "placed", "editable": False},
    ),
    "update-payment": (
        "payment_methods.list",
        {"customer": "self"},
        {"cards": 1, "expired": 1},
    ),
    "promo-code": ("promo.validate", {"code": "WINTER20"}, {"valid": False}),
    "product-questions": (
        "catalog.search",
        {"query": "trail runner wide"},
        {"results": 3},
    ),
    "login": ("auth.reset_link", {"channel": "email"}, {"sent": True}),
    "talk-human": ("support.hours", {"team": "care"}, {"open": "8 am to 8 pm"}),
    "warranty": (
        "warranty.check",
        {"order_id": "RO-40318"},
        {"covered": True, "years": 2},
    ),
    "gift-cards": ("giftcard.balance", {"card": "last4:1142"}, {"balance": "25.00"}),
    "shipping-costs": (
        "shipping.rates",
        {"country": "CA"},
        {"express": "14.95", "free_over": "75.00"},
    ),
}
# What an error turn calls when its topic has no lookup of its own.
FALLBACK_LOOKUP = ("orders.search", {"customer": "self"}, {"orders": 2})
# The refund the release's broke turn created: the tool still says pending.
REFUND_CREATE = (
    "refund.create",
    {"order_id": "RO-58985", "amount": "49.90"},
    {"status": "pending_settlement"},
)
# Every other session of the release topic creates its refund on its first
# turn, after the status lookup, and the tool says issued. Each call takes
# as long as the tool did that day (``scenarios.tool_call_ms``), so the tool
# lane reads its slowest 1 in 20 step up the morning after the release.
REFUND_TOPIC = "refund-status"
REFUND_ISSUED = (
    "refund.create",
    {"order_id": "RO-58985", "amount": "49.90"},
    {"status": "issued"},
)
# A turn that called the refund tool lasts this long past the call.
AFTER_TOOL_MS = 300
# A coding run's steps, in turn: an LLM call, then the tools it called.
CODING_STEPS = ("llm", "read_file", "edit_file", "run_tests")
CODING_TOOLS: dict[str, tuple[dict, dict]] = {
    "read_file": ({"path": "src/billing/service.ts"}, {"lines": 214}),
    "edit_file": ({"path": "src/billing/service.ts"}, {"changed_lines": 18}),
    "run_tests": ({"command": "npm test"}, {"passed": 42, "failed": 0}),
}
CODING_FAILED_TESTS = {"passed": 40, "failed": 2}
CODING_DONE = "Done. The change is in and the checks pass."
REFUSED = (
    "Topics rows are saved; ClickHouse refused the spans ({reason}). Run again "
    "with --reset --end {end}."
)
SPAN_INSERT_SETTINGS = {"insert_allow_materialized_columns": 1, "async_insert": 0}
# A live span's key, as the spans table orders it: (trace id, span id, type,
# service name, start hour as Unix seconds).
SpanKey = tuple[str, str, str, str, int]


@dataclass(frozen=True)
class SpanUnit:
    """One unit that gets spans: its entry as ``ProjectSeed`` keeps it, its
    project and the project's spec."""

    entry: dict
    project: Project
    spec: seed.ProjectSpec


@dataclass
class Plan:
    """One project's rows, built in memory before anything is written. Spans
    are rows of the Postgres span shape the adapter reads, with their
    trace's name. ``runs`` is the ``--end`` of every run whose rows may be
    live (``live_runs``); a plan with no units only takes those out."""

    project: Project
    spec: seed.ProjectSpec
    units: list[SpanUnit]
    spans: list[dict] = field(default_factory=list)
    traces: list[Trace] = field(default_factory=list)
    sessions: list[TraceSession] = field(default_factory=list)
    end_users: dict[str, EndUser] = field(default_factory=dict)
    runs: list[datetime] = field(default_factory=list)
    # Written by ``Every``: ``units`` are this week's units of every unit
    # written, ``earlier`` the week before's, and the rows themselves are
    # already in ClickHouse.
    every: bool = False
    earlier: list[SpanUnit] = field(default_factory=list)

    def window(self) -> tuple[datetime, datetime] | None:
        """The first span's start and a microsecond past the last's."""
        starts = [span["start_time"] for span in self.spans]
        if not starts:
            return None
        return min(starts), max(starts) + timedelta(microseconds=1)


@dataclass(frozen=True)
class Published:
    """What one project's publication wrote: rows inserted, and spans of an
    earlier run tombstoned."""

    name: str
    project_id: str
    spans: int
    traces: int
    sessions: int
    end_users: int
    tombstoned: int
    since: datetime | None = None
    until: datetime | None = None

    def summary(self) -> str:
        sessions = f", {self.sessions:,} sessions" if self.sessions else ""
        return (
            f"{self.name}: ClickHouse got {self.spans:,} spans, {self.traces:,} "
            f"traces{sessions} and {self.end_users:,} end users; "
            f"{self.tombstoned:,} spans of an earlier run were tombstoned."
        )

    def backfill(self) -> str:
        """The operator's observed-catalog backfill for this project, so the
        filter and Split pickers list the seeded keys
        (fi-collector/PROPERTY_CATALOG_OSS.md)."""
        if self.since is None or self.until is None:
            return f"{self.name}: no spans, so no observed-catalog backfill."
        return (
            f"Observed-catalog backfill for {self.name} (operator step): "
            "fi-observed-catalog-backfill --source spans "
            f"--project {self.project_id} --since {_rfc3339(self.since)} "
            f"--until {_rfc3339(self.until)}"
        )


# ── Which units ─────────────────────────────────────────────────────────────
def _example_rule() -> tuple[int, Callable[[list], list]]:
    """The topic page's example cards: how many of a topic's newest units it
    reads, and how it picks the cards from them."""
    from tracer.views.topics import sessions

    return sessions.EXAMPLE_POOL, sessions.pick_examples


@dataclass(eq=False)
class _Card:
    """A unit as the example rule reads its fact. Two units never compare
    equal, as two facts never do."""

    entry: dict

    @property
    def outcome(self) -> str:
        return str(self.entry["outcome"])

    @property
    def broke_turn(self) -> int | None:
        turn = self.entry["broke_turn"]
        return None if turn is None else int(turn)

    @property
    def attrs(self) -> dict:
        attrs: dict = self.entry["attrs"]
        return attrs


# A kept unit: its order (start, assignment id, index) and its entry.
Kept = tuple[datetime, str, int, dict]


def _kept(entry: dict) -> Kept:
    """A unit in the order the topic page reads a topic's units, newest
    last: by start, then by its assignment's id; the index breaks the rest."""
    return (
        entry["time"],
        str(entry.get("assignment_id") or ""),
        int(entry["index"]),
        entry,
    )


class Picker:
    """Keeps this week's units of each want topic that get spans: its newest,
    as many as its quota, and the units its example cards show, which the
    topic page picks from its newest ``pool``. With ``spread`` (a topic's
    key and a stride), every stride-th unit of that topic this week is kept
    too, so its units reach back over the whole week. Offers draw nothing at
    random."""

    def __init__(
        self,
        quotas: dict[str, int],
        pool: int | None = None,
        spread: tuple[str, int] | None = None,
    ):
        self.quotas = quotas
        self.pool = _example_rule()[0] if pool is None else pool
        self.kept: dict[str, list[Kept]] = {key: [] for key in quotas}
        self.spread = spread
        self.spread_kept: list[dict] = []

    def offer(self, entry: dict) -> None:
        if self.spread is not None:
            key, stride = self.spread
            if entry["topic"] == key and entry["index"] % stride == 0:
                self.spread_kept.append(entry)
        kept = self.kept.get(entry["topic"])
        if kept is None:
            return
        # Every topic keeps its card pool, whatever its quota.
        room = max(self.quotas[entry["topic"]], self.pool)
        if room <= 0:
            return
        item = _kept(entry)
        if len(kept) < room:
            heapq.heappush(kept, item)
        elif item[:3] > kept[0][:3]:
            heapq.heapreplace(kept, item)

    def newest(self, key: str, count: int) -> list[dict]:
        """A topic's ``count`` newest units, newest first."""
        return [item[3] for item in heapq.nlargest(count, self.kept[key])]

    def chosen(self, extra: Iterable[dict] = ()) -> list[dict]:
        """Each topic's newest units, as many as its quota, the spread
        topic's units over the week, and ``extra`` (once each), oldest
        first."""
        found = {
            entry["unit_id"]: entry
            for key, quota in self.quotas.items()
            for entry in self.newest(key, quota)
        }
        for entry in [*self.spread_kept, *extra]:
            found.setdefault(entry["unit_id"], entry)
        return sorted(found.values(), key=lambda entry: (entry["time"], entry["index"]))

    def examples(self) -> list[dict]:
        """The units each topic's example cards show: the topic page's own
        pick over the same newest units it reads."""
        _, pick = _example_rule()
        out: list[dict] = []
        for key in self.kept:
            pool = [_Card(entry) for entry in self.newest(key, self.pool)]
            out += [card.entry for card in pick(pool)]
        return out


def quotas(
    spec: seed.ProjectSpec, volumes: dict[str, list[int]], units: int
) -> dict[str, int]:
    """Each want topic's units, adding up to ``units`` (or to the week, when
    the week holds fewer): ``FLOOR`` each or the topic's whole week when that
    is less, and the rest in proportion to what each week holds beyond it."""
    week = {topic.key: sum(volumes[topic.key][seed.WEEK :]) for topic in spec.want}
    keys = list(week)
    units = max(0, min(units, sum(week.values())))
    floors = [min(FLOOR, week[key]) for key in keys]
    if units <= sum(floors):
        return dict(zip(keys, seed.allocate(units, floors), strict=True))
    more = seed.allocate(
        units - sum(floors),
        [week[key] - least for key, least in zip(keys, floors, strict=True)],
    )
    return {
        key: least + extra for key, least, extra in zip(keys, floors, more, strict=True)
    }


def picker_for(project_seed: seed.ProjectSeed, span_units: int | None) -> Picker | None:
    """The picker of a project that gets spans; None for one that doesn't,
    or when ``span_units`` is 0. ``None`` (every unit) is ``Every``'s, which
    the command makes itself."""
    unit = SPANNED.get(project_seed.spec.key)
    if unit is None or span_units is None or span_units <= 0:
        return None
    units = span_units if unit == SESSIONS else span_units // CODING_SHARE
    if units <= 0:
        return None
    spec = project_seed.spec
    spread = None
    if unit == SESSIONS and spec.release is not None:
        # The release topic's sessions over the whole week, about
        # ``SPREAD_PER_DAY`` a day: its Ask run then reads every day of the
        # rollout.
        key = spec.release.topic
        week = sum(project_seed.volumes[key][seed.WEEK :])
        spread = (key, max(1, week // (SPREAD_PER_DAY * seed.WEEK)))
    return Picker(quotas(spec, project_seed.volumes, units), spread=spread)


# ── Rows ────────────────────────────────────────────────────────────────────
def plans(seeds: list[seed.ProjectSeed], prompt: dict) -> list[Plan]:
    """Each spanned project's rows: its picked units, the first failed unit of
    each topic (what the root causes cite), the report's picks and each
    topic's example cards. A project that gets no spans this run but has a
    recorded run gets an empty plan, which takes that run's rows out.
    ``prompt`` is ``seed_prompt``'s ``{version: PromptVersion id}``."""
    out = []
    for project_seed in seeds:
        if project_seed.spec.key not in SPANNED:
            continue
        project, spec = project_seed.project, project_seed.spec
        picker = project_seed.picker
        if isinstance(picker, Every):
            # Written already, with the Topics rows: this week's units.
            out.append(picker.plan)
            continue
        runs = live_runs(project)
        if not isinstance(picker, Picker):
            if runs:
                out.append(Plan(project, spec, [], runs=runs))
            continue
        cited = list(project_seed.first_failed.values())
        cited += [entry for picked in project_seed.picks.values() for entry in picked]
        cited += picker.examples()
        plan = Plan(
            project,
            spec,
            [SpanUnit(entry, project, spec) for entry in picker.chosen(cited)],
            runs=runs,
        )
        for unit in plan.units:
            build(plan, unit, prompt, project_seed.timeline.end)
        out.append(plan)
    return out


# ── The runs whose rows may be live ─────────────────────────────────────────
def live_runs(project: Project) -> list[datetime]:
    """The ``--end`` of every run whose rows may still be live in ClickHouse,
    oldest first, as the seeded project records them."""
    found = (project.metadata or {}).get(RUNS_KEY)
    ends: set[datetime] = set()
    for value in found if isinstance(found, list) else []:
        parsed = parse_datetime(str(value))
        if parsed is not None:
            ends.add(_aware(parsed))
    return sorted(ends)


def record_runs(
    project: Project, ends: Iterable[datetime], *, every: bool = False
) -> None:
    """Records ``ends`` as the runs whose rows may be live; none clears it.
    ``every`` marks them a whole run's rows (``EVERY_KEY``). Only the seed's
    own keys of the seeded project's metadata change."""
    metadata = dict(project.metadata or {})
    kept = sorted({_aware(end) for end in ends})
    if kept:
        metadata[RUNS_KEY] = [end.isoformat() for end in kept]
    else:
        metadata.pop(RUNS_KEY, None)
    if every and kept:
        metadata[EVERY_KEY] = True
    else:
        metadata.pop(EVERY_KEY, None)
    Project._base_manager.filter(pk=project.pk).update(metadata=metadata)
    project.metadata = metadata


def note_run(seeds: list[seed.ProjectSeed]) -> None:
    """Adds this run's ``--end`` to each project that gets spans. Called in
    the Topics rows' transaction, before ClickHouse is written, so rows a
    refusal leaves behind are found by the next run. A project whose every
    unit is written (``Every``) is marked so, and so is one whose live rows
    are an earlier such run's, so the next write buries them all first."""
    for project_seed in seeds:
        picker = project_seed.picker
        if isinstance(picker, Picker | Every):
            project = project_seed.project
            every = isinstance(picker, Every) or bool(
                (project.metadata or {}).get(EVERY_KEY)
            )
            record_runs(
                project,
                [*live_runs(project), project_seed.timeline.end],
                every=every,
            )


def look_window(runs: Iterable[datetime], end: datetime) -> tuple[datetime, datetime]:
    """Where live rows are read: from ``LOOK_BACK`` before the earliest
    recorded run (or this one) to a microsecond past the latest."""
    ends = [_aware(run) for run in runs] + [end]
    return min(ends) - LOOK_BACK, max(ends) + timedelta(microseconds=1)


def build(plan: Plan, unit: SpanUnit, prompt: dict, end: datetime) -> None:
    """Adds one unit's rows to ``plan``."""
    if SPANNED.get(unit.spec.key) == SESSIONS:
        _support(plan, unit, prompt, end)
    else:
        _coding(plan, unit, end)


def span_id(project_pk, unit_id: str, *parts) -> str:
    """A span id as collectors write one: 16 hex characters."""
    return seed.seed_id(project_pk, "span", unit_id, *parts).hex[:16]


def trace_id(project_pk, unit_id: str, turn: int) -> str:
    return str(seed.seed_id(project_pk, "trace", unit_id, turn))


def end_user_id(project_pk, user_id: str) -> uuid.UUID:
    return seed.seed_id(project_pk, "end-user", user_id)


def _before(value: datetime, end: datetime) -> datetime:
    """``value``, kept strictly before ``end``: the Topics sweep reads spans
    from ``end`` on, so a seeded span is never read again as new."""
    return min(value, end - timedelta(microseconds=1))


def _ms(value: int) -> timedelta:
    return timedelta(milliseconds=value)


def _split(total: float | int, parts: int, scale: int = 1) -> list[int]:
    """``total * scale`` in ``parts`` whole shares that add up exactly."""
    return seed.allocate(round(float(total) * scale), [1] * max(1, parts))


def _end_user(plan: Plan, unit: SpanUnit) -> uuid.UUID:
    """The unit's end user, first seen at its earliest seeded unit."""
    entry, project = unit.entry, unit.project
    user = plan.end_users.get(entry["user_id"])
    if user is None:
        user = EndUser(
            id=end_user_id(project.id, entry["user_id"]),
            organization_id=project.organization_id,
            workspace_id=project.workspace_id,
            project_id=project.id,
            user_id=entry["user_id"],
            created_at=entry["time"],
            updated_at=entry["time"],
        )
        plan.end_users[entry["user_id"]] = user
    elif entry["time"] < user.created_at:
        user.created_at = user.updated_at = entry["time"]
    return user.id


def _span(project: Project, **fields: Any) -> dict:
    """A span in the Postgres row shape ``adapt`` reads. Its created and
    updated times are its start, as a collector's first write sets them."""
    start = fields["start_time"]
    return {
        "project_id": project.id,
        "org_id": project.organization_id,
        "parent_span_id": "",
        "status": "OK",
        "status_message": "",
        "model": "",
        "provider": "",
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost": 0.0,
        "span_attributes": {},
        "resource_attributes": {},
        "metadata": {},
        "end_user_id": None,
        "trace_session_id": None,
        "prompt_version_id": None,
        "created_at": start,
        "updated_at": start,
        "deleted": False,
        **fields,
    }


@functools.lru_cache(maxsize=8)
def _tool_step(end: datetime) -> datetime:
    """The hour the refund tool got slower, for a run ending at ``end``."""
    return seed.scenarios.tool_step_at(seed.Timeline(end))


def _took(start: datetime, end: datetime) -> int:
    """A span's latency as its start and end say: a span cut short at the
    run's ``--end`` says the time it had, never more than its trace."""
    return max(0, round((end - start).total_seconds() * 1000))


def _tool(
    project: Project,
    call: tuple[str, dict, dict],
    *,
    failed: bool,
    start: datetime,
    latency: int,
    root_end: datetime,
    **ids: Any,
) -> dict:
    name, arguments, result = call
    finish = max(start, min(start + _ms(latency), root_end))
    return _span(
        project,
        **ids,
        observation_type="tool",
        name=name,
        start_time=start,
        end_time=finish,
        latency_ms=_took(start, finish),
        input=json.dumps(arguments),
        output="" if failed else json.dumps(result),
        status="ERROR" if failed else "OK",
        status_message=TIMED_OUT if failed else "",
        span_attributes={"tool.name": name},
    )


def _error_turns(turns: int, count: int, skip: int | None) -> set[int]:
    """The turns whose lookup timed out: the first ``count``, past the turn
    the release broke on (whose refund tool answered)."""
    order = [n for n in range(1, turns + 1) if n != skip]
    return set(order[: max(0, count)])


def _support(plan: Plan, unit: SpanUnit, prompt: dict, end: datetime) -> None:
    """A support session: one trace per turn, each a root agent span with its
    tool calls and one LLM span."""
    entry, project, spec = unit.entry, unit.project, unit.spec
    pid = project.id
    unit_id = entry["unit_id"]
    attrs = entry["attrs"]
    pairs = seed._conversation(entry)
    turns = len(pairs)
    version = str(attrs.get("prompt_version") or "")
    model = str(attrs.get("model") or "")
    provider = PROVIDERS.get(model, "")
    latency = int(entry["metrics"]["latency_ms"])
    tokens = _split(entry["metrics"]["tokens"], turns)
    costs = _split(entry["metrics"]["cost_usd"], turns, COST_UNITS)
    broke = entry["broke_turn"] if entry["release_failure"] else None
    errors = _error_turns(turns, int(entry["error_count"]), broke)
    lookup = LOOKUPS.get(entry["topic"])
    user = _end_user(plan, unit)
    started, last = entry["time"], entry["last_seen"]
    gap = (last - started) / turns
    resource = {"service.name": spec.name, "deployment.environment": ENVIRONMENT}
    # The object and the list only the spans carry (``_insights_demo_attrs``).
    extra = typed_attrs.span_attrs(spec.key, int(entry["index"]))
    plan.sessions.append(
        TraceSession(
            id=uuid.UUID(unit_id),
            project_id=pid,
            name=unit_id,
            created_at=started,
            updated_at=started,
        )
    )
    step_at = _tool_step(end)
    for n, (customer, agent) in enumerate(pairs, start=1):
        at = started + gap * (n - 1)
        trace = trace_id(pid, unit_id, n)
        root = span_id(pid, unit_id, n, "root")
        calls: list[tuple[str, dict, dict]] = []
        if n == 1 and lookup is not None:
            calls.append(lookup)
        if broke is not None and n == broke:
            calls.append(REFUND_CREATE)
        elif broke is None and n == 1 and entry["topic"] == REFUND_TOPIC:
            calls.append(REFUND_ISSUED)
        failed = n in errors
        if failed and not calls:
            calls.append(lookup or FALLBACK_LOOKUP)
        # The refund tool's call, as long as the tool took that day; the
        # turn lasts past it.
        refund_ms = 0
        if any(call[0] == REFUND_CREATE[0] for call in calls):
            index = int(entry["index"])
            refund_ms = seed.scenarios.tool_call_ms(spec.key, index, at, step_at)
        turn_ms = max(latency, refund_ms + AFTER_TOOL_MS) if refund_ms else latency
        root_end = min(at + _ms(turn_ms), end)
        # A turn the run's --end cuts short says the time it had, so a trace
        # never reads longer than its session.
        took = _took(at, root_end)
        ids: dict[str, Any] = {
            "trace_id": trace,
            "trace_session_id": unit_id,
            "end_user_id": user,
            "resource_attributes": resource,
            "trace_name": SUPPORT_AGENT,
        }
        plan.spans.append(
            _span(
                project,
                **ids,
                id=root,
                observation_type="agent",
                name=SUPPORT_AGENT,
                start_time=at,
                end_time=root_end,
                latency_ms=took,
                input=customer,
                output=agent,
                model=model,
                provider=provider,
                status="ERROR" if failed else "OK",
                status_message=TIMED_OUT if failed else "",
                span_attributes={
                    **attrs,
                    **extra,
                    PROMPT_TEMPLATE_VERSION: version,
                    "session.id": unit_id,
                    "user.id": entry["user_id"],
                },
            )
        )
        step = max(1, min(250, latency // 4))
        for k, call in enumerate(calls):
            plan.spans.append(
                _tool(
                    project,
                    call,
                    failed=failed and k == 0,
                    start=_before(at + _ms(1 + k), end),
                    latency=refund_ms if call[0] == REFUND_CREATE[0] else step,
                    root_end=root_end,
                    **ids,
                    id=span_id(pid, unit_id, n, "tool", k),
                    parent_span_id=root,
                )
            )
        llm_start = _before(at + _ms(1 + len(calls)), end)
        llm_end = max(llm_start, root_end)
        llm_took = max(1, min(latency - step * len(calls), _took(llm_start, llm_end)))
        turn_tokens = tokens[n - 1]
        prompt_tokens = turn_tokens * 3 // 4
        plan.spans.append(
            _span(
                project,
                **ids,
                id=span_id(pid, unit_id, n, "llm"),
                parent_span_id=root,
                observation_type="llm",
                name=f"chat {model}",
                start_time=llm_start,
                end_time=llm_end,
                latency_ms=llm_took,
                input=[
                    {"role": "system", "content": seed.PROMPT_TEXT.get(version, "")},
                    {"role": "user", "content": customer},
                ],
                output={"role": "assistant", "content": agent},
                model=model,
                provider=provider,
                prompt_tokens=prompt_tokens,
                completion_tokens=turn_tokens - prompt_tokens,
                total_tokens=turn_tokens,
                cost=costs[n - 1] / COST_UNITS,
                prompt_version_id=prompt.get(version),
                span_attributes={
                    "prompt_version": version,
                    PROMPT_TEMPLATE_VERSION: version,
                    "gen_ai.system": provider,
                    "gen_ai.request.model": model,
                },
            )
        )
        plan.traces.append(
            Trace(
                id=uuid.UUID(trace),
                project_id=pid,
                name=SUPPORT_AGENT,
                session_id=uuid.UUID(unit_id),
                metadata={"seeded_by": seed.SEED_MARK, "run": end.isoformat()},
                input=customer,
                output=agent,
                tags=[],
                created_at=at,
                updated_at=at,
            )
        )


def _coding(plan: Plan, unit: SpanUnit, end: datetime) -> None:
    """A coding run: one trace whose root holds the ask and the final reply,
    with its drawn number of steps (LLM calls and the tools they called)."""
    entry, project, spec = unit.entry, unit.project, unit.spec
    pid = project.id
    trace = entry["unit_id"]
    attrs = entry["attrs"]
    model = str(attrs.get("model") or "")
    provider = PROVIDERS.get(model, "")
    release = str(attrs.get("service_version") or "")
    metrics = entry["metrics"]
    steps = max(1, int(metrics.get("steps") or 1))
    latency = int(metrics["latency_ms"])
    kinds = [CODING_STEPS[s % len(CODING_STEPS)] for s in range(steps)]
    calls = [s for s, kind in enumerate(kinds) if kind == "llm"]
    tools = [s for s, kind in enumerate(kinds) if kind != "llm"]
    tokens = _split(metrics["tokens"], len(calls))
    costs = _split(metrics["cost_usd"], len(calls), COST_UNITS)
    # Each error the fact counts is one tool step that timed out. The seed
    # counts at most two, and at most steps - 1, which the tool steps cover.
    errors = set(tools[: max(0, int(entry["error_count"]))])
    reply = entry["reply"] if entry["failed"] and entry["reply"] else CODING_DONE
    user = _end_user(plan, unit)
    started = entry["time"]
    # A run of the week before's last day ends with its unit, before this
    # week's window starts (``seed_insights_demo``'s ``last_seen``).
    root_end = min(started + _ms(latency), end, entry["last_seen"])
    gap = (root_end - started) / (steps + 1)
    root = span_id(pid, trace, "root")
    ids: dict[str, Any] = {
        "trace_id": trace,
        "end_user_id": user,
        "resource_attributes": {
            "service.name": spec.name,
            "service.version": release,
            "deployment.environment": ENVIRONMENT,
        },
        "trace_name": CODING_AGENT,
    }
    plan.spans.append(
        _span(
            project,
            **ids,
            id=root,
            observation_type="agent",
            name=CODING_AGENT,
            start_time=started,
            end_time=root_end,
            latency_ms=_took(started, root_end),
            input=entry["ask"],
            output=reply,
            model=model,
            provider=provider,
            status="ERROR" if errors else "OK",
            status_message=TIMED_OUT if errors else "",
            span_attributes={
                **attrs,
                "service.version": release,
                "user.id": entry["user_id"],
            },
        )
    )
    step_ms = max(1, latency // (steps + 1))
    for s, kind in enumerate(kinds):
        start = _before(started + gap * (s + 1), end)
        if kind == "llm":
            share = calls.index(s)
            prompt_tokens = tokens[share] * 3 // 4
            plan.spans.append(
                _span(
                    project,
                    **ids,
                    id=span_id(pid, trace, "step", s),
                    parent_span_id=root,
                    observation_type="llm",
                    name=f"chat {model}",
                    start_time=start,
                    end_time=max(start, min(start + _ms(step_ms), root_end)),
                    latency_ms=step_ms,
                    input=[{"role": "user", "content": entry["ask"]}],
                    output={"role": "assistant", "content": reply},
                    model=model,
                    provider=provider,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=tokens[share] - prompt_tokens,
                    total_tokens=tokens[share],
                    cost=costs[share] / COST_UNITS,
                    span_attributes={
                        "gen_ai.system": provider,
                        "gen_ai.request.model": model,
                    },
                )
            )
            continue
        arguments, result = CODING_TOOLS[kind]
        if kind == "run_tests" and entry["failed"]:
            result = CODING_FAILED_TESTS
        plan.spans.append(
            _tool(
                project,
                (kind, arguments, result),
                failed=s in errors,
                start=start,
                latency=step_ms,
                root_end=root_end,
                **ids,
                id=span_id(pid, trace, "step", s),
                parent_span_id=root,
            )
        )
    plan.traces.append(
        Trace(
            id=uuid.UUID(trace),
            project_id=pid,
            name=CODING_AGENT,
            metadata={"seeded_by": seed.SEED_MARK, "run": end.isoformat()},
            input=entry["ask"],
            output=reply,
            tags=[],
            created_at=started,
            updated_at=started,
        )
    )


# ── Every unit ──────────────────────────────────────────────────────────────
# With --every-unit, every unit the Topics rows count, both weeks, gets its
# rows, so Observe, the filters, Ask, New report and Build dataset read the
# population Topics counts. The units are kept while the Topics rows are
# made; their rows are built and written after the commit, this many spans
# built at a time.
EVERY_BATCH = 50_000
# The seeded project's metadata flag that its live rows are a whole run's:
# the next run buries them in ClickHouse itself (``bury_project``), whatever
# it writes.
EVERY_KEY = "seed_span_every"
EVERY_SAME_END = (
    "This --end's ClickHouse rows are live already. Every unit's rows are "
    "written once a --end: run again with --reset and a later --end (or "
    "none, for now)."
)
EVERY_REFUSED = (
    "Topics rows are saved; ClickHouse refused the spans ({reason}). Run "
    "again with --reset and a later --end (or none)."
)
# The seed's own statements are capped, so on a stack whose ClickHouse is
# small (the live one has 3 GiB) a statement of the seed's fails before the
# server has to stop someone else's read.
SEED_MEMORY = 600_000_000
BURY_SETTINGS = {
    "insert_allow_materialized_columns": 1,
    "async_insert": 0,
    "max_threads": 1,
    "max_insert_threads": 1,
    "max_block_size": 4096,
    "min_insert_block_size_rows": 4096,
    "min_insert_block_size_bytes": 0,
    "max_memory_usage": SEED_MEMORY,
}
EVERY_INSERT_SETTINGS = {
    **SPAN_INSERT_SETTINGS,
    "max_threads": 1,
    "max_insert_threads": 1,
    "max_memory_usage": SEED_MEMORY,
}
# Spans in one insert (each goes through the rollups' materialized views
# too, about 50 KB of memory a span), and a breath between inserts for the
# merges.
EVERY_INSERT = 1_000
EVERY_PAUSE = 0.25


# Each table's time column. A burial statement takes the rows of whole
# ten-minute buckets of it, at most about BURY_ROWS rows: a row written to
# spans costs ClickHouse about 50 KB while it goes in (its materialized
# views and projections), and the live stack gives ClickHouse 3 GiB.
BURY_SLICES = {
    "spans": "start_time",
    "trace_sessions": "first_seen",
    "end_users": "first_seen",
}
BURY_ROWS = 1_000
BURY_BUCKET = timedelta(minutes=10)
# Traces are removed, not buried: the trace dictionary (trace_dict) loads
# every row of traces, deleted or not, so buried traces of earlier runs
# would stay in ClickHouse's memory for good (about 1.3 KB a trace; a run of
# every unit writes hundreds of thousands).
# The rollups the spans feed through their materialized views (each hour's
# spans, each session's, each hour's traces) count every live span written
# and never a tombstone, so a buried run's spans would stay counted there
# for good: after a reseed, Observe and Ask counted three runs' traces. The
# project's rows of each go after its burial, and this run's spans count
# anew as they are written.
ROLLUPS = ("spans_hourly_rollup", "spans_per_session", "trace_count_rollup")
# What every reseed removes outright (``remove_project_rows``).
REMOVED = ("traces", *ROLLUPS)
# How often a removal's progress is read, in seconds, and how long it may
# take in all.
REMOVE_POLL = 1.0
REMOVE_WAIT = 1800


@dataclass(frozen=True)
class Budget:
    """How hard the seed's own statements may press the ClickHouse at hand
    (``budget_for``): rows in one insert, rows one burial statement takes,
    the memory one statement may use, and the seconds between span
    inserts."""

    insert: int
    bury: int
    memory: int
    pause: float
    # Processes building and writing the units' rows at once (1: this one).
    workers: int = 1
    # Whether an earlier run's spans are removed outright rather than buried
    # (``remove_project_rows``).
    purge: bool = False


# A small ClickHouse (the e2e stack gives it 3 GiB): small statements, with a
# breath between inserts for the merges, from this process alone.
SMALL_BUDGET = Budget(
    insert=EVERY_INSERT, bury=BURY_ROWS, memory=SEED_MEMORY, pause=EVERY_PAUSE
)
# A ClickHouse allowed at least ROOMY_MEMORY (the live stack's 30 GiB) takes
# inserts of ROOMY_INSERT spans, about 1 GB on the way in, and burials of
# ROOMY_BURY rows, which stream in small blocks, with no pause. One statement
# still uses at most a STATEMENT_SHARE of the server's memory, and never more
# than STATEMENT_MEMORY, so the reads it serves meanwhile keep theirs.
ROOMY_MEMORY = 8 * 2**30
ROOMY_INSERT = 20_000
ROOMY_BURY = 200_000
STATEMENT_SHARE = 8
STATEMENT_MEMORY = 4 * 2**30
# Building a span costs this process more than ClickHouse takes to write
# it, so on such a server ROOMY_WORKERS processes (at most one a CPU) build
# and write the units' rows at once, each statement still capped as above.
ROOMY_WORKERS = 6
SERVER_MEMORY = (
    "SELECT value FROM system.server_settings WHERE name = 'max_server_memory_usage'"
)


def budget_for(client) -> Budget:
    """The budget for the server ``client`` talks to, from the memory it is
    allowed (``max_server_memory_usage``): the small one when that is below
    ROOMY_MEMORY, unset (0) or cannot be read."""
    try:
        rows = client.query(SERVER_MEMORY).result_rows
        limit = int(rows[0][0])
    except Exception:  # noqa: BLE001 - an unread limit takes the small budget
        return SMALL_BUDGET
    if limit < ROOMY_MEMORY:
        return SMALL_BUDGET
    memory = min(limit // STATEMENT_SHARE, STATEMENT_MEMORY)
    workers = max(1, min(ROOMY_WORKERS, os.cpu_count() or 1))
    return Budget(
        insert=ROOMY_INSERT,
        bury=ROOMY_BURY,
        memory=memory,
        pause=0.0,
        workers=workers,
        purge=True,
    )


# A buried span keeps its tombstone in the table for good (no cleanup merge
# drops it), so each reseed added a run's worth (3.4 million at full size)
# for every read of the project to scan; after two reseeds the explainer's
# behaviour read hit its 1 GiB budget. A read without FINAL also counted a
# buried span until its part merged. On a roomy server an earlier run's
# spans (and any tombstones of runs before) are removed outright instead
# (``remove_project_rows``).
# Rows removed outright go through the app's own guarded remover, the one
# ``manage.py ch_trace_retention`` runs (``retention.execute``): in each
# partition that holds the project's rows, one mutation scoped to the
# project, waited for, and refused (so the run is refused, its Topics rows
# kept) while another mutation of the table is pending, on a replicated
# table without the retention cluster, or when the disk lacks three times
# the partition's size. The statements and their guards are that module's;
# the seed carries none of its own. Its tables are spans, traces and the
# rollups; sessions and end users are always buried.
PROJECT_PREDICATE = "project_id IN %(projects)s"


def _remover():
    """The native client the retention remover works with (``v2_client``)."""
    from tracer.services.clickhouse.v2 import retention

    return retention.v2_client()


def _project_partitions(client, table: str, project_id: str) -> list[tuple[str, int]]:
    """``[(partition id, bytes on disk)]`` of each partition of ``table``
    holding any row of the project, deleted or not. ``table`` comes only
    from the retention module's own list."""
    held = client.execute(
        f"SELECT DISTINCT _partition_id FROM {table} WHERE {PROJECT_PREDICATE}",
        {"projects": (project_id,)},
    )
    if not held:
        return []
    sizes = {
        str(partition): int(size)
        for partition, size in client.execute(
            "SELECT partition_id, sum(bytes_on_disk) FROM system.parts "
            "WHERE database = currentDatabase() AND table = %(table)s AND active "
            "GROUP BY partition_id",
            {"table": table},
        )
    }
    found = sorted(str(row[0]) for row in held)
    return [(partition, sizes.get(partition, 0)) for partition in found]


def remove_project_rows(project_id: str, tables: Iterable[str]) -> int:
    """Removes every row of the project from each of ``tables`` (names the
    retention module lists) that this ClickHouse has, partition by
    partition, through ``retention.execute``. Returns the partitions it
    removed rows from. Raises ``retention.RetentionRefused`` when a guard
    refuses."""
    from django.conf import settings

    from tracer.services.clickhouse.v2 import retention

    project_id = str(uuid.UUID(project_id))
    names = tuple(tables)
    cluster = getattr(settings, "TRACE_RETENTION_CH_CLUSTER", "") or ""
    client = _remover()
    done = 0
    try:
        present = {
            str(row[0])
            for row in client.execute(
                "SELECT name FROM system.tables "
                "WHERE database = currentDatabase() AND name IN %(names)s",
                {"names": names},
            )
        }
        for name in names:
            # A stack without the table (a rollup) has nothing to take out.
            if name not in present:
                continue
            table = retention.TABLES_BY_NAME[name]
            for partition, size in _project_partitions(client, name, project_id):
                retention.execute(
                    client,
                    retention.PartitionAction(
                        table,
                        partition,
                        "delete",
                        size,
                        org_count=1,
                        predicate=PROJECT_PREDICATE,
                        params={"projects": (project_id,)},
                    ),
                    cluster=cluster,
                    poll_seconds=REMOVE_POLL,
                    timeout_seconds=REMOVE_WAIT,
                )
                done += 1
    finally:
        client.disconnect()
    return done


def _bury_sql(table: str, columns: tuple[str, ...]) -> str:
    """One INSERT ... SELECT that writes the not-deleted rows of a project
    in ``table`` begun in one slice of time again with ``is_deleted = 1``
    and the burial's own newer version. It reads without FINAL, streaming in
    small blocks: a key with an older row not yet merged away gets the same
    tombstone twice, which the table keeps once. ``table`` and ``columns``
    come only from this module and the writers' own lists."""
    version = "_version" if "_version" in columns else "version"
    since = BURY_SLICES[table]
    picks = []
    for column in columns:
        if column == "is_deleted":
            picks.append("toUInt8(1)")
        elif column == "updated_at":
            picks.append("now64(6, 'UTC')")
        elif column == version == "_version":
            picks.append("{now:UInt64}")
        elif column == version:
            picks.append("fromUnixTimestamp64Micro({now_us:Int64}, 'UTC')")
        else:
            picks.append(column)
    return (
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"SELECT {', '.join(picks)} FROM {table} "
        "WHERE project_id = {project:UUID} AND is_deleted = 0 "
        f"AND {since} >= fromUnixTimestamp64Micro({{lo:Int64}}, 'UTC') "
        f"AND {since} < fromUnixTimestamp64Micro({{hi:Int64}}, 'UTC')"
    )


def _bury_windows(
    client, table: str, project_id: str, most: int = BURY_ROWS
) -> list[tuple]:
    """``[(start, end)]``: the project's not-deleted rows of ``table`` in
    windows of whole ten-minute buckets of about ``most`` rows each, from
    one count a bucket (no FINAL). A bucket larger than that is a window of
    its own."""
    since = BURY_SLICES[table]
    buckets = client.query(
        f"SELECT toUnixTimestamp(toStartOfTenMinutes({since})) AS bucket, count() "
        f"FROM {table} WHERE project_id = {{project:UUID}} AND is_deleted = 0 "
        "GROUP BY bucket ORDER BY bucket",
        parameters={"project": project_id},
    ).result_rows
    windows: list[tuple] = []
    low = high = None
    rows = 0
    for bucket, count in buckets:
        start = datetime.fromtimestamp(int(bucket), UTC)
        if low is not None and rows + int(count) > most:
            windows.append((low, high))
            low, rows = None, 0
        if low is None:
            low = start
        high = start + BURY_BUCKET
        rows += int(count)
    if low is not None:
        windows.append((low, high))
    return windows


def bury_project(client, project_id: str, budget: Budget = SMALL_BUDGET) -> int:
    """Takes an earlier run's rows of the seeded project out of ClickHouse.
    Every live session and end user, and on a small server every live span,
    is written again deleted, in ClickHouse itself: an INSERT ... SELECT for
    each window of about ``budget.bury`` rows a table holds
    (``_bury_windows``), scoped to the project, so each statement stays
    within the budget. Then the project's traces and its rows of the spans'
    rollups (``REMOVED``), and on a roomy server its spans, are removed
    outright (``remove_project_rows``). Returns the live spans taken out."""
    from tracer.services.clickhouse.v2.adapter import CH_INSERT_COLUMNS
    from tracer.services.clickhouse.v2.curated_writer import (
        _END_USER_COLUMNS,
        _TRACE_SESSION_COLUMNS,
    )

    found = client.query(
        "SELECT count() FROM spans "
        "WHERE project_id = {project:UUID} AND is_deleted = 0",
        parameters={"project": project_id},
    ).result_rows
    tables: tuple = (
        ("trace_sessions", _TRACE_SESSION_COLUMNS),
        ("end_users", _END_USER_COLUMNS),
    )
    if not budget.purge:
        spans = ("spans", (*CH_INSERT_COLUMNS, "trace_name", "_version"))
        tables = (spans, *tables)
    now = time.time_ns()
    settings = {**BURY_SETTINGS, "max_memory_usage": budget.memory}
    for table, columns in tables:
        sql = _bury_sql(table, columns)
        for low, high in _bury_windows(client, table, project_id, budget.bury):
            client.command(
                sql,
                parameters={
                    "project": project_id,
                    "now": now,
                    "now_us": now // 1000,
                    "lo": _micros(low),
                    "hi": _micros(high),
                },
                settings=settings,
            )
    removed = ("spans",) if budget.purge else ()
    remove_project_rows(project_id, (*removed, *REMOVED))
    return int(found[0][0]) if found else 0


class Every:
    """Keeps every unit of a spanned project, both weeks, as the seed makes
    it, and after the Topics rows are committed writes them to ClickHouse
    (``write``): the project's live rows of earlier runs buried first, then
    support-agent a session a unit and a trace a turn, coding-agent a trace
    a unit, each built as the newest units are (``build``), ``EVERY_BATCH``
    spans at a time. This week's units are also on ``plan.units``, as the
    Ask runs and the eval results read them. Offers draw nothing at random.
    """

    every_day = True

    def __init__(self, project_seed: seed.ProjectSeed, prompt: dict):
        self.project = project_seed.project
        self.spec = project_seed.spec
        self.timeline = project_seed.timeline
        self.prompt = prompt
        # The ClickHouse client ``write`` is handed; untyped, as elsewhere here.
        self.client: Any = None
        self.entries: list[dict] = []
        self.plan = Plan(self.project, self.spec, [], every=True)
        self.counts: Counter = Counter()
        self.first: datetime | None = None
        self.last: datetime | None = None
        self.types: dict | None = None
        self.version = 0
        self.buried = 0
        self.budget = SMALL_BUDGET

    def start(self) -> None:
        """Refuses a --end whose rows are live already, as writing them again
        would count them twice in the per-session rollups."""
        if self.timeline.end in live_runs(self.project):
            raise CommandError(EVERY_SAME_END)

    def offer(self, entry: dict) -> None:
        self.entries.append(entry)
        unit = SpanUnit(entry, self.project, self.spec)
        if int(entry.get("day", seed.WEEK)) >= seed.WEEK:
            self.plan.units.append(unit)
        else:
            self.plan.earlier.append(unit)

    def write(self, client) -> Published:
        """Takes out what earlier runs left live, writes every kept unit's
        rows and every end user, records this run as the project's one live
        run, and says what went in. Raises what ClickHouse raises."""
        self.client = client
        # Statements sized for the server at hand (``budget_for``).
        self.budget = budget_for(client)
        self.buried = bury_project(client, str(self.project.id), self.budget)
        self.version = time.time_ns()
        self.types = _span_types(client)
        end = self.timeline.end
        if self.budget.workers > 1:
            self._write_at_once(end)
        else:
            for entry in self.entries:
                unit = SpanUnit(entry, self.project, self.spec)
                build(self.plan, unit, self.prompt, end)
                if len(self.plan.spans) >= EVERY_BATCH:
                    self.flush()
            self.flush()
        self._end_users()
        record_runs(self.project, [end], every=True)
        until = self.last + timedelta(microseconds=1) if self.last else None
        return Published(
            name=self.spec.name,
            project_id=str(self.project.id),
            spans=self.counts["spans"],
            traces=self.counts["traces"],
            sessions=self.counts["sessions"],
            end_users=self.counts["end_users"],
            tombstoned=self.buried,
            since=self.first,
            until=until,
        )

    def flush(self) -> None:
        plan, budget = self.plan, self.budget
        self._took(_write_plan(self.client, plan, budget, self.version, self.types))

    def _took(self, done: dict) -> None:
        """Adds what one write put in to the run's counts and time span."""
        for key in ("spans", "traces", "sessions"):
            self.counts[key] += done[key]
        low, high = done["first"], done["last"]
        if low is not None:
            self.first = low if self.first is None else min(self.first, low)
            self.last = high if self.last is None else max(self.last, high)

    def _write_at_once(self, end) -> None:
        """Builds and writes the units' rows in ``budget.workers`` processes
        at once, ``WORKER_UNITS`` units a job, each process with its own
        ClickHouse client and the same version; their end users come back
        to this one, which writes them once (``_end_users``). The processes
        are started fresh (spawn), so none shares this one's database
        connections; they read and write ClickHouse only."""
        import multiprocessing

        from tracer.management.commands import _insights_demo_workers as workers

        job = {
            "project": self.project,
            "spec": self.spec.key,
            "prompt": self.prompt,
            "end": end,
            "version": self.version,
            "types": self.types,
            "budget": self.budget,
        }
        chunks = [
            self.entries[start : start + WORKER_UNITS]
            for start in range(0, len(self.entries), WORKER_UNITS)
        ]
        context = multiprocessing.get_context("spawn")
        with context.Pool(self.budget.workers, initializer=workers.ready) as pool:
            jobs = [(job, chunk) for chunk in chunks]
            for done in pool.imap_unordered(workers.write_units, jobs):
                self._took(done)
                for user in done["end_users"]:
                    kept = self.plan.end_users.get(user.user_id)
                    if kept is None or user.created_at < kept.created_at:
                        self.plan.end_users[user.user_id] = user

    def _end_users(self) -> None:
        from tracer.services.clickhouse.v2.curated_writer import (
            _END_USER_COLUMNS,
            end_user_to_row,
        )

        users = list(self.plan.end_users.values())
        step = self.budget.insert
        for start in range(0, len(users), step):
            self.client.insert(
                "end_users",
                [end_user_to_row(user) for user in users[start : start + step]],
                column_names=list(_END_USER_COLUMNS),
                settings={"async_insert": 0, "max_memory_usage": self.budget.memory},
            )
        self.counts["end_users"] = len(users)


# Units a worker process builds and writes in one job (``_write_units``).
WORKER_UNITS = 5_000


def _write_plan(client, plan: Plan, budget: Budget, version: int, types) -> dict:
    """Writes a plan's built spans, traces and sessions with ``client`` and
    empties them. Returns how many of each went in, and the first and last
    span's start (None when there were no spans)."""
    from tracer.services.clickhouse.v2.adapter import (
        CH_INSERT_COLUMNS,
        adapt,
        row_to_tuple,
    )
    from tracer.services.clickhouse.v2.curated_writer import (
        _TRACE_SESSION_COLUMNS,
        trace_session_to_row,
    )
    from tracer.services.clickhouse.v2.trace_writer import (
        _TRACE_COLUMNS,
        _trace_to_row,
    )

    done = {
        "spans": len(plan.spans),
        "traces": len(plan.traces),
        "sessions": len(plan.sessions),
        "first": None,
        "last": None,
    }
    if plan.spans:
        starts = [span["start_time"] for span in plan.spans]
        done["first"], done["last"] = min(starts), max(starts)
        rows = [(span, row_to_tuple(adapt(span))) for span in plan.spans]
        _insert_spans(
            client,
            rows,
            CH_INSERT_COLUMNS,
            version,
            types=types,
            batch=budget.insert,
            settings={**EVERY_INSERT_SETTINGS, "max_memory_usage": budget.memory},
            pause=budget.pause,
        )
    settings = {"async_insert": 0, "max_memory_usage": budget.memory}
    for start in range(0, len(plan.traces), budget.insert):
        chunk = plan.traces[start : start + budget.insert]
        client.insert(
            "traces",
            [_trace_to_row(trace) for trace in chunk],
            column_names=list(_TRACE_COLUMNS),
            settings=settings,
        )
    if plan.sessions:
        client.insert(
            "trace_sessions",
            [trace_session_to_row(session) for session in plan.sessions],
            column_names=list(_TRACE_SESSION_COLUMNS),
            settings=settings,
        )
    plan.spans, plan.traces, plan.sessions = [], [], []
    return done


def _write_units(args) -> dict:
    """A worker's job: builds one share of a project's units, as
    ``Every.write`` does, writes their rows with its own client, and returns
    what went in with the end users it met."""
    job, entries = args
    spec = next(s for s in seed.PROJECTS if s.key == job["spec"])
    project, budget = job["project"], job["budget"]
    plan = Plan(project, spec, [], every=True)
    totals = {"spans": 0, "traces": 0, "sessions": 0, "first": None, "last": None}

    def took(done: dict) -> None:
        for key in ("spans", "traces", "sessions"):
            totals[key] += done[key]
        if done["first"] is not None:
            totals["first"] = min(filter(None, (totals["first"], done["first"])))
            totals["last"] = max(filter(None, (totals["last"], done["last"])))

    with _client() as client:
        for entry in entries:
            build(plan, SpanUnit(entry, project, spec), job["prompt"], job["end"])
            if len(plan.spans) >= EVERY_BATCH:
                took(_write_plan(client, plan, budget, job["version"], job["types"]))
        took(_write_plan(client, plan, budget, job["version"], job["types"]))
    return {**totals, "end_users": list(plan.end_users.values())}


def every_for(project_seed: seed.ProjectSeed, prompt: dict) -> Every | None:
    """The keeper of every unit of a project that gets spans (a --end whose
    rows are live refused); None for a project that gets none."""
    if project_seed.spec.key not in SPANNED:
        return None
    writer = Every(project_seed, prompt)
    writer.start()
    return writer


def write_every(writers: list[Every], timeline: seed.Timeline) -> list[Published]:
    """Writes each project's kept units to ClickHouse, after the Topics rows
    are committed (``Every.write``). Any failure raises a CommandError that
    says the Topics rows are saved and how to finish; the projects record
    this run, so the next run buries whatever this one left."""
    if not writers:
        return []
    try:
        with _client() as client:
            return [writer.write(client) for writer in writers]
    except Exception as exc:
        raise CommandError(EVERY_REFUSED.format(reason=_reason(exc))) from exc


# ── Publication ─────────────────────────────────────────────────────────────
def publish(plans: list[Plan], timeline: seed.Timeline) -> list[Published]:
    """Writes every plan's rows to ClickHouse, after the Topics rows are
    committed, reading each project's live rows around every run it records.
    A project whose live rows are a whole run's (``EVERY_KEY``) has them
    buried first, in ClickHouse itself. Any failure raises a CommandError
    that says the Topics rows are saved and how to finish, and leaves the
    record as it was. Once all is written, each project records only this
    run, or none when it got no spans."""
    if not plans:
        return []
    end = timeline.end
    try:
        with _client() as client:
            published = []
            budget = budget_for(client)
            for plan in plans:
                if (plan.project.metadata or {}).get(EVERY_KEY):
                    bury_project(client, str(plan.project.id), budget)
                    plan.runs = []
                published.append(_publish(client, plan, look_window(plan.runs, end)))
    except Exception as exc:
        raise CommandError(
            REFUSED.format(reason=_reason(exc), end=end.isoformat())
        ) from exc
    for plan in plans:
        record_runs(plan.project, [end] if plan.spans else [])
    return published


def _client():
    """One ClickHouse client for the whole publication, as the onboarding
    demo publisher opens one."""
    from clickhouse_connect import get_client

    from tracer.services.clickhouse.v2 import get_v2_config

    config = get_v2_config()
    return get_client(
        host=config["host"],
        port=config["http_port"],
        username=config["user"],
        password=config["password"] or "",
        database=config["database"],
    )


def _reason(exc: Exception) -> str:
    text = str(exc).strip().splitlines()
    head = text[0][:200] if text else ""
    return f"{type(exc).__name__}: {head}" if head else type(exc).__name__


def _rfc3339(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _micros(value: datetime) -> int:
    return round(value.astimezone(UTC).timestamp() * 1_000_000)


def _hour(value: datetime) -> int:
    hour = value.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return int(hour.timestamp())


def _service(span: dict) -> str:
    return str((span.get("resource_attributes") or {}).get("service.name") or "")


def span_key(span: dict) -> SpanKey:
    return (
        str(span["trace_id"]),
        str(span["id"]),
        str(span["observation_type"]),
        _service(span),
        _hour(span["start_time"]),
    )


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _window_params(project_id: str, window: tuple[datetime, datetime]) -> dict:
    return {
        "project": project_id,
        "lo": _micros(window[0]),
        "hi": _micros(window[1]),
    }


def _live_spans(
    client, project_id: str, window: tuple[datetime, datetime]
) -> tuple[dict[str, set[SpanKey]], int]:
    """The project's live span keys in the window, by trace, and the newest
    version among them. Reads only the seed's own project."""
    rows = client.query(
        "SELECT trace_id, id, observation_type, service_name, "
        "toUnixTimestamp(toStartOfHour(start_time)) AS hour, _version "
        "FROM spans FINAL "
        "WHERE project_id = {project:UUID} "
        "AND start_time >= fromUnixTimestamp64Micro({lo:Int64}, 'UTC') "
        "AND start_time < fromUnixTimestamp64Micro({hi:Int64}, 'UTC') "
        "AND is_deleted = 0",
        parameters=_window_params(project_id, window),
    ).result_rows
    live: dict[str, set[SpanKey]] = defaultdict(set)
    newest = 0
    for trace, span, kind, service, hour, version in rows:
        key = (str(trace), str(span), str(kind), str(service), int(hour))
        live[str(trace)].add(key)
        newest = max(newest, int(version or 0))
    return live, newest


def _live_ids(
    client,
    table: str,
    column: str,
    since: str,
    project_id: str,
    window: tuple[datetime, datetime],
) -> set[str]:
    """The ids of a table's live rows of the project that began in the window.
    ``table``, ``column`` and ``since`` come only from this module."""
    rows = client.query(
        f"SELECT toString({column}) FROM {table} FINAL "
        "WHERE project_id = {project:UUID} AND is_deleted = 0 "
        f"AND {since} >= fromUnixTimestamp64Micro({{lo:Int64}}, 'UTC') "
        f"AND {since} < fromUnixTimestamp64Micro({{hi:Int64}}, 'UTC')",
        parameters=_window_params(project_id, window),
    ).result_rows
    return {str(row[0]) for row in rows}


def _bury(
    client,
    table: str,
    columns: tuple[str, ...],
    column: str,
    project_id: str,
    ids: set[str],
) -> int:
    """Writes the live rows of these ids again with ``is_deleted = 1`` and a
    newer version, read back whole so each lands on its own key and
    partition. ``table`` and ``column`` come only from this module."""
    version_column = "_version" if "_version" in columns else "version"
    deleted_at = columns.index("is_deleted")
    version_at = columns.index(version_column)
    updated_at = columns.index("updated_at") if "updated_at" in columns else None
    ordered = sorted(ids)
    buried = 0
    for start in range(0, len(ordered), ID_BATCH):
        rows = client.query(
            f"SELECT {', '.join(columns)} FROM {table} FINAL "
            "WHERE project_id = {project:UUID} AND is_deleted = 0 "
            f"AND has({{ids:Array(String)}}, toString({column}))",
            parameters={
                "project": project_id,
                "ids": ordered[start : start + ID_BATCH],
            },
        ).result_rows
        if not rows:
            continue
        now = datetime.now(UTC)
        out = []
        for row in rows:
            values = list(row)
            values[deleted_at] = 1
            old = values[version_at]
            if version_column == "_version":
                values[version_at] = max(time.time_ns(), int(old or 0) + 1)
            else:
                floor = _aware(old) + timedelta(microseconds=1) if old else now
                values[version_at] = max(now, floor)
            if updated_at is not None:
                values[updated_at] = now
            out.append(values)
        client.insert(
            table, out, column_names=list(columns), settings={"async_insert": 0}
        )
        buried += len(out)
    return buried


def _tombstone(project_id: str, trace_ids: list[str], live: dict) -> int:
    """Tombstones every live span of these traces with the app's own
    insert-only helper, ``ID_BATCH`` traces a call."""
    from tracer.services.clickhouse.v2 import collector_tombstones

    written = 0
    for start in range(0, len(trace_ids), ID_BATCH):
        chunk = trace_ids[start : start + ID_BATCH]
        # Spans of these traces outside the window count too, so the limit
        # leaves room over the ones read.
        limit = 2 * sum(len(live.get(trace, ())) for trace in chunk) + 100
        written += collector_tombstones.tombstone_spans(project_id, chunk, limit=limit)
    return written


def _publish(client, plan: Plan, window: tuple[datetime, datetime]) -> Published:
    from tracer.services.clickhouse.v2.adapter import (
        CH_INSERT_COLUMNS,
        adapt,
        row_to_tuple,
    )
    from tracer.services.clickhouse.v2.curated_writer import (
        _END_USER_COLUMNS,
        _TRACE_SESSION_COLUMNS,
        end_user_to_row,
        trace_session_to_row,
    )
    from tracer.services.clickhouse.v2.trace_writer import _TRACE_COLUMNS, _trace_to_row

    project_id = str(plan.project.id)
    # Built before anything is written, so a row the adapter refuses stops the
    # publication before its first insert.
    spans = [(span, span_key(span), row_to_tuple(adapt(span))) for span in plan.spans]
    wanted: dict[str, set[SpanKey]] = defaultdict(set)
    for _, key, _ in spans:
        wanted[key[0]].add(key)

    live, newest = _live_spans(client, project_id, window)
    # A trace with a live span the new rows lack is replaced whole: its spans
    # are tombstoned and all its new ones written. A trace whose live spans
    # are a part of the new ones only gets the rest.
    stale = sorted(trace for trace, keys in live.items() if keys - wanted[trace])
    tombstoned = _tombstone(project_id, stale, live) if stale else 0
    redo = set(stale)

    traces = {str(trace.id): trace for trace in plan.traces}
    sessions = {str(session.id): session for session in plan.sessions}
    users = {str(user.id): user for user in plan.end_users.values()}
    live_traces = _live_ids(client, "traces", "id", "created_at", project_id, window)
    live_sessions = _live_ids(
        client, "trace_sessions", "trace_session_id", "first_seen", project_id, window
    )
    live_users = _live_ids(
        client, "end_users", "end_user_id", "first_seen", project_id, window
    )
    _bury(client, "traces", _TRACE_COLUMNS, "id", project_id, live_traces - set(traces))
    _bury(
        client,
        "trace_sessions",
        _TRACE_SESSION_COLUMNS,
        "trace_session_id",
        project_id,
        live_sessions - set(sessions),
    )
    _bury(
        client,
        "end_users",
        _END_USER_COLUMNS,
        "end_user_id",
        project_id,
        live_users - set(users),
    )

    new_traces = [
        trace for key, trace in traces.items() if key not in live_traces or key in redo
    ]
    new_sessions = [s for key, s in sessions.items() if key not in live_sessions]
    new_users = [u for key, u in users.items() if key not in live_users]
    new_spans = [
        (span, row)
        for span, key, row in spans
        if key[0] in redo or key not in live.get(key[0], ())
    ]
    if new_traces:
        client.insert(
            "traces",
            [_trace_to_row(trace) for trace in new_traces],
            column_names=list(_TRACE_COLUMNS),
            settings={"async_insert": 0},
        )
    if new_sessions:
        client.insert(
            "trace_sessions",
            [trace_session_to_row(session) for session in new_sessions],
            column_names=list(_TRACE_SESSION_COLUMNS),
            settings={"async_insert": 0},
        )
    if new_users:
        client.insert(
            "end_users",
            [end_user_to_row(user) for user in new_users],
            column_names=list(_END_USER_COLUMNS),
            settings={"async_insert": 0},
        )
    if new_spans:
        _insert_spans(client, new_spans, CH_INSERT_COLUMNS, newest)
    since_until = plan.window()
    return Published(
        name=plan.spec.name,
        project_id=project_id,
        spans=len(new_spans),
        traces=len(new_traces),
        sessions=len(new_sessions),
        end_users=len(new_users),
        tombstoned=tombstoned,
        since=since_until[0] if since_until else None,
        until=since_until[1] if since_until else None,
    )


def _span_types(client) -> dict[str, str]:
    """The server's own type of each column of ``spans``."""
    return {
        column["name"]: column["type"]
        for column in client.query("DESCRIBE TABLE spans").named_results()
    }


def _insert_spans(
    client,
    rows: list[tuple[dict, tuple]],
    columns: tuple[str, ...],
    newest: int,
    *,
    types: dict[str, str] | None = None,
    batch: int = INSERT_BATCH,
    settings: dict | None = None,
    pause: float = 0.0,
) -> None:
    """Inserts spans as the onboarding publisher does: with the trace's name
    (its dictionary may not hold a new trace yet) and the server's own column
    types (the client's lookup leaves materialized columns out). Every row
    carries one version newer than any span read live, so a span written
    again after its tombstone is the one that stays. ``pause`` seconds pass
    between inserts."""
    names = [*columns, "trace_name", "_version"]
    if types is None:
        types = _span_types(client)
    version = max(time.time_ns(), newest + 2)
    for start in range(0, len(rows), batch):
        if pause and start:
            time.sleep(pause)
        client.insert(
            "spans",
            [
                (*row, span["trace_name"], version)
                for span, row in rows[start : start + batch]
            ],
            column_names=names,
            column_type_names=[types[name] for name in names],
            settings=settings or SPAN_INSERT_SETTINGS,
        )
