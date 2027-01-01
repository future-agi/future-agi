"""The Topics landing's Explore views worked out ahead by the topic sweep,
beside Who is hit hardest's copies (``hurt_snapshot``).

A first open of What moved, What to fix first, Struggles with few errors,
Evals vs users, Where the money goes or Who is hit hardest's pair grid
reads the rows for seconds, and so does the first read of a grouping's
topic rows and change cards in a new hour. The landing's window ends on the
next whole hour, so the sweep reads each as the landing opens it (live,
Past 7D, no hub filters, no topic, compare with the previous 7 days, each
lens's default measure) over the hour's windows
(``hurt_snapshot.windows_ahead``): the rows and cards into their own
copies, each view's answer under the key the Explore view reads
(``explore.result_key``). A first open in the hour is then served from it.
Last, each grouping's rows by the Measure menu's slow measures
(``SLOW_MEASURES``) are read the same way, for a first pick in the hour.

Only an answer that is not kept yet is read. One warm shares the deadline
its caller gives it: no read starts with less than MIN_LEFT_S left, and the
next warm reads what this one did not. One read's failure never stops the
others. Not an Explore view: it stays out of ``explore.VIEWS``.
"""

from __future__ import annotations

import time
from datetime import datetime

import structlog

from tracer.services.topics import explore, freshness

logger = structlog.get_logger(__name__)

# The views read ahead, cheapest to miss last; "hurt_grid" is Who is hit
# hardest's "Show all pairs" (its ranked rows are hurt_snapshot's).
VIEWS = ("moved", "fixfirst", "silent", "evals", "spend", "hurt_grid")
# What the landing opens each view with.
COMPARE = "prev7"
SIGNAL = "reasked"
DAYS = 7
# A read with less than this left is not started.
MIN_LEFT_S = 20
# How users feel's picture: its lens, and the share it opens with.
FEEL_LENS = "feel"
FEEL_PICTURE_MEASURE = "frustrated_share"
# The views the landing sends its measure to; the others read the view's
# own default.
MEASURED = ("moved", "hurt")
# The Measure menu's slow measures, which the menu itself reads ahead as it
# opens: a first read of the rows by Cost per session in a new hour took
# 12.6 s on the quiet demo stack, far longer than a pick right after the
# menu opens waits. The sweep reads the rows by each the grouping offers,
# after its views.
SLOW_MEASURES = ("cost_per_session", "latency_p95")


def landing_read(view_id: str, *, lens: str, unit: str) -> tuple[str, dict]:
    """(view, params) as the Explore view builds them for the landing's own
    read of ``view_id``."""
    view = "hurt" if view_id == "hurt_grid" else view_id
    return view, {
        "run_id": None,
        "run": None,
        "signal": SIGNAL if view == "silent" else None,
        "eval_id": None,
        "attributes": None,
        "split": None,
        "grid": view_id == "hurt_grid",
        "filters": [],
        "rows_lens": explore.rows_lens(lens),
        "unit": unit,
    }


def measure_for(view: str, lens: str, default_measure: str) -> str:
    """The measure the Explore view reads the landing's request with."""
    if view in MEASURED:
        return default_measure
    return "ended_badly" if lens == "short" else "resolution_rate"


def lenses(config) -> list[str]:
    """The landing's lenses, What users want first; basic mode has no feel
    lens."""
    from tracer.services.topics.explore import hurt_snapshot

    basic = getattr(config, "reading_mode", "") == hurt_snapshot.BASIC_MODE
    found = [
        lens
        for lens in hurt_snapshot._lens_ids(config)
        if not (basic and lens == hurt_snapshot.FEEL_LENS)
    ]
    return sorted(found, key=lambda lens: lens != "want")


@freshness.fresh()
def warm(project, config, now: datetime, *, deadline: float) -> int:
    """Reads the landing's Explore views ahead and keeps them; how many
    answers were kept. The rows and cards are read as they are now, never
    answered with the build before (``freshness.fresh``). ``deadline`` is a
    ``time.monotonic()`` value. Never raises."""
    from tracer.services.topics.explore import hurt_snapshot

    basic = getattr(config, "reading_mode", "") == hurt_snapshot.BASIC_MODE
    unit = getattr(config, "unit", None) or "sessions"
    kept = 0
    try:
        wanted = lenses(config)
        windows = hurt_snapshot.windows_ahead(now, DAYS)
    except Exception:  # noqa: BLE001 - the warm is only skipped
        logger.exception("topics_explore_ahead_failed", project_id=str(project.pk))
        return 0
    for window in windows:
        for lens in wanted:
            default = hurt_snapshot._default_measure(project, lens, basic)
            # The rows and change cards first: every landing reads them.
            if deadline - time.monotonic() < MIN_LEFT_S:
                return kept
            _read_landing(project, lens, window, default)
            for view_id in VIEWS:
                if deadline - time.monotonic() < MIN_LEFT_S:
                    logger.info(
                        "topics_explore_ahead_out_of_time",
                        project_id=str(project.pk),
                        kept=kept,
                    )
                    return kept
                kept += _read_one(project, view_id, lens, window, default, unit)
            for measure_id in slow_measures(project, lens, default):
                if deadline - time.monotonic() < MIN_LEFT_S:
                    return kept
                _read_rows(project, lens, window, measure_id)
    return kept


def slow_measures(project, lens: str, default: str) -> list[str]:
    """The slow measures the grouping's Measure menu offers, but the one it
    opens with (its rows are read first); none when the menu is unread, and
    none on How users feel, whose picture's menu offers only the feelings'
    shares."""
    from tracer.services.topics import measures

    if lens == FEEL_LENS:
        return []
    try:
        catalog = measures.catalog(project, lens)
    except Exception:  # noqa: BLE001 - those reads stay on request
        logger.exception(
            "topics_explore_ahead_catalog_failed",
            project_id=str(project.pk),
            lens=lens,
        )
        return []
    offered = {
        item.get("id")
        for group in catalog.get("groups") or []
        for item in group.get("items") or []
    }
    return [m for m in SLOW_MEASURES if m in offered and m != default]


def _read_rows(project, lens, window, measure_id) -> None:
    """The grouping's topic rows by ``measure_id`` for the window, read into
    their own copy as a Measure pick reads them."""
    from tracer.services.topics import analytics

    try:
        analytics.overview(
            project,
            lens,
            window=window,
            compare=COMPARE,
            measure_id=measure_id,
            unit_ids=None,
            sort=None,
            with_why=False,
            filters=[],
        )
    except Exception:  # noqa: BLE001 - that read stays on request
        logger.exception(
            "topics_explore_ahead_measure_failed",
            project_id=str(project.pk),
            lens=lens,
            measure=measure_id,
        )


def _read_landing(project, lens, window, measure_id) -> None:
    """The landing's topic rows and change cards for the window, read into
    their own copies: ``analytics.overview`` and ``changes.cards`` keep each
    per exact request and data stamp (why links and the order are applied
    on every read, outside the copy), so a copy already kept costs one
    cache read."""
    from tracer.services.topics import analytics, changes

    try:
        analytics.overview(
            project,
            lens,
            window=window,
            compare=COMPARE,
            measure_id=measure_id,
            unit_ids=None,
            sort=None,
            with_why=False,
            filters=[],
        )
        changes.cards(
            project,
            lens,
            window=window,
            compare=COMPARE,
            measure_id=measure_id,
            unit_ids=None,
            filters=[],
        )
    except Exception:  # noqa: BLE001 - those reads stay on request
        logger.exception(
            "topics_explore_ahead_landing_failed",
            project_id=str(project.pk),
            lens=lens,
        )
    if lens != FEEL_LENS:
        return
    # How users feel draws its own picture: the requests (What users want)
    # measured by a feeling's share, Frustrated first (overview.js:2085).
    # Its first open read it on request (4 s on the demo project).
    try:
        analytics.overview(
            project,
            "want",
            window=window,
            compare=COMPARE,
            measure_id=FEEL_PICTURE_MEASURE,
            unit_ids=None,
            sort="measure",
            with_why=False,
            filters=[],
        )
    except Exception:  # noqa: BLE001 - that read stays on request
        logger.exception(
            "topics_explore_ahead_feel_picture_failed",
            project_id=str(project.pk),
        )


def _read_one(project, view_id, lens, window, default, unit) -> int:
    """Reads one view ahead unless its answer is already kept; 1 when it was
    kept now."""
    view, params = landing_read(view_id, lens=lens, unit=unit)
    measure_id = measure_for(view, lens, default)
    try:
        key = explore.result_key(
            view,
            project,
            lens=lens,
            window=window,
            compare=COMPARE,
            measure_id=measure_id,
            topic_id=None,
            params=params,
        )
        if key is None or explore.kept(key, project) is not None:
            return 0
        out = explore.run(
            view,
            project,
            lens=lens,
            window=window,
            compare=COMPARE,
            measure_id=measure_id,
            unit_ids=None,
            topic_id=None,
            params=params,
            source=explore.SOURCE_LIVE,
            keep_as=key,
        )
    except Exception:  # noqa: BLE001 - that read stays on request
        logger.exception(
            "topics_explore_ahead_failed",
            project_id=str(project.pk),
            view=view_id,
            lens=lens,
        )
        return 0
    return 1 if explore.storable(out) else 0
