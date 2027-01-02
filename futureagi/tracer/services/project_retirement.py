"""Marks what a deleted project stored as deleted, in the background.

``soft_delete_projects`` deletes the project, its settings and the first
``INLINE_ROWS`` of its stored rows in the request, and writes a
``ProjectRetirement`` row in the same transaction. The scheduled
``retire_deleted_projects`` activity works those rows off from there:

* Postgres: scores, evaluations, spans, traces and sessions
  (``project_rows`` tells which evaluations and scores are the project's).
* ClickHouse ``traces`` and ``spans`` (``project_tombstones``).
* ClickHouse ``tracer_eval_logger`` and ``model_hub_score`` are copies of the
  Postgres tables, kept by change capture, whose versions only it may set. They
  follow the Postgres rows; nothing here writes to them.

The ClickHouse rollups and catalogs add up inserts and hold no row to mark.
They are read for a live project only.

Nothing is removed for good, and what was stored after the deletion is left
alone. A row that another project or organization may own is left live too, and
its step is listed in ``ProjectRetirement.unresolved``.

Every write holds the project and the work on it (``_Run.held``) and first
checks that the project is still deleted, by the same deletion, and that this
run still has the work. A restore, a second deletion or another run waits for
the write to end, and the next write finds out about it.

A pass goes through the steps once and keeps its place, so a lost worker costs
one batch. A project is finished after a whole pass that began some time after
the deletion and found nothing: rows that were on their way are found by then.

One activity runs at a time, in short batches with a pause after each. It looks
at the clock before each batch. A large project takes as many runs as it needs,
and the others get their turn in between.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Any

import structlog
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from tfc.routers import force_primary
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.project_retirement import ProjectRetirement
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.services import project_rows
from tracer.services.clickhouse.read_budget import is_time_limit_error
from tracer.services.clickhouse.v2 import project_tombstones
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)
from tracer.services.eval_tasks.entries import soft_delete_eval_results

logger = structlog.get_logger(__name__)

# The rows of one table that the delete request itself marks. A small project
# is done when the request answers; a large one does not hold its locks long.
INLINE_ROWS = 2_000

# Postgres rows read, and marked in one transaction, at a time.
_BATCH = 1_000
# Traces, sessions or scores whose owner is looked up at a time.
_LOOKUPS = 500
# Projects of the organization that one lookup of the scores' ids asks for.
_LOOKUP_PROJECTS = 2_000
# Left to everyone else's queries after each batch.
_PAUSE_SECONDS = 0.05
# Longer than the activity may run (``retire_deleted_projects``).
_LEASE = timedelta(minutes=15)
# After the deletion, and after each pass that found something, before the pass
# that checks the work: rows in transit have arrived by then.
_RECHECK_AFTER = timedelta(minutes=10)
# Rows with an unclear owner are looked at again this often.
_UNRESOLVED_AFTER = timedelta(days=1)
_LONGEST_WAIT = timedelta(hours=1)
# The days ``toDate`` knows, and so the partitions of ``spans``.
_FIRST_DAY, _LAST_DAY = date(1970, 1, 1), date(2149, 6, 6)
_DAY_HOURS = 24

_PAUSED, _FAILED, _PASSED, _LOST = "paused", "failed", "passed", "lost"
# Scores that name their project, and scores that do not.
_SCORE_STEPS = frozenset({"scores", "unstamped_scores"})


class _OutOfTime(Exception):
    """The run has used its budget."""


class _Superseded(Exception):
    """The project was restored or deleted anew, or another run has the work."""


class _ClickHouseUnavailable(Exception):
    """ClickHouse holds rows of the project and its reads are turned off."""


def schedule(projects: Iterable[tuple[Any, Any]], *, cutoff: datetime) -> None:
    """Record the work for these ``(project id, organization id)`` pairs,
    deleted at ``cutoff``, in the caller's transaction. A project that was
    restored and is deleted again starts over."""
    needs_clickhouse = project_tombstones.clickhouse_configured()
    ProjectRetirement.objects.bulk_create(
        [
            ProjectRetirement(
                project_id=project_id,
                organization_id=organization_id,
                cutoff=cutoff,
                needs_clickhouse=needs_clickhouse,
                due_at=cutoff,
            )
            for project_id, organization_id in projects
        ],
        update_conflicts=True,
        unique_fields=["project_id"],
        update_fields=[
            "organization_id",
            "cutoff",
            "needs_clickhouse",
            "progress",
            "unresolved",
            "attempts",
            "due_at",
            "finished_at",
        ],
    )


def run_due(budget_seconds: float) -> dict[str, int]:
    """Work on the projects that are due, the longest waiting first, until the
    budget is spent or none is due. Returns counts for the log."""
    deadline = time.monotonic() + budget_seconds
    counts = {"projects": 0, "rows": 0, "finished": 0, "failed": 0}
    # No read may come from a replica that lags behind the deletion.
    with force_primary():
        while time.monotonic() < deadline:
            job = _take()
            if job is None:
                break
            counts["projects"] += 1
            if not _still_deleted(job):
                # Restored since, or gone with its organization.
                counts["finished"] += _settle(
                    job, finished_at=timezone.now(), progress={}
                )
                continue
            run = _Run(job, deadline)
            outcome = _advance(run)
            if outcome == _PASSED:
                outcome = _last_look(job)
            counts["rows"] += run.rows
            counts["failed"] += outcome == _FAILED
            counts["finished"] += _record(job, outcome)
    return counts


def _take() -> ProjectRetirement | None:
    """Take the next due project. It is due again after the lease, so no other
    run takes it meanwhile, and one does if this run is lost. One that is being
    written for is passed over, however old its lease."""
    now = timezone.now()
    with transaction.atomic():
        job = (
            ProjectRetirement.objects.select_for_update(skip_locked=True)
            .filter(finished_at__isnull=True, due_at__lte=now)
            .order_by("due_at")
            .first()
        )
        if job is not None:
            job.due_at = now + _LEASE
            job.save(update_fields=["due_at"])
    return job


def _still_deleted(job: ProjectRetirement) -> bool:
    """Whether the project is deleted. Deleted at another time than recorded,
    it was restored and deleted past ``soft_delete_projects``; the work then
    starts over with that time."""
    deleted_at = list(
        Project._base_manager.filter(
            pk=job.project_id, organization_id=job.organization_id, deleted=True
        ).values_list("deleted_at", flat=True)
    )
    if not deleted_at:
        return False
    [moment] = deleted_at
    if moment is not None and moment != job.cutoff:
        again = {"cutoff": moment, "progress": {}, "unresolved": [], "attempts": 0}
        if _settle(job, **again):
            for name, value in again.items():
                setattr(job, name, value)
    return True


class _Run:
    """One try at one project: what it knows of the job, its time, and its hold
    on the project.

    ``job.progress`` holds ``started``, when the pass began; ``done`` and
    ``failed``, names of steps, the latter in the order they were last tried;
    ``changed``, whether the pass marked anything or left something for the
    next one; ``partial``, whether it goes through some of the steps only;
    ``unresolved``, names of steps that left a row live because its owner is
    unclear; and ``at``, the place of each step that has one.
    """

    def __init__(self, job: ProjectRetirement, deadline: float) -> None:
        self.job = job
        self.deadline = deadline
        self.rows = 0

    def time_is_up(self) -> bool:
        return time.monotonic() >= self.deadline

    def go_on(self) -> None:
        """Call before each batch, also one that only reads. What a read found
        is written, or kept for the next run, before this is called again, so
        every run gets further however long its reads take."""
        if self.time_is_up():
            raise _OutOfTime

    def pause(self) -> None:
        time.sleep(_PAUSE_SECONDS)

    def at(self, step: str) -> dict[str, Any]:
        """The place of a step. ``keep`` or ``held`` stores what is put in."""
        places: dict[str, dict[str, Any]] = self.job.progress.setdefault("at", {})
        return places.setdefault(step, {})

    def count(self, rows: int) -> None:
        self.rows += rows
        if rows:
            self.job.progress["changed"] = True

    def unresolved(self, step: str) -> None:
        steps = self.job.progress.setdefault("unresolved", [])
        if step not in steps:
            steps.append(step)

    def keep(self) -> None:
        """Store the place of the pass."""
        if not _settle(self.job, progress=self.job.progress):
            raise _Superseded

    @contextmanager
    def held(self) -> Iterator[None]:
        """A transaction that holds the project and its work, for one write.

        The gate, then the project, then its rows: the order of every other
        delete, and the work after the project as in ``soft_delete_projects``.
        Keep reads of ClickHouse outside, the locks last as long as the block.
        """
        job = self.job
        with cooperative_pg_response_writer(), transaction.atomic():
            project = (
                Project._base_manager.using("default")
                .select_for_update(no_key=True, of=("self",))
                .filter(
                    pk=job.project_id,
                    organization_id=job.organization_id,
                    deleted=True,
                    deleted_at=job.cutoff,
                )
                .values_list("pk", flat=True)
            )
            work = (
                ProjectRetirement.objects.using("default")
                .select_for_update()
                .filter(
                    pk=job.pk,
                    cutoff=job.cutoff,
                    due_at=job.due_at,
                    finished_at__isnull=True,
                )
                .values_list("pk", flat=True)
            )
            if not list(project) or not list(work) or timezone.now() >= job.due_at:
                raise _Superseded
            yield
            self.keep()


def _advance(run: _Run) -> str:
    """Go on with the project's pass.

    A step that fails does not keep the later ones from running: ClickHouse
    may be down while Postgres is not. It is tried again on the next run, after
    the steps that have not failed, so it cannot use up their time. The failed
    ones take turns: the one that was tried last comes last.
    """
    job = run.job
    progress = job.progress
    progress.setdefault("started", timezone.now().isoformat())
    done: list[str] = progress.setdefault("done", [])
    failed: list[str] = progress.setdefault("failed", [])
    left = [name for name in _STEPS if name not in done]
    outcome = _PASSED
    turns = [name for name in left if name not in failed]
    turns += [name for name in failed if name in left]
    for name in turns:
        try:
            run.go_on()
            if name in failed:
                # Its turn is used, however this try ends.
                failed.remove(name)
                failed.append(name)
            _STEPS[name](run)
        except _OutOfTime:
            return _FAILED if outcome == _FAILED else _PAUSED
        except _Superseded:
            logger.info("project_retirement_superseded", project_id=str(job.project_id))
            return _LOST
        except Exception as exc:  # noqa: BLE001 - logged and tried again
            _log_failure(job, name, exc)
            outcome = _FAILED
            if name not in failed:
                failed.append(name)
            continue
        done.append(name)
        progress.get("at", {}).pop(name, None)
        if name in failed:
            failed.remove(name)
    return outcome


def _log_failure(job: ProjectRetirement, step: str, exc: Exception) -> None:
    """The class only: a database error can quote what it read."""
    logger.error(
        "project_retirement_step_failed",
        project_id=str(job.project_id),
        step=step,
        attempts=job.attempts + 1,
        error_type=type(exc).__name__,
    )


def _another_pass(job: ProjectRetirement) -> bool:
    """Whether a whole pass has to follow this one: it changed something, or it
    began too early to find what was still on its way."""
    started = datetime.fromisoformat(job.progress["started"])
    return bool(job.progress.get("changed")) or started < job.cutoff + _RECHECK_AFTER


def _last_look(job: ProjectRetirement) -> str:
    """End a pass that found nothing with a look for a score that got its
    project between the two score steps: neither of them saw it.

    A look that fails is tried again like a step. All the steps are done by
    then, so the next run has nothing but this look left, and looks anew.
    """
    if _another_pass(job):
        return _PASSED
    try:
        if _stamped_scores(job).exists():
            job.progress["changed"] = True
    except Exception as exc:  # noqa: BLE001 - logged and tried again
        _log_failure(job, "last_look", exc)
        return _FAILED
    return _PASSED


def _record(job: ProjectRetirement, outcome: str) -> bool:
    """Store where the project stands and when it is due; True once it is
    finished."""
    now = timezone.now()
    if outcome == _LOST:
        return False
    if outcome == _FAILED:
        wait = min(timedelta(minutes=2 ** min(job.attempts, 6)), _LONGEST_WAIT)
        _settle(
            job, due_at=now + wait, progress=job.progress, attempts=job.attempts + 1
        )
        return False
    if outcome == _PAUSED:
        _settle(job, due_at=now, progress=job.progress, attempts=0)
        return False

    unresolved = job.progress.get("unresolved", [])
    if unresolved:
        logger.warning(
            "project_retirement_rows_unresolved",
            project_id=str(job.project_id),
            steps=unresolved,
        )
    settled = {"attempts": 0, "unresolved": unresolved}
    if _another_pass(job):
        # A whole pass again, until a late enough one finds nothing.
        _settle(job, due_at=now + _RECHECK_AFTER, progress={}, **settled)
        return False
    if unresolved:
        # Nothing else is left: only those steps are gone through again.
        again = set(unresolved)
        if again & _SCORE_STEPS:
            # A score that gets its project moves from one of them to the other.
            again |= _SCORE_STEPS
        rest = {"partial": True, "done": [name for name in _STEPS if name not in again]}
        _settle(job, due_at=now + _UNRESOLVED_AFTER, progress=rest, **settled)
        return False
    if job.progress.get("partial"):
        # Resolved. Only a whole pass can say that nothing is left.
        _settle(job, due_at=now, progress={}, **settled)
        return False
    return _settle(job, finished_at=now, progress={}, **settled)


def _settle(job: ProjectRetirement, **values: Any) -> bool:
    """Write ``values`` unless the project was deleted anew, or its lease was
    taken over, since it was taken; whether they were written."""
    return bool(
        ProjectRetirement.objects.filter(
            pk=job.pk, cutoff=job.cutoff, due_at=job.due_at, finished_at__isnull=True
        ).update(**values)
    )


# ---------------------------------------------------------------------------
# The steps. Each goes on from its place until nothing is left.
# ---------------------------------------------------------------------------


def _mark(
    run: _Run,
    rows: models.QuerySet[Any],
    mark: Callable[[models.QuerySet[Any]], int],
    *,
    in_order: bool = True,
) -> None:
    """``mark`` the rows that are live now, a batch to a transaction.

    ``rows`` is asked again by the statement that writes: a row that stopped
    being the project's since it was read is not marked. ``in_order`` reads
    them by ``created_at``, which passes over what is marked already where an
    index has that order.
    """
    since = None
    while True:
        run.go_on()
        left = rows if since is None else rows.filter(created_at__gte=since)
        ordered = left.order_by("created_at") if in_order else left.order_by()
        found = list(ordered.values_list("pk", "created_at")[:_BATCH])
        if found:
            with run.held():
                run.count(mark(rows.filter(pk__in=[pk for pk, _created_at in found])))
            run.pause()
        if len(found) < _BATCH:
            return
        if in_order:
            since = found[-1][1]


def _pages(run: _Run, step: str, rows: models.QuerySet[Any]) -> Iterator[list[str]]:
    """The ids of ``rows``, ``_LOOKUPS`` at a time, from behind the last page
    that was worked off.

    A page is stored (``ids``) before the caller gets it, and stays until the
    caller comes back for the next. A run that had only the time to read it
    leaves it to the next run, which does not read it again. What else the
    caller puts in the place goes with the page.
    """
    place = run.at(step)
    while True:
        if "ids" not in place:
            run.go_on()
            found = _page_behind(rows, place.get("after"))
            if not found:
                return
            last_pk, last_created_at = found[-1]
            place["ids"] = [str(pk) for pk, _created_at in found]
            place["last"] = [last_created_at.isoformat(), str(last_pk)]
            run.keep()
        yield place["ids"]
        last = place["last"]
        place.clear()
        place["after"] = last
        run.keep()


def _page_behind(
    rows: models.QuerySet[Any], after: list[str] | None
) -> list[tuple[Any, datetime]]:
    """The next ids and times of ``rows``, oldest first."""
    if after is not None:
        created_at, pk = after
        moment = datetime.fromisoformat(created_at)
        rows = rows.filter(created_at__gte=moment).filter(
            Q(created_at__gt=moment) | Q(pk__gt=pk)
        )
    return list(
        rows.order_by("created_at", "pk").values_list("pk", "created_at")[:_LOOKUPS]
    )


def _project_rows(
    run: _Run, model: type[Trace] | type[ObservationSpan] | type[TraceSession]
) -> None:
    cutoff = run.job.cutoff
    _mark(
        run,
        model.no_workspace_objects.filter(
            project_id=run.job.project_id, created_at__lte=cutoff
        ),
        lambda rows: rows.update(deleted=True, deleted_at=cutoff),
    )


def _mark_scores(rows: models.QuerySet[Any]) -> int:
    now = timezone.now()
    # updated_at moves too, as in retire_trace_scores.
    return rows.update(deleted=True, deleted_at=now, updated_at=now)


def _mark_evaluations(rows: models.QuerySet[EvalLogger]) -> int:
    return soft_delete_eval_results(rows.order_by("pk"))


def _stamped_scores(job: ProjectRetirement) -> models.QuerySet[Any]:
    return project_rows.stamped_scores(
        [job.project_id], job.organization_id, job.cutoff
    )


def _scores(run: _Run) -> None:
    _mark(run, _stamped_scores(run.job), _mark_scores)


def _unstamped_scores(run: _Run) -> None:
    """Scores from before a score named its project. Whose they are is asked of
    both stores: a span id that Postgres knows from this project can be another
    project's in ClickHouse."""
    job, step = run.job, "unstamped_scores"
    with_clickhouse = _uses_clickhouse(job)
    workspace_id = (
        Project._base_manager.values_list("workspace_id", flat=True)
        .filter(pk=job.project_id)
        .get()
    )
    rows = project_rows.unstamped_scores(job.organization_id, workspace_id, job.cutoff)
    place = run.at(step)
    for ids in _pages(run, step, rows):
        if "scores" not in place:
            place["scores"] = project_rows.score_sources(rows.filter(pk__in=ids))
            place["found"] = []
        if with_clickhouse:
            _ask_clickhouse(run, place)
        sources, owners = _score_owners(job, place)
        verdicts = {
            source: project_rows.score_verdict(source, owners, job.project_id)
            for source in sources
        }
        mine = {
            source for source, found in verdicts.items() if found == project_rows.MINE
        }
        marked = 0
        if mine:
            with run.held():
                marked = _mark_unchanged_scores(job, rows, mine)
                run.count(marked)
        if marked < len(mine) or project_rows.CONTESTED in verdicts.values():
            run.unresolved(step)
        run.pause()


def _mark_unchanged_scores(
    job: ProjectRetirement,
    rows: models.QuerySet[Any],
    mine: set[project_rows.ScoreSource],
) -> int:
    """Mark those of ``mine`` that still name what they were judged by. They
    are locked first, so they name it until they are marked."""
    locked = project_rows.still_unstamped(
        rows.filter(pk__in=[source.score_id for source in mine]),
        job.project_id,
        job.organization_id,
    )
    unchanged = mine.intersection(
        project_rows.score_sources(
            locked.order_by("pk").select_for_update(of=("self",))
        )
    )
    return _mark_scores(rows.filter(pk__in=[source.score_id for source in unchanged]))


def _score_owners(
    job: ProjectRetirement, place: dict[str, Any]
) -> tuple[list[project_rows.ScoreSource], project_rows.SourceOwners]:
    """The scores of the page, and who owns what they name as far as known."""
    sources = [project_rows.ScoreSource._make(row) for row in place["scores"]]
    return sources, project_rows.SourceOwners(
        job.organization_id, sources, place["found"]
    )


def _ask_clickhouse(run: _Run, place: dict[str, Any]) -> None:
    """Find the owners that ClickHouse knows for the scores in ``place``.

    First for the project alone. Most of an organization's scores turn out to
    be other projects' by that, and only for the rest are the others asked.
    """
    job = run.job
    mine = str(job.project_id)
    if not place.get("narrowed"):
        _ask_projects(run, place, lambda after, _limit: [] if after else [mine])
        sources, owners = _score_owners(job, place)
        place["scores"] = [
            source
            for source in sources
            if project_rows.score_verdict(source, owners, mine) != project_rows.OTHER
        ]
        place.update(narrowed=True, read=0)
        run.keep()
    # As they are stored. Whose they are is not asked here: that would take its
    # time in every run, before the run gets any further.
    sources = [project_rows.ScoreSource._make(row) for row in place["scores"]]
    if sources:
        workspaces = {source.workspace_id for source in sources}
        _ask_projects(
            run,
            place,
            lambda after, limit: project_rows.other_projects(
                job.organization_id, mine, workspaces, after=after, limit=limit
            ),
        )


def _ask_projects(
    run: _Run,
    place: dict[str, Any],
    projects_behind: Callable[[str | None, int], list[str]],
) -> None:
    """Every read of ``SOURCE_READS``, over as many projects at a time as one
    read can look through. Each answer is stored with the place it was got at:
    the number of the ``read``, and the last project (``asked``). When the time
    is up after the projects are found, they are stored (``pending``) and are
    what the next run asks about first."""
    job = run.job
    sources = [project_rows.ScoreSource._make(row) for row in place["scores"]]
    reads = project_tombstones.SOURCE_READS
    while place.get("read", 0) < len(reads):
        read = reads[place.get("read", 0)]
        ids = project_rows.ids_of_kind(sources, read.kind)
        projects: list[str] = []
        limit = place.get("projects", _LOOKUP_PROJECTS)
        if ids:
            run.go_on()
            projects = place.get("pending", [])
            if not projects:
                projects = projects_behind(place.get("asked"), limit)
        if projects:
            if run.time_is_up():
                place["pending"] = projects
                run.keep()
                raise _OutOfTime
            try:
                found = project_tombstones.projects_of_sources(
                    projects, job.organization_id, read, ids
                )
            except Exception as exc:
                if len(projects) == 1 or not is_time_limit_error(exc):
                    raise
                place["projects"] = len(projects) // 2
                place.pop("pending", None)
                run.keep()
                continue
            known = {tuple(row) for row in place["found"]}
            known |= {(read.kind, *row) for row in found}
            place["found"] = sorted(known)
            place["projects"] = min(limit * 2, _LOOKUP_PROJECTS)
            place.pop("pending", None)
        if len(projects) == limit:
            place["asked"] = projects[-1]
        else:
            place["read"] = place.get("read", 0) + 1
            place.pop("asked", None)
        run.keep()


def _config_evaluations(run: _Run) -> None:
    """Results of the project's evaluation configs. Those of its tasks are a
    step of their own: a search that finds nothing leaves no place to go on
    from, and may take all the time of a run."""
    rows = project_rows.evaluations_by_config([run.job.project_id], run.job.cutoff)
    _mark(run, rows, _mark_evaluations, in_order=False)


def _task_evaluations(run: _Run) -> None:
    """Results that name a task of the project and no config."""
    rows = project_rows.evaluations_by_task([run.job.project_id], run.job.cutoff)
    _mark(run, rows, _mark_evaluations, in_order=False)


def _trace_evaluations(run: _Run) -> None:
    """Results that name neither, by the project's traces."""
    job, step = run.job, "trace_evaluations"
    traces = Trace._base_manager.filter(
        project_id=job.project_id, created_at__lte=job.cutoff
    )
    for ids in _pages(run, step, traces):
        _mark(
            run,
            project_rows.evaluations_on_traces([job.project_id], ids, job.cutoff),
            _mark_evaluations,
            in_order=False,
        )
        if project_rows.contested_evaluations_on_traces(
            job.project_id, ids, job.cutoff
        ).exists():
            run.unresolved(step)


def _session_evaluations(run: _Run) -> None:
    job, step = run.job, "session_evaluations"
    sessions = TraceSession._base_manager.filter(
        project_id=job.project_id, created_at__lte=job.cutoff
    )
    for ids in _pages(run, step, sessions):
        _mark(
            run,
            project_rows.evaluations_on_sessions([job.project_id], ids, job.cutoff),
            _mark_evaluations,
            in_order=False,
        )


def _uses_clickhouse(job: ProjectRetirement) -> bool:
    """Whether to look in ClickHouse. An install that keeps nothing there has
    nothing to do; one whose reads are turned off for now has, and waits."""
    if project_tombstones.clickhouse_reads_enabled():
        return True
    if job.needs_clickhouse:
        raise _ClickHouseUnavailable
    return False


def _clickhouse_traces(run: _Run) -> None:
    if not _uses_clickhouse(run.job):
        return
    place = run.at("clickhouse_traces")
    before = project_tombstones.version_at(run.job.cutoff)
    while True:
        run.go_on()
        page = project_tombstones.live_trace_page(
            run.job.project_id, before=before, after=place.get("after")
        )
        if page.rows:
            with run.held():
                project_tombstones.write_traces(page.rows)
                run.count(len(page.rows))
                place["after"] = page.after
            run.pause()
        if not page.more:
            return


def _clickhouse_spans(run: _Run) -> None:
    """A day at a time, in order. The place is the first day not looked at yet
    (``since``) and, once it is found, the ``day`` to work on. That one is
    stored before anything is done with it and stays until it is done, so the
    time spent looking for it is not lost."""
    if not _uses_clickhouse(run.job):
        return
    place = run.at("clickhouse_spans")
    while "day" in place or _find_span_day(run, place):
        _retire_span_day(run, place)


def _find_span_day(run: _Run, place: dict[str, Any]) -> bool:
    """Look for the next day with spans; False when there is none.

    One read looks at ``days`` days. They double while nothing is found, so
    empty years cost a few reads, and halve when the read takes too long.
    """
    since = date.fromisoformat(place.get("since", _FIRST_DAY.isoformat()))
    while since <= _LAST_DAY:
        run.go_on()
        days = place.get("days", 1)
        last = min(since + timedelta(days=days - 1), _LAST_DAY)
        try:
            day = project_tombstones.next_span_day(run.job.project_id, since, last)
        except Exception as exc:
            if not is_time_limit_error(exc):
                raise
            if days > 1:
                place["days"] = days // 2
                run.keep()
                continue
            # One day that is slow to look at is not empty.
            day = since
        if day is not None:
            place.clear()
            place["day"] = day.isoformat()
            run.keep()
            return True
        since = last + timedelta(days=1)
        place.update(since=since.isoformat(), days=days * 2)
        run.keep()
        run.pause()
    return False


def _retire_span_day(run: _Run, place: dict[str, Any]) -> None:
    """Work off ``place["day"]``, as many ``hours`` at a time as one read can
    list, from ``hour`` on and from behind the span ``after``.

    When the time is up after a listing, its next page is stored (``listed``)
    and is the first thing the next run works on.
    """
    job = run.job
    day = date.fromisoformat(place["day"])
    before = project_tombstones.version_at(job.cutoff)
    while True:
        hour = place.get("hour", 0)
        count = min(place.get("hours", _DAY_HOURS), _DAY_HOURS - hour)
        hours = project_tombstones.SpanHours(day, hour, count)
        run.go_on()
        if "listed" in place:
            listed = map(project_tombstones.LiveSpan.stored, place["listed"])
            _retire_spans(run, place, hours, list(listed))
            continue
        try:
            found = project_tombstones.live_span_keys(
                job.project_id,
                job.organization_id,
                hours,
                before=before,
                after=place.get("after"),
            )
        except Exception as exc:
            if count == 1 or not is_time_limit_error(exc):
                raise
            place["hours"] = count // 2
            run.keep()
            continue
        if found.contested:
            run.unresolved("clickhouse_spans")
        for page in project_tombstones.span_pages(found.spans):
            if run.time_is_up():
                place["listed"] = page
                run.keep()
                raise _OutOfTime
            _retire_spans(run, place, hours, page)
        if found.more:
            place["after"] = found.after
        elif hour + count < _DAY_HOURS:
            place.pop("after", None)
            place.update(hour=hour + count, hours=count * 2)
        else:
            place.clear()
            place["since"] = (day + timedelta(days=1)).isoformat()
            run.keep()
            return
        run.keep()


def _retire_spans(
    run: _Run,
    place: dict[str, Any],
    hours: project_tombstones.SpanHours,
    spans: list[project_tombstones.LiveSpan],
) -> None:
    """Write the tombstones of one page of spans, and the place behind it."""
    job = run.job
    found = project_tombstones.span_tombstones(
        job.project_id,
        job.organization_id,
        hours,
        spans,
        before=project_tombstones.version_at(job.cutoff),
    )
    if found.contested:
        run.unresolved("clickhouse_spans")
    if len(found.rows) < len(spans):
        # Something changed since they were listed. The next pass looks again.
        run.job.progress["changed"] = True
    with run.held():
        if found.rows:
            project_tombstones.write_spans(found.rows)
        run.count(len(found.rows))
        place["after"] = spans[-1].place
        place.pop("listed", None)
    run.pause()


_STEPS: dict[str, Callable[[_Run], None]] = {
    "scores": _scores,
    "unstamped_scores": _unstamped_scores,
    "config_evaluations": _config_evaluations,
    "task_evaluations": _task_evaluations,
    "trace_evaluations": _trace_evaluations,
    "session_evaluations": _session_evaluations,
    "spans": lambda run: _project_rows(run, ObservationSpan),
    "traces": lambda run: _project_rows(run, Trace),
    "sessions": lambda run: _project_rows(run, TraceSession),
    "clickhouse_traces": _clickhouse_traces,
    "clickhouse_spans": _clickhouse_spans,
}
