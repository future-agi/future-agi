"""Try a project's own lens on a few of its sessions before adding it.

A handful of sessions are drawn from the scope the way discovery draws its
sample (the Sessions list's own queries, in hash order), read with
``insights.units`` and summarised for the one lens (``summarise``). Each row
is the session, the start of what its user wrote and the lens's label for
it. Nothing is stored.

A project whose Topics reads traces (voice calls, or a project without
sessions) is previewed on traces; each row's ``session_id`` then carries the
trace id.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from ee.agenthub.insights.llm import InsightModelError, InsightModelSetupError, Spend
from ee.agenthub.insights.units import UnitText
from ee.agenthub.topics import discover, summarise
from tracer.services import instant_eval_rows as rows

LENS_ID = "preview"
SAMPLE_SIZE = 5
MAX_SAMPLE_SIZE = 10
# Sessions drawn per row asked for: a session with no text to read is
# skipped.
DRAW_FACTOR = 2


def preview(
    project_id: str,
    *,
    question: str,
    mode: str = "auto",
    labels=(),
    scope_filters=None,
    window: tuple[datetime, datetime] | None = None,
    agent_description: str = "",
    redact_pii: bool = False,
    sample_size: int = SAMPLE_SIZE,
    spend: Spend | None = None,
    unit: str | None = None,
) -> list[dict]:
    """``[{session_id, excerpt, label}]`` for up to ``sample_size`` sessions
    of the scope read through one lens: its ``question``, answered freely
    (``auto``) or with one of ``labels`` or ``Other`` (``list``).

    ``scope_filters`` are in the list filter shape, already validated (and
    bound to the asking user) by the caller; without a date filter they are
    read over ``window``, else the last 30 days. With ``redact_pii`` the
    excerpts are redacted as the text sent to the model is.

    Raises ValueError for a lens with no question (``PopulationUnavailable``,
    also a ValueError, when the scope can't be read on the server), and the
    model's error when no session could be read."""
    lens = {
        "id": LENS_ID,
        "question": question,
        "mode": mode,
        "labels": list(labels or []),
    }
    if not summarise.resolve_lenses([lens]):
        raise ValueError("no lens to read")
    size = max(1, min(int(sample_size or SAMPLE_SIZE), MAX_SAMPLE_SIZE))
    spend = spend if spend is not None else Spend()
    unit = discover.resolve_unit(project_id, unit)
    filters = discover.scope_with_window(scope_filters, window)
    population = rows.count_population(str(project_id), unit, filters)
    if population.count <= 0:
        return []
    picked = rows.pick_rows(
        str(project_id),
        unit,
        population.filters,
        n=min(size * DRAW_FACTOR, population.count),
        after=None,
    )
    session_ids = [rid for rid, _ in picked]
    loaded = (
        discover.load_units(str(project_id), unit, session_ids) if session_ids else {}
    )
    # In the sample's order, which the loader doesn't keep.
    sessions: list[UnitText] = []
    for session_id in session_ids:
        unit_text = loaded.get(session_id)
        if unit_text is not None and unit_text.content.strip() and len(sessions) < size:
            sessions.append(unit_text)
    stopped: list[InsightModelSetupError] = []

    def one(unit):
        if stopped:
            return None
        try:
            return summarise.summarise(
                unit.content,
                [lens],
                agent_description=agent_description,
                redact_pii=redact_pii,
                spend=spend,
                key=unit.unit_id,
            )
        except InsightModelSetupError as exc:
            stopped.append(exc)
        except InsightModelError:
            pass
        return None

    with ThreadPoolExecutor(max_workers=max(1, len(sessions))) as pool:
        readings = list(pool.map(one, sessions))
    if stopped:
        raise stopped[0]
    out = []
    for unit_text, reading in zip(sessions, readings, strict=True):
        if reading is None:
            continue
        excerpt = (
            summarise._redacted(unit_text.excerpt) if redact_pii else unit_text.excerpt
        )
        out.append(
            {
                "session_id": unit_text.unit_id,
                "excerpt": excerpt,
                "label": reading["lenses"][LENS_ID]["label"],
            }
        )
    if sessions and not out:
        raise InsightModelError(discover.NOTHING_READ, unavailable=True)
    return out


def examples(
    project_id: str,
    picked,
    *,
    unit: str | None = None,
    redact_pii: bool = False,
) -> list[dict]:
    """``[{session_id, excerpt, label}]`` for units a grouping preview
    already put in its groups (``picked``: ``[(unit id, group)]``), in that
    order: their opening words, read with no model. A unit with no text to
    show is left out."""
    from tracer.services.topics.store import canonical_unit_id

    picked = list(picked or [])
    if not picked:
        return []
    unit = discover.resolve_unit(project_id, unit)
    ids = [unit_id for unit_id, _ in picked]
    loaded = discover.load_units(str(project_id), unit, ids, redact_pii=redact_pii)
    by_id = {canonical_unit_id(key): text for key, text in (loaded or {}).items()}
    out = []
    for unit_id, label in picked:
        unit_text = by_id.get(canonical_unit_id(unit_id))
        if unit_text is None or getattr(unit_text, "content_unavailable", False):
            continue
        excerpt = (
            summarise._redacted(unit_text.excerpt) if redact_pii else unit_text.excerpt
        )
        if not str(excerpt or "").strip():
            continue
        out.append(
            {"session_id": unit_text.unit_id, "excerpt": excerpt, "label": label}
        )
    return out
