"""Scenarios the Insights demo seed (``seed_insights_demo``) adds so the
design's data-dependent states show on the seeded projects.

- **Evals that score every unit.** Each project gets the design's evals
  (support-agent: Task completion, the default, and Tone; coding-agent: Diff
  quality, a score; voice-concierge: Empathy), each an organization template
  with its versions and an eval config of the project, and every unit's
  result on its fact (``TopicSessionFact.evals``), which Evals vs users, the
  topic page's eval chart and the eval filters read. Task completion passes
  most of the refunds the release broke (the agent said "Done"), so it
  misses the drop users felt; Warranty claim and Promo code are missed the
  same way, Cancel subscription and Change delivery address score low with
  their users ("Both low"), and Talk to a human is a hand-off. Tone v4 went
  live on day 9 with a stricter rubric, so Tone steps down 12 points while
  nothing about the agent changed; its template keeps v3 as the version
  before, so the change names it.
- **The release's rollout.** Prompt v2.4 reaches the traffic over the first
  days of the week instead of all at once (``RAMP``), scaled so the week
  still runs 85% on it, so the change's dose chart has days part of the way
  rolled out.
- **Sub-topics of a falls-short topic.** "Said it was done but the tool
  failed" is split by what was left undone, so its page has sub-topics.
- **The tool lane of the release's explanation.** The refund tool got
  slower the morning after the release, while the sessions on Prompt v2.3
  held, so the explanation rules the tool out with its speed as proof.

Every value here comes from a hash of the unit's place in the data, never
from the seed's random stream, so the Topics rows the seed wrote before stay
exactly as they were.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger

SCENARIO_MARK = "seed_insights_demo:scenarios"

# ── The rollout ─────────────────────────────────────────────────────────────
# The release's share of each day's units this week, before scaling to the
# release's weekly share: under a third of the first day, more each of the
# next three days, and from then on all but about one unit in eight, so the
# version before keeps units on every day of the same-days check and the
# days spread out along the dose chart's line.
RAMP = (0.30, 0.66, 0.82, 0.87, 0.87, 0.87, 0.87)


def ramp_news(counts: list[int], share: float) -> list[int]:
    """How many of each day's units this week ran the release: in proportion
    to ``RAMP`` and each day's units, adding up to ``share`` of the week
    (rounded), never more than a day holds."""
    total = sum(counts)
    target = round(total * share)
    weights = [n * RAMP[d % len(RAMP)] for d, n in enumerate(counts)]
    whole = sum(weights)
    if not total or not whole:
        return [0] * len(counts)
    raw = [w * target / whole for w in weights]
    out = [min(n, int(value)) for n, value in zip(counts, raw, strict=True)]
    order = sorted(range(len(raw)), key=lambda d: (-(raw[d] - int(raw[d])), d))
    left = target - sum(out)
    while left > 0:
        moved = False
        for d in order:
            if left <= 0:
                break
            if out[d] < counts[d]:
                out[d] += 1
                left -= 1
                moved = True
        if not moved:
            break
    return out


def drifted(rates: tuple, drift: float) -> tuple:
    """``rates`` (resolved, partial, escalated, unresolved) with ``drift`` of
    the resolved share moved to unresolved: the units without the release
    doing a little worse too."""
    if not drift:
        return tuple(rates)
    resolved, partial, escalated, unresolved = rates
    moved = min(drift, resolved)
    return (resolved - moved, partial, escalated, unresolved + moved)


# ── Sub-topics of a falls-short topic ───────────────────────────────────────
# ``{project key: {falls-short topic key: ((sub-topic name, want topic
# keys), ...)}}``: a unit of a listed want topic goes to that sub-topic; the
# last one takes the rest.
SHORT_SUBTOPICS: dict[str, dict[str, tuple[tuple[str, tuple[str, ...]], ...]]] = {
    "support": {
        "tool-failed": (
            ("Refund still pending", ("refund-status", "return-item", "warranty")),
            ("Subscription still active", ("cancel-sub", "update-payment")),
            ("Order change not saved", ()),
        ),
    },
    # One falls-short topic of each project is split, so each has the
    # how-often waterfall of its sub-topics.
    "coding": {
        "fake-api": (
            ("Called a removed function", ("upgrade-dep",)),
            ("Made up a method", ("add-endpoint", "refactor")),
            ("Wrong library version", ()),
        ),
    },
    "voice": {
        "misheard": (
            ("Misheard a date", ("book", "reschedule", "cancel")),
            ("Misheard a name", ("refill", "nurse")),
            ("Misheard a number", ()),
        ),
    },
}


def short_subtopics(project_key: str, short_key: str) -> tuple[str, ...]:
    """The sub-topic names of one falls-short topic, in order."""
    found = SHORT_SUBTOPICS.get(project_key, {}).get(short_key, ())
    return tuple(name for name, _ in found)


def short_sub_index(project_key: str, short_key: str, want_key: str) -> int | None:
    """Which sub-topic of the falls-short topic a unit of ``want_key`` goes
    to; None when the falls-short topic has none."""
    found = SHORT_SUBTOPICS.get(project_key, {}).get(short_key, ())
    if not found:
        return None
    for index, (_, wants) in enumerate(found):
        if want_key in wants:
            return index
    return len(found) - 1


# ── Evals ───────────────────────────────────────────────────────────────────
PASS_FAIL = "Pass/Fail"
SCORE = "score"


@dataclass(frozen=True)
class EvalSpec:
    """One eval that scores every unit of a project.

    ``resolved`` and ``failed`` are the pass shares (or, for a score, the
    mean score from 0 to 1) of a unit that ended resolved and of one that
    did not; ``topics`` overrides both for a want topic; ``release`` is the
    share for a unit the release broke. ``versions`` are the template's
    version numbers, oldest first: the last is the default. With
    ``changed_day``, the last version went live that day (at
    ``changed_hour`` UTC) and moved every share by ``drop``; else every
    version predates the data. ``rubrics`` gives each version its own
    ``(criteria, judge model)``, oldest first, so the change says what it
    changed in how the eval judges; without it every version judges by
    ``criteria``."""

    key: str
    name: str
    output: str
    criteria: str
    resolved: float
    failed: float
    topics: dict = field(default_factory=dict)
    release: float | None = None
    versions: tuple = (1,)
    changed_day: int | None = None
    changed_hour: float = 10.5
    drop: float = 0.0
    default: bool = False
    rubrics: tuple = ()


# Tone's rubric before and after v4, which went live on day 9: one line
# more, read by a stricter judge.
TONE_V3 = "Pass if the reply is polite, clear and on topic."
TONE_V4 = f"{TONE_V3}\nPenalise apologies without action."

EVALS = {
    "support": (
        EvalSpec(
            "taskcomp",
            "Task completion",
            PASS_FAIL,
            "Pass when the agent completed what the customer asked for.",
            resolved=0.96,
            failed=0.22,
            topics={
                # The agent's reply reads complete while the user's problem is
                # not: the eval misses these.
                "warranty": (0.96, 0.55),
                "promo-code": (0.96, 0.55),
                # Low with their users ("Both low").
                "cancel-sub": (0.96, 0.29),
                "change-address": (0.96, 0.27),
            },
            # The design's "eval 89% vs resolved 61%" on Refund status.
            release=0.81,
            default=True,
        ),
        EvalSpec(
            "tone",
            "Tone",
            PASS_FAIL,
            TONE_V4,
            resolved=0.95,
            failed=0.80,
            topics={"cancel-sub": (0.70, 0.55)},
            versions=(3, 4),
            changed_day=9,
            drop=0.12,
            # v4 added a line to the rubric and moved to another judge.
            rubrics=((TONE_V3, "gpt-5.1-mini"), (TONE_V4, "claude-haiku-5-5")),
        ),
    ),
    "coding": (
        EvalSpec(
            "diffquality",
            "Diff quality",
            SCORE,
            "Scores the diff from 0 to 100: correct, minimal and readable.",
            resolved=0.88,
            failed=0.70,
            # The release's calls to an API the library does not have read
            # as clean diffs.
            release=0.85,
            default=True,
        ),
    ),
    "voice": (
        EvalSpec(
            "empathy",
            "Empathy",
            PASS_FAIL,
            "Pass when the agent acknowledges the caller and responds kindly.",
            resolved=0.93,
            failed=0.62,
            default=True,
        ),
    ),
}
# A score's spread around its mean, in points of 100.
SCORE_SPREAD = 0.12
# With every unit written, the share of the units of both weeks the evals'
# results are written on (an eval task that samples).
EVAL_LOGGED_SHARE = 0.25
# How long before the data the versions that predate it were made.
OLD_VERSION_AGE = timedelta(days=40)


def _seed_id(*parts):
    from tracer.management.commands.seed_insights_demo import seed_id

    return seed_id(*parts)


def eval_template_id(project_pk, key: str):
    return _seed_id(project_pk, "eval", key, "template")


def eval_config_id(project_pk, key: str):
    return _seed_id(project_pk, "eval", key, "config")


def eval_version_id(project_pk, key: str, number: int):
    return _seed_id(project_pk, "eval", key, "version", number)


def draw(project_key: str, index: int, salt: str) -> float:
    """A fixed number in [0, 1) for one unit and one use."""
    key = f"{SCENARIO_MARK}:{project_key}:{salt}:{index}"
    digest = hashlib.sha256(key.encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def eval_logged(project_key: str, index) -> bool:
    """Whether a unit is among the ``EVAL_LOGGED_SHARE`` whose eval results
    are written when every unit is."""
    return draw(project_key, int(index), "eval-logged") < EVAL_LOGGED_SHARE


def changed_at(spec: EvalSpec, timeline) -> datetime | None:
    """When the eval's last version went live; None when it predates the
    data."""
    if spec.changed_day is None:
        return None
    at: datetime = timeline.day_start(spec.changed_day)
    return at + timedelta(hours=spec.changed_hour)


def eval_share(
    spec: EvalSpec,
    topic_key: str,
    resolved: bool,
    release_failure: bool,
    started: datetime,
    timeline,
) -> float:
    """The pass share (or mean score) of one unit under the version it was
    scored with."""
    if release_failure and spec.release is not None:
        share = spec.release
    else:
        on, off = spec.topics.get(topic_key, (spec.resolved, spec.failed))
        share = on if resolved else off
    at = changed_at(spec, timeline)
    if at is not None and started >= at:
        share -= spec.drop
    return min(1.0, max(0.0, share))


def unit_evals(seed, index: int, topic_key: str, bucket: str, release_failure, started):
    """``{config id: result}`` for one unit: ``{"passed": bool}`` for a
    pass/fail eval, ``{"score": 0-100}`` for a score."""
    out = {}
    for spec in EVALS.get(seed.spec.key, ()):
        share = eval_share(
            spec,
            topic_key,
            bucket == "resolved",
            bool(release_failure),
            started,
            seed.timeline,
        )
        u = draw(seed.spec.key, index, f"eval:{spec.key}")
        config = str(eval_config_id(seed.project.id, spec.key))
        if spec.output == SCORE:
            value = share + SCORE_SPREAD * (2 * u - 1)
            out[config] = {"score": round(100 * min(1.0, max(0.0, value)), 1)}
        else:
            out[config] = {"passed": u < share}
    return out


def template_name(project_key: str, spec: EvalSpec) -> str:
    """The template's name, as Evals names one (lower case, hyphens), with
    its project's key first: unique in the organization and apart from the
    built-in evals ("support-task-completion"). The config keeps the
    eval's own name, which the pages show."""
    return f"{project_key}-{spec.name.lower().replace(' ', '-')}"


def _template_config(spec: EvalSpec) -> dict:
    config = {
        "output": spec.output,
        "eval_type_id": "CustomPromptEvaluator",
        "required_keys": ["conversation"],
        "rule_prompt": f"{spec.criteria}\n\nConversation:\n{{{{conversation}}}}",
        "custom_eval": True,
        "template_format": "mustache",
        "pass_threshold": 0.5,
    }
    if spec.output == SCORE:
        config["score_range"] = [0, 100]
    return config


def seed_evals(seed) -> int:
    """Writes each eval of the project: its template, its versions (dated as
    the spec says, the last the default) and its config. Returns how many
    evals were written."""
    project, timeline, user = seed.project, seed.timeline, seed.user
    specs = EVALS.get(seed.spec.key, ())
    for spec in specs:
        config = _template_config(spec)
        template = EvalTemplate(
            id=eval_template_id(project.id, spec.key),
            name=template_name(seed.spec.key, spec),
            organization_id=project.organization_id,
            workspace_id=project.workspace_id,
            owner=OwnerChoices.USER.value,
            eval_type="llm",
            eval_tags=[],
            config=config,
            description=spec.criteria,
            criteria=spec.criteria,
            visible_ui=True,
            pass_threshold=0.5,
        )
        template.save(force_insert=True)
        live = changed_at(spec, timeline)
        old = timeline.today - OLD_VERSION_AGE
        for n, number in enumerate(spec.versions):
            last = number == spec.versions[-1]
            made = live if last and live is not None else old
            pk = eval_version_id(project.id, spec.key, number)
            criteria, judge = (
                spec.rubrics[n] if n < len(spec.rubrics) else (spec.criteria, "")
            )
            EvalTemplateVersion.objects.create(
                id=pk,
                eval_template=template,
                version_number=number,
                prompt_messages=[],
                config_snapshot=config,
                criteria=criteria,
                model=judge,
                is_default=last,
                created_by=user,
                organization_id=project.organization_id,
                workspace_id=project.workspace_id,
            )
            EvalTemplateVersion._base_manager.filter(pk=pk).update(
                created_at=made, updated_at=made
            )
        saved = CustomEvalConfig.objects.create(
            id=eval_config_id(project.id, spec.key),
            project=project,
            eval_template=template,
            name=spec.name,
            mapping={"conversation": "transcript_full"},
            error_localizer=False,
            filters={},
            config={"mapping": {"conversation": "transcript_full"}},
        )
        CustomEvalConfig._base_manager.filter(pk=saved.pk).update(
            created_at=timeline.today - OLD_VERSION_AGE
        )
    return len(specs)


def eval_ids(projects_by_key: dict) -> dict:
    """The eval rows the scenarios wrote, by model, for a reset: each
    project's eval configs and templates (the versions go with their
    template). ``projects_by_key``: the seeded projects by spec key."""
    configs, templates = [], []
    for key, project in projects_by_key.items():
        for spec in EVALS.get(key, ()):
            configs.append(eval_config_id(project.id, spec.key))
            templates.append(eval_template_id(project.id, spec.key))
    return {CustomEvalConfig: configs, EvalTemplate: templates}


def eval_results(plan) -> list[tuple[EvalLogger, dict]]:
    """The seeded evals' results on a spanned project's traces, as the eval
    runner writes one per trace and eval, each with its unit's entry: a
    unit's result (``TopicSessionFact.evals``, kept on its entry) lands on
    its last trace, where it ended, anchored to that trace's root span."""
    from tracer.management.commands import _insights_demo_spans as spans
    from tracer.models.observation_span import EvalTargetType

    project, spec = plan.project, plan.spec
    specs = EVALS.get(spec.key, ())
    if not specs:
        return []
    sessions = spans.SPANNED.get(spec.key) == spans.SESSIONS
    units = plan.units
    if getattr(plan, "every", False):
        # Every unit is written: the evals ran on a share of them, both
        # weeks, as a sampled eval task does, so an eval's chart and its
        # explanation read every day.
        units = [
            unit
            for unit in [*getattr(plan, "earlier", ()), *units]
            if eval_logged(spec.key, unit.entry["index"])
        ]
    rows: list[tuple[EvalLogger, dict]] = []
    for unit in units:
        entry = unit.entry
        evals = entry.get("evals") or {}
        if sessions:
            last = len(seed_module()._conversation(entry))
            trace = spans.trace_id(project.id, entry["unit_id"], last)
            root = spans.span_id(project.id, entry["unit_id"], last, "root")
        else:
            trace = entry["unit_id"]
            root = spans.span_id(project.id, entry["unit_id"], "root")
        for eval_spec in specs:
            config = eval_config_id(project.id, eval_spec.key)
            result = evals.get(str(config))
            if not result:
                continue
            output: dict = {}
            if eval_spec.output == SCORE:
                output["output_float"] = float(result["score"]) / 100
            else:
                output["output_bool"] = bool(result["passed"])
                output["output_float"] = 1.0 if result["passed"] else 0.0
            reason = _reason(eval_spec, result)
            row = EvalLogger(
                id=_seed_id(project.id, "eval-result", eval_spec.key, trace),
                target_type=EvalTargetType.TRACE,
                trace_id=trace,
                observation_span_id=root,
                custom_eval_config_id=config,
                eval_id=str(eval_template_id(project.id, eval_spec.key)),
                eval_type_id="CustomPromptEvaluator",
                status="completed",
                eval_explanation=reason,
                results_explanation={"reason": reason},
                **output,
            )
            rows.append((row, entry))
    return rows


def seed_module():
    from tracer.management.commands import seed_insights_demo

    return seed_insights_demo


def spans_module():
    from tracer.management.commands import _insights_demo_spans

    return _insights_demo_spans


def _reason(spec: EvalSpec, result: dict) -> str:
    if spec.output == SCORE:
        return f"{spec.name} scored {result['score']:g} of 100."
    return f"{spec.name}: {'pass' if result['passed'] else 'fail'}."


def write_eval_results(plans) -> list[str]:
    """Writes the seeded evals' results on every spanned project's traces,
    each dated at its unit's last activity. A line for each project."""
    lines = []
    for plan in plans:
        found = eval_results(plan)
        if not found:
            continue
        EvalLogger.objects.bulk_create([row for row, _ in found], batch_size=1000)
        seed_module().stamp_rows(
            EvalLogger, {row.pk: entry["last_seen"] for row, entry in found}
        )
        noun = (
            "sessions"
            if spans_module().SPANNED.get(plan.spec.key) == spans_module().SESSIONS
            else "traces"
        )
        lines.append(
            f"{plan.spec.name}: {len(found):,} eval results on its spanned {noun}."
        )
    return lines


# ── The tool lane of the release's explanation ──────────────────────────────
# The refund tool's slowest-1-in-20 call time before and after it got slower,
# in ms, and how long after the release that happened.
TOOL_NAME = "refund.create"
TOOL_P95 = (1200.0, 3100.0)
TOOL_STEP_AFTER = timedelta(hours=10)
TOOL_CALLS_PER_HOUR = 40
TOOL_HOURS = 72


def tool_step_at(timeline) -> datetime:
    """The hour the refund tool got slower: the morning after the release."""
    at: datetime = timeline.marker_at() + timedelta(minutes=1) + TOOL_STEP_AFTER
    return at.replace(minute=0, second=0, microsecond=0)


def tool_call_ms(project_key: str, index: int, at: datetime, step_at) -> int:
    """How long one unit's refund tool call took, from a hash of its place:
    most calls well under the slowest 1 in 20, which is ``TOOL_P95``'s
    before ``step_at`` and after it, and the slowest up to 1.6 times that
    (a gentle tail, so a read of the 95th percentile lands near it)."""
    p95 = TOOL_P95[1] if at >= step_at else TOOL_P95[0]
    u = draw(project_key, index, "tool-ms")
    if u < 0.95:
        share = 0.25 + 0.75 * (u / 0.95) ** 2
    else:
        share = 1.0 + 0.6 * (u - 0.95) / 0.05
    return round(p95 * share)


def tool_event(seed):
    """``(event, origin)``: the refund tool getting slower the morning after
    the release, as the tool lane's own collector names such a step, with
    the calls of each hour around it. The calls an hour follow the release
    topic's units; the slowest 1 in 20 varies a little hour to hour."""
    from tracer.services.why.collectors import tool

    timeline = seed.timeline
    at = tool_step_at(timeline)
    hours: list[dict] = []
    for h in range(-TOOL_HOURS // 2, TOOL_HOURS // 2):
        t = at + timedelta(hours=h)
        if t >= timeline.end:
            break
        slow = TOOL_P95[1] if h >= 0 else TOOL_P95[0]
        wobble = 1 + 0.06 * (2 * draw(seed.spec.key, h + 1000, "tool-p95") - 1)
        n = max(
            tool.MIN_CALLS,
            round(TOOL_CALLS_PER_HOUR * (0.7 + 0.6 * draw(seed.spec.key, h, "calls"))),
        )
        errors = round(n * 0.01 * draw(seed.spec.key, h, "tool-errors"))
        hours.append({"t": t, "n": n, "errors": errors, "p95_ms": round(slow * wobble)})
    before = [hour for hour in hours if hour["t"] < at]
    after = [hour for hour in hours if hour["t"] >= at]
    if not before or not after:
        return None, ""
    segments = [
        {
            "start": before[0]["t"],
            "end": before[-1]["t"],
            "mean": sum(h["p95_ms"] for h in before) / len(before),
        },
        {
            "start": after[0]["t"],
            "end": after[-1]["t"],
            "mean": sum(h["p95_ms"] for h in after) / len(after),
        },
    ]
    # The two segments are the step itself, as the collector's change-point
    # read finds it on these hours.
    event = tool._event(TOOL_NAME, tool.LATENCY, hours, at, *segments)
    return event, tool.FROM_SPANS


# ── Changes marked by hand, and what they moved ─────────────────────────────
@dataclass(frozen=True)
class MarkedChange:
    """A change someone recorded: with "Mark a change" (its lane, name and
    when it landed, a day of the data and an hour of it, UTC), or a release
    CI sent with its notes (``kind`` "release", ``metadata``)."""

    project: str
    kind: str
    name: str
    day: int
    hour: float
    metadata: tuple = ()


# A release of voice-concierge that answers repeated questions from the
# gateway's response cache: it rolls out over three days and each call on
# it costs 15% less (``unit_release``).
CACHE_RELEASE = "Concierge 3.2"
CACHE_PREVIOUS = "Concierge 3.1"
CACHE_DAY, CACHE_HOUR = 8, 9.0
CACHE_RAMP = (0.5, 0.65, 0.75)
CACHE_COST = 0.85

MARKED = (
    # Landed the evening before coding-agent's Agent 1.9 and never checked.
    MarkedChange("coding", "model", "Default model: claude-sonnet-5-5", 6, 22.5),
    # Two changes to how support-agent answers product questions, twenty
    # minutes apart.
    MarkedChange("support", "model", "gpt-5.1 for product answers", 9, 10.0),
    MarkedChange("support", "prompt", "Product answers prompt v3", 9, 10 + 1 / 3),
    MarkedChange(
        "voice",
        "release",
        CACHE_RELEASE,
        CACHE_DAY,
        CACHE_HOUR,
        (
            ("component", "agent"),
            ("previous", CACHE_PREVIOUS),
            ("current", CACHE_RELEASE),
            ("summary", "Answers repeated questions from the response cache."),
        ),
    ),
)


def unit_release(project_key: str, index: int, started, timeline):
    """``(release, cost factor)`` of a unit of a project with a quiet
    release: the release it ran (the one before until it went live, then
    more of the calls each day), and what its cost is multiplied by. ``(None,
    1.0)`` for any other project."""
    if project_key != "voice":
        return None, 1.0
    live = _at(timeline, CACHE_DAY, CACHE_HOUR)
    if started < live:
        return CACHE_PREVIOUS, 1.0
    days = (started.date() - live.date()).days
    share = CACHE_RAMP[min(days, len(CACHE_RAMP) - 1)]
    if draw(project_key, index, "cache-release") < share:
        return CACHE_RELEASE, CACHE_COST
    return CACHE_PREVIOUS, 1.0


# Of the calls on the cache release that would have ended unresolved,
# handed over or partly done, this share are sorted out instead: the
# answer is ready while the caller is still on the line.
CACHE_BETTER = 0.7


def better_bucket(project_key: str, index: int, bucket: str, started, timeline):
    """How a unit ended, given the quiet release it ran: a call on the cache
    release is sorted out more often (``CACHE_BETTER``)."""
    release, _ = unit_release(project_key, index, started, timeline)
    if release != CACHE_RELEASE or bucket == "resolved":
        return bucket
    if draw(project_key, index, "cache-better") < CACHE_BETTER:
        return "resolved"
    return bucket


@dataclass(frozen=True)
class CostStep:
    """From ``day`` at ``hour`` UTC, the units of ``topic`` (every topic when
    empty) cost ``factor`` times as much."""

    project: str
    topic: str
    day: int
    hour: float
    factor: float


COST_STEPS = (
    # The two product-answer changes made those sessions a quarter dearer.
    CostStep("support", "product-questions", 9, 10.0, 1.25),
)


def _at(timeline, day: int, hour: float) -> datetime:
    start: datetime = timeline.day_start(day)
    return start + timedelta(hours=hour)


def cost_factor(project_key: str, topic_key: str, started, timeline) -> float:
    """What a unit's cost is multiplied by for the cost steps it ran after."""
    factor = 1.0
    for step in COST_STEPS:
        if step.project != project_key or step.topic not in ("", topic_key):
            continue
        if started >= _at(timeline, step.day, step.hour):
            factor *= step.factor
    return factor


def marked_id(project_pk, change: MarkedChange):
    return _seed_id(project_pk, "marked", change.kind, change.name)


def seed_marked(seed) -> int:
    """Records the project's changes marked by hand. Returns how many."""
    from tracer.models.why import ChangeMarker

    project, timeline = seed.project, seed.timeline
    mine = [change for change in MARKED if change.project == seed.spec.key]
    for change in mine:
        ChangeMarker.no_workspace_objects.create(
            id=marked_id(project.id, change),
            project=project,
            organization_id=project.organization_id,
            workspace_id=project.workspace_id,
            kind=change.kind,
            name=change.name,
            at=_at(timeline, change.day, change.hour),
            source="api" if change.kind == "release" else "ui",
            metadata=dict(change.metadata),
        )
    return len(mine)


def marked_ids(projects_by_key: dict) -> list:
    return [
        marked_id(projects_by_key[change.project].id, change)
        for change in MARKED
        if change.project in projects_by_key
    ]


# ── Why stories ─────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class Story:
    """A saved explanation of one topic's measure, run through the
    explainer's own stages over the seeded data: ``measure`` is a measure id,
    or ``eval:<eval key>`` for one of the project's seeded evals. With no
    ``topic`` the measure is read over every topic of "What users want".
    With ``split_new`` (a new want topic's key) the change is read across
    the day that topic was first seen, as the page asks it with a time,
    instead of searched for. ``kinds`` are the verdicts the story is written
    for; another one is reported loudly."""

    key: str
    project: str
    topic: str
    measure: str
    about: str
    kinds: tuple
    split_new: str = ""


STORIES = (
    Story(
        "release",
        "coding",
        "upgrade-dep",
        "resolution_rate",
        "Agent 1.9 caused most of the drop; runs on 1.8 fell too",
        ("cause", "partial"),
    ),
    Story(
        "overlap",
        "support",
        "product-questions",
        "cost_per_session",
        "two changes landed together",
        ("overlap",),
    ),
    Story(
        "eval-changed",
        "support",
        "track-order",
        "eval:tone",
        "the eval changed, not the agent",
        ("eval_changed",),
    ),
    Story(
        "good-news",
        "voice",
        "book",
        "resolution_rate",
        "a change for the better: the response cache release",
        ("cause", "partial"),
    ),
    # Story C: the whole project's resolution fell mostly because a new
    # kind of request that rarely resolves came in, not because the agent
    # changed. Read across Cancel subscription's first day, as the Refund
    # drop the day before would otherwise be the change found.
    Story(
        "users",
        "support",
        "",
        "resolution_rate",
        "your users changed: Cancel subscription is new",
        ("mix",),
        split_new="cancel-sub",
    ),
)
# The line a story whose verdict is not the one it is written for prints.
STORY_MISMATCH = "NOT AS WRITTEN"


def story_id(project_pk, key: str):
    return _seed_id(project_pk, "explanation", "story", key)


def story_ids(projects_by_key: dict) -> list:
    return [
        story_id(projects_by_key[story.project].id, story.key)
        for story in STORIES
        if story.project in projects_by_key
    ]


def _story_metric(seed, story: Story) -> dict | None:
    from tracer.services.why import topic_series

    measure = story.measure
    if measure.startswith("eval:"):
        key = measure.removeprefix("eval:")
        measure = f"eval:{eval_config_id(seed.project.id, key)}"
    asked = {"type": topic_series.TYPE, "id": measure, "lens": "want"}
    if story.topic:
        asked["topic_id"] = str(seed.topic_ids[("want", story.topic)])
    metric: dict | None = topic_series.resolve(seed.project, asked)
    return metric


def story_split_at(seed, story: Story) -> datetime | None:
    """The start of the day the story's new topic was first seen, which its
    change is read across; None for a story whose change is searched for."""
    if not story.split_new:
        return None
    topic = next(t for t in seed.spec.want if t.key == story.split_new)
    if topic.new_since is None:
        return None
    start: datetime = seed.timeline.day_start(topic.new_since)
    return start


STAGE_NAMES = (
    "read_series",
    "collect_events",
    "compare_candidates",
    "split_change",
    "decide",
    "summarise_behaviour",
    "save",
)


def run_stages(explanation_id: str) -> None:
    """Runs an open explanation through the explainer's stages, in the
    order its workflow runs them."""
    from tracer.services.why import explanations

    for name in STAGE_NAMES:
        getattr(explanations, name)(explanation_id)


def seed_story(seed, story: Story):
    """Asks the explainer the story's question over the seeded data, as the
    Why page asks it (the last 14 days, by day), and runs it to the end.
    Returns the saved explanation."""
    from tracer.models.why import WhyExplanation
    from tracer.services.why import explanations

    metric = _story_metric(seed, story)
    if metric is None:
        raise ValueError(f"the {story.measure} measure is not readable")
    timeline = seed.timeline
    start, end = timeline.day_start(0), timeline.window_end()
    label = f"{metric.get('name', '')} · {metric.get('measure_label', '')}"
    explanation = WhyExplanation.no_workspace_objects.create(
        id=story_id(seed.project.id, story.key),
        project=seed.project,
        organization_id=seed.project.organization_id,
        workspace_id=seed.project.workspace_id,
        created_by=seed.user,
        request=explanations.request_for(
            metric, label, start, end, "day", split_at=story_split_at(seed, story)
        ),
    )
    run_stages(str(explanation.pk))
    explanation.refresh_from_db()
    return explanation


def seed_stories(seeds, only=None) -> list[str]:
    """Each story of a seeded project, a line for each: its verdict, or why
    it was not written. A story that fails leaves nothing behind."""
    from django.db import transaction

    from tracer.models.why import WhyExplanation

    by_key = {seed.spec.key: seed for seed in seeds}
    lines = []
    for story in STORIES:
        seed = by_key.get(story.project)
        if seed is None or (only is not None and story.key not in only):
            continue
        name = f"Why story {story.key} ({seed.spec.name})"
        try:
            with transaction.atomic():
                saved = seed_story(seed, story)
        except Exception as exc:  # noqa: BLE001 - one story never stops the seed
            WhyExplanation._base_manager.filter(
                pk=story_id(seed.project.id, story.key)
            ).delete()
            reason = f"{type(exc).__name__}: {exc}"[:200]
            lines.append(f"{name}: not written ({reason})")
            continue
        verdict = (saved.result or {}).get("verdict") or {}
        kind = verdict.get("kind")
        mark = "" if kind in story.kinds else f"{STORY_MISMATCH}, "
        lines.append(
            f"{name}: {mark}{saved.status}, {kind}: "
            f"{verdict.get('headline', '')} ({story.about})"
        )
    return lines


# ── The eval's own change, read from its results ────────────────────────────
# A saved explanation of support-agent's Tone pass rate over its results, as
# Observe and its eval monitors read it (an eval metric): the eval changed,
# not the agent. The change is then marked as expected from it, as "Mark as
# expected" marks it, and an Observe monitor on Tone's percentage change
# skips the step that mark covers.
EVAL_STORY = "eval-metric"
EVAL_STORY_EVAL = ("support", "tone")
EVAL_STORY_KINDS = ("eval_changed",)
MONITOR_NAME = "Tone pass rate"
# The results reach ClickHouse through CDC after the commit: the story waits
# for this share of them, at most CDC_WAIT seconds, CDC_POLL apart.
CDC_SHARE = 0.98
CDC_WAIT = 300
CDC_POLL = 5


def eval_story_id(project_pk):
    return _seed_id(project_pk, "explanation", "story", EVAL_STORY)


def expected_marker_id(project_pk):
    return _seed_id(project_pk, "marked", "expected", EVAL_STORY)


def eval_monitor_id(project_pk):
    return _seed_id(project_pk, "monitor", EVAL_STORY)


def eval_story_rows(projects_by_key: dict) -> dict:
    """The eval story's rows, by model, for a reset: its explanation, the
    change marked as expected from it, and the monitor."""
    from tracer.models.monitor import UserAlertMonitor
    from tracer.models.why import ChangeMarker, WhyExplanation

    project = projects_by_key.get(EVAL_STORY_EVAL[0])
    if project is None:
        return {}
    return {
        WhyExplanation: [eval_story_id(project.id)],
        ChangeMarker: [expected_marker_id(project.id)],
        UserAlertMonitor: [eval_monitor_id(project.id)],
    }


def _eval_metric(config) -> dict:
    """The eval metric an explanation of ``config`` asks about, as the Why
    page sends it, with its output type."""
    from tracer.services.clickhouse.query_builders.eval_metrics import (
        normalize_eval_output_type,
    )
    from tracer.utils.helper import eval_output_type_for_config

    output = normalize_eval_output_type(eval_output_type_for_config(config))
    return {"type": "eval_metric", "id": str(config.pk), "output": output}


def _cdc_caught_up(config_id: str, written: int) -> int:
    """How many of the eval's results ClickHouse holds, once it holds
    CDC_SHARE of ``written`` or CDC_WAIT seconds have passed; -1 when it
    cannot be read."""
    import time

    from tracer.services.clickhouse.eval_logger_table import (
        eval_logger_source,
        eval_logger_version_column,
    )

    # Each result's newest version, live, as the eval's series reads it: an
    # earlier run's results, deleted since, are not counted.
    table, live = eval_logger_source(include_cdc_tombstone_guard=True)
    version = eval_logger_version_column(table)
    sql = (
        f"SELECT count() FROM (SELECT id, ({live}) AS row_live FROM {table} "
        "PREWHERE custom_eval_config_id = {config:UUID} "
        f"ORDER BY {version} DESC LIMIT 1 BY id) WHERE row_live"
    )
    found = -1
    waited = 0
    try:
        with spans_module()._client() as client:
            while True:
                rows = client.query(sql, parameters={"config": config_id}).result_rows
                found = int(rows[0][0]) if rows else 0
                if found >= CDC_SHARE * written or waited >= CDC_WAIT:
                    return found
                time.sleep(CDC_POLL)
                waited += CDC_POLL
    except Exception:  # noqa: BLE001 - an unread count leaves the wait out
        return found


def _mark_expected(explanation) -> bool:
    """Marks the change the explanation found as expected, as the page's
    "Mark as expected" records it. False when it names none."""
    import hashlib as _hashlib

    from tracer.models.why import EXPECTED, SOURCE_UI, ChangeMarker
    from tracer.services.why.explanations import _at
    from tracer.services.why.lanes import utc

    result = explanation.result or {}
    lead = result.get("cause_event_id")
    event = next(
        (e for e in result.get("events") or [] if e.get("id") == lead and lead),
        None,
    )
    if event is None or not str(event.get("label") or "").strip():
        return False
    project = explanation.project
    ChangeMarker.no_workspace_objects.create(
        id=expected_marker_id(project.id),
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        kind=EXPECTED,
        name=str(event["label"]).strip()[:128],
        at=utc(_at(str(event["at"]))),
        source=SOURCE_UI,
        created_by=explanation.created_by,
        metadata={
            "event_key": _hashlib.sha256(str(lead).encode()).hexdigest(),
            "explanation_id": str(explanation.pk),
        },
    )
    return True


def _eval_monitor(seed, config) -> None:
    """An Observe monitor on the eval's pass rate, alerting on a drop of
    more than 8% against the week before (warning at 5%)."""
    from tracer.models.monitor import (
        ComparisonOperatorChoices,
        MonitorMetricTypeChoices,
        ThresholdCalculationMethodChoices,
        UserAlertMonitor,
    )

    project = seed.project
    UserAlertMonitor.no_workspace_objects.create(
        id=eval_monitor_id(project.id),
        name=MONITOR_NAME,
        metric_type=MonitorMetricTypeChoices.EVALUATION_METRICS,
        metric=str(config.pk),
        threshold_metric_value="Passed",
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        created_by=seed.user,
        project=project,
        threshold_operator=ComparisonOperatorChoices.LESS_THAN,
        threshold_type=ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE,
        critical_threshold_value=8.0,
        warning_threshold_value=5.0,
    )


def seed_eval_story(seeds, plans=None) -> list[str]:
    """The eval story (``EVAL_STORY``), once the eval results are written
    and ClickHouse holds them: the explanation run through the stages, its
    change marked as expected and the monitor; then, over every unit's
    plan (``plans``), its finished re-score with both versions
    (``_insights_demo_rescore``). A line each; a part that fails leaves
    nothing behind."""
    from django.db import transaction

    from tracer.models.why import WhyExplanation
    from tracer.services.why import explanations

    key, eval_key = EVAL_STORY_EVAL
    seed = next((s for s in seeds if s.spec.key == key), None)
    if seed is None:
        return []
    name = f"Why story {EVAL_STORY} ({seed.spec.name})"
    project, timeline = seed.project, seed.timeline
    config = (
        CustomEvalConfig.objects.select_related("eval_template")
        .filter(pk=eval_config_id(project.id, eval_key))
        .first()
    )
    written = EvalLogger._base_manager.filter(
        custom_eval_config_id=eval_config_id(project.id, eval_key), deleted=False
    ).count()
    if config is None or not written:
        return [f"{name}: not written (no eval results)"]
    held = _cdc_caught_up(str(config.pk), written)
    metric = _eval_metric(config)
    label = explanations.metric_label(metric, config.name or "")
    pk = eval_story_id(project.id)
    try:
        with transaction.atomic():
            saved = WhyExplanation.no_workspace_objects.create(
                id=pk,
                project=project,
                organization_id=project.organization_id,
                workspace_id=project.workspace_id,
                created_by=seed.user,
                request=explanations.request_for(
                    metric,
                    label,
                    timeline.day_start(0),
                    timeline.window_end(),
                    "day",
                ),
            )
            run_stages(str(saved.pk))
            saved.refresh_from_db()
            kind = ((saved.result or {}).get("verdict") or {}).get("kind")
            marked = kind in EVAL_STORY_KINDS and _mark_expected(saved)
            _eval_monitor(seed, config)
    except Exception as exc:  # noqa: BLE001 - one story never stops the seed
        WhyExplanation._base_manager.filter(pk=pk).delete()
        reason = f"{type(exc).__name__}: {exc}"[:200]
        return [f"{name}: not written ({reason})"]
    verdict = (saved.result or {}).get("verdict") or {}
    mark = "" if kind in EVAL_STORY_KINDS else f"{STORY_MISMATCH}, "
    note = "marked as expected" if marked else "not marked"
    lines = [
        f"{name}: {mark}{saved.status}, {kind}: {verdict.get('headline', '')} "
        f"(read over {held:,} of {written:,} results; {note}; monitor "
        f'"{MONITOR_NAME}")'
    ]
    plan = next(
        (p for p in plans or () if p.spec.key == key and getattr(p, "every", False)),
        None,
    )
    if kind in EVAL_STORY_KINDS and plan is not None:
        from tracer.management.commands import _insights_demo_rescore as rescores

        try:
            with transaction.atomic():
                lines.append(rescores.seed_rescore(seed, plan, saved))
        except Exception as exc:  # noqa: BLE001 - the story stands without it
            lines.append(
                f"Why re-score: not written ({type(exc).__name__}: {exc})"[:200]
            )
    return lines


def read_behaviour(explanation_id) -> str:
    """Reads how the agent behaves with the saved explanation's cause and
    without it, with the explainer's own behaviour stage, once the spans
    are written: the stage runs on an open explanation, so the saved one is
    opened for it and closed again. Returns a line for the command."""
    from tracer.models.why import WhyExplanation
    from tracer.services.why import explanations

    rows = WhyExplanation._base_manager.filter(pk=explanation_id)
    kept = rows.values("status", "stage", "progress").first()
    if kept is None:
        return ""
    rows.update(status="running", stage=explanations.EXPLAIN)
    try:
        explanations.summarise_behaviour(str(explanation_id))
    except Exception as exc:  # noqa: BLE001 - the snapshot stands without it
        rows.update(**kept)
        return f"Why behaviour: not read ({type(exc).__name__})."
    rows.update(**kept)
    part = (rows.values_list("result", flat=True).first() or {}).get("behaviour")
    summary = (part or {}).get("summary") or {}
    reason = (part or {}).get("reason")
    read = f"Why behaviour: {len(summary.get('rows') or [])} rows read"
    return f"{read} ({reason})." if reason else f"{read}."
