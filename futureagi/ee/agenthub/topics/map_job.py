"""Writes the conversation map's positions for one lens of a project.

``layout_lens`` (nightly, after the refit) lays out a stratified sample of the
last 30 days with ``map_layout.layout``, started from the previous positions
so groups stay put, then places every other unit of the last 14 days next to
its nearest sampled neighbours. ``place_lens`` (every 10 minutes) places only
units read since, against the latest layout's sample. Placed units are drawn
hollow until the next layout.

Reads the store's facts and assignments; writes ``TopicMapLayout`` and
``TopicMapPoint`` only. No model calls and no billing. One run per project and
lens at a time (a Postgres advisory lock); a busy lens is skipped.
"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from datetime import timedelta

import numpy as np
import structlog

from ee.agenthub.topics import map_layout

logger = structlog.get_logger(__name__)

LAYOUT_DAYS = 30
PLACE_DAYS = 14
PCA_DIMS = 50
PLACE_BATCH = 2000
FEEL_WANT_WEIGHT = 0.6
MIN_POINTS = 10
MAPPED = ("want", "short", "feel", "did")
# Points written in one transaction, which holds the project meanwhile.
WRITE_BATCH = 200
UPDATE_BATCH = 500
CREATE_BATCH = 1000
LOOKUP_BATCH = 2000
SAMPLE_CAP = map_layout.SAMPLE_CAP
_LOCK_NAMESPACE = "topics-map-layout"


def _result(points=0, placed=0, layout_version=None, skipped=None) -> dict:
    return {
        "points": points,
        "placed": placed,
        "layout_version": layout_version,
        "skipped": skipped,
    }


def lock_key(project_id, lens: str) -> int:
    """A stable signed 64-bit key for the project and lens (``hash()`` is
    salted per process, so it can't be used across workers)."""
    digest = hashlib.sha256(f"{_LOCK_NAMESPACE}:{project_id}:{lens}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def _try_lock(key: int) -> bool:
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
        return bool(cursor.fetchone()[0])


def _unlock(key: int) -> None:
    from django.db import connection

    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_unlock(%s)", [key])


@contextmanager
def _lens_lock(project_id, lens: str):
    """A session lock held for the run, outside any transaction, so the long
    t-SNE never holds a transaction open."""
    key = lock_key(project_id, lens)
    held = _try_lock(key)
    try:
        yield held
    finally:
        if held:
            _unlock(key)


def _config(project_id):
    from tracer.models.topics import TopicConfig, TopicConfigStatus

    config = (
        TopicConfig.no_workspace_objects.filter(project_id=project_id)
        .select_related("project")
        .first()
    )
    if config is None or config.status != TopicConfigStatus.LIVE:
        return None
    return config


def _embed_model(config, lens: str, since) -> str:
    """The embedding model the lens's centroids were built with; the newest
    reading's model when the config does not say."""
    from tracer.services.topics import store

    if getattr(config, "embed_model", ""):
        configured: str = config.embed_model
        return configured
    newest = (
        store.facts(config.project, window=(since, _now()))
        .filter(embeddings__has_key=lens)
        .exclude(embed_model="")
        .order_by("-read_at")
        .values_list("embed_model", flat=True)
        .first()
    )
    return newest or ""


def _now():
    from django.utils import timezone

    return timezone.now()


def _normalise(rows: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(rows, axis=1, keepdims=True)
    normalised: np.ndarray = rows / np.where(norms > 0, norms, 1.0)
    return normalised


def _vectors(config, lens: str, fact_ids: list, width: int | None = None):
    """(fact ids, unit ids, matrix) for the facts that carry a vector for the
    lens; rows of another width are dropped. ``feel`` lays out on its own
    vector joined with 0.6 x the want vector, so each feeling's units gather
    by what they asked for."""
    from django.db.models.fields.json import KeyTransform

    from tracer.services.topics import store

    ids, units, rows = [], [], []
    for start in range(0, len(fact_ids), LOOKUP_BATCH):
        chunk = fact_ids[start : start + LOOKUP_BATCH]
        query = store.facts(config.project).filter(id__in=chunk)
        query = query.annotate(v=KeyTransform(lens, "embeddings"))
        fields = ["id", "unit_id", "v"]
        if lens == "feel":
            query = query.annotate(w=KeyTransform("want", "embeddings"))
            fields.append("w")
        for row in query.values(*fields):
            vector = row.get("v")
            if not isinstance(vector, list) or not vector:
                continue
            if lens == "feel":
                want = row.get("w")
                if not isinstance(want, list) or len(want) != len(vector):
                    want = [0.0] * len(vector)
                vector = list(vector) + [FEEL_WANT_WEIGHT * float(v) for v in want]
            ids.append(row["id"])
            units.append(row["unit_id"])
            rows.append(vector)
    if not rows:
        return [], [], np.zeros((0, width or 0))
    if width is None:
        widths: dict[int, int] = {}
        for vector in rows:
            widths[len(vector)] = widths.get(len(vector), 0) + 1
        width = max(widths, key=lambda w: (widths[w], w))
    keep = [i for i, vector in enumerate(rows) if len(vector) == width]
    matrix = np.asarray([rows[i] for i in keep], dtype=np.float64)
    if lens == "feel" and len(matrix):
        matrix = _normalise(matrix)
    return [ids[i] for i in keep], [units[i] for i in keep], matrix


def _pca(sample: np.ndarray):
    """(mean, components) of the centred sample, at most ``PCA_DIMS`` axes."""
    mean = sample.mean(axis=0)
    centred = sample - mean
    if not centred.size:
        return mean, np.zeros((0, sample.shape[1]))
    _, _, vt = np.linalg.svd(centred, full_matrices=False)
    return mean, vt[: min(PCA_DIMS, vt.shape[0])]


def _reduce(rows: np.ndarray, mean: np.ndarray, components: np.ndarray) -> np.ndarray:
    reduced: np.ndarray = (rows - mean) @ components.T
    return reduced


def write_points(
    project_id, lens: str, rows, *, placed: bool, version: str, now
) -> int:
    """Writes a point for each fact still live, and returns how many it
    wrote. ``rows`` is ``[(fact_id, unit_id, (x, y, z))]``.

    A unit can be removed while its position is worked out: each batch is a
    transaction of its own that takes the project first, as a removal does,
    and leaves out what was removed. Call it in no transaction, so that a
    removal or a drain waits for one batch at most."""
    from django.db import transaction

    from tracer.services.topics import store

    rows = list(rows)
    written = 0
    for start in range(0, len(rows), WRITE_BATCH):
        batch = rows[start : start + WRITE_BATCH]
        with transaction.atomic():
            store.lock_project(project_id)
            live = store._live_facts(project_id, [fact_id for fact_id, _, _ in batch])
            batch = [row for row in batch if row[0] in live]
            written += _write_batch(
                project_id, lens, batch, placed=placed, version=version, now=now
            )
    return written


def _write_batch(
    project_id, lens: str, rows: list, *, placed: bool, version: str, now
) -> int:
    """Update-then-create, never ``bulk_create(update_conflicts=…)``: the
    unique constraint is partial (live rows only), so Postgres can't target
    it."""
    from tracer.models.topics import TopicMapPoint

    existing = {}
    for start in range(0, len(rows), LOOKUP_BATCH):
        chunk = [fact_id for fact_id, _, _ in rows[start : start + LOOKUP_BATCH]]
        for found in TopicMapPoint.no_workspace_objects.filter(
            project_id=project_id, lens=lens, fact_id__in=chunk
        ):
            existing[str(found.fact_id)] = found
    updates, creates = [], []
    for fact_id, unit_id, (x, y, z) in rows:
        point = existing.get(str(fact_id))
        if point is None:
            creates.append(
                TopicMapPoint(
                    project_id=project_id,
                    lens=lens,
                    fact_id=fact_id,
                    unit_id=str(unit_id),
                    x=float(x),
                    y=float(y),
                    z=float(z),
                    placed=placed,
                    layout_version=version,
                )
            )
            continue
        point.x, point.y, point.z = float(x), float(y), float(z)
        point.placed = placed
        point.layout_version = version
        point.updated_at = now
        updates.append(point)
    if updates:
        TopicMapPoint.no_workspace_objects.bulk_update(
            updates,
            ["x", "y", "z", "placed", "layout_version", "updated_at"],
            batch_size=UPDATE_BATCH,
        )
    if creates:
        TopicMapPoint.no_workspace_objects.bulk_create(creates, batch_size=CREATE_BATCH)
    return len(rows)


def _retire_points(project_id, lens: str, *, before, now) -> None:
    """Takes the units that started before ``before`` off the map. A removal
    updates the same points in an order of its own, so each batch takes the
    project first, as in ``write_points``: neither waits for the other while
    it holds a point the other needs."""
    from django.db import transaction

    from tracer.models.topics import TopicMapPoint
    from tracer.services.topics import store

    points = TopicMapPoint.no_workspace_objects.using("default")
    old = points.filter(
        project_id=project_id, lens=lens, fact__started_at__lt=before
    ).order_by("pk")
    point_ids = list(old.values_list("pk", flat=True))
    for start in range(0, len(point_ids), WRITE_BATCH):
        with transaction.atomic():
            store.lock_project(project_id)
            points.filter(pk__in=point_ids[start : start + WRITE_BATCH]).update(
                deleted=True, deleted_at=now
            )


def _place(
    config,
    lens,
    *,
    model,
    mean,
    components,
    sample_reduced,
    coords,
    exclude,
    version,
    now,
    only_unplaced=False,
):
    """Places the lens's facts of the last 14 days (not in ``exclude``) next
    to the sample, in batches; returns how many were placed."""
    from django.db.models import Exists, OuterRef

    from tracer.models.topics import TopicMapPoint
    from tracer.services.topics import store

    project_id = config.project_id
    query = (
        store.facts(config.project, window=(now - timedelta(days=PLACE_DAYS), now))
        .filter(embeddings__has_key=lens, embed_model=model)
        .exclude(id__in=list(exclude))
    )
    if only_unplaced:
        live = TopicMapPoint.no_workspace_objects.filter(
            project_id=project_id, lens=lens, fact_id=OuterRef("pk")
        )
        query = query.exclude(Exists(live))
    fact_ids = list(query.order_by("id").values_list("id", flat=True))
    width = components.shape[1] if components.size else None
    placed = 0
    for start in range(0, len(fact_ids), PLACE_BATCH):
        ids, units, matrix = _vectors(
            config, lens, fact_ids[start : start + PLACE_BATCH], width
        )
        if not len(matrix):
            continue
        result = map_layout.place_new(
            _reduce(matrix, mean, components), sample_reduced, coords
        )
        placed += write_points(
            project_id,
            lens,
            zip(ids, units, result.coords.tolist(), strict=True),
            placed=True,
            version=version,
            now=now,
        )
    return placed


def layout_lens(project_id, lens: str) -> dict:
    """A full layout of the lens: ``{points, placed, layout_version,
    skipped}``."""
    if lens not in MAPPED:
        return _result(skipped="off")
    config = _config(project_id)
    if config is None:
        return _result(skipped="off")
    with _lens_lock(project_id, lens) as held:
        if not held:
            return _result(skipped="busy")
        try:
            return _layout(config, lens)
        except ValueError:
            logger.exception(
                "topics_map_layout_bad_input", project_id=str(project_id), lens=lens
            )
            return _result(skipped="bad_input")


def _layout(config, lens: str) -> dict:
    from tracer.models.topics import TopicConfig, TopicMapLayout, TopicMapPoint
    from tracer.services.topics import store

    now = _now()
    project = config.project
    since = now - timedelta(days=LAYOUT_DAYS)
    model = _embed_model(config, lens, since)
    candidates = list(
        store.assignments(project, lens, window=(since, now), include_other=True)
        .filter(fact__embed_model=model, fact__embeddings__has_key=lens)
        .order_by("fact_id")
        .values_list("fact_id", "topic_id")
    )
    if len(candidates) < MIN_POINTS:
        return _result(skipped="too_few")
    topics = [str(topic_id or "other") for _, topic_id in candidates]
    chosen = map_layout.stratified_sample(
        np.empty((len(candidates), 0)), topics, cap=SAMPLE_CAP
    )
    sample_ids = [candidates[int(i)][0] for i in chosen]
    ids, units, matrix = _vectors(config, lens, sample_ids)
    if len(ids) < MIN_POINTS:
        return _result(skipped="too_few")

    previous = {
        str(row["fact_id"]): (row["x"], row["y"], row["z"])
        for start in range(0, len(ids), LOOKUP_BATCH)
        for row in TopicMapPoint.no_workspace_objects.filter(
            project_id=project.id,
            lens=lens,
            fact_id__in=ids[start : start + LOOKUP_BATCH],
        ).values("fact_id", "x", "y", "z")
    }
    prev = np.full((len(ids), 3), np.nan)
    for index, fact_id in enumerate(ids):
        if str(fact_id) in previous:
            prev[index] = previous[str(fact_id)]
    known = bool(np.isfinite(prev).all(axis=1).any())
    coords = map_layout.layout(matrix, prev if known else None)
    version = map_layout.layout_version(coords, [str(i) for i in ids])

    layout = TopicMapLayout.no_workspace_objects.create(
        project=project,
        lens=lens,
        layout_version=version,
        scheme=map_layout.LAYOUT_SCHEME,
        computed_at=now,
        point_count=len(ids),
        sessions_per_point=0,
        bounds={
            "min": [round(float(v), 4) for v in coords.min(axis=0)],
            "max": [round(float(v), 4) for v in coords.max(axis=0)],
        },
    )
    written = write_points(
        project.id,
        lens,
        zip(ids, units, coords.tolist(), strict=True),
        placed=False,
        version=version,
        now=now,
    )
    if written != len(ids):
        # Some units were removed while they were laid out.
        TopicMapLayout.no_workspace_objects.filter(pk=layout.pk).update(
            point_count=written
        )
    mean, components = _pca(matrix)
    placed = _place(
        config,
        lens,
        model=model,
        mean=mean,
        components=components,
        sample_reduced=_reduce(matrix, mean, components),
        coords=coords,
        exclude=set(ids),
        version=version,
        now=now,
    )
    _retire_points(project.id, lens, before=since, now=now)
    TopicConfig.no_workspace_objects.filter(pk=config.pk).update(last_layout_at=now)
    logger.info(
        "topics_map_laid_out",
        project_id=str(project.id),
        lens=lens,
        points=written,
        placed=placed,
        layout_version=version,
    )
    return _result(points=written, placed=placed, layout_version=version)


def place_lens(project_id, lens: str) -> dict:
    """Places units read since the latest layout: ``{points, placed,
    layout_version, skipped}``."""
    if lens not in MAPPED:
        return _result(skipped="off")
    config = _config(project_id)
    if config is None:
        return _result(skipped="off")
    with _lens_lock(project_id, lens) as held:
        if not held:
            return _result(skipped="busy")
        try:
            return _place_only(config, lens)
        except ValueError:
            logger.exception(
                "topics_map_place_bad_input", project_id=str(project_id), lens=lens
            )
            return _result(skipped="bad_input")


def _place_only(config, lens: str) -> dict:
    from tracer.models.topics import TopicMapLayout, TopicMapPoint

    now = _now()
    project = config.project
    layout = (
        TopicMapLayout.no_workspace_objects.filter(project_id=project.id, lens=lens)
        .order_by("-computed_at")
        .first()
    )
    if layout is None:
        return _result(skipped="no_layout")
    sample = list(
        TopicMapPoint.no_workspace_objects.filter(
            project_id=project.id,
            lens=lens,
            placed=False,
            layout_version=layout.layout_version,
        ).values_list("fact_id", "x", "y", "z")
    )
    where = {str(fact_id): (x, y, z) for fact_id, x, y, z in sample}
    ids, _, matrix = _vectors(config, lens, [fact_id for fact_id, *_ in sample])
    if not ids:
        return _result(layout_version=layout.layout_version, skipped="too_few")
    coords = np.asarray([where[str(fact_id)] for fact_id in ids], dtype=np.float64)
    mean, components = _pca(matrix)
    placed = _place(
        config,
        lens,
        model=_embed_model(config, lens, now - timedelta(days=LAYOUT_DAYS)),
        mean=mean,
        components=components,
        sample_reduced=_reduce(matrix, mean, components),
        coords=coords,
        exclude=set(),
        version=layout.layout_version,
        now=now,
        only_unplaced=True,
    )
    return _result(placed=placed, layout_version=layout.layout_version)
