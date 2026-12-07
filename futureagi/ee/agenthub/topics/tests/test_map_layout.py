"""Topics map layout: bounds, determinism, continuity, sampling, placement.

Pure numpy, scikit-learn and scipy; no database.
"""

import time

import numpy as np
import pytest
import sklearn.manifold  # noqa: F401
from scipy.spatial import Delaunay
from threadpoolctl import threadpool_limits

from ee.agenthub.topics.map_layout import (
    BOUNDS,
    group_centroids,
    layout,
    layout_version,
    place_new,
    stratified_sample,
)

# Map units; the box is 20 x 20 x 6.
CONTINUITY_MEAN_SHIFT = 2.5
CONTINUITY_CENTROID_SHIFT = 1.5
RUNTIME_LIMIT_S = 300


def blobs(n_blobs=6, per_blob=50, dims=32, seed=0, spread=0.5):
    rng = np.random.default_rng(seed)
    centres = rng.normal(scale=10.0, size=(n_blobs, dims))
    labels = np.repeat(np.arange(n_blobs), per_blob)
    points = centres[labels] + rng.normal(scale=spread, size=(len(labels), dims))
    return points, labels


def within_bounds(coords):
    return bool((np.abs(coords) <= np.asarray(BOUNDS) + 1e-9).all())


def mean_shift(a, b):
    return float(np.linalg.norm(a - b, axis=1).mean())


def turned(coords):
    # Half a turn in x-y: a previous layout no fresh run would reproduce.
    return coords * np.array([-1.0, -1.0, 1.0])


def assert_stays_near(again, prev, labels):
    known = np.isfinite(prev).all(axis=1)
    # The previous layout is far from a fresh run, so staying near it can only
    # come from using it.
    assert mean_shift(again[known], prev[known]) < CONTINUITY_MEAN_SHIFT
    before = group_centroids(prev[known], labels[known])
    after = group_centroids(again[known], labels[known])
    for old, new in zip(before, after, strict=True):
        shift = np.linalg.norm(np.subtract(new["centroid"], old["centroid"]))
        assert shift < CONTINUITY_CENTROID_SHIFT


class TestLayout:
    def test_coordinates_fill_the_map_box(self):
        points, _ = blobs()
        coords = layout(points, seed=1)
        assert coords.shape == (len(points), 3)
        assert np.isfinite(coords).all()
        assert within_bounds(coords)
        # The widest axis reaches the edge of the box.
        assert np.isclose(np.abs(coords / np.asarray(BOUNDS)).max(), 1.0)

    @pytest.mark.parametrize("n", [0, 1, 2, 5])
    def test_small_inputs_stay_in_bounds(self, n):
        points, _ = blobs(n_blobs=1, per_blob=max(n, 1), dims=8)
        coords = layout(points[:n], seed=1)
        assert coords.shape == (n, 3)
        assert np.isfinite(coords).all()
        assert within_bounds(coords)

    def test_rejects_bad_input(self):
        with pytest.raises(ValueError):
            layout(np.zeros(5))
        with pytest.raises(ValueError):
            layout(np.full((3, 4), np.nan))
        with pytest.raises(ValueError):
            layout(np.zeros((20, 4)), prev_coords=np.zeros((19, 3)))

    def test_same_seed_gives_identical_coordinates(self):
        # One thread, so parallel sums cannot change order between runs. The
        # sklearn.manifold import above loads the OpenMP runtime this limits.
        points, _ = blobs()
        with threadpool_limits(limits=1):
            first = layout(points, seed=5)
            second = layout(points, seed=5)
        assert np.array_equal(first, second)
        assert layout_version(first, seed=5) == layout_version(second, seed=5)

    def test_rerun_from_previous_layout_stays_put(self):
        points, labels = blobs()
        first = layout(points, seed=1)
        prev = turned(first)
        assert mean_shift(prev, first) > 2 * CONTINUITY_MEAN_SHIFT
        again = layout(points, prev_coords=prev, seed=1)
        assert within_bounds(again)
        assert_stays_near(again, prev, labels)

    def test_rerun_on_changed_data_stays_put(self):
        points, labels = blobs()
        prev = turned(layout(points, seed=1))
        rng = np.random.default_rng(3)
        moved = points + rng.normal(scale=0.05, size=points.shape)
        again = layout(moved, prev_coords=prev, seed=1)
        assert within_bounds(again)
        assert_stays_near(again, prev, labels)

    def test_repeated_reruns_keep_the_map_size(self):
        points, _ = blobs()
        coords = layout(points, seed=1)
        for seed in (2, 3, 4):
            coords = layout(points, prev_coords=coords, seed=seed)
            assert within_bounds(coords)
            assert np.isclose(np.abs(coords / np.asarray(BOUNDS)).max(), 1.0)

    def test_points_without_a_previous_position_are_laid_out_too(self):
        points, labels = blobs()
        prev = turned(layout(points, seed=1))
        prev[::10] = np.nan
        again = layout(points, prev_coords=prev, seed=1)
        assert again.shape == prev.shape
        assert np.isfinite(again).all()
        assert within_bounds(again)
        assert_stays_near(again, prev, labels)

    def test_few_points_align_onto_the_previous_layout(self):
        points, _ = blobs(n_blobs=1, per_blob=6, dims=8)
        prev = turned(layout(points, seed=1))
        again = layout(points, prev_coords=prev, seed=1)
        assert within_bounds(again)
        np.testing.assert_allclose(again, prev, atol=1e-6)

    @pytest.mark.parametrize(
        "rows",
        [
            np.ones((20, 8)),
            np.full((21, 8), 0.1),
            np.tile(np.random.default_rng(4).normal(size=8), (21, 1)),
        ],
    )
    def test_identical_rows_stay_finite(self, rows):
        for prev in (None, np.zeros((len(rows), 3))):
            coords = layout(rows, prev_coords=prev)
            assert coords.shape == (len(rows), 3)
            assert np.isfinite(coords).all()
            assert within_bounds(coords)

    def test_too_few_known_rows_start_fresh(self):
        points, _ = blobs()
        prev = np.full((len(points), 3), np.nan)
        prev[:2] = 1.0
        with threadpool_limits(limits=1):
            fresh = layout(points, seed=3)
            seeded = layout(points, prev_coords=prev, seed=3)
        assert np.array_equal(fresh, seeded)


class TestStratifiedSample:
    def test_everything_under_the_cap(self):
        labels = ["a"] * 30 + ["b"] * 20
        picked = stratified_sample(np.zeros((50, 2)), labels, cap=100)
        assert picked.tolist() == list(range(50))

    def test_cap_respected_and_every_topic_keeps_ten(self):
        labels = (
            ["big"] * 3000
            + [f"mid{i}" for i in range(40) for _ in range(30)]
            + [f"tiny{i}" for i in range(5) for _ in range(4)]
        )
        labels = np.asarray(labels)
        picked = stratified_sample(np.zeros((len(labels), 1)), labels, cap=1000)
        assert len(picked) == 1000
        assert len(set(picked.tolist())) == 1000
        assert np.all(np.diff(picked) > 0)
        topics, counts = np.unique(labels[picked], return_counts=True)
        chosen = dict(zip(topics.tolist(), counts.tolist(), strict=True))
        for topic in set(labels.tolist()):
            if topic.startswith("tiny"):
                assert chosen[topic] == 4
            else:
                assert chosen[topic] >= 10
        assert chosen["big"] > chosen["mid0"]

    def test_same_seed_same_sample(self):
        labels = ["a"] * 500 + ["b"] * 300
        rows = np.zeros((len(labels), 1))
        first = stratified_sample(rows, labels, cap=200, seed=4)
        assert np.array_equal(first, stratified_sample(rows, labels, cap=200, seed=4))
        assert not np.array_equal(
            first, stratified_sample(rows, labels, cap=200, seed=5)
        )

    def test_cap_wins_when_topics_cannot_all_keep_ten(self):
        labels = np.asarray([f"t{i}" for i in range(200) for _ in range(20)])
        picked = stratified_sample(np.zeros((len(labels), 1)), labels, cap=1000)
        assert len(picked) == 1000
        _, counts = np.unique(labels[picked], return_counts=True)
        assert counts.tolist() == [5] * 200

    def test_more_topics_than_the_cap(self):
        labels = np.asarray([f"t{i}" for i in range(30) for _ in range(2)])
        picked = stratified_sample(np.zeros((len(labels), 1)), labels, cap=10)
        assert len(picked) == 10
        assert len(set(labels[picked].tolist())) == 10

    def test_length_mismatch_raises(self):
        with pytest.raises(ValueError):
            stratified_sample(np.zeros((3, 1)), ["a", "b"])


class TestPlaceNew:
    def setup_method(self):
        self.points, _ = blobs(dims=16, seed=2)
        rng = np.random.default_rng(7)
        self.coords = rng.uniform(-1, 1, size=(len(self.points), 3)) * BOUNDS

    def test_lands_inside_its_neighbours_hull_and_is_flagged_placed(self):
        rng = np.random.default_rng(8)
        queries = self.points[:12] + rng.normal(scale=0.3, size=(12, 16))
        result = place_new(queries, self.points, self.coords, k=8)
        assert result.coords.shape == (12, 3)
        assert result.placed.dtype == bool
        assert result.placed.all()
        for query, placed in zip(queries, result.coords, strict=True):
            distances = np.linalg.norm(self.points - query, axis=1)
            neighbours = self.coords[np.argsort(distances)[:8]]
            assert Delaunay(neighbours).find_simplex(placed) >= 0
        assert within_bounds(result.coords)

    def test_a_duplicate_takes_its_twin_position(self):
        result = place_new(self.points[[7]], self.points, self.coords)
        np.testing.assert_allclose(result.coords[0], self.coords[7], atol=1e-6)

    def test_fewer_sampled_points_than_k(self):
        result = place_new(self.points[:1], self.points[:3], self.coords[:3], k=8)
        assert np.all(result.coords[0] >= self.coords[:3].min(axis=0) - 1e-9)
        assert np.all(result.coords[0] <= self.coords[:3].max(axis=0) + 1e-9)

    def test_batches_match_one_at_a_time(self):
        rng = np.random.default_rng(9)
        queries = rng.normal(scale=10.0, size=(1500, 16))
        together = place_new(queries, self.points, self.coords).coords
        for row in (0, 1023, 1024, 1499):
            alone = place_new(queries[[row]], self.points, self.coords).coords
            np.testing.assert_allclose(together[row], alone[0])

    def test_nothing_new(self):
        result = place_new(np.zeros((0, 16)), self.points, self.coords)
        assert result.coords.shape == (0, 3)
        assert result.placed.shape == (0,)

    def test_mismatched_inputs_raise(self):
        with pytest.raises(ValueError):
            place_new(self.points[:1], self.points, self.coords[:5])
        with pytest.raises(ValueError):
            place_new(np.zeros((1, 4)), self.points, self.coords)
        with pytest.raises(ValueError):
            place_new(np.zeros((1, 16)), np.zeros((0, 16)), np.zeros((0, 3)))


class TestCentroidsAndVersion:
    def test_group_centroids(self):
        coords = np.array([[0.0, 0.0, 0.0], [4.0, 2.0, 1.0], [2.0, 2.0, -1.0]])
        groups = group_centroids(coords, ["b", "a", "b"])
        assert groups == [
            {"topic_id": "a", "centroid": [4.0, 2.0, 1.0], "sessions": 1},
            {"topic_id": "b", "centroid": [1.0, 1.0, -0.5], "sessions": 2},
        ]

    def test_layout_version_is_stable_and_sensitive(self):
        coords = np.array([[1.0, -2.0, 0.0], [3.5, 0.25, -1.0]])
        version = layout_version(coords, ids=["s1", "s2"])
        assert len(version) == 16
        assert layout_version(coords.copy(), ids=["s1", "s2"]) == version
        assert layout_version(coords + 1e-6, ids=["s1", "s2"]) == version
        assert layout_version(coords + 0.01, ids=["s1", "s2"]) != version
        assert layout_version(coords, ids=["s1", "s3"]) != version
        assert layout_version(coords, ids=["s1", "s2"], seed=99) != version

    def test_negative_zero_hashes_like_zero(self):
        negative = layout_version(np.array([[-0.0, 0.0, 0.0]]))
        assert negative == layout_version(np.zeros((1, 3)))


@pytest.mark.slow
def test_full_sample_layout_finishes_in_time():
    rng = np.random.default_rng(11)
    centres = rng.normal(size=(50, 384))
    labels = rng.integers(0, 50, size=5000)
    points = centres[labels] + rng.normal(scale=0.3, size=(5000, 384))
    points /= np.linalg.norm(points, axis=1, keepdims=True)
    picked = stratified_sample(points, labels)
    assert len(picked) == 5000
    started = time.monotonic()
    coords = layout(points[picked])
    elapsed = time.monotonic() - started
    assert coords.shape == (5000, 3)
    assert within_bounds(coords)
    assert elapsed < RUNTIME_LIMIT_S
