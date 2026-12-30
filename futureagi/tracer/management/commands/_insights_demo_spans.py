"""TrajectDB rows for the Insights demo seed (``seed_insights_demo``).

The seed's Topics rows are read straight from Postgres, but everything behind
the transcript drawer, the hub filters, Split by, Ask and Observe reads
TrajectDB. This module writes a bounded, deterministic set of rows there:
spans, traces, trace sessions and end users, shaped as collector ingest
writes them. No Postgres trace or span row is written, as the collector
writes none either.

With ``--every-unit`` (``Every``), every unit the Topics rows count gets its
rows instead, both weeks, so every view reads the population Topics counts.
The units are kept while the Topics rows are made and written after the
commit, in inserts of a few MiB.

Such a run is written once to a project id: erasing millions of spans to
write them again holds the server's write lock for each trace. A ``--reset``
therefore retires the project and writes a new copy of it under a new id
(``spent``, ``seed_insights_demo.replace_project``). The retired copy's rows
are not removed: they stay in TrajectDB, where they keep costing storage. Each
reset adds another run's worth.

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

Publication runs after the Topics rows are committed, through the adapter every
write to TrajectDB uses (``trajectdb.writers``). Each seeded project
records the ``--end`` of every run whose rows may still be live (``RUNS_KEY``
in its metadata, which a reset keeps): this run's goes in with the commit,
and once publication succeeds only the run now live is left. With
``--span-units``, publication first reads what is live for the project around
every recorded run. A trace with live spans that the new rows do not have is
erased (``writers.deletes.clear_traces``) and written again; trace, session
and end-user rows no longer seeded are hidden; and only rows
not already live are inserted. A project that gets no spans this run, but has
a recorded run, is published empty, so its earlier rows go. A rerun with the
same ``--end`` therefore writes nothing twice, and another ``--end``, or
``--span-units 0``, replaces every run before. With no recorded run and no
spans to write, nothing is read or written.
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
# Live spans read at a time.
READ_PAGE = 20_000
# Where an earlier run's spans are looked for: its 14 days and a day over.
LOOK_BACK = timedelta(days=15)
# The seeded project's metadata key that holds, as ISO times, the --end of
# every run whose TrajectDB rows may still be live.
RUNS_KEY = "seed_span_runs"
# The seeded project's metadata flag that a run's spans were written, or may
# have been. It stays when ``RUNS_KEY`` is cleared.
WRITTEN_KEY = "seed_span_written"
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
    "Topics rows are saved; TrajectDB refused the spans ({reason}). Run again "
    "with --reset --end {end}."
)
# A live span: (trace id, span id, start in epoch nanoseconds).
SpanKey = tuple[str, str, int]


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
    # already in TrajectDB.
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
    earlier run erased (``tombstoned``)."""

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
            f"{self.name}: TrajectDB got {self.spans:,} spans, {self.traces:,} "
            f"traces{sessions} and {self.end_users:,} end users; "
            f"{self.tombstoned:,} spans of an earlier run were erased."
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
    def failure_present(self) -> bool:
        return bool(self.entry["failed"])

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
    """The ``--end`` of every run whose rows may still be live in TrajectDB,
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
        metadata[WRITTEN_KEY] = True
    else:
        metadata.pop(RUNS_KEY, None)
    if every and kept:
        metadata[EVERY_KEY] = True
    else:
        metadata.pop(EVERY_KEY, None)
    Project._base_manager.filter(pk=project.pk).update(metadata=metadata)
    project.metadata = metadata


def spent(project: Project, every: bool) -> bool:
    """Whether a run may not write to this project's id again, so the seed
    retires it and writes a new copy: its rows are a whole run's
    (``EVERY_KEY``), or this run writes every unit (``every``) and any run
    wrote spans before. A project no run wrote spans to keeps its id."""
    metadata = project.metadata or {}
    if metadata.get(EVERY_KEY):
        return True
    return every and bool(metadata.get(WRITTEN_KEY) or live_runs(project))


def note_run(seeds: list[seed.ProjectSeed]) -> None:
    """Adds this run's ``--end`` to each project that gets spans. Called in
    the Topics rows' transaction, before TrajectDB is written, so rows a
    refusal leaves behind are known to the next run. A project whose every
    unit is written (``Every``) is marked so."""
    for project_seed in seeds:
        picker = project_seed.picker
        if isinstance(picker, Picker | Every):
            project = project_seed.project
            record_runs(
                project,
                [*live_runs(project), project_seed.timeline.end],
                every=isinstance(picker, Every),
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
# The seeded project's metadata flag that its rows are a whole run's: the
# next reset retires the project and writes a new copy (``spent``).
EVERY_KEY = "seed_span_every"
EVERY_REFUSED = (
    "Topics rows are saved; TrajectDB refused the spans ({reason}). Run "
    "again with --reset: it writes new copies of these projects, and what "
    "this run wrote stays in TrajectDB."
)
# Processes that build and write the units' rows at once, at most one a CPU:
# building a span costs more than storing it. Each sends inserts of a few MiB
# (the client cuts them), one at a time.
WORKERS = 4


class Every:
    """Keeps every unit of a spanned project, both weeks, as the seed makes
    it, and after the Topics rows are committed writes them to TrajectDB
    (``write``): support-agent a session a unit and a trace a turn,
    coding-agent a trace a unit, each built as the newest units are
    (``build``), ``EVERY_BATCH`` spans at a time. The project is one no run
    has written spans to (``spent``), so nothing is read or replaced first.
    This week's units are also on ``plan.units``, as the Ask runs and the eval
    results read them. Offers draw nothing at random.
    """

    every_day = True

    def __init__(self, project_seed: seed.ProjectSeed, prompt: dict):
        self.project = project_seed.project
        self.spec = project_seed.spec
        self.timeline = project_seed.timeline
        self.prompt = prompt
        # The TrajectDB client ``write`` is handed; untyped, as elsewhere here.
        self.client: Any = None
        self.entries: list[dict] = []
        self.plan = Plan(self.project, self.spec, [], every=True)
        self.counts: Counter = Counter()
        self.first: datetime | None = None
        self.last: datetime | None = None
        self.version = 0
        self.workers = max(1, min(WORKERS, os.cpu_count() or 1))

    def offer(self, entry: dict) -> None:
        self.entries.append(entry)
        unit = SpanUnit(entry, self.project, self.spec)
        if int(entry.get("day", seed.WEEK)) >= seed.WEEK:
            self.plan.units.append(unit)
        else:
            self.plan.earlier.append(unit)

    def write(self, client) -> Published:
        """Writes every kept unit's rows and every end user, and says what
        went in. Raises what TrajectDB raises."""
        self.client = client
        self.version = time.time_ns()
        end = self.timeline.end
        if self.workers > 1:
            self._write_at_once(end)
        else:
            for entry in self.entries:
                unit = SpanUnit(entry, self.project, self.spec)
                build(self.plan, unit, self.prompt, end)
                if len(self.plan.spans) >= EVERY_BATCH:
                    self.flush()
            self.flush()
        self._end_users()
        until = self.last + timedelta(microseconds=1) if self.last else None
        return Published(
            name=self.spec.name,
            project_id=str(self.project.id),
            spans=self.counts["spans"],
            traces=self.counts["traces"],
            sessions=self.counts["sessions"],
            end_users=self.counts["end_users"],
            tombstoned=0,
            since=self.first,
            until=until,
        )

    def flush(self) -> None:
        self._took(_write_plan(self.client, self.plan, self.version))

    def _took(self, done: dict) -> None:
        """Adds what one write put in to the run's counts and time span."""
        for key in ("spans", "traces", "sessions"):
            self.counts[key] += done[key]
        low, high = done["first"], done["last"]
        if low is not None:
            self.first = low if self.first is None else min(self.first, low)
            self.last = high if self.last is None else max(self.last, high)

    def _write_at_once(self, end) -> None:
        """Builds and writes the units' rows in ``workers`` processes at once,
        ``WORKER_UNITS`` units a job, each process with its own TrajectDB
        client and the same version; their end users come back to this one,
        which writes them once (``_end_users``). The processes are started
        fresh (spawn), so none shares this one's database connections; they
        read and write TrajectDB only."""
        import multiprocessing

        from tracer.management.commands import _insights_demo_workers as workers

        job = {
            "project": self.project,
            "spec": self.spec.key,
            "prompt": self.prompt,
            "end": end,
            "version": self.version,
        }
        chunks = [
            self.entries[start : start + WORKER_UNITS]
            for start in range(0, len(self.entries), WORKER_UNITS)
        ]
        context = multiprocessing.get_context("spawn")
        with context.Pool(self.workers, initializer=workers.ready) as pool:
            jobs = [(job, chunk) for chunk in chunks]
            for done in pool.imap_unordered(workers.write_units, jobs):
                self._took(done)
                for user in done["end_users"]:
                    kept = self.plan.end_users.get(user.user_id)
                    if kept is None or user.created_at < kept.created_at:
                        self.plan.end_users[user.user_id] = user

    def _end_users(self) -> None:
        users = list(self.plan.end_users.values())
        self.client.insert_rows(
            "curated_end_users", (_user_row(user, self.version) for user in users)
        )
        self.counts["end_users"] = len(users)


# Units a worker process builds and writes in one job (``_write_units``).
WORKER_UNITS = 5_000


def _span_row(span: dict, version: int) -> dict:
    """A span's row at ``version``: newer than any run's before it, so a span
    written again under the same id is the one that stays."""
    from tracer.services.trajectdb.writers.adapter import span_row

    row = span_row(span, ingested_at_ns=time.time_ns())
    return {**row, "_version": version}


def _session_row(session: TraceSession, version: int) -> dict:
    from tracer.services.trajectdb.writers.dimensions import (
        CuratedSession,
        session_row,
    )

    return session_row(
        CuratedSession(session.project_id, session.id, session.name or ""),
        version_ns=version,
        first_seen=session.created_at,
    )


def _user_row(user: EndUser, version: int) -> dict:
    from tracer.services.trajectdb.writers.dimensions import (
        CuratedEndUser,
        end_user_row,
    )

    row = end_user_row(
        CuratedEndUser(
            project_id=user.project_id,
            end_user_id=user.id,
            organization_id=user.organization_id,
            user_id=user.user_id,
            user_id_type=user.user_id_type,
            user_id_hash=user.user_id_hash,
            metadata=user.metadata,
        ),
        version_ns=version,
        first_seen=user.created_at,
    )
    # Also for a user with neither a hash nor metadata: an earlier run's delete
    # marker must not outlive it.
    return {**row, "version": version}


def _write_plan(client, plan: Plan, version: int) -> dict:
    """Writes a plan's built spans, traces and sessions with ``client`` and
    empties them. Returns how many of each went in, and the first and last
    span's start (None when there were no spans)."""
    from tracer.services.trajectdb.writers.adapter import trace_row
    from tracer.services.trajectdb.writers.traces import insert_trace_rows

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
        client.insert_rows("spans", (_span_row(span, version) for span in plan.spans))
    insert_trace_rows(
        (trace_row(trace, version_ns=version) for trace in plan.traces), client=client
    )
    client.insert_rows(
        "curated_trace_sessions",
        (_session_row(session, version) for session in plan.sessions),
    )
    plan.spans, plan.traces, plan.sessions = [], [], []
    return done


def _write_units(args) -> dict:
    """A worker's job: builds one share of a project's units, as
    ``Every.write`` does, writes their rows with its own client, and returns
    what went in with the end users it met."""
    job, entries = args
    spec = next(s for s in seed.PROJECTS if s.key == job["spec"])
    project, version = job["project"], job["version"]
    plan = Plan(project, spec, [], every=True)
    totals = {"spans": 0, "traces": 0, "sessions": 0, "first": None, "last": None}

    def took(done: dict) -> None:
        for key in ("spans", "traces", "sessions"):
            totals[key] += done[key]
        if done["first"] is not None:
            totals["first"] = min(filter(None, (totals["first"], done["first"])))
            totals["last"] = max(filter(None, (totals["last"], done["last"])))

    client = _client()
    for entry in entries:
        build(plan, SpanUnit(entry, project, spec), job["prompt"], job["end"])
        if len(plan.spans) >= EVERY_BATCH:
            took(_write_plan(client, plan, version))
    took(_write_plan(client, plan, version))
    return {**totals, "end_users": list(plan.end_users.values())}


def every_for(project_seed: seed.ProjectSeed, prompt: dict) -> Every | None:
    """The keeper of every unit of a project that gets spans; None for a
    project that gets none."""
    if project_seed.spec.key not in SPANNED:
        return None
    return Every(project_seed, prompt)


def write_every(writers: list[Every], timeline: seed.Timeline) -> list[Published]:
    """Writes each project's kept units to TrajectDB, after the Topics rows
    are committed (``Every.write``). Any failure raises a CommandError that
    says the Topics rows are saved and how to finish; the projects record
    this run, so the next reset leaves them and writes new copies."""
    if not writers:
        return []
    try:
        client = _client()
        return [writer.write(client) for writer in writers]
    except Exception as exc:
        raise CommandError(EVERY_REFUSED.format(reason=_reason(exc))) from exc


# ── Publication ─────────────────────────────────────────────────────────────
def publish(plans: list[Plan], timeline: seed.Timeline) -> list[Published]:
    """Writes every plan's rows to TrajectDB, after the Topics rows are
    committed, reading each project's live rows around every run it records.
    Any failure raises a CommandError that says the Topics rows are saved and
    how to finish, and leaves the record as it was. Once all is written, each
    project records only this run, or none when it got no spans."""
    if not plans:
        return []
    end = timeline.end
    try:
        client = _client()
        published = [
            _publish(client, plan, look_window(plan.runs, end)) for plan in plans
        ]
    except Exception as exc:
        raise CommandError(
            REFUSED.format(reason=_reason(exc), end=end.isoformat())
        ) from exc
    for plan in plans:
        record_runs(plan.project, [end] if plan.spans else [])
    return published


def _client():
    """This process's TrajectDB client."""
    from tracer.services.trajectdb.client import get_trajectdb_client

    return get_trajectdb_client()


def _reason(exc: Exception) -> str:
    text = str(exc).strip().splitlines()
    head = text[0][:200] if text else ""
    return f"{type(exc).__name__}: {head}" if head else type(exc).__name__


def _rfc3339(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def span_key(span: dict) -> SpanKey:
    from tracer.services.trajectdb.writers.adapter import epoch_ns

    start = _aware(span["start_time"]).astimezone(UTC)
    return str(span["trace_id"]), str(span["id"]), epoch_ns(start)


def _live_spans(
    client, project_id: str, window: tuple[datetime, datetime]
) -> dict[str, set[SpanKey]]:
    """The project's live span keys in the window, by trace. Reads only the
    seed's own project."""
    from tracer.services.trajectdb.writers.adapter import epoch_ns

    live: dict[str, set[SpanKey]] = defaultdict(set)
    low, high = (epoch_ns(edge.astimezone(UTC)) for edge in window)
    after = ("", "")
    while True:
        rows = client.query(
            """
            SELECT trace_id, span_id, start_ns
            FROM spans
            WHERE project_id = {project:String}
              AND start_ns >= {lo:Int64} AND start_ns < {hi:Int64}
              AND (trace_id > {trace:String}
                   OR (trace_id = {trace:String} AND span_id > {span:String}))
            ORDER BY trace_id, span_id
            LIMIT {page:UInt32}
            """,
            {
                "project": project_id,
                "lo": low,
                "hi": high,
                "trace": after[0],
                "span": after[1],
                "page": READ_PAGE,
            },
        ).rows
        for trace, span, start in rows:
            live[str(trace)].add((str(trace), str(span), int(start)))
        if len(rows) < READ_PAGE:
            return live
        after = (str(rows[-1][0]), str(rows[-1][1]))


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
    from tracer.services.trajectdb.params import datetime_text

    # A time is stored as text of one width, which orders as the time does.
    rows = client.query(
        f"SELECT {column} FROM {table} FINAL "
        "WHERE project_id = {project:String} AND is_deleted = 0 "
        f"AND {since} >= {{lo:String}} AND {since} < {{hi:String}}",
        {
            "project": project_id,
            "lo": datetime_text(window[0]),
            "hi": datetime_text(window[1]),
        },
    ).rows
    return {str(row[0]) for row in rows}


def _bury(
    client, table: str, column: str, project_id: str, ids: set[str], version: int
) -> None:
    """Hides the live rows of these ids: a row of the same key with
    ``is_deleted = 1`` and a newer version. ``table`` and ``column`` come only
    from this module."""
    client.insert_rows(
        table,
        (
            {
                "project_id": project_id,
                column: row_id,
                "version": version,
                "is_deleted": 1,
            }
            for row_id in sorted(ids)
        ),
    )


def _publish(client, plan: Plan, window: tuple[datetime, datetime]) -> Published:
    from tracer.services.trajectdb.writers import deletes
    from tracer.services.trajectdb.writers.adapter import trace_row
    from tracer.services.trajectdb.writers.traces import insert_trace_rows

    project_id = str(plan.project.id)
    version = time.time_ns()
    # Built before anything is written, so a row the adapter refuses stops the
    # publication before its first insert.
    spans = [(span_key(span), _span_row(span, version)) for span in plan.spans]
    wanted: dict[str, set[str]] = defaultdict(set)
    for key, _ in spans:
        wanted[key[0]].add(key[1])

    live = _live_spans(client, project_id, window)
    # A trace with a live span the new rows lack is replaced whole: its spans
    # are erased and all its new ones written. Otherwise only the spans that
    # are missing, or that start at another time, are written.
    stale = sorted(
        trace
        for trace, keys in live.items()
        if {span for _, span, _ in keys} - wanted[trace]
    )
    tombstoned = deletes.clear_traces(project_id, stale, client=client)
    redo = set(stale)

    traces = {str(trace.id): trace for trace in plan.traces}
    sessions = {str(session.id): session for session in plan.sessions}
    users = {str(user.id): user for user in plan.end_users.values()}
    tables = {
        "curated_traces": ("trace_id", "created_at", traces),
        "curated_trace_sessions": ("trace_session_id", "first_seen", sessions),
        "curated_end_users": ("end_user_id", "first_seen", users),
    }
    had: dict[str, set[str]] = {}
    for table, (column, since, rows) in tables.items():
        had[table] = _live_ids(client, table, column, since, project_id, window)
        _bury(client, table, column, project_id, had[table] - set(rows), version)

    new_traces = [
        trace
        for key, trace in traces.items()
        if key not in had["curated_traces"] or key in redo
    ]
    new_sessions = [
        s for key, s in sessions.items() if key not in had["curated_trace_sessions"]
    ]
    new_users = [u for key, u in users.items() if key not in had["curated_end_users"]]
    new_spans = [
        row for key, row in spans if key[0] in redo or key not in live.get(key[0], ())
    ]
    insert_trace_rows(
        (trace_row(trace, version_ns=version) for trace in new_traces), client=client
    )
    client.insert_rows(
        "curated_trace_sessions", (_session_row(s, version) for s in new_sessions)
    )
    client.insert_rows("curated_end_users", (_user_row(u, version) for u in new_users))
    client.insert_rows("spans", new_spans)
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
