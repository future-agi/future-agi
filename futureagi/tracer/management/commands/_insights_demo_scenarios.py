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

from django.db.models import Q

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger

SCENARIO_MARK = "seed_insights_demo:scenarios"

# ── The rollout ─────────────────────────────────────────────────────────────
# The release's share of each day's units this week, before scaling to the
# release's weekly share: most of the first day still runs the version
# before, and nearly everything runs it from the fourth day on.
RAMP = (0.45, 0.75, 0.92, 0.96, 0.97, 0.97, 0.98)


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


# ── Sub-topics of a falls-short topic ───────────────────────────────────────
# ``{project key: {falls-short topic key: ((sub-topic name, want topic
# keys), ...)}}``: a unit of a listed want topic goes to that sub-topic; the
# last one takes the rest.
SHORT_SUBTOPICS = {
    "support": {
        "tool-failed": (
            ("Refund still pending", ("refund-status", "return-item", "warranty")),
            ("Subscription still active", ("cancel-sub", "update-payment")),
            ("Order change not saved", ()),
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
    version predates the data."""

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
            release=0.86,
            default=True,
        ),
        EvalSpec(
            "tone",
            "Tone",
            PASS_FAIL,
            "Pass when the reply is polite, clear and says what happens next.",
            resolved=0.95,
            failed=0.80,
            topics={"cancel-sub": (0.70, 0.55)},
            versions=(3, 4),
            changed_day=9,
            drop=0.12,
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


def changed_at(spec: EvalSpec, timeline) -> datetime | None:
    """When the eval's last version went live; None when it predates the
    data."""
    if spec.changed_day is None:
        return None
    return timeline.day_start(spec.changed_day) + timedelta(hours=spec.changed_hour)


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
        for number in spec.versions:
            last = number == spec.versions[-1]
            made = live if last and live is not None else old
            pk = eval_version_id(project.id, spec.key, number)
            EvalTemplateVersion.objects.create(
                id=pk,
                eval_template=template,
                version_number=number,
                prompt_messages=[],
                config_snapshot=config,
                criteria=spec.criteria,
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


def remove_eval_results(config_ids) -> int:
    """Takes out the eval results written for the seeded evals (their Error
    Feed memberships through the service first, as a reset of an Ask run
    does). Returns how many rows went."""
    from tracer.services.eval_tasks.entries import soft_delete_eval_results

    results = EvalLogger._base_manager.filter(
        Q(custom_eval_config_id__in=list(config_ids))
    )
    soft_delete_eval_results(results)
    return results.delete()[0]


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
    rows: list[tuple[EvalLogger, dict]] = []
    for unit in plan.units:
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
        by_time: dict[datetime, list] = {}
        for row, entry in found:
            by_time.setdefault(entry["last_seen"], []).append(row.pk)
        for at, pks in by_time.items():
            EvalLogger._base_manager.filter(pk__in=pks).update(
                created_at=at, updated_at=at
            )
        noun = "sessions" if plan.sessions else "traces"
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


def tool_event(seed):
    """``(event, origin)``: the refund tool getting slower the morning after
    the release, as the tool lane's own collector names such a step, with
    the calls of each hour around it. The calls an hour follow the release
    topic's units; the slowest 1 in 20 varies a little hour to hour."""
    from tracer.services.why.collectors import tool

    timeline = seed.timeline
    at = timeline.marker_at() + timedelta(minutes=1) + TOOL_STEP_AFTER
    at = at.replace(minute=0, second=0, microsecond=0)
    hours = []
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
