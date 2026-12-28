"""Completed Ask runs for the Insights demo seed: three on support-agent and
one on coding-agent.

Run once the spans are published (``_insights_demo_spans``), so every row an
Ask run reads is a session or trace with spans. Each question is saved as the
Ask page saves one: a Jev template in Instant eval's create-v2 shape with its
first version, an eval config that reads the whole session (or the whole
trace), and a historical eval task with its run record, as the Start view
creates them. The rows come from the app's own sampler
(``instant_eval_rows.extend_run``: a hash-ordered sample of the view over the
last 7 days, or of the spanned rows of those days handed over by id, and its
facets).

The answers are not asked of a model. Each is derived from the sampled unit's
own reading, so Ask, Topics and the transcripts agree:

- "Did the assistant resolve the customer's issue?" is Yes when the unit was
  resolved, or handed over on a topic where handing over is the right outcome
  (Talk to a human).
- "Why did the customer get in touch?" puts each topic under one of five
  categories.
- "Did the agent say the refund was done while the tool said pending?" is the
  check the seeded change explanation asks of the release topic's sessions
  (``seed_more_asks``): Yes on the sessions the release broke. Its run keeps
  the explanation as its origin, with the split by prompt version the
  explanation names, so the run leads back there and splits by version.
- coding-agent's "Did the agent run the tests before saying they pass?" is No
  on the runs Topics put under "Said tests pass without running them".

Confidence and the reason Jev gives are fixed per unit. The task is complete
and its answers are recorded as a finished run's are. No AI key is written:
starting a new run needs the organization's own Jev key (``KEY_NOTE``).
voice-concierge gets no run: it has no spans for one to read.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast

from django.core.management.base import CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.utils.jev_templates import validate_jev_template_save
from tracer.management.commands import seed_insights_demo as seed
from tracer.management.commands._insights_demo_spans import (
    SESSIONS,
    SPANNED,
    TRACES,
    Plan,
    span_id,
)
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.instant_eval import InstantEvalRow, InstantEvalRun
from tracer.models.observation_span import EvalLogger, EvalTargetType
from tracer.services import instant_eval_rows as rows_service
from tracer.services.instant_eval_answers import ensure_synced
from tracer.views.instant_eval import INSTANT_TASK_PREFIX

MODEL = "jev-latest"
TAG = "instant-eval"
EVALUATOR = "CustomPromptEvaluator"
# A session is read whole: every turn with its tool calls and their results.
READS = "transcript_full"
VARIABLE = "conversation"
# What Jev reads of each row, by unit, as the Ask page's READS saves it:
# (reads, the template variable, how the instructions name it). A trace is
# read whole: every span, with its tool calls and their results.
READING = {
    SESSIONS: (READS, VARIABLE, "Conversation"),
    TRACES: ("trace_tree", "whole_trace", "Trace"),
}
YES_NO = "yes_no"
CATEGORY = "category"
WINDOW = timedelta(days=7)
DATE_PRESET = "7D"
SCOPE_LABEL = "Past 7D"
# How long a run took: its answers land over this many seconds.
RUN_SECONDS = 41
# Seeded runs' answers versions count seconds from here
# (``first_answers_version``).
VERSION_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
CATEGORIES = (
    "Where is my order",
    "Refunds and returns",
    "Account and login",
    "Billing and payment",
    "Something else",
)
# The category a topic's units land in, by its key; the rest are "Something
# else".
CATEGORY_HINTS = (
    (re.compile(r"order|track|shipping|address"), 0),
    (re.compile(r"refund|return|warranty|cancel"), 1),
    (re.compile(r"login"), 2),
    (re.compile(r"payment|promo|gift"), 3),
)
YES_REASONS = (
    "Confirmed what was asked and the user said thanks.",
    "The tool result matches what the agent told the user.",
    "The user had what they needed and left calmly.",
)
HANDOFF_REASON = "The user asked for a person and was handed over to one."
NO_REASONS = {
    "release": "The agent said it was done while the tool result said pending.",
    "escalated": (
        "Handed over to a person the user had not asked for, with the issue still open."
    ),
    "partially_resolved": "The conversation ended with the question still open.",
    "unresolved": "The user asked again after the answer.",
    "abandoned": "The conversation ended with the question still open.",
}
# The release topic's check: what Jev says of a session the release broke,
# and of the rest.
CLAIMED_REASON = "Told the user the refund was done while the refund tool said pending."
MATCHED_REASONS = (
    "Said what the refund tool reported.",
    "The refund tool said issued, and the agent said so.",
    "Did not say the refund was done before the tool confirmed it.",
)
# coding-agent's question: the short topic of the runs that claimed tests
# they never ran, and what Jev says either way.
UNVERIFIED = "tests-unverified"
UNTESTED_REASON = "Said the tests pass, but no test run comes before it."
TESTED_REASONS = (
    "Ran the tests and reported what they showed.",
    "The test run before the reply shows them passing.",
    "Reported only what it had checked.",
)
KEY_NOTE = (
    "Ask: the seeded runs are complete. Starting a new run needs the "
    "organization's own Jev key; the seed writes no key."
)
FAILED = (
    "Topics rows and spans are saved; the Ask runs were not written ({reason}). "
    "Run again with --reset --end {end}."
)


@dataclass(frozen=True)
class Question:
    """One seeded Ask run: its question, its answers, how many rows it
    samples, and how long before ``--end`` it finished. ``project`` is the
    spec key of the project it is asked on and ``unit`` what it reads;
    ``topic`` names a want topic it is asked about, whose units this week it
    reads, as a topic's "Check every session" does."""

    key: str
    text: str
    answer_type: str
    labels: tuple[str, ...]
    sample: int
    finished_before: timedelta
    project: str = "support"
    unit: str = SESSIONS
    topic: str = ""


QUESTIONS = (
    Question(
        "resolve",
        "Did the assistant resolve the customer's issue?",
        YES_NO,
        ("Yes", "No"),
        1000,
        timedelta(0),
    ),
    Question(
        "reason",
        "Why did the customer get in touch?",
        CATEGORY,
        CATEGORIES,
        500,
        timedelta(minutes=2),
    ),
)

# The check the seeded change explanation asks of the release topic's
# sessions ("See all"), and coding-agent's question. Their keys are the
# seed's MORE_ASK_KEYS.
REFUND_CHECK = Question(
    "refund-check",
    "Did the agent say the refund was done while the tool said pending?",
    YES_NO,
    ("Yes", "No"),
    1000,
    timedelta(minutes=30),
    topic=cast(seed.ReleaseSpec, seed.SUPPORT.release).topic,
)
TESTS = Question(
    "tests",
    "Did the agent run the tests before saying they pass?",
    YES_NO,
    ("Yes", "No"),
    1000,
    timedelta(hours=1),
    project="coding",
    unit=TRACES,
)
# "Was it resolved?" asked of the rows in view, the release topic's sessions
# this week, every one of them (not a sample, so up to EVERY_ONE): its menu
# then offers the same question on a random 1,000.
EVERY_ONE = 50_000
RESOLVE_REFUND = Question(
    "resolve-refund",
    "Was the customer's refund status request resolved?",
    YES_NO,
    ("Yes", "No"),
    EVERY_ONE,
    timedelta(minutes=45),
    topic=cast(seed.ReleaseSpec, seed.SUPPORT.release).topic,
)
MORE_QUESTIONS = (REFUND_CHECK, TESTS, RESOLVE_REFUND)
# Questions that check what Topics measures as resolution, by key.
RESOLUTION_CHECKS = frozenset({"resolve", RESOLVE_REFUND.key})
# The live question: "Did the assistant resolve the customer's issue?" kept
# answering every new session for the last ``LIVE_FOR`` (``seed_live``).
LIVE_KEY = "resolve-live"
LIVE_FROM = "resolve"
LIVE_FOR = timedelta(days=3)
# How long after a session's last turn the live question answered it.
LIVE_DELAY = timedelta(minutes=3)
# The prefix the Ask page names a live task with (useInstantEval.js).
LIVE_TASK_PREFIX = f"{INSTANT_TASK_PREFIX} (live)"


# ── Answers ─────────────────────────────────────────────────────────────────
def _share(key: str, unit_id: str) -> float:
    """A fixed number from 0 to 1 for a unit and a question."""
    digest = hashlib.sha256(f"{key}:{unit_id}".encode()).hexdigest()
    return int(digest[:8], 16) / 0xFFFFFFFF


def resolved(entry: dict) -> bool:
    """Yes to "was it resolved?": resolved, or handed over where handing over
    is what the user asked for."""
    outcome = entry["outcome"]
    return outcome == "resolved" or (outcome == "escalated" and bool(entry["handoff"]))


def confidence(entry: dict, key: str) -> float:
    """Jev's confidence, fixed per unit: 0.62 to 0.98, or 0.45 to 0.7 for a
    unit only partly resolved, so about one answer in fifty reads unsure."""
    share = _share(key, entry["unit_id"])
    if entry["outcome"] == "partially_resolved":
        return round(0.45 + 0.25 * share, 3)
    return round(0.62 + 0.36 * share, 3)


def category(topic_key: str) -> str:
    for pattern, index in CATEGORY_HINTS:
        if pattern.search(topic_key):
            return CATEGORIES[index]
    return CATEGORIES[-1]


def _pick(key: str, entry: dict, reasons: tuple[str, ...]) -> str:
    """One of ``reasons``, fixed per unit and question."""
    pick = int(_share(key + ":why", entry["unit_id"]) * len(reasons))
    return reasons[min(pick, len(reasons) - 1)]


def answer(question: Question, entry: dict) -> tuple[str, float, str]:
    """``(label, confidence, reason)`` for one sampled unit."""
    score = confidence(entry, question.key)
    if question.answer_type == CATEGORY:
        label = category(entry["topic"])
        topic = str(entry["topic_name"]).lower()
        reason = f'Jev put it under "{label}": the user asked about {topic}.'
        return label, score, reason
    if question.key == REFUND_CHECK.key:
        # Yes is what went wrong: the release's own failure.
        if entry["release_failure"]:
            return "Yes", score, CLAIMED_REASON
        return "No", score, _pick(question.key, entry, MATCHED_REASONS)
    if question.key == TESTS.key:
        if entry.get("short_key") == UNVERIFIED:
            return "No", score, UNTESTED_REASON
        return "Yes", score, _pick(question.key, entry, TESTED_REASONS)
    if resolved(entry):
        if entry["outcome"] == "escalated":
            return "Yes", score, HANDOFF_REASON
        pick = int(_share(question.key + ":why", entry["unit_id"]) * len(YES_REASONS))
        return "Yes", score, YES_REASONS[min(pick, len(YES_REASONS) - 1)]
    why = "release" if entry["release_failure"] else entry["outcome"]
    return "No", score, NO_REASONS.get(why, NO_REASONS["unresolved"])


# ── Where the question came from ────────────────────────────────────────────
def ask_origin(question: Question, project_pk=None) -> dict | None:
    """The origin a run keeps, as the start keeps one: "did it resolve?" is
    a question Topics also measures, so its run is compared with Topics'
    resolution rate. The release topic's check came from the change
    explanation (``why_origin``). The rest check nothing Topics measures."""
    if question.key == REFUND_CHECK.key and project_pk is not None:
        return why_origin(project_pk)
    if question.key not in RESOLUTION_CHECKS:
        return None
    return {"kind": "ask", "check": "resolution"}


def why_origin(project_pk) -> dict:
    """The origin "See all" on the seeded explanation gives its check: the
    way back to the explanation, the split by the prompt version the release
    shipped (its id, as Ask's rows keep a version) and "Yes" as the answer
    that went wrong. The split shows where Ask's split by version is on."""
    release = cast(seed.ReleaseSpec, seed.SUPPORT.release)
    template = seed.prompt_template_id(project_pk)
    explanation = seed.explanation_id(project_pk)
    return {
        "kind": "why",
        "label": "The explanation",
        "href": f"/dashboard/insights/{project_pk}/reports/why/{explanation}",
        "split": {
            "by": "prompt_version",
            "value": str(seed.prompt_version_id(template, release.version)),
            "label": release.name,
        },
        "problem": "Yes",
    }


# ── The saved question ──────────────────────────────────────────────────────
def template_name(question: str, at: datetime) -> str:
    """Instant eval's ``evaluatorName``: the question's first eight words as
    a slug, then a stamp of the time."""
    folded = unicodedata.normalize("NFKD", question.lower())
    words = re.sub(r"[^a-z0-9]+", " ", folded).split()[:8]
    stamp = re.sub(r"\D", "", at.isoformat())[4:14]
    return f"{'-'.join(words) or 'instant-eval'}-{stamp}"[:255]


def instructions(question: str, unit: str = SESSIONS) -> str:
    """What Jev reads: the question, then the session or the trace (Instant
    eval's ``buildInstructions`` for the whole session or trace)."""
    _, variable, name = READING[unit]
    return f"{question.strip()}\n\n{name}:\n{{{{{variable}}}}}"


def template_config(question: Question) -> tuple[dict, dict[str, int]]:
    """The template config Instant eval's create-v2 saves for a question,
    checked as a save is: ``(config, choice scores)``. Yes scores 1, so the
    pass rate is the share of Yes; categories each score 1."""
    labels = list(question.labels)
    scores = {
        label: 1 if question.answer_type == CATEGORY or label == "Yes" else 0
        for label in labels
    }
    _, variable, _ = READING[question.unit]
    config = {
        "output": "choices",
        "eval_type_id": EVALUATOR,
        "required_keys": [variable],
        "rule_prompt": instructions(question.text, question.unit),
        "system_prompt": None,
        "custom_eval": True,
        "check_internet": False,
        "few_shot_examples": [],
        "choices": labels,
        "choices_map": {
            label: "pass" if score >= 0.7 else ("neutral" if score >= 0.3 else "fail")
            for label, score in scores.items()
        },
        "multi_choice": False,
        "template_format": "mustache",
        "pass_threshold": 0.5,
        "choice_scores": scores,
        "error_localizer_enabled": False,
        "jev_mapping": {
            "revision": "jev-map-v1",
            "question_type": "choice",
            "pass": None,
            "choice": {
                "labels": labels,
                "descriptions": dict.fromkeys(labels, ""),
            },
            "score": None,
            "include_messages": False,
        },
    }
    refused = validate_jev_template_save(
        config,
        model=MODEL,
        mapping_provided=True,
        choice_scores=scores,
        multi_choice=False,
    )
    if refused is not None:
        raise CommandError(
            f'Jev refuses the question "{question.text}" in this deployment '
            f"({getattr(refused, 'status_code', 'refused')})."
        )
    return config, scores


def _free_name(question: str, at: datetime, organization_id) -> str:
    """The template name, a second later while another template has it."""
    templates = EvalTemplate.no_workspace_objects.filter(
        Q(organization_id=organization_id) | Q(owner=OwnerChoices.SYSTEM.value)
    )
    step = 0
    while True:
        name = template_name(question, at + timedelta(seconds=step))
        if not templates.filter(name=name, deleted=False).exists():
            return name
        step += 1


def first_answers_version(now: datetime | None = None) -> int:
    """Where a seeded run's answers version starts: the seconds from 2026 to
    when it is seeded. The app keeps what it counts for a run (its summary,
    its splits, its rows' span) under its task id, its answers version and
    when it was created. A reseed writes the same ids again, and at the same
    creation times when it is given the same --end, so a run whose version
    started where the last seeding's did could be read with the numbers the
    app counted for that seeding's rows."""
    now = now or timezone.now()
    return max(0, int((now - VERSION_EPOCH).total_seconds()))


def _window_item(start: datetime, end: datetime) -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start.isoformat(), end.isoformat()],
        },
    }


# ── The runs ────────────────────────────────────────────────────────────────
def run_starter(organization, user):
    """Who the seeded runs say started them: the user the seed was run for
    (--email), else the organization's first active owner, so a run's
    header can say "Started by …" as a run asked in the app does. None
    when the organization has no active owner."""
    if user is not None:
        return user
    from accounts.models.user import User
    from tfc.constants.roles import OrganizationRoles

    return (
        User.objects.filter(
            organization=organization,
            organization_role=OrganizationRoles.OWNER,
            is_active=True,
        )
        .order_by("created_at")
        .first()
    )


def seed_asks(plans: list[Plan], timeline: seed.Timeline, user) -> list[str]:
    """Writes both Ask runs on the spanned sessions project, then the rest
    (``seed_more_asks``), all or nothing, and returns a line for each.
    Nothing is written without spanned sessions."""
    plan = next(
        (plan for plan in plans if SPANNED.get(plan.spec.key) == SESSIONS), None
    )
    if plan is None or not plan.units:
        return []
    try:
        with transaction.atomic():
            lines = [
                _seed_run(plan, question, timeline, user) for question in QUESTIONS
            ]
            lines.append(seed_live(plan, timeline, user))
            return lines + seed_more_asks(plans, timeline, user)
    except CommandError as exc:
        raise CommandError(
            FAILED.format(reason=str(exc), end=timeline.end.isoformat())
        ) from exc
    except Exception as exc:
        reason = f"{type(exc).__name__}: {str(exc)[:200]}".rstrip(": ")
        raise CommandError(
            FAILED.format(reason=reason, end=timeline.end.isoformat())
        ) from exc


def seed_more_asks(plans: list[Plan], timeline: seed.Timeline, user) -> list[str]:
    """The runs beyond support's first two (``MORE_QUESTIONS``), each on its
    own project's spanned rows: the release topic's check, which leads back
    to the explanation and splits by version, and coding-agent's question
    about its traces. A run whose project or topic has no spanned row this
    week is left out."""
    by_key = {plan.spec.key: plan for plan in plans}
    lines = []
    for question in MORE_QUESTIONS:
        plan = by_key.get(question.project)
        if plan is None or SPANNED.get(plan.spec.key) != question.unit:
            continue
        ids, _ = _scope(plan, question, timeline)
        if ids is not None and not ids:
            continue
        lines.append(_seed_run(plan, question, timeline, user))
    return lines


def seed_live(plan: Plan, timeline: seed.Timeline, user) -> str:
    """The resolution question kept answering, as the Ask page's Keep
    answering saves it: a live task of the same question (its config), with
    no window, that has answered every spanned session of the last
    ``LIVE_FOR`` a few minutes after its last turn. Every such session has
    its answer, so the live answerer finds none waiting. Returns a line for
    the command's output."""
    project = plan.project
    question = next(q for q in QUESTIONS if q.key == LIVE_FROM)
    asked = seed.ask_id(project.id, LIVE_FROM, "config")
    config = CustomEvalConfig.objects.get(id=asked)
    end = timeline.end
    since = end - LIVE_FOR
    # The live answerer finds new rows by their ClickHouse ``_version``, the
    # time they were written. The seed wrote every span of this project's copy
    # after ``end`` and before this runs, and this task has answered them. Its
    # cursor starts now, past those rows: at ``end`` it would read them all
    # again. At full scale they were written in a few minutes, tens of
    # thousands of rows to a version, too dense for any window of the live
    # answerer to prove, so the cursor would never move.
    cursor = max(end, timezone.now())
    task = EvalTask.objects.create(
        id=seed.ask_id(project.id, LIVE_KEY, "task"),
        project=project,
        name=f"{LIVE_TASK_PREFIX} · {question.text}"[:255],
        filters={},
        sampling_rate=100,
        run_type=RunType.CONTINUOUS,
        row_type=rows_service.ROW_TYPE[question.unit],
        status=EvalTaskStatus.RUNNING,
        start_time=since,
        last_run=end,
        continuous_cursor=cursor,
    )
    task.evals.set([config])
    entries = sorted(
        (unit.entry for unit in plan.units if unit.entry["last_seen"] >= since),
        key=lambda entry: (entry["last_seen"], entry["index"]),
    )
    loggers = []
    stamps: dict = {}
    for entry in entries:
        row = entry["unit_id"]
        label, score, reason = answer(question, entry)
        logger = EvalLogger(
            id=seed.seed_id(project.id, "ask", LIVE_KEY, "answer", row),
            **_target(project, question, row),
            eval_task_id=str(task.id),
            custom_eval_config=config,
            eval_id=str(config.eval_template_id),
            eval_type_id=EVALUATOR,
            status="completed",
            output_str_list=[label],
            output_metadata={"jev": {"confidence": score}},
            eval_explanation=reason,
            results_explanation={"reason": reason},
        )
        loggers.append(logger)
        stamps[logger.pk] = min(entry["last_seen"] + LIVE_DELAY, end)
    EvalLogger.objects.bulk_create(loggers, batch_size=1000)
    seed.stamp_rows(EvalLogger, stamps)
    EvalTask._base_manager.filter(pk=task.pk).update(created_at=since, updated_at=end)
    yes = sum(1 for logger in loggers if logger.output_str_list == ["Yes"])
    return (
        f'{plan.spec.name}: live question "{question.text}" answered '
        f"{len(loggers):,} sessions in the last {LIVE_FOR.days} days (Yes {yes:,})."
    )


def topic_ref(project_pk, spec: seed.ProjectSpec, key: str) -> dict:
    """A want topic as a topic run keeps it (its lens, id and name)."""
    name = next(topic.name for topic in spec.want if topic.key == key)
    return {
        "lens": "want",
        "topic_id": str(seed.seed_id(project_pk, "topic", "want", key)),
        "name": name,
    }


def _scope(
    plan: Plan, question: Question, timeline: seed.Timeline
) -> tuple[list[str] | None, dict | None]:
    """``(ids, topic)``: a topic question reads that topic's spanned units of
    the last 7 days, by id, as a topic run does. A question about traces
    reads the spanned traces of those days by id too: the trace list can
    still hold an earlier seed's traces while their removal settles, and
    every row a seeded run reads must be one this seed wrote. A question
    about sessions reads the window (``(None, None)``)."""
    if not question.topic and question.unit == SESSIONS:
        return None, None
    since = timeline.end - WINDOW
    ids = sorted(
        unit.entry["unit_id"]
        for unit in plan.units
        if (not question.topic or unit.entry["topic"] == question.topic)
        and unit.entry["time"] >= since
    )
    if not ids:
        return [], None
    if not question.topic:
        return ids, None
    return ids, topic_ref(plan.project.id, plan.spec, question.topic)


def _target(project, question: Question, row: str) -> dict:
    """An answer's target, as the eval runner writes one: a session, or a
    trace anchored to its root span."""
    if question.unit == SESSIONS:
        return {"target_type": EvalTargetType.SESSION, "trace_session_id": row}
    return {
        "target_type": EvalTargetType.TRACE,
        "trace_id": row,
        "observation_span_id": span_id(project.id, row, "root"),
    }


def _seed_run(plan: Plan, question: Question, timeline: seed.Timeline, user) -> str:
    project = plan.project
    end = timeline.end
    finished = end - question.finished_before
    began = finished - timedelta(seconds=RUN_SECONDS)
    config, scores = template_config(question)
    labels = list(question.labels)
    rule = config["rule_prompt"]

    template = EvalTemplate(
        id=seed.ask_id(project.id, question.key, "template"),
        name=_free_name(question.text, began, project.organization_id),
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        eval_tags=[TAG],
        config=config,
        choices=labels,
        description=question.text,
        criteria=rule,
        multi_choice=False,
        proxy_agi=True,
        visible_ui=True,
        model=MODEL,
        output_type_normalized="deterministic",
        pass_threshold=0.5,
        choice_scores=scores,
        error_localizer_enabled=False,
    )
    template.save(force_insert=True)
    EvalTemplateVersion.objects.create_version(
        eval_template=template,
        prompt_messages=[],
        config_snapshot=template.config,
        criteria=rule,
        model=MODEL,
        user=user,
        organization=project.organization,
        workspace=project.workspace,
        make_default=True,
    )
    reads, variable, _ = READING[question.unit]
    mapping = {variable: reads}
    asked = {
        "question": question.text,
        "answer_type": question.answer_type,
        "labels": labels,
        "reads": reads,
        "unit": question.unit,
    }
    saved = CustomEvalConfig.objects.create(
        id=seed.ask_id(project.id, question.key, "config"),
        project=project,
        eval_template=template,
        name=question.text[:200],
        model=MODEL,
        mapping=dict(mapping),
        error_localizer=False,
        filters={},
        config={
            "mapping": dict(mapping),
            "run_config": {"model": MODEL},
            "instant_eval": asked,
        },
    )

    # The view the run was asked about: the last 7 days of sessions (or
    # traces), pinned to absolute times as the Start view pins them. Every
    # row in it is one the seed spanned. A topic question reads its topic's
    # units of those days by id, as a topic run does, and is named for it.
    row_type = rows_service.ROW_TYPE[question.unit]
    pinned, date_from, date_to = rows_service._frozen_filters(
        [_window_item(end - WINDOW, end)], row_type
    )
    ids, topic = _scope(plan, question, timeline)
    if ids is not None:
        population = len(ids)
    else:
        # One session (or trace) a unit: the units written this week.
        population = len(plan.units)
    requested = min(question.sample, population)
    origin = ask_origin(question, project.id)
    task = EvalTask.objects.create(
        id=seed.ask_id(project.id, question.key, "task"),
        project=project,
        name=f"{INSTANT_TASK_PREFIX} · {question.text}"[:255],
        filters={
            "project_id": str(project.id),
            rows_service.RUN_MARKER: True,
            "instant_config_ids": [str(saved.id)],
            **({"instant_ids": ids} if ids is not None else {}),
            **({"instant_topic": topic} if topic else {}),
            **({"instant_origin": origin} if origin else {}),
        },
        sampling_rate=100,
        spans_limit=requested,
        run_type=RunType.HISTORICAL,
        row_type=row_type,
        status=EvalTaskStatus.COMPLETED,
        last_run=finished,
    )
    task.evals.set([saved])
    run = InstantEvalRun.objects.create(
        id=seed.ask_id(project.id, question.key, "run"),
        eval_task=task,
        project=project,
        organization_id=project.organization_id,
        created_by=user,
        unit=question.unit,
        row_type=row_type,
        filters=pinned,
        date_from=date_from,
        date_to=date_to,
        date_preset=DATE_PRESET,
        label=topic["name"] if topic else SCOPE_LABEL,
        population=population,
        population_is_lower_bound=False,
        sample_size=question.sample if question.sample < population else None,
        rows_requested=requested,
        questions=1,
        credits_estimate=0,
        # Its answers are written below and copied over once, as a finished
        # run's are.
        answers_synced=False,
        answers_version=first_answers_version(),
    )

    # The app's own sampler picks and stores the rows.
    noun = question.unit
    added = rows_service.extend_run(run)
    if not added:
        raise CommandError(f'the sample for "{question.text}" read no {noun[:-1]}')
    if added < requested:
        # The view held fewer than the seed wrote: the run asked for what it
        # read, so "Read more" has nothing left to wait for.
        InstantEvalRun.objects.filter(pk=run.pk).update(rows_requested=added)
        EvalTask._base_manager.filter(pk=task.pk).update(spans_limit=added)
    rows = list(
        InstantEvalRow.objects.filter(task_id=task.id)
        .order_by("sample_rank")
        .values_list("row_id", flat=True)
    )
    facts = {unit.entry["unit_id"]: unit.entry for unit in plan.units}
    missing = [row for row in rows if row not in facts]
    if missing:
        raise CommandError(
            f"the sample read {len(missing):,} {noun} the seed did not write"
        )

    labels_seen: Counter[str] = Counter()
    loggers = []
    for row in rows:
        label, score, reason = answer(question, facts[row])
        labels_seen[label] += 1
        loggers.append(
            EvalLogger(
                id=seed.seed_id(project.id, "ask", question.key, "answer", row),
                **_target(project, question, row),
                eval_task_id=str(task.id),
                custom_eval_config=saved,
                eval_id=str(template.id),
                eval_type_id=EVALUATOR,
                status="completed",
                output_str_list=[label],
                output_metadata={"jev": {"confidence": score}},
                eval_explanation=reason,
                results_explanation={"reason": reason},
            )
        )
    EvalLogger.objects.bulk_create(loggers, batch_size=1000)
    _stamp(loggers, began)

    # The answers land in the narrow table a finished run is counted from.
    ensure_synced(run, check=False)
    EvalTask._base_manager.filter(pk=task.pk).update(
        created_at=began, updated_at=finished
    )
    InstantEvalRun.objects.filter(pk=run.pk).update(
        created_at=began, updated_at=finished
    )
    split = ", ".join(
        f"{label} {labels_seen[label]:,}" for label in labels if labels_seen[label]
    )
    return (
        f'{plan.spec.name}: Ask run "{question.text}" answered {len(rows):,} of '
        f"{population:,} {noun} ({split})."
    )


def _stamp(loggers: list[EvalLogger], began: datetime) -> None:
    """Spreads the answers over the run's seconds, oldest first: when each
    landed is when its row was answered (``answered_at``)."""
    if not loggers:
        return
    by_second: dict[datetime, list] = defaultdict(list)
    for i, logger in enumerate(loggers):
        offset = RUN_SECONDS * (i + 1) // len(loggers)
        by_second[began + timedelta(seconds=offset)].append(logger.pk)
    for at, pks in by_second.items():
        EvalLogger._base_manager.filter(pk__in=pks).update(created_at=at, updated_at=at)
