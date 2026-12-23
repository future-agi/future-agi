"""Find a project's first topics, per lens, on a sample of its sessions.

Up to SAMPLE_SIZE units are drawn from the scope the way a report draws its
sample (the Sessions or Trace list's own queries, in hash order), read with
``insights.units`` and summarised once for every lens. The unit is the
project's Topics unit (CONTRACT C2): sessions, or traces for voice projects
and projects without sessions.

Reading goes through ``ee.agenthub.topics.read.read_unit``, which falls back
to a basic reading without a model when no model can be used (CONTRACT C3),
so a preview never stops for want of a provider.

A lens the model answers freely (``auto``) is grouped as Insights groups a
report: each unit's answer is embedded, k-means makes the base clusters, each
is named against its nearest outside answers (``naming.name_group``: the
thinking model, else the group's most distinctive words) and, when every
name came from the model, organised under a few top-level topics. A lens
with the project's own labels (``list``) is grouped by those labels.

Embeddings come from ``ee.agenthub.topics.embed.embed_texts``: model
serving, else the configured provider, else a fixed hashing vectoriser that
needs no fitting, so its vectors stay comparable across runs.
``EmbeddingsUnavailable`` is raised only when all of them fail. TF-IDF
vectors are fitted per run and could not be compared with the next one, so
they are never used.

A session whose source data is past the organization's retention, or whose
arrival is unknown under a finite retention, is not read. With ``redact_pii``
every cut in the session text is clear of a value redaction would replace, so
no part of one reaches the model.

What is returned holds counts and unit ids only: no quotes, summaries or
vectors are kept, unless the caller asks with ``keep=True`` (turning Topics
on, which stores them as facts and centroids).
"""

from __future__ import annotations

import copy
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, cast

import numpy as np
import structlog

from ee.agenthub.insights import clustering, facets, units
from ee.agenthub.insights.facets import OUTCOMES
from ee.agenthub.insights.llm import InsightModelError, InsightModelSetupError, Spend
from ee.agenthub.topics import attribute_lens, summarise
from ee.agenthub.topics.naming import is_leftover
from ee.agenthub.topics.read import mark_of
from tracer.services import instant_eval_rows as rows
from tracer.services.analysis_retention import source_time
from tracer.services.topics import session_source

logger = structlog.get_logger(__name__)

SAMPLE_SIZE = 500
# The window a scope without a date filter is read over.
WINDOW_DAYS = 30
DATE_TYPES = frozenset({"date", "datetime", "timestamp"})
# The date filter ops that set a bound; the others only exclude within one.
DATE_BOUND_OPS = frozenset(
    {
        "between",
        "equals",
        "greater_than",
        "greater_than_or_equal",
        "less_than",
        "less_than_or_equal",
    }
)
LOAD_BATCH = 200
SUMMARISE_WORKERS = 8
NAMING_WORKERS = 6
LANGUAGE_CHARS = 40

EMBEDDINGS_UNAVAILABLE = (
    "Topics can't be found right now because the embedding service is not "
    "available. Try again shortly."
)
NOTHING_READ = "The analysis model could not read these sessions. Try again shortly."
SESSIONS = "sessions"
TRACES = "traces"
UNITS = (SESSIONS, TRACES)
MODEL = "model"
KEYWORDS = "keywords"


class EmbeddingsUnavailable(Exception):
    """No embedding path could embed the answers."""

    def __init__(self, message: str = EMBEDDINGS_UNAVAILABLE):
        super().__init__(message)


def resolve_unit(project_id, unit: str | None) -> str:
    """``unit``, else the project's Topics unit (CONTRACT C2)."""
    if unit in UNITS:
        return unit
    from tracer.services.topics.setup_preview import unit_for_id

    resolved = unit_for_id(project_id)
    return resolved if resolved in UNITS else SESSIONS


def load_units(project_id: str, unit: str, unit_ids, *, redact_pii: bool = False):
    """{unit id: UnitText} for sessions or traces. Session text to be
    redacted is cut clear of the values redaction replaces."""
    if unit == TRACES:
        return units.load_traces(str(project_id), list(unit_ids))
    return units.load_sessions(
        str(project_id), list(unit_ids), clear_cuts=bool(redact_pii)
    )


def _serving_vectors(texts: list[str]):
    """The embedding path before ``ee.agenthub.topics.embed`` existed: model
    serving only, checked right before the call."""
    from agentic_eval.core.embeddings.serving_client import serving_available

    if not serving_available():
        raise EmbeddingsUnavailable()
    from tracer.queries.eval_clustering import embed_texts

    return embed_texts(texts), "serving"


def _vectors(
    texts: list[str], *, local_only=False, pinned=None
) -> tuple[np.ndarray, str]:
    """(unit-normalised embeddings of ``texts``, the embedding model). Any
    failure, or a result of the wrong shape or with non-finite values, is
    EmbeddingsUnavailable: an embedding is never replaced by another kind."""
    # The fallback takes no options, so it can't share embed_texts' signature.
    embed: Callable[..., tuple[Any, str]]
    try:
        from ee.agenthub.topics.embed import embed_texts

        embed = embed_texts
    except ImportError:
        embed = _serving_vectors
    try:
        options: dict[str, Any] = {}
        if local_only:
            options["local_only"] = True
        if pinned:
            options["model"] = pinned
        raw, embed_model = embed(texts, **options)
        vectors = np.asarray(raw, dtype=float)
    except EmbeddingsUnavailable:
        raise
    except Exception as exc:
        raise EmbeddingsUnavailable() from exc
    if (
        vectors.ndim != 2
        or len(vectors) != len(texts)
        or not np.isfinite(vectors).all()
    ):
        raise EmbeddingsUnavailable()
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.where(norms == 0, 1, norms), str(embed_model or "")


def _is_date_item(item: dict) -> bool:
    """Whether ``item`` bounds the dates, read as the list queries read it."""
    from tracer.services.clickhouse.query_builders.base import BaseQueryBuilder

    if not BaseQueryBuilder.is_datetime_filter(item):
        return False
    config = item.get("filter_config") or item.get("filterConfig") or {}
    filter_type = config.get("filter_type") or config.get("filterType")
    if filter_type and str(filter_type).lower() not in DATE_TYPES:
        return False
    return (config.get("filter_op") or config.get("filterOp")) in DATE_BOUND_OPS


def scope_with_window(
    scope_filters, window: tuple[datetime, datetime] | None = None
) -> list[dict]:
    """The scope's filters with a date range: their own, else ``window``,
    else the last WINDOW_DAYS days."""
    filters = [dict(item) for item in scope_filters or [] if item]
    if any(_is_date_item(item) for item in filters):
        return filters
    if window is None:
        from django.utils import timezone

        end = timezone.now()
        window = (end - timedelta(days=WINDOW_DAYS), end)
    filters.append(
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [window[0].isoformat(), window[1].isoformat()],
            },
        }
    )
    return filters


def _sample(
    project_id: str,
    filters: list[dict],
    size: int,
    unit: str = SESSIONS,
    unit_ids=None,
):
    """(units in the scope, up to ``size`` unit ids from it). Given
    ``unit_ids``, those are the sample (in their order, up to ``size``); the
    scope is still counted."""
    population = rows.count_population(str(project_id), unit, filters)
    if unit_ids is not None:
        seen: dict[str, None] = {}
        for unit_id in unit_ids:
            if unit_id:
                seen.setdefault(str(unit_id), None)
        return population, list(seen)[:size]
    if population.count <= 0:
        return population, []
    picked = session_source.pick_rows(
        str(project_id),
        unit,
        population.filters,
        n=min(size, population.count),
        after=None,
    )
    return population, [rid for rid, _ in picked]


def _organization_id(project_id: str):
    from tracer.models.project import Project

    return (
        Project._base_manager.filter(pk=project_id)
        .values_list("organization_id", flat=True)
        .first()
    )


def _retention_cutoff(project_id: str) -> datetime | None:
    """The source cutoff of the project's organization, None when its data is
    kept without limit. A project that can't be found has no policy to read
    under: ValueError."""
    from tfc.ee_gates import trace_retention_cutoff

    organization_id = _organization_id(project_id)
    if organization_id is None:
        raise ValueError("no such project")
    cutoff: datetime | None = trace_retention_cutoff(organization_id)
    return cutoff


def _retained(unit, cutoff: datetime | None) -> bool:
    """Whether a session may be read under ``cutoff``: an unknown arrival
    can't show that it is within a finite retention."""
    if cutoff is None:
        return True
    arrived = source_time(unit.source_created_at)
    return arrived is not None and arrived >= cutoff


def _reader():
    """``read.read_unit`` (with its basic fallback, CONTRACT C3), else the
    model-only ``summarise.summarise`` of builds without it."""
    try:
        from ee.agenthub.topics.read import read_unit
    except ImportError:
        return None
    return read_unit


def _summarise_all(
    sessions,
    lenses,
    *,
    agent_description,
    redact_pii,
    spend,
    reading_model="fast",
    basic_only=False,
    keep=False,
):
    """{unit id: reading} for the units that could be read, and how many
    could not. Units with the same text are read once and share the reading.
    Without a basic fallback, after a setup error no other call can succeed,
    so the units not started yet are left and the error is raised. With
    ``keep`` the whole reading is kept, with its reading mode and the
    ``mark`` of what it comes from (``read.mark_of``)."""
    read_unit = _reader()
    stopped: list[InsightModelSetupError] = []

    def one(unit):
        if stopped:
            return unit.unit_id, None, False, MODEL
        try:
            if basic_only:
                from ee.agenthub.topics.basic import local_reading

                reading = local_reading(unit.content, lenses, redact_pii=redact_pii)
                mode = "basic"
            elif read_unit is not None:
                reading, mode = read_unit(
                    unit.content,
                    lenses,
                    agent_description=agent_description,
                    redact_pii=redact_pii,
                    reading_model=reading_model,
                    spend=spend,
                )
            else:
                reading, mode = (
                    summarise.summarise(
                        unit.content,
                        lenses,
                        agent_description=agent_description,
                        redact_pii=redact_pii,
                        spend=spend,
                        key=unit.unit_id,
                    ),
                    MODEL,
                )
        except InsightModelSetupError as exc:
            stopped.append(exc)
            return unit.unit_id, None, False, MODEL
        except InsightModelError:
            return unit.unit_id, None, True, MODEL
        return unit.unit_id, reading, False, mode

    marks = {
        unit_text.unit_id: mark_of(
            unit_text,
            lenses,
            agent_description=agent_description,
            redact_pii=redact_pii,
            reading_model=reading_model,
        )
        for unit_text in sessions
    }
    first: dict[str, Any] = {}
    for unit_text in sessions:
        first.setdefault(marks[unit_text.unit_id], unit_text)
    readings: dict[str, dict] = {}
    failed = 0
    with ThreadPoolExecutor(max_workers=SUMMARISE_WORKERS) as pool:
        read = dict(zip(first, pool.map(one, first.values()), strict=True))
        for unit_text in sessions:
            unit_id, mark = unit_text.unit_id, marks[unit_text.unit_id]
            _, reading, lost, mode = read[mark]
            failed += lost
            if reading is None:
                continue
            if keep:
                started = getattr(unit_text, "time", None)
                readings[unit_id] = {
                    **copy.deepcopy(reading),
                    "mark": mark if (mode or MODEL) == MODEL else "",
                    "reading_mode": mode or MODEL,
                    "started_at": started.isoformat() if started else None,
                    "user_id": getattr(unit_text, "user_id", "") or "",
                    "metrics": dict(getattr(unit_text, "metrics", None) or {}),
                }
            else:
                # Only what grouping needs is kept.
                readings[unit_id] = {
                    "lenses": reading["lenses"],
                    "outcome": reading["outcome"],
                    "failure_present": reading["failure_present"],
                }
    if stopped:
        raise stopped[0]
    return readings, failed


def _question(lens: dict) -> str:
    if lens.get("question"):
        return cast(str, lens["question"])
    if lens["id"] in summarise.BUILT_IN:
        return facets.LENSES[summarise.BUILT_IN[lens["id"]]].title
    # A map-only lens (CONTRACT C4) reads its instruction.
    return str(lens.get("instruction") or "What the agent did")


def _context(lens: dict, agent_description: str, naming_language: str) -> str:
    agent = " ".join(agent_description.split()) or "an AI application"
    lines = [f"Agent: {agent}", f"Report question: {_question(lens)}"]
    language = " ".join(str(naming_language or "").split())[:LANGUAGE_CHARS]
    if language:
        lines.append(f"Write every name and description in {language}.")
    return "\n".join(lines)


def _included(lens: dict, reading: dict) -> bool:
    """Whether a session takes part in a lens's topics, decided as Insights
    decides it for the lens (no backed failure, no shortfall topic)."""
    answer = reading["lenses"].get(lens["id"], {})
    lens_key = summarise.BUILT_IN.get(lens["id"], "custom")
    return facets.included(
        {
            "lens_answer": answer.get("answer", ""),
            "failure_present": reading["failure_present"],
            "attributes": {},
        },
        lens_key,
        [],
    )


def _item_text(answer: dict) -> str:
    label = answer.get("label", "").strip()
    text = answer.get("answer", "").strip()
    return f"{label}. {text}" if label else text


def _namer():
    """``naming.name_group`` (thinking model, else keyword names), else the
    model-only ``clustering.name_cluster`` of builds without it, as
    ``(inside, outside, *, context, spend) -> (name, description, named_by)``."""
    try:
        from ee.agenthub.topics.naming import name_group
    except ImportError:
        pass
    else:
        return name_group

    def by_model(inside, outside, *, context, spend):
        name, description = clustering.name_cluster(
            inside, outside, context=context, spend=spend
        )
        return name, description, MODEL

    return by_model


def _name_groups(
    groups, items, vectors, context, spend, *, basic_only=False
) -> list[tuple[str, str, str]]:
    """A name, description and who named it per group. Each group's sample
    and nearest outside items are drawn in order first, so the names do not
    depend on which naming call finishes first."""
    rng = np.random.default_rng(clustering.SEED)
    asks = []
    for index, members in enumerate(groups):
        chosen = members
        if len(members) > clustering.NAMING_INSIDE:
            drawn = rng.choice(members, clustering.NAMING_INSIDE, replace=False)
            chosen = sorted(int(i) for i in drawn)
        centroid = vectors[members].mean(axis=0)
        others = [i for g, group in enumerate(groups) if g != index for i in group]
        others.sort(key=lambda i: -float(vectors[i] @ centroid))
        inside = [items[i].text for i in chosen]
        outside = [items[i].text for i in others[: clustering.NAMING_OUTSIDE]]
        asks.append((inside, outside))

    if basic_only:
        from ee.agenthub.topics.naming import keyword_name

        return [keyword_name(inside, outside) for inside, outside in asks]
    name_group = _namer()

    def one(ask):
        inside, outside = ask
        return name_group(inside, outside, context=context, spend=spend)

    with ThreadPoolExecutor(max_workers=NAMING_WORKERS) as pool:
        return list(pool.map(one, asks))


def _cluster(items, context: str, spend: Spend, *, basic_only=False, pinned=None):
    """([(topic node, its subtopic nodes)], {item key: vector}, embed_model,
    {node id: named_by}) for one lens's items. Groups named by their words,
    not the model, stay flat: organising them needs the model too."""
    vectors, embed_model = _vectors(
        [item.text for item in items], local_only=basic_only, pinned=pinned
    )
    n = len(items)
    labels = clustering.kmeans(
        vectors, clustering.base_cluster_count(n), min_size=3 if n < 300 else 5
    )
    groups = [np.where(labels == c)[0].tolist() for c in range(int(labels.max()) + 1)]
    names = _name_groups(groups, items, vectors, context, spend, basic_only=basic_only)
    subs: list[clustering.Node] = []
    by_name: dict[str, clustering.Node] = {}
    named_by: dict[str, str] = {}
    for group, (name, description, namer) in zip(groups, names, strict=True):
        if is_leftover(name):
            continue
        members = [items[i].key for i in group]
        existing = by_name.get(name.lower())
        if existing:  # two clusters the model saw as one theme
            existing.members.extend(members)
            continue
        node = clustering.Node(
            id=clustering._new_id(),
            name=name,
            description=description,
            level=2,
            members=members,
        )
        by_name[name.lower()] = node
        named_by[node.id] = namer or MODEL
        subs.append(node)
    by_key = {item.key: vectors[index] for index, item in enumerate(items)}
    flat: list[tuple[clustering.Node, list]] = [(sub, []) for sub in subs]
    if len(subs) <= 3 or any(namer == KEYWORDS for namer in named_by.values()):
        return flat, by_key, embed_model, named_by
    try:
        tops = clustering.organise(subs, context, spend)
    except InsightModelError:
        logger.warning("topics_organise_skipped", groups=len(subs))
        return flat, by_key, embed_model, named_by
    tops = [top for top in tops if not is_leftover(top.name)]
    for top in tops:
        named_by.setdefault(top.id, MODEL)
    nodes = [(top, [s for s in subs if s.parent_id == top.id]) for top in tops]
    return nodes, by_key, embed_model, named_by


def _by_label(lens: dict, readings: dict) -> list[tuple[clustering.Node, list]]:
    """[(topic node, no subtopics)] per label of a list lens, in its order."""
    members: dict[str, list[str]] = {}
    for session_id, reading in readings.items():
        label = reading["lenses"].get(lens["id"], {}).get("label") or summarise.OTHER
        members.setdefault(label, []).append(session_id)
    nodes: list[tuple[clustering.Node, list]] = []
    for label in [*lens["labels"], summarise.OTHER]:
        if members.get(label):
            node = clustering.Node(id=label, name=label, description="", level=1)
            node.members = members[label]
            nodes.append((node, []))
    return nodes


def _entry(node: clustering.Node, readings: dict) -> dict:
    session_ids = sorted(set(node.members))
    counts = Counter(readings[s]["outcome"] for s in session_ids)
    return {
        "name": node.name,
        "description": node.description,
        "sessions": len(session_ids),
        "outcomes": {outcome: counts.get(outcome, 0) for outcome in OUTCOMES},
        "session_ids": session_ids,
    }


def _ordered(entries: list[dict]) -> list[dict]:
    return sorted(entries, key=lambda e: (-e["sessions"], e["name"].casefold()))


def _lens_items(lens, readings) -> list:
    return [
        clustering.Item(
            key=session_id,
            text=_item_text(reading["lenses"].get(lens["id"], {})),
        )
        for session_id, reading in readings.items()
        if _included(lens, reading)
    ]


def _lens_topics(
    lens,
    readings,
    *,
    agent_description,
    naming_language,
    spend,
    keep=False,
    basic_only=False,
    pinned=None,
):
    """(the lens's topics, {unit id: vector} when kept, embed_model). A list
    lens is grouped by its labels; with ``keep`` its answers are embedded
    too, so its topics get centroids."""
    vectors: dict = {}
    embed_model = ""
    named_by: dict[str, str] = {}
    if lens["mode"] == "list":
        nodes = _by_label(lens, readings)
        # A grouping split by an attribute sorts by value, never by meaning.
        if keep and not lens.get("attribute"):
            items = [
                clustering.Item(
                    key=session_id,
                    text=_item_text(reading["lenses"].get(lens["id"], {})),
                )
                for session_id, reading in readings.items()
            ]
            if items:
                found, embed_model = _vectors(
                    [item.text for item in items], local_only=basic_only, pinned=pinned
                )
                vectors = {item.key: found[i] for i, item in enumerate(items)}
    else:
        items = _lens_items(lens, readings)
        if not items:
            return [], {}, ""
        context = _context(lens, agent_description, naming_language)
        nodes, vectors, embed_model, named_by = _cluster(
            items, context, spend, basic_only=basic_only, pinned=pinned
        )
    topics = []
    for top, children in nodes:
        entry = _entry(top, readings)
        entry["lens"] = lens["id"]
        subtopics = []
        for child in children:
            sub = _entry(child, readings)
            if keep:
                sub["named_by"] = named_by.get(child.id, MODEL)
            subtopics.append(sub)
        entry["subtopics"] = _ordered(subtopics)
        if keep:
            entry["named_by"] = named_by.get(top.id, MODEL)
        topics.append(entry)
    kept = (
        {key: [float(x) for x in vector] for key, vector in vectors.items()}
        if keep
        else {}
    )
    return _ordered(topics), kept, embed_model


def discover(
    project_id: str,
    *,
    lenses,
    scope_filters=None,
    window: tuple[datetime, datetime] | None = None,
    agent_description: str = "",
    redact_pii: bool = False,
    naming_language: str = "",
    sample_size: int = SAMPLE_SIZE,
    spend: Spend | None = None,
    keep: bool = False,
    unit: str | None = None,
    unit_ids=None,
    reading_model: str = "fast",
    basic_only: bool = False,
    pinned: str | None = None,
) -> dict:
    """A first set of topics for every lens in ``lenses`` (``summarise``'s
    lens specs), from up to SAMPLE_SIZE units of the scope.

    ``scope_filters`` are in the list filter shape, already validated (and
    bound to the asking user) by the caller; without a date filter they are
    read over ``window``, else the last WINDOW_DAYS days. ``unit`` is
    ``sessions`` or ``traces``; None reads the project's Topics unit. Unit
    ids are the ids the Sessions or Trace list shows. Given ``unit_ids``,
    those units are read instead of a fresh sample.

    Returns ``{population, sampled, summarised, topics, unit, embed_model}``:
    how many units the scope holds, how many were drawn and how many were
    read (what a caller bills for), and per lens its topics, largest first,
    each ``{lens, name, description, sessions, outcomes, session_ids,
    subtopics}``. With ``keep`` each topic also says who named it
    (``named_by``), and the result carries ``readings`` ({unit id: the whole
    reading with its ``reading_mode``}) and ``vectors`` ({lens: {unit id:
    vector}}). A drawn unit past the organization's retention, or with an
    unknown arrival under a finite one, is not read.

    Raises ValueError with no lens to read or for a project that can't be
    found (``PopulationUnavailable``, also a ValueError, when the scope can't
    be read on the server), EmbeddingsUnavailable when no embedding path
    works, ``RetentionPolicyUnavailable`` when the organization's retention
    can't be read (before anything is read), and the model's error when no
    unit could be read."""
    agent_description = agent_description or ""
    resolved = summarise.resolve_lenses(lenses)
    if not resolved:
        raise ValueError("no lens to read")
    unit = resolve_unit(project_id, unit)
    spend = spend if spend is not None else Spend()
    size = max(1, min(int(sample_size or SAMPLE_SIZE), SAMPLE_SIZE))
    filters = scope_with_window(scope_filters, window)
    cutoff = _retention_cutoff(project_id)
    population, session_ids = _sample(project_id, filters, size, unit, unit_ids)
    result = {
        "population": population.count,
        "sampled": len(session_ids),
        "summarised": 0,
        "topics": [],
        "unit": unit,
        "embed_model": "",
    }
    if keep:
        result["readings"] = {}
        result["vectors"] = {}
    if not session_ids:
        return result
    loaded = {}
    # Read in the batches a report reads its units in.
    for start in range(0, len(session_ids), LOAD_BATCH):
        batch = session_ids[start : start + LOAD_BATCH]
        loaded.update(load_units(project_id, unit, batch, redact_pii=redact_pii))
    # A unit whose full content could not be read (lost or corrupt
    # deduplicated items, the kill switch) has no text and no arrival: it is
    # counted on its own, before the retention check would call it expired.
    readable = [
        unit_text
        for unit_text in loaded.values()
        if not getattr(unit_text, "content_unavailable", False)
    ]
    retained = [unit_text for unit_text in readable if _retained(unit_text, cutoff)]
    order = {session_id: index for index, session_id in enumerate(session_ids)}
    sessions = sorted(
        (unit_text for unit_text in retained if unit_text.content.strip()),
        key=lambda unit_text: (
            order.get(unit_text.unit_id, len(order)),
            unit_text.unit_id,
        ),
    )
    readings, failed = _summarise_all(
        sessions,
        resolved,
        agent_description=agent_description,
        redact_pii=redact_pii,
        spend=spend,
        reading_model=reading_model,
        basic_only=basic_only,
        keep=keep,
    )
    if not readings and failed:
        raise InsightModelError(NOTHING_READ, unavailable=True)
    if attribute_lens.of(resolved) and readings:
        # A grouping split by an attribute labels each unit by its value.
        attribute_lens.apply(
            readings,
            resolved,
            attribute_lens.stored_attrs(project_id, unit, list(readings), window),
        )
    result["summarised"] = len(readings)
    for lens in resolved:
        topics, vectors, embed_model = _lens_topics(
            lens,
            readings,
            agent_description=agent_description,
            naming_language=naming_language,
            spend=spend,
            keep=keep,
            basic_only=basic_only,
            pinned=pinned or (result["embed_model"] if basic_only else None),
        )
        result["topics"].extend(topics)
        if embed_model:
            result["embed_model"] = embed_model
        if keep:
            result["vectors"][lens["id"]] = vectors
    if keep:
        result["readings"] = readings
    # Why sampled units were not summarised, by count (never their text):
    # nothing was loaded for them, their full content could not be read,
    # they are past retention, they have no readable text, or the read
    # failed.
    logger.info(
        "topics_discovered",
        project_id=str(project_id),
        unit=unit,
        sampled=len(session_ids),
        not_loaded=max(0, len(session_ids) - len(loaded)),
        content_unavailable=len(loaded) - len(readable),
        expired=len(readable) - len(retained),
        no_text=len(retained) - len(sessions),
        summarised=len(readings),
        failed=failed,
        topics=len(result["topics"]),
    )
    return result
