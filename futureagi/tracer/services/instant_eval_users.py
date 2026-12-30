"""Which users a user question reads: the Users view's own population.

A user question is asked about the Users view: its window, its filters and
its search text. ``count_users`` and ``pick_users`` resolve that population
with the Users list itself (``UsersListManager.matching_user_ids``), so a run
reads exactly the users the view lists.

A count reads for a time budget per call, and the next call carries on; until it
has read them all, the users found so far are a lower bound. A page of users that
can't be read in an estimate's budget is read once off the request, so the next
estimate finds it.

``cityhash64(user id)`` order is the same uniform random sample, and extends the
same way, as for the traces, spans and sessions a run picks
(``instant_eval_rows``). ``count_view`` and ``pick_view`` resolve any unit's view,
for Instant eval and Insights alike.

``user_sessions`` reads each user's latest sessions inside the run's window.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import defaultdict
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

import structlog
from django.conf import settings
from django.core.cache import cache

from tracer.services.instant_eval_rows import (
    SESSIONS_PER_USER,
    Population,
    PopulationUnavailable,
    _aware,
    _frozen_filters,
    lowest_hashes,
    view_deadline,
)
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb.errors import is_read_budget_error

logger = structlog.get_logger(__name__)

# Users one statement answers. Each works out all of the view's users again, so
# most views are one page.
USER_PAGE = 200_000
# A count is kept this long, and a count in progress resumes within it.
COUNT_CACHE_TTL = 600
# Pages read off the request, for the next estimate.
_LATER = ThreadPoolExecutor(max_workers=2, thread_name_prefix="instant-eval-users")


def estimate_budget_s() -> float:
    # How long an estimate (asked again on every filter edit) may spend
    # counting users before it reports the users found so far as a lower bound.
    return float(getattr(settings, "INSTANT_EVAL_USERS_ESTIMATE_BUDGET_S", 3))


def run_budget_s() -> float:
    # How long starting a run may spend finishing that count, or picking a
    # report's sample, before it gives up and says so.
    return float(getattr(settings, "INSTANT_EVAL_USERS_RUN_BUDGET_S", 60))


class UsersCountIncomplete(PopulationUnavailable):
    """Counting the users took longer than a run may wait. What was counted
    is kept, so asking again carries on from there."""

    def __init__(self, counted: int):
        self.counted = counted
        super().__init__(
            f"Still counting these users ({counted:,} so far). Try again in a "
            "moment, or narrow the filters or the date range."
        )


def unsupported_filter_columns(filters: list[dict]) -> list[str]:
    """System fields a Users filter names that the Users list has no column
    for. The list would read each as a span attribute no span carries, and
    match no user (or every one) without saying so. A custom attribute, an
    eval or annotation result, a date, a per-user column (traces, cost,
    sessions, latency, ...) and a span dimension it answers from the user's
    spans (status, model, name, ...) are all supported."""
    from tracer.services.trajectdb.query_builders.session_user_view_helpers import (
        SPAN_DIMENSIONS,
        USER_COLUMNS,
        filter_col_type,
        filter_column,
        is_user_date_filter,
    )

    unsupported: list[str] = []
    for item in filters or []:
        kind = filter_col_type(item)
        if is_user_date_filter(item) or kind in ("EVAL_METRIC", "ANNOTATION"):
            continue
        column = filter_column(item)
        property_id = str(item.get("property_id") or item.get("propertyId") or "")
        system = kind in ("SYSTEM_METRIC", "NORMAL") or property_id.startswith(
            "system_attribute:"
        )
        if system and column not in USER_COLUMNS and column not in SPAN_DIMENSIONS:
            unsupported.append(column)
    return list(dict.fromkeys(unsupported))


def unsupported_filter_message(filters: list[dict]) -> str | None:
    """The sentence a Users scope with unsupported system fields is refused
    with, or None."""
    unsupported = unsupported_filter_columns(filters)
    if not unsupported:
        return None
    names = ", ".join(f'"{column}"' for column in unsupported)
    return f"The Users view can't filter on {names}."


def _deadline(budget_s: float | None) -> ReadDeadline:
    if budget_s is None:
        return view_deadline()
    return view_deadline(max(1, int(budget_s * 1000)))


class _UsersView:
    """The Users view a question is asked about, pinned to its window."""

    def __init__(self, project_id: str, filters: list[dict], search: str | None):
        from tracer.models.project import Project
        from tracer.services.users_list_manager import UsersListManager

        self.project_id = str(project_id)
        self.search = (search or "").strip() or None
        self.pinned, self.start, self.end = _frozen_filters(filters, "sessions")
        org_id = (
            Project.objects.filter(id=self.project_id)
            .values_list("organization_id", flat=True)
            .first()
        )
        if org_id is None:
            raise PopulationUnavailable("Project not found.")
        try:
            # The page's projection is irrelevant here: only what the filters
            # need is read.
            self.manager = UsersListManager(
                organization_id=str(org_id),
                allowed_project_ids=[self.project_id],
                project_id=self.project_id,
                search=self.search,
                filters=self.pinned,
                requested_columns=[],
            )
        except ValueError as exc:
            raise PopulationUnavailable(str(exc)) from exc

    def pages(
        self, *, after: str | None = None, deadline: ReadDeadline
    ) -> Iterator[list[str]]:
        """The ids of the view's users past ``after``, in id order. The last page
        is shorter than USER_PAGE."""
        while True:
            try:
                page = self.manager.matching_user_ids(
                    limit=USER_PAGE, after=after, deadline=deadline
                )
            except ValueError as exc:
                raise PopulationUnavailable(
                    "These filters can't be read on the server."
                ) from exc
            yield page
            if len(page) < USER_PAGE:
                return
            after = page[-1]

    def cache_key(self) -> str:
        raw = json.dumps(
            [self.project_id, self.pinned, self.search], sort_keys=True, default=str
        )
        return "ie-users-count:v4:" + hashlib.sha1(raw.encode()).hexdigest()


def _count_on(
    view: _UsersView, key: str, state: dict[str, Any], deadline: ReadDeadline
) -> dict[str, Any]:
    """Count the users after the state's place, keeping the progress after each
    page, until the last one. Raises when the deadline passes first."""
    for page in view.pages(after=state["after"], deadline=deadline):
        state = {
            "total": state["total"] + len(page),
            "after": page[-1] if page else state["after"],
            "done": len(page) < USER_PAGE,
        }
        cache.set(key, state, COUNT_CACHE_TTL)
    return state


def _count_later(view: _UsersView, key: str) -> None:
    """Carry on with a count too slow for an estimate off the request, once at a
    time, for the next estimate."""
    reading = f"{key}:reading"
    if not cache.add(reading, 1, timeout=int(run_budget_s()) + 30):
        return

    def work() -> None:
        try:
            _count_on(view, key, _counted(key), _deadline(run_budget_s()))
        except Exception:
            logger.warning("instant_eval_users_read_later_failed", exc_info=True)
        finally:
            cache.delete(reading)

    _LATER.submit(work)


def _counted(key: str) -> dict[str, Any]:
    return cache.get(key) or {"total": 0, "after": None, "done": False}


def count_users(
    project_id: str,
    filters: list[dict],
    *,
    search: str | None = None,
    finish: bool = False,
) -> Population:
    """How many users the Users view lists for these filters and search.

    Users are counted within a time budget per call, and each call carries on
    where the last one stopped: until every user is counted, the count so far is
    a lower bound. ``finish`` (a run about to start) counts to the end within the
    run's budget, or raises ``UsersCountIncomplete``."""
    view = _UsersView(project_id, filters, search)
    key = view.cache_key()
    state = _counted(key)
    if not state["done"]:
        started = time.monotonic()
        deadline = _deadline(run_budget_s() if finish else estimate_budget_s())
        try:
            state = _count_on(view, key, state, deadline)
        except Exception as exc:
            if not is_read_budget_error(exc):
                raise
            state = _counted(key)
            if finish and not state["done"]:
                raise UsersCountIncomplete(state["total"]) from exc
            _count_later(view, key)
        logger.info(
            "instant_eval_users_counted",
            project_id=view.project_id,
            total=state["total"],
            done=state["done"],
            ms=int((time.monotonic() - started) * 1000),
        )
    return Population(
        state["total"], not state["done"], view.start, view.end, view.pinned
    )


def pick_users(
    project_id: str,
    filters: list[dict],
    *,
    n: int,
    after: int | None,
    search: str | None = None,
    budget_s: float | None = None,
) -> list[tuple[str, int]]:
    """The view's next ``n`` users in hash order, as (end user id, hash). None
    when ``budget_s`` runs out: which come first takes all of the ids."""
    if n <= 0:
        return []
    view = _UsersView(project_id, filters, search)
    try:
        return lowest_hashes(view.pages(deadline=_deadline(budget_s)), n, after)
    except Exception as exc:
        if budget_s is None or not is_read_budget_error(exc):
            raise
        return []


def user_sessions(
    project_id: str, user_ids: list[str], start: datetime, end: datetime
) -> list[str]:
    """Each user's latest sessions inside the window, newest first. A merged
    user's sessions under its old ids count as its own."""
    from tracer.services.trajectdb.span_reader import get_reader

    if not user_ids:
        return []
    with get_reader() as reader:
        roots = reader.roots_by_end_user_ids(
            [str(u) for u in user_ids],
            project_id=str(project_id),
            since=_aware(start),
            until=_aware(end),
        )
    first: dict[tuple[str, str], Any] = {}
    for span in roots:
        if not span.trace_session_id or not span.end_user_id:
            continue
        key = (str(span.end_user_id), str(span.trace_session_id))
        if key not in first or span.start_time < first[key]:
            first[key] = span.start_time
    by_user: dict[str, list[tuple[Any, str]]] = defaultdict(list)
    for (user, session), started in first.items():
        by_user[user].append((started, session))
    out: list[str] = []
    seen: set[str] = set()
    for user in [str(u) for u in user_ids]:
        latest = sorted(by_user.get(user, []), reverse=True)[:SESSIONS_PER_USER]
        for _, session in latest:
            if session not in seen:
                seen.add(session)
                out.append(session)
    return out


def count_view(
    project_id: str,
    unit: str,
    filters: list[dict],
    *,
    search: str | None = None,
    finish: bool = False,
) -> Population:
    """How many rows any unit's view holds: users here, the other units from
    their grid's own count (``instant_eval_rows``)."""
    from tracer.services.instant_eval_rows import count_population

    if unit == "users":
        return count_users(project_id, filters, search=search, finish=finish)
    return count_population(project_id, unit, filters)


def pick_view(
    project_id: str,
    unit: str,
    filters: list[dict],
    *,
    n: int,
    after: int | None,
    search: str | None = None,
    budget_s: float | None = None,
) -> list[tuple[str, int]]:
    """The next ``n`` rows of any unit's view in hash order."""
    from tracer.services.instant_eval_rows import pick_rows

    if unit == "users":
        return pick_users(
            project_id, filters, n=n, after=after, search=search, budget_s=budget_s
        )
    return pick_rows(project_id, unit, filters, n=n, after=after)
