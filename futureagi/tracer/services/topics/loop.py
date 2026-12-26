"""What Close the loop made for a topic: its live eval, its dataset and the
tests its sessions became in Simulate environments.

Each is found again by the topic's id, never by its name: two topics can share
a name (in one project, in two groupings or in two projects) and a topic can
be renamed. What was made keeps the topic with it, so nothing is stored for
this alone:

- Create eval asks its question of the topic (an Ask run, which keeps the
  topic it read, ``EvalTask.filters.instant_topic``) and then of every new
  session (a live task on the same question). The topic's eval is the live
  task whose question was asked of the topic.
- A dataset built from the topic keeps it in ``Dataset.metadata.topic``.
- An evidence import made from the topic's sessions keeps it in
  ``EvidenceImport.selection.topic``.

What a merged topic made belongs to the topic it was merged into.

Also the one rule for which of a topic's sessions went wrong (``case_result``),
which the step's counts, its dataset and its tests share.

Read-only but for the references it builds; no model call, no ClickHouse read.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from typing import Any

from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.utils import timezone

from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.topics import FactOutcome, Topic, TopicSessionFact, TopicStatus
from tracer.services.topics import store

# Where a dataset and an evidence import keep the topic they were made from.
TOPIC_KEY = "topic"
# The grouping whose topics are the ways the agent falls short.
SHORT_LENS = "short"

WRONG = "wrong"
RIGHT = "right"
UNCLEAR = "unclear"
RESULT_WORDS = {
    WRONG: "Went wrong",
    RIGHT: "Went right",
    UNCLEAR: "Unclear",
}
WRONG_OUTCOMES = frozenset(
    {
        FactOutcome.UNRESOLVED,
        FactOutcome.ABANDONED,
        FactOutcome.ESCALATED,
        FactOutcome.PARTIALLY_RESOLVED,
    }
)

# The dataset columns read from how Topics read the row's session or trace.
RESULT_FIELD = "topic_result"
OUTCOME_FIELD = "topic_outcome"
FAILURE_FIELD = "topic_failure"
TOPIC_FIELDS = frozenset({RESULT_FIELD, OUTCOME_FIELD, FAILURE_FIELD})

# Datasets fills its rows in the background; one with fewer rows than it was
# built from is still filling this long after it was made, then short of them.
FILLING_FOR = timedelta(minutes=30)
# The newest evidence imports of a topic that are read.
MAX_IMPORTS = 50
# What a sent session is by the status of its case (``EvidenceImportCase``),
# furthest along first: a test there now, waiting for a review, being drafted
# or not drafted yet. Any other was left out.
TESTS_OF_STATUS = {
    "added": "added",
    "drafted": "to_review",
    "queued": "drafting",
    "pending": "waiting",
}
TEST_STATES = tuple(TESTS_OF_STATUS.values())
# The hand-over the review opens on: where drafts wait for a person, else where
# some are on their way.
REVIEW_STATES = ("to_review", "drafting", "waiting")
# The newest live tasks of a project that are read.
MAX_LIVE = 200
# A live task that is gone or broken is no eval.
ENDED = (EvalTaskStatus.DELETED, EvalTaskStatus.FAILED)
# A run of an eval's question that still answers.
ANSWERING = (EvalTaskStatus.PENDING, EvalTaskStatus.RUNNING)


# ─── Which sessions went wrong ───────────────────────────────────────────────
def case_result(lens: str, outcome: str | None) -> str:
    """Whether a topic's session went wrong, right, or neither can be told.
    Every session of a falls-short topic shows the shortfall, however it
    ended; anywhere else it is how the session ended."""
    if lens == SHORT_LENS or outcome in WRONG_OUTCOMES:
        return WRONG
    return RIGHT if outcome == FactOutcome.RESOLVED else UNCLEAR


def _failure(fact) -> str:
    """What went wrong in the session, in the reading's own words."""
    readings = fact.lens_readings if isinstance(fact.lens_readings, dict) else {}
    reading = readings.get(SHORT_LENS)
    said = reading.get("answer") if isinstance(reading, dict) else None
    return str(said or fact.failure_mode or "").strip()


def readings_for_units(project_id, lens: str, unit_ids) -> dict[str, dict[str, str]]:
    """``{canonical unit id: {topic field: text}}`` of the units that have a
    reading: how each went, how it ended and what went wrong in it."""
    ids = {store.canonical_unit_id(unit_id) for unit_id in unit_ids if unit_id}
    if not ids:
        return {}
    facts = TopicSessionFact.no_workspace_objects.filter(
        project_id=project_id, unit_id__in=ids
    ).only("unit_id", "outcome", "lens_readings", "failure_mode")
    found = {}
    for fact in facts:
        result = case_result(lens, fact.outcome)
        found[fact.unit_id] = {
            RESULT_FIELD: RESULT_WORDS[result],
            OUTCOME_FIELD: FactOutcome(fact.outcome).label,
            FAILURE_FIELD: _failure(fact) if result == WRONG else "",
        }
    return found


# ─── The topic, as what is made from it keeps it ─────────────────────────────
def open_topic(project, topic_id):
    """The project's topic a step may be done for, or None when it is gone,
    hidden or merged."""
    return (
        Topic.objects.filter(project=project, id=topic_id)
        .exclude(status__in=(TopicStatus.HIDDEN, TopicStatus.MERGED))
        .first()
    )


def topic_reference(topic, *, filters: str = "", **extra) -> dict[str, Any]:
    """The topic as a dataset or an import keeps it. The name is the one it
    had then, for people; ``filters`` says in words what the page was narrowed
    to, for what was made holds only those sessions."""
    return {
        "project_id": str(topic.project_id),
        "topic_id": str(topic.id),
        "lens": topic.lens,
        "name": topic.name,
        "filters": filters.strip(),
        **extra,
    }


def topic_ids(project, topic_id) -> list[str]:
    """The topic's id and those of the topics merged into it."""
    wanted = str(topic_id)
    merged = store.merge_map(project)
    return [wanted, *sorted(old for old, live in merged.items() if live == wanted)]


# ─── The eval ────────────────────────────────────────────────────────────────
def _narrowed(filters) -> bool:
    """Whether a live task keeps to some of the project's new sessions."""
    ignored = {"project_id", "date_range", "date_preset"}
    return any(
        value not in (None, "", [], {})
        for key, value in (filters or {}).items()
        if key not in ignored
    )


def _question(config) -> str:
    asked = (config.config or {}).get("instant_eval")
    return str(asked.get("question") or "") if isinstance(asked, dict) else ""


def topic_eval(project, ids: list[str]) -> dict | None:
    """The live eval that asks every new session a question first asked of the
    topic: one that answers before a paused one, then the newest. ``run_id`` is
    the run on the topic it was made with, while that still answers, and
    ``shared`` whether the question was asked of another topic too, so stopping
    it here would stop it there."""
    live = [
        task
        for task in EvalTask.no_workspace_objects.filter(
            project=project, run_type=RunType.CONTINUOUS
        )
        .exclude(status__in=ENDED)
        .order_by("-created_at")
        .prefetch_related("evals")[:MAX_LIVE]
        if not _narrowed(task.filters)
        and not task.sampling_policy
        and task.sampling_rate in (None, 100)
    ]
    live.sort(key=lambda task: task.status not in ANSWERING)
    configs = list({config.id for task in live for config in task.evals.all()})
    if not configs:
        return None
    # The runs of the live questions alone: a run keeps every id it read, so
    # the others' filters are left unread. Deleted runs count: clearing one
    # from Ask's history leaves the eval.
    runs = list(
        EvalTask._base_manager.filter(project=project, evals__in=configs)
        .exclude(run_type=RunType.CONTINUOUS)
        .annotate(
            asked_topic=KeyTextTransform(
                "topic_id", KeyTransform("instant_topic", "filters")
            )
        )
        .filter(asked_topic__isnull=False)
        .order_by("-created_at")
        .values("id", "evals__id", "asked_topic", "status", "deleted", "created_at")
    )
    asked = {run["evals__id"] for run in runs if run["asked_topic"] in ids}
    task = next(
        (one for one in live if any(c.id in asked for c in one.evals.all())), None
    )
    if task is None:
        return None
    [config, *_] = [config for config in task.evals.all() if config.id in asked]
    same = [run for run in runs if run["evals__id"] == config.id]
    # Create eval starts its run, then saves the live task: a run of the same
    # question started later is someone's own.
    made_with = next(
        (
            run
            for run in same
            if run["asked_topic"] in ids and run["created_at"] <= task.created_at
        ),
        None,
    )
    answering = (
        made_with is not None
        and not made_with["deleted"]
        and made_with["status"] in ANSWERING
    )
    return {
        "id": str(task.id),
        "name": task.name or "",
        "status": task.status,
        "question": _question(config),
        "run_id": str(made_with["id"]) if answering else None,
        "shared": any(run["asked_topic"] not in ids for run in same),
        "created_at": task.created_at,
    }


# ─── The dataset ─────────────────────────────────────────────────────────────
def topic_datasets(project, ids: list[str], *, workspace=None):
    """The datasets built from the topic that the caller's workspace has,
    newest first."""
    from model_hub.models.develop_dataset import Dataset
    from tracer.services.dataset_export_scope import workspace_scope_q

    return Dataset.no_workspace_objects.filter(
        workspace_scope_q("workspace", workspace, project.organization),
        organization_id=project.organization_id,
        **{
            f"metadata__{TOPIC_KEY}__project_id": str(project.id),
            f"metadata__{TOPIC_KEY}__topic_id__in": ids,
        },
    ).order_by("-created_at")


def topic_dataset(project, ids: list[str], *, workspace=None) -> dict | None:
    """The newest dataset built from the topic: how many rows it has, and
    whether more are on their way."""
    from model_hub.models.develop_dataset import Row

    dataset = topic_datasets(project, ids, workspace=workspace).first()
    if dataset is None:
        return None
    reference = dataset.metadata.get(TOPIC_KEY) or {}
    rows = Row.no_workspace_objects.filter(dataset_id=dataset.id).count()
    expected = reference.get("rows")
    expected = expected if isinstance(expected, int) else rows
    recent = timezone.now() - dataset.created_at < FILLING_FOR
    return {
        "id": str(dataset.id),
        "name": dataset.name,
        "rows": rows,
        "expected_rows": max(rows, expected),
        "filling": rows < expected and recent,
        "filters": str(reference.get("filters") or ""),
        "created_at": dataset.created_at,
    }


# ─── The tests in Simulate ───────────────────────────────────────────────────
def _sent_sessions(environment, import_ids) -> dict[str, tuple[str | None, Any]]:
    """``{session id: (state, import id)}`` of what ``import_ids`` sent to the
    environment, each session once, as far along as any of its cases is. One
    that repeats a case there, or was merged into one, is what that case is,
    whoever sent it: a session that already is a test needs no second one. The
    import is the one that holds the case."""
    from simulate.models.evidence_import import EvidenceImportCase
    from simulate.services.evidence_import import _gone_from_suite, _stale_drafts

    there = EvidenceImportCase.no_workspace_objects.filter(
        evidence_import__environment_id=environment.id,
        evidence_import__deleted=False,
    )
    follows = {
        EvidenceImportCase.Status.DUPLICATE.value: "duplicate_of_id",
        EvidenceImportCase.Status.MERGED.value: "merged_into_id",
    }
    cases: dict[Any, dict] = {}
    sent: list[dict] = []
    wanted = Q(evidence_import_id__in=import_ids, variant=0)
    while True:
        found = list(
            there.filter(wanted)
            .order_by()
            .values(
                "id", "source_id", "status", "evidence_import_id", *follows.values()
            )
        )
        sent = sent or found
        cases.update({row["id"]: row for row in found})
        next_ids = {
            row[follows[row["status"]]] for row in found if row["status"] in follows
        } - {None, *cases}
        if not next_ids:
            break
        wanted = Q(id__in=next_ids)
    # A test somebody removed since, and a draft the environment changed under,
    # are no longer there: sending the session again is how it comes back.
    left = set(
        there.filter(id__in=list(cases))
        .filter(_gone_from_suite(environment) | _stale_drafts(environment))
        .values_list("id", flat=True)
    )

    def held_by(row):
        """The case that says what became of ``row``, if it is still there."""
        seen = set()
        while row is not None and row["status"] in follows:
            if row["id"] in seen:
                return None
            seen.add(row["id"])
            row = cases.get(row[follows[row["status"]]])
        return None if row is None or row["id"] in left else row

    rank = {state: n for n, state in enumerate((*TEST_STATES, None))}
    states: dict[str, tuple[str | None, Any]] = {}
    for row in sent:
        case = held_by(row)
        state = TESTS_OF_STATUS.get(case["status"]) if case else None
        held_in = case["evidence_import_id"] if state else None
        best = states.get(row["source_id"])
        if best is None or rank[state] < rank[best[0]]:
            states[row["source_id"]] = (state, held_in)
    return states


def topic_tests(project, ids: list[str]) -> list[dict]:
    """For each environment the topic's sessions were sent to, newest first:
    how many were sent and what became of them (``TESTS_OF_STATUS``), each
    session once however often it was sent. ``import_id`` is the hand-over
    whose drafts wait for a person, else the newest."""
    try:
        from simulate.models.evidence_import import EvidenceImport
    except ImportError:
        return []
    from simulate.services.harness_environment import environment_name

    imports = list(
        EvidenceImport.no_workspace_objects.filter(
            organization_id=project.organization_id,
            project_id=project.id,
            environment__deleted=False,
            **{f"selection__{TOPIC_KEY}__topic_id__in": ids},
        )
        .select_related("environment")
        .order_by("-created_at")[:MAX_IMPORTS]
    )
    sent_to: dict[Any, list] = {}
    for one in imports:
        sent_to.setdefault(one.environment_id, []).append(one)
    tests = []
    for hand_overs in sent_to.values():
        newest = hand_overs[0]
        sessions = _sent_sessions(newest.environment, [one.id for one in hand_overs])
        counts = Counter(state for state, _ in sessions.values())
        review = next(
            (
                held_in
                for wanted in REVIEW_STATES
                for state, held_in in sessions.values()
                if state == wanted
            ),
            newest.id,
        )
        tests.append(
            {
                "environment_id": str(newest.environment_id),
                "environment_name": environment_name(newest.environment),
                "import_id": str(review),
                "sent": len(sessions),
                **{state: counts[state] for state in TEST_STATES},
                "created_at": newest.created_at,
            }
        )
    return tests


def loop_of(project, topic_id, *, workspace=None) -> dict:
    """What the loop made for the topic, each None (or empty) when there is
    none."""
    ids = topic_ids(project, topic_id)
    return {
        "eval": topic_eval(project, ids),
        "dataset": topic_dataset(project, ids, workspace=workspace),
        "tests": topic_tests(project, ids),
    }
