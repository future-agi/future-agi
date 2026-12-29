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
from typing import Any, NamedTuple

from django.db.models import Count, Exists, OuterRef, Q
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.utils import timezone

from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.instant_eval import InstantEvalRun
from tracer.models.observation_span import EvalEntryStatus, EvalLogger
from tracer.models.topics import FactOutcome, Topic, TopicSessionFact, TopicStatus
from tracer.services.topics import store

# Where a dataset and an evidence import keep the topic they were made from.
TOPIC_KEY = "topic"
# In an import's reference to its topic: which of its sources are the topic's,
# where others were picked beside them.
TOPIC_SOURCES = "source_ids"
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
# As many sessions as the step hands to an environment at once.
HAND_OVER = 50
# What a sent session is by the status of its case (``EvidenceImportCase``),
# furthest along first: a test there now, waiting for a review, being drafted
# or not drafted yet. Any other was left out. An added case is a test once the
# suite is saved with it: until then no run takes it (``TO_SAVE``).
TESTS_OF_STATUS = {
    "added": "added",
    "drafted": "to_review",
    "queued": "drafting",
    "pending": "waiting",
}
TO_SAVE = "to_save"
TEST_STATES = ("added", TO_SAVE, "to_review", "drafting", "waiting")
# A test that was archived: no run takes it, though the suite holds it on. The
# environment still takes its session no second time, so restoring it there is
# how it comes back.
ARCHIVED = "archived"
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


def maker(user) -> dict[str, str] | None:
    """Who made a thing, so whoever undoes it knows whose it is; None when
    nobody is on record."""
    if user is None:
        return None
    return {"id": str(user.pk), "name": str(user.name or user.email or "").strip()}


# ─── The eval ────────────────────────────────────────────────────────────────
def _narrowed(filters) -> bool:
    """Whether a live task keeps to some of the project's new sessions."""
    ignored = {"project_id", "date_range", "date_preset"}
    return any(
        value not in (None, "", [], {})
        for key, value in (filters or {}).items()
        if key not in ignored
    )


def _answered_share(task) -> float | None:
    """How many of the new sessions a live task answers, in percent; None where
    a sampling rule picks them. Tasks, where the step leads, can lower it."""
    if task.sampling_policy:
        return None
    return 100.0 if task.sampling_rate is None else float(task.sampling_rate)


def _began(task):
    """From when on a live task answers: when it was made, or resumed from now
    on (a change back to its question, or Resume on the topic's page)."""
    return max(task.created_at, task.start_time or task.created_at)


def _question(config) -> str:
    asked = (config.config or {}).get("instant_eval")
    return str(asked.get("question") or "") if isinstance(asked, dict) else ""


def _live_answers(task) -> dict[str, Any]:
    """What a live eval gave to new sessions, which goes when the eval is
    deleted: ``answers``, how many, and the ``issue_count`` Error Feed issues
    that close with them, the first of them in ``issues`` as Error Feed names
    them (``eval_clustering.closed_without``)."""
    from tracer.queries.eval_clustering import closed_without

    answers = EvalLogger.objects.filter(eval_task_id=str(task.id))
    issues = closed_without(answers)
    return {
        "answers": answers.filter(status=EvalEntryStatus.COMPLETED).count(),
        "issues": issues.names,
        "issue_count": issues.total,
    }


def topic_eval(project, ids: list[str]) -> dict | None:
    """The live eval that asks new sessions a question first asked of the topic:
    one that answers before a paused one, one that answers them all before one
    that answers a share (``sampling_rate``), then the one that began last
    (``_began``): of two paused ones, the one whose place the other had taken is
    the topic's once the question was changed back to it, and not before,
    whatever share either answered. ``run_id`` is
    the run on the topic it was made with, while that still answers;
    ``answers_id`` the same run as long as Ask holds its answers; and
    ``shared`` whether the question was asked outside the topic too, of another
    topic or in Ask: there is one live task for a question, so stopping it here
    would stop it there."""
    live = [
        task
        for task in EvalTask.no_workspace_objects.filter(
            project=project, run_type=RunType.CONTINUOUS
        )
        .exclude(status__in=ENDED)
        .order_by("-created_at")
        .prefetch_related("evals")[:MAX_LIVE]
        if not _narrowed(task.filters)
    ]
    live.sort(key=_began, reverse=True)

    def rank(task) -> tuple[bool, bool]:
        answers = task.status in ANSWERING
        return not answers, answers and _answered_share(task) != 100

    live.sort(key=rank)
    configs = list({config.id for task in live for config in task.evals.all()})
    if not configs:
        return None
    # The runs of the live questions alone: a run keeps every id it read, so
    # the others' filters are left unread. A topic's deleted runs count:
    # clearing one from Ask's history leaves the eval.
    runs = list(
        EvalTask._base_manager.filter(project=project, evals__in=configs)
        .exclude(run_type=RunType.CONTINUOUS)
        .annotate(
            asked_topic=KeyTextTransform(
                "topic_id", KeyTransform("instant_topic", "filters")
            )
        )
        .filter(Q(asked_topic__isnull=False) | Q(deleted=False))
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
    # Create eval starts its run, then saves the live task, or has the one that
    # asked this before answer from then on: a run of the same question started
    # later is someone's own.
    since = _began(task)
    made_with = next(
        (
            run
            for run in same
            if run["asked_topic"] in ids and run["created_at"] <= since
        ),
        None,
    )
    answering = (
        made_with is not None
        and not made_with["deleted"]
        and made_with["status"] in ANSWERING
    )
    # A live task names nobody; the run it was made with does.
    asked_by = (
        InstantEvalRun.objects.filter(eval_task_id=made_with["id"])
        .select_related("created_by")
        .first()
        if made_with is not None
        else None
    )
    return {
        "id": str(task.id),
        "name": task.name or "",
        "status": task.status,
        "question": _question(config),
        "sampling_rate": _answered_share(task),
        "run_id": str(made_with["id"]) if made_with is not None and answering else None,
        "answers_id": str(made_with["id"])
        if made_with is not None and not made_with["deleted"]
        else None,
        "shared": any(run["asked_topic"] not in ids for run in same),
        **_live_answers(task),
        "made_by": maker(asked_by.created_by) if asked_by is not None else None,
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


def dataset_rows(dataset) -> dict[str, Any]:
    """How many ``rows`` a dataset built from a topic has, and whether more are
    on their way (``filling``). ``expected_rows`` counts those that never came
    in too; a row somebody deleted since did come in."""
    from model_hub.models.develop_dataset import Row

    rows = Row._base_manager.filter(dataset_id=dataset.id).aggregate(
        written=Count("id"), kept=Count("id", filter=Q(deleted=False))
    )
    expected = (dataset.metadata.get(TOPIC_KEY) or {}).get("rows")
    missing = max(0, expected - rows["written"]) if isinstance(expected, int) else 0
    recent = timezone.now() - dataset.created_at < FILLING_FOR
    return {
        "rows": rows["kept"],
        "expected_rows": rows["kept"] + missing,
        "filling": missing > 0 and recent,
    }


def rows_to_come(dataset) -> int | None:
    """How many rows the dataset will have, while a topic's rows still come in;
    None for any other."""
    if not isinstance(dataset.metadata, dict) or TOPIC_KEY not in dataset.metadata:
        return None
    if timezone.now() - dataset.created_at >= FILLING_FOR:
        return None
    rows = dataset_rows(dataset)
    return rows["expected_rows"] if rows["filling"] else None


def topic_dataset(project, ids: list[str], *, workspace=None) -> dict | None:
    """The newest dataset built from the topic, and how far its rows are in
    (``dataset_rows``)."""
    found = topic_datasets(project, ids, workspace=workspace)
    dataset = found.select_related("user").first()
    if dataset is None:
        return None
    reference = dataset.metadata.get(TOPIC_KEY) or {}
    return {
        "id": str(dataset.id),
        "name": dataset.name,
        **dataset_rows(dataset),
        "filters": str(reference.get("filters") or ""),
        "made_by": maker(dataset.user),
        "created_at": dataset.created_at,
    }


# ─── The tests in Simulate ───────────────────────────────────────────────────
class SentSession(NamedTuple):
    """What a sent session is in an environment (one of TEST_STATES or ARCHIVED,
    None for one left out), and the case that says so with the import that holds
    it."""

    state: str | None
    case_id: Any = None
    import_id: Any = None


def _archived_tests(environment_id):
    """The environment's tests somebody archived: the suite holds them on, and a
    run leaves them out (``harness_run_plan``)."""
    from simulate.models import HostedHarnessScenario

    return HostedHarnessScenario.no_workspace_objects.filter(
        job_id=environment_id, archived_at__isnull=False
    )


def _sent_sessions(environment, imports) -> dict[str, SentSession]:
    """``{session id: SentSession}`` of what the topic's ``imports`` sent to the
    environment, each session once, as far along as any of its cases is, and
    without those picked beside the topic's (TOPIC_SOURCES). One that repeats a
    case there, or was merged into one, is what that case is, whoever sent it: a
    session that already is a test needs no second one."""
    from simulate.models import HarnessSuiteMember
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
    # Of an import with others beside them, the topic's own.
    own = {
        one.id: {store.canonical_unit_id(source_id) for source_id in named}
        for one in imports
        if (named := one.selection[TOPIC_KEY].get(TOPIC_SOURCES)) is not None
    }
    cases: dict[Any, dict] = {}
    sent: list[dict] = []
    wanted = Q(evidence_import_id__in=[one.id for one in imports], variant=0)
    while True:
        found = list(
            there.filter(wanted)
            .order_by()
            .values(
                "id",
                "source_id",
                "status",
                "scenario_key",
                "evidence_import_id",
                *follows.values(),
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

    saved = set(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).values_list("scenario_key", flat=True)
    )
    archived = set(
        _archived_tests(environment.id).values_list("scenario_key", flat=True)
    )

    def now(row) -> SentSession:
        case = held_by(row)
        state = TESTS_OF_STATUS.get(case["status"]) if case else None
        if case is None or state is None:
            return SentSession(None)
        if state == "added" and case["scenario_key"] in archived:
            state = ARCHIVED
        elif state == "added" and case["scenario_key"] not in saved:
            state = TO_SAVE
        return SentSession(state, case["id"], case["evidence_import_id"])

    rank = {state: n for n, state in enumerate((*TEST_STATES, ARCHIVED, None))}
    states: dict[str, SentSession] = {}
    for row in sent:
        named = own.get(row["evidence_import_id"])
        if named is not None and store.canonical_unit_id(row["source_id"]) not in named:
            continue
        found_now = now(row)
        best = states.get(row["source_id"])
        if best is None or rank[found_now.state] < rank[best.state]:
            states[row["source_id"]] = found_now
    return states


# How an Epoch on a topic's sessions stands, as its card says it.
EPOCH_RUNNING = "running"
EPOCH_WON = "won"
EPOCH_NO_FIX = "no_fix"
EPOCH_ENDED = "ended"
EPOCH_STATES = (EPOCH_RUNNING, EPOCH_WON, EPOCH_NO_FIX, EPOCH_ENDED)


def topic_epoch(import_ids) -> dict | None:
    """The newest Epoch run on the topic's sessions in an environment:
    ``{state, fix_run_id, import_id}``, None when none was started or it was
    dismissed. It runs from its first measuring run on; ``ended`` is one that
    stopped before it could tell. The review of its hand-over (``import_id``)
    shows it, and why it ended, also before it has a fix run."""
    from simulate.models.agent_fix import AgentFixIssueJob, AgentFixRun
    from simulate.selectors.agent_fix_issue import job_epoch

    job = (
        AgentFixIssueJob.no_workspace_objects.filter(
            Q(baseline_run__isnull=False)
            | Q(fix_run__isnull=False)
            | Q(ending__isnull=False),
            evidence_import_id__in=import_ids,
        )
        .select_related("fix_run")
        .order_by("-created_at")
        .first()
    )
    if job is None:
        return None
    run = job_epoch(job)
    if run is not None and run.closed_as:
        return None
    states = AgentFixRun.State
    if run is None:
        state = EPOCH_ENDED if job.ending else EPOCH_RUNNING
    elif run.state in AgentFixRun.ACTIVE_STATES:
        state = EPOCH_RUNNING
    else:
        ended_as: dict[str, str] = {
            states.READY: EPOCH_WON,
            states.NO_IMPROVEMENT: EPOCH_NO_FIX,
        }
        state = ended_as.get(run.state, EPOCH_ENDED)
    return {
        "state": state,
        "fix_run_id": str(run.pk) if run is not None else None,
        "import_id": str(job.evidence_import_id),
    }


def topic_tests(project, ids: list[str]) -> list[dict]:
    """For each environment the topic's sessions were sent to, newest first:
    how many were sent, and the tests and drafts they are there now by state
    (TEST_STATES), beside those that were archived (ARCHIVED), which are tests no
    more. Sessions of one conversation share a test, so there can be fewer of
    those than sessions: ``held_ids`` are the sessions that are in one, archived
    or not, ``left_ids`` those that were left out and can be sent again. ``import_id`` is the hand-over
    whose drafts wait for a person, else the newest; ``epoch`` the newest one
    run on them (``topic_epoch``)."""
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
        import_ids = [one.id for one in hand_overs]
        sessions = _sent_sessions(newest.environment, hand_overs)
        held = {one.case_id: one.state for one in sessions.values() if one.state}
        counts = Counter(held.values())
        review = next(
            (
                one.import_id
                for wanted in REVIEW_STATES
                for one in sessions.values()
                if one.state == wanted
            ),
            newest.id,
        )
        tests.append(
            {
                "environment_id": str(newest.environment_id),
                "environment_name": environment_name(newest.environment),
                "import_id": str(review),
                "sent": len(sessions),
                **{state: counts[state] for state in (*TEST_STATES, ARCHIVED)},
                "held_ids": [key for key, one in sessions.items() if one.state],
                "left_ids": [key for key, one in sessions.items() if not one.state],
                "epoch": topic_epoch(import_ids),
                "created_at": newest.created_at,
            }
        )
    return tests


def _covers(project, lens, ids: list[str], tests: int) -> bool:
    """Whether so many tests of the topic's sessions, sent from elsewhere, stand
    for its own: as many as its step hands over at once, or half of all its
    sessions that went wrong. One test of a hundred covers nothing."""
    if not tests or tests >= HAND_OVER:
        return bool(tests)
    wrong = store.assignments(project, lens, topic_ids=ids)
    if lens != SHORT_LENS:
        wrong = wrong.filter(fact__outcome__in=WRONG_OUTCOMES)
    return bool(wrong.order_by()[: 2 * tests + 1].count() <= 2 * tests)


def topic_shared(project, ids: list[str], tests: list[dict]) -> list[dict]:
    """For each environment, newest hand-over first, the topic's sessions that
    went wrong and are there through another topic or a pick in Observe: their
    ``session_ids``, how many of them are ``tests`` a run takes, not drafts or
    tests nobody saved, and whether those stand for the topic's own
    (``covers``); beside them those whose test was archived (``archived_ids``).
    Simulate takes none of them a second time (``imported_observe_sources``), so
    the topic can't send them. What it sent
    itself is in ``tests`` (``topic_tests``) alone."""
    try:
        from simulate.models.evidence_import import EvidenceImport, EvidenceImportCase
    except ImportError:
        return []
    from simulate.models import HarnessSuiteMember
    from simulate.selectors.error_feed_evidence import imported_observe_sources
    from simulate.services.harness_environment import environment_name

    lenses = Topic.all_objects.filter(id=ids[0]).values_list("lens", flat=True)
    lens = lenses.first() or ""
    imports = EvidenceImport.no_workspace_objects
    last_of_each = (
        imports.filter(
            organization_id=project.organization_id,
            project_id=project.id,
            environment__deleted=False,
        )
        .order_by("environment_id", "-created_at")
        .distinct("environment_id")
    )
    newest = (
        imports.filter(id__in=last_of_each.values("id"))
        .select_related("environment")
        .order_by("-created_at")[:MAX_IMPORTS]
    )
    held = {one["environment_id"]: set(one["held_ids"]) for one in tests}
    shared = []
    for one in newest:
        own = held.get(str(one.environment_id), set())
        there = {
            store.canonical_unit_id(source_id): source_id
            for source_id in EvidenceImportCase.no_workspace_objects.filter(
                evidence_import__environment_id=one.environment_id,
                evidence_import__project_id=project.id,
                evidence_import__deleted=False,
                variant=0,
            ).values_list("source_id", flat=True)
            if source_id not in own
        }
        if not there:
            continue
        outcomes = store.assignments(
            project, lens, topic_ids=ids, unit_ids=set(there)
        ).values_list("unit_id", "fact__outcome")
        states = imported_observe_sources(
            one.environment,
            project,
            [
                there[unit_id]
                for unit_id, outcome in outcomes
                if case_result(lens, outcome) == WRONG
            ],
        )
        if not states:
            continue
        # As in `topic_tests`: added is a test once the suite is saved with it.
        saved = HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=one.environment.suite_version_id
        )
        tests_there = (
            EvidenceImportCase.no_workspace_objects.filter(
                evidence_import__environment_id=one.environment_id,
                evidence_import__deleted=False,
                source_id__in=[key for key, how in states.items() if how == "added"],
                status=EvidenceImportCase.Status.ADDED,
                scenario_key__in=saved.values("scenario_key"),
                variant=0,
            )
            .annotate(
                archived=Exists(
                    _archived_tests(one.environment_id).filter(
                        scenario_key=OuterRef("scenario_key")
                    )
                )
            )
            .order_by()
            .values_list("source_id", "archived")
            .distinct()
        )
        run: set[str] = set()
        archived: set[str] = set()
        for source_id, is_archived in tests_there:
            (archived if is_archived else run).add(source_id)
        archived -= run
        shared.append(
            {
                "environment_id": str(one.environment_id),
                "environment_name": environment_name(one.environment),
                "session_ids": sorted(set(states) - archived),
                "archived_ids": sorted(archived),
                "tests": len(run),
                "covers": _covers(project, lens, ids, len(run)),
            }
        )
    return shared


def loop_of(project, topic_id, *, workspace=None) -> dict:
    """What the loop made for the topic, each None (or empty) when there is
    none."""
    ids = topic_ids(project, topic_id)
    tests = topic_tests(project, ids)
    return {
        "eval": topic_eval(project, ids),
        "dataset": topic_dataset(project, ids, workspace=workspace),
        "tests": tests,
        "shared": topic_shared(project, ids, tests),
    }
