"""Stable 3D map coordinates for Topics.

A layout run takes a stratified sample of session embeddings, reduces them
with PCA, embeds them in 3D with t-SNE started from the previous layout, and
rotates the result onto that layout (orthogonal Procrustes) so the map does
not jump between runs. Coordinates fit x, y in -10..10 and z in -3..3.
Sessions that arrive between runs are placed at the weighted mean of their
nearest sampled neighbours and flagged ``placed`` until the next run.

Pure numpy, scikit-learn and scipy on in-memory arrays: no storage, no model
calls. The embeddings come from the embedding model directly; never from a
per-run fitted fallback, whose vectors are not comparable across runs.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

SEED = 17
SAMPLE_CAP = 5000
MIN_PER_TOPIC = 10
PCA_DIMS = 50
PERPLEXITY = 30.0
TSNE_ITERATIONS = 500
# Fewer points than this skip t-SNE and use the first three PCA axes.
MIN_TSNE_POINTS = 10
# Fewest points with a previous position needed to align onto it.
MIN_ALIGN_POINTS = 4
NEIGHBOURS = 8
# Half-widths of the map box: x, y in -10..10 and z in -3..3.
BOUNDS = (10.0, 10.0, 3.0)
# t-SNE starts from a tiny spread so early exaggeration can work.
INIT_SPREAD = 1e-4
LAYOUT_SCHEME = "pca50-tsne3-procrustes-v1"
_PLACE_BATCH = 1024
_MIN_DISTANCE = 1e-12
# PCA spread below this times the largest input value (at least 1) is none.
_FLAT_TOLERANCE = 1e-9


@dataclass(frozen=True)
class Placement:
    coords: np.ndarray  # (m, 3)
    placed: np.ndarray  # (m,) bool, True for every row


def _matrix(embeddings) -> np.ndarray:
    matrix = np.asarray(embeddings, dtype=np.float64)
    if matrix.ndim != 2:
        raise ValueError("embeddings must be a 2D array")
    if not np.isfinite(matrix).all():
        raise ValueError("embeddings must be finite")
    return matrix


def _bounds() -> np.ndarray:
    return np.asarray(BOUNDS, dtype=np.float64)


def stratified_sample(
    embeddings,
    topic_ids: Sequence,
    cap: int = SAMPLE_CAP,
    min_per_topic: int = MIN_PER_TOPIC,
    seed: int = SEED,
) -> np.ndarray:
    """Sorted row indices of at most ``cap`` points.

    Every topic keeps ``min_per_topic`` points (all of them when it has
    fewer); the rest of the cap is shared in proportion to topic size. When
    the topics cannot all have the minimum inside the cap, the cap wins and
    each topic gets an equal share of it.
    """
    n = len(topic_ids)
    if len(embeddings) != n:
        raise ValueError("embeddings and topic_ids must have the same length")
    if cap < 1:
        raise ValueError("cap must be positive")
    if n <= cap:
        return np.arange(n, dtype=np.intp)
    rng = np.random.default_rng(seed)
    groups: dict[str, list[int]] = {}
    for index, topic in enumerate(topic_ids):
        groups.setdefault(str(topic), []).append(index)
    keys = sorted(groups)
    members = {key: rng.permutation(groups[key]) for key in keys}
    sizes = np.array([len(groups[key]) for key in keys])

    floor = min_per_topic
    if len(keys) * min_per_topic > cap:
        floor = max(1, cap // len(keys))
    quota = np.minimum(sizes, floor)
    if quota.sum() > cap:
        # More topics than the cap: one point each from the largest topics.
        order = sorted(range(len(keys)), key=lambda i: (-sizes[i], keys[i]))
        quota = np.zeros(len(keys), dtype=int)
        quota[order[:cap]] = 1
    else:
        remaining = cap - int(quota.sum())
        left = sizes - quota
        share = remaining * left / left.sum()
        extra = np.floor(share).astype(int)
        short = remaining - int(extra.sum())
        if short:
            fractions = share - extra
            order = sorted(range(len(keys)), key=lambda i: (-fractions[i], keys[i]))
            extra[order[:short]] += 1
        quota = np.minimum(quota + extra, sizes)
    chosen = [
        members[key][: int(count)]
        for key, count in zip(keys, quota, strict=True)
        if count
    ]
    return np.sort(np.concatenate(chosen).astype(np.intp))


def _reduce(matrix: np.ndarray) -> np.ndarray:
    """PCA to at most ``PCA_DIMS`` axes, padded to at least three."""
    centred = matrix - matrix.mean(axis=0)
    dims = min(PCA_DIMS, *centred.shape)
    if dims:
        u, s, _ = np.linalg.svd(centred, full_matrices=False)
        # Fix each axis' sign so the same data always gives the same axes.
        signs = np.sign(u[np.argmax(np.abs(u), axis=0), np.arange(u.shape[1])])
        reduced = (u * np.where(signs == 0, 1.0, signs))[:, :dims] * s[:dims]
    else:
        reduced = np.zeros((len(matrix), 0))
    if reduced.shape[1] < 3:
        padding = np.zeros((len(matrix), 3 - reduced.shape[1]))
        reduced = np.hstack([reduced, padding])
    return reduced


def _weighted_neighbours(
    queries: np.ndarray, points: np.ndarray, values: np.ndarray, k: int
) -> np.ndarray:
    """Inverse-distance weighted mean of ``values`` over each query's ``k``
    nearest ``points``. Weights are positive and sum to one, so every result
    lies inside its neighbours' convex hull."""
    k = min(k, len(points))
    point_norms = (points**2).sum(axis=1)
    out = np.empty((len(queries), values.shape[1]))
    for start in range(0, len(queries), _PLACE_BATCH):
        batch = queries[start : start + _PLACE_BATCH]
        squared = (batch**2).sum(axis=1)[:, None] + point_norms[None, :]
        squared -= 2 * batch @ points.T
        nearest = np.argpartition(squared, k - 1, axis=1)[:, :k]
        # Exact distances for the chosen neighbours, so a duplicate scores 0.
        distances = np.linalg.norm(points[nearest] - batch[:, None, :], axis=2)
        weights = 1.0 / np.maximum(distances, _MIN_DISTANCE)
        weights /= weights.sum(axis=1, keepdims=True)
        out[start : start + len(batch)] = np.einsum(
            "qk,qkc->qc", weights, values[nearest]
        )
    return out


def _initial(
    reduced: np.ndarray, unit_prev: np.ndarray, known: np.ndarray
) -> np.ndarray | None:
    """Previous positions (new rows placed by their neighbours), centred and
    shrunk to a tiny spread for the t-SNE start."""
    init = unit_prev.copy()
    if (~known).any():
        init[~known] = _weighted_neighbours(
            reduced[~known], reduced[known], unit_prev[known], NEIGHBOURS
        )
    init -= init.mean(axis=0)
    spread = float(init.std(axis=0).max())
    if spread <= 0:
        return None
    return init * (INIT_SPREAD / spread)


def _align(
    raw: np.ndarray, unit_prev: np.ndarray, known: np.ndarray
) -> np.ndarray | None:
    """Rotate, scale and shift ``raw`` onto the previous layout (unit box),
    fitting on the rows that have a previous position."""
    from scipy.linalg import orthogonal_procrustes

    source = raw[known]
    target = unit_prev[known]
    source_mean = source.mean(axis=0)
    target_mean = target.mean(axis=0)
    a = source - source_mean
    b = target - target_mean
    norm = float((a**2).sum())
    if norm <= 0:
        return None
    rotation, singular_sum = orthogonal_procrustes(a, b)
    scale = float(singular_sum) / norm
    if not np.isfinite(scale) or scale <= 0:
        return None
    return (raw - source_mean) @ rotation * scale + target_mean


def _stretch(coords: np.ndarray) -> np.ndarray:
    """Centre and scale by one factor so the widest axis fills -1..1. One
    factor keeps the shape, so a later rotation can line up with it."""
    centred = coords - (coords.max(axis=0) + coords.min(axis=0)) / 2
    half = float(np.abs(centred).max()) if centred.size else 0.0
    return centred / (half if half > 0 else 1.0)


def _fit(coords: np.ndarray) -> np.ndarray:
    """Scale an aligned layout about the origin by one factor so its widest
    reach is 1. No shift and no per-axis stretch, so it keeps its place and
    shape; on unchanged data the factor is close to 1, and repeated runs can
    neither shrink nor grow the map."""
    half = float(np.abs(coords).max()) if coords.size else 0.0
    return coords / (half if half > 0 else 1.0)


def layout(embeddings, prev_coords=None, seed: int = SEED) -> np.ndarray:
    """3D coordinates, one row per embedding, inside ``BOUNDS``.

    ``prev_coords`` is the previous layout in the same row order as
    ``embeddings``, shape (n, 3), with NaN rows for points that had no
    previous position. With enough known rows, t-SNE starts from it and the
    result is aligned onto it; otherwise the run starts fresh and ``seed``
    sets the start. Bit-identical reruns need a single thread (for example
    ``threadpoolctl.threadpool_limits(1)``): parallel sums can differ in the
    last bits.
    """
    matrix = _matrix(embeddings)
    n = len(matrix)
    if n == 0:
        return np.zeros((0, 3))
    reduced = _reduce(matrix)
    # Identical rows leave nothing to lay out: put them all at the centre.
    scale = max(1.0, float(np.abs(matrix).max(initial=0.0)))
    flat = float(np.ptp(reduced)) <= _FLAT_TOLERANCE * scale
    unit_prev: np.ndarray | None = None
    known = np.zeros(n, dtype=bool)
    if prev_coords is not None:
        prev = np.asarray(prev_coords, dtype=np.float64)
        if prev.shape != (n, 3):
            raise ValueError("prev_coords must have shape (len(embeddings), 3)")
        known = np.isfinite(prev).all(axis=1)
        if known.sum() >= MIN_ALIGN_POINTS:
            unit_prev = np.where(known[:, None], prev, 0.0) / _bounds()

    if flat:
        raw = np.zeros((n, 3))
    elif n < MIN_TSNE_POINTS:
        raw = reduced[:, :3]
    else:
        from sklearn.manifold import TSNE

        init = None
        if unit_prev is not None:
            init = _initial(reduced, unit_prev, known)
        raw = TSNE(
            n_components=3,
            perplexity=min(PERPLEXITY, (n - 1) / 3),
            init="pca" if init is None else init,
            max_iter=TSNE_ITERATIONS,
            random_state=seed,
        ).fit_transform(reduced)
        if not np.isfinite(raw).all():
            raw = reduced[:, :3]

    if unit_prev is not None:
        aligned = _align(raw, unit_prev, known)
        if aligned is not None:
            return _fit(aligned) * _bounds()
    return _stretch(raw) * _bounds()


def place_new(
    new_embeddings,
    sample_embeddings,
    sample_coords,
    k: int = NEIGHBOURS,
) -> Placement:
    """Place sessions that arrived after the layout run at the inverse-distance
    weighted mean of their ``k`` nearest sampled neighbours. Every row is
    flagged placed until the next layout run positions it."""
    queries = _matrix(new_embeddings)
    points = _matrix(sample_embeddings)
    coords = np.asarray(sample_coords, dtype=np.float64)
    if coords.shape != (len(points), 3):
        raise ValueError("sample_coords must have shape (len(sample_embeddings), 3)")
    if len(queries) and queries.shape[1] != points.shape[1]:
        raise ValueError("new and sampled embeddings must have the same width")
    if len(queries) == 0:
        return Placement(np.zeros((0, 3)), np.zeros(0, dtype=bool))
    if len(points) == 0 or k < 1:
        raise ValueError("placing needs at least one sampled neighbour")
    placed = _weighted_neighbours(queries, points, coords, k)
    return Placement(placed, np.ones(len(queries), dtype=bool))


def group_centroids(coords, topic_ids: Sequence) -> list[dict]:
    """Mean position and point count per topic, ordered by topic id."""
    points = np.asarray(coords, dtype=np.float64)
    if len(points) != len(topic_ids):
        raise ValueError("coords and topic_ids must have the same length")
    groups: dict[str, list[int]] = {}
    labels: dict[str, object] = {}
    for index, topic in enumerate(topic_ids):
        groups.setdefault(str(topic), []).append(index)
        labels.setdefault(str(topic), topic)
    return [
        {
            "topic_id": labels[key],
            "centroid": [float(v) for v in points[groups[key]].mean(axis=0)],
            "sessions": len(groups[key]),
        }
        for key in sorted(groups)
    ]


def layout_version(coords, ids: Sequence | None = None, seed: int = SEED) -> str:
    """A short stable hash of a layout: the scheme, seed, row ids and the
    coordinates rounded to 4 decimals."""
    points = np.asarray(coords, dtype=np.float64)
    digest = hashlib.sha256()
    digest.update(f"{LAYOUT_SCHEME}|{seed}|{points.shape}".encode())
    for row_id in () if ids is None else ids:
        digest.update(b"\x1f" + str(row_id).encode())
    # Adding 0.0 turns -0.0 into 0.0 so both hash the same.
    rounded = (np.round(points, 4) + 0.0).astype("<f4")
    digest.update(rounded.tobytes())
    return digest.hexdigest()[:16]
