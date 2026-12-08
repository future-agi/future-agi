"""Topics map layout: bounds, determinism, continuity, sampling, placement.

Pure numpy, scikit-learn and scipy; no database.
"""

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import numpy as np
import pytest
from scipy.spatial import Delaunay
from threadpoolctl import threadpool_info, threadpool_limits

from ee.agenthub.topics import map_layout
from ee.agenthub.topics.map_layout import (
    group_centroids,
    layout,
    layout_version,
    place_new,
    stratified_sample,
)

# Half-widths of the map box: x, y in -10..10 and z in -3..3.
MAP_BOX = np.array([10.0, 10.0, 3.0])
# A rerun keeps its widest reach at least this share of the box.
MIN_REACH = 0.9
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
    return bool((np.abs(coords) <= MAP_BOX + 1e-9).all())


def reach(coords):
    # Widest reach as a share of the box: 1 touches its edge.
    return float(np.abs(coords / MAP_BOX).max())


def rms_spread(coords):
    # Root-mean-square distance from the centre, as a share of the box.
    unit = coords / MAP_BOX
    return float(np.sqrt(((unit - unit.mean(axis=0)) ** 2).sum(axis=1).mean()))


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
        assert np.isclose(reach(coords), 1.0)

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
        points, _ = blobs()
        first = layout(points, seed=5)
        second = layout(points, seed=5)
        assert np.array_equal(first, second)
        assert layout_version(first, seed=5) == layout_version(second, seed=5)

    def test_first_layout_runs_on_one_thread(self):
        env = os.environ.copy()
        for key in (
            "OPENBLAS_NUM_THREADS",
            "MKL_NUM_THREADS",
            "BLIS_NUM_THREADS",
            "OMP_NUM_THREADS",
            "OMP_THREAD_LIMIT",
        ):
            env[key] = "2"
        subprocess.run(
            [sys.executable, "-m", "ee.agenthub.topics.tests._first_layout"],
            cwd=Path(map_layout.__file__).resolve().parents[3],
            env=env,
            timeout=60,
            check=True,
        )

    def test_overlapping_layouts_restore_the_worker_pools(self, monkeypatch):
        points = np.arange(18.0).reshape(6, 3)
        layout(points)  # Load the runtimes before setting the worker's limits.
        first_inside, second_arrived, first_returned = Event(), Event(), Event()
        original = map_layout._layout
        seen = {}

        # Signal when the second call reaches the held lock, or, without the
        # guard, when it has already set its limit. The first call exits first.
        lock = getattr(map_layout, "_LAYOUT_LOCK", None)
        if lock is not None:

            class WatchedLock:
                def __enter__(self):
                    if first_inside.is_set():
                        second_arrived.set()
                    return lock.__enter__()

                def __exit__(self, *args):
                    return lock.__exit__(*args)

            monkeypatch.setattr(map_layout, "_LAYOUT_LOCK", WatchedLock())

        def observed(rows, prev, seed):
            if seed == 1:
                first_inside.set()
                assert second_arrived.wait(10)
            else:
                second_arrived.set()
                assert first_returned.wait(10)
            seen[seed] = [pool["num_threads"] for pool in threadpool_info()]
            return original(rows, prev, seed)

        def blas_limits():
            return {
                pool["filepath"]: pool["num_threads"]
                for pool in threadpool_info()
                if pool["user_api"] == "blas"
            }

        monkeypatch.setattr(map_layout, "_layout", observed)
        with threadpool_limits(limits=2, user_api="blas"):
            before = blas_limits()
            assert 2 in before.values()
            with ThreadPoolExecutor(max_workers=2) as workers:
                first = workers.submit(layout, points, seed=1)
                assert first_inside.wait(10)
                second = workers.submit(layout, points, seed=2)
                try:
                    first.result(timeout=15)
                finally:
                    first_returned.set()
                second.result(timeout=15)
            assert blas_limits() == before
        assert set(seen[1]) == set(seen[2]) == {1}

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

    def test_rerun_follows_a_moved_row_and_a_new_row(self):
        points, labels = blobs()
        prev = turned(layout(points, seed=1))
        moved, new = 0, 60  # rows of clusters 0 and 1
        current = points.copy()
        current[moved] = points[labels == 3][0] + 0.01
        prev[new] = np.nan
        again = layout(current, prev_coords=prev, seed=1)
        anchors = np.ones(len(points), dtype=bool)
        anchors[[moved, new]] = False
        assert_stays_near(again[anchors], prev[anchors], labels[anchors])
        centres = np.array(
            [again[anchors & (labels == topic)].mean(axis=0) for topic in range(6)]
        )
        # Each lands in the cluster its embedding is in now, not where the
        # previous layout had it.
        for row, cluster in ((moved, 3), (new, 1)):
            distances = np.linalg.norm(centres - again[row], axis=1)
            assert int(np.argmin(distances)) == cluster

    def test_dropping_the_edge_points_leaves_the_rest_in_place(self):
        # Three real dimensions, so PCA of any subset is a rigid copy and the
        # alignment is exact; under ten points t-SNE is skipped.
        points = np.random.default_rng(5).normal(size=(9, 3))
        prev = turned(layout(points, seed=1))
        keep = ~np.isclose(np.abs(prev / MAP_BOX).max(axis=1), 1.0)
        assert keep.sum() >= 4
        assert reach(prev[keep]) < 1.0
        again = layout(points[keep], prev_coords=prev[keep], seed=1)
        np.testing.assert_allclose(again, prev[keep], atol=1e-6)

    def test_repeated_reruns_keep_the_map_size(self):
        points, _ = blobs(per_blob=25)
        coords = layout(points, seed=1)
        first = rms_spread(coords)
        for seed in range(2, 17):
            coords = layout(points, prev_coords=coords, seed=seed)
            assert within_bounds(coords)
            assert reach(coords) >= MIN_REACH - 1e-9
            assert 2 / 3 < rms_spread(coords) / first < 1.5

    def test_a_rerun_grows_a_shrunk_map_back(self):
        # One row on the edge and the rest squeezed into the middle is what
        # shrinking to fit an outlier leaves behind. The data has no such
        # outlier, so the rerun grows the map back instead of keeping it small.
        points = np.random.default_rng(5).normal(size=(9, 3))
        first = layout(points, seed=1)
        edge = int(np.argmax(np.abs(first / MAP_BOX).max(axis=1)))
        prev = first * 0.1
        prev[edge] = first[edge]
        again = layout(points, prev_coords=prev, seed=1)
        assert within_bounds(again)
        assert reach(again) >= MIN_REACH - 1e-9

    def test_an_overflowing_outlier_does_not_shrink_the_rest(self):
        # Unit-box coordinates: most points well inside, one past the edge.
        rng = np.random.default_rng(7)
        inside = rng.uniform(-0.7, 0.7, size=(50, 3))
        coords = np.vstack([inside, [[1.6, -0.2, 0.3]]])
        fitted = map_layout._fit(coords, floor=MIN_REACH)

        def spread(points):
            centred = points - points.mean(axis=0)
            return float(np.sqrt((centred**2).sum(axis=1).mean()))

        # The map keeps its spread about its own centre and fits the box.
        assert np.isclose(spread(fitted), spread(coords), rtol=1e-6)
        assert float(np.abs(fitted).max()) < 1.0
        # Everything inside moves out from the centre by one common factor,
        # a little at most.
        centre = coords.mean(axis=0)
        factor = (fitted[:50] - centre) / (inside - centre)
        assert np.allclose(factor, factor[0, 0])
        assert 1.0 <= factor[0, 0] < 1.2
        # The outlier is drawn in and stays on its side.
        assert 0.9 <= fitted[50, 0] < 1.0
        # The order along each axis is kept.
        for axis in range(3):
            assert (np.argsort(fitted[:, axis]) == np.argsort(coords[:, axis])).all()

    def test_a_fitted_map_is_kept_on_the_next_fit(self):
        # Once inside the box, fitting again changes nothing, so a rerun
        # that lands in the same place keeps every session where it was.
        rng = np.random.default_rng(11)
        coords = rng.normal(scale=0.25, size=(200, 3))
        coords[0] = [2.5, 0.0, 0.0]
        once = map_layout._fit(coords, floor=MIN_REACH)
        twice = map_layout._fit(once, floor=MIN_REACH)
        np.testing.assert_array_equal(twice, once)

    def test_alignment_keeps_the_previous_spread(self):
        rng = np.random.default_rng(6)
        raw = rng.normal(size=(40, 3))
        target = raw[:, ::-1] * 0.3 + rng.normal(scale=0.1, size=raw.shape)
        known = np.ones(len(raw), dtype=bool)
        aligned = map_layout._align(raw, target, known)
        spread = np.linalg.norm(aligned - aligned.mean(axis=0))
        assert np.isclose(spread, np.linalg.norm(target - target.mean(axis=0)))

    def test_a_previous_layout_on_a_line_does_not_hold_the_map_there(self):
        points, _ = blobs()
        prev = np.zeros((len(points), 3))
        prev[:, 0] = np.linspace(-10.0, 10.0, len(points))
        known = np.ones(len(points), dtype=bool)
        reduced = map_layout._reduce(points)
        start = map_layout._initial(reduced, prev / MAP_BOX, known)
        assert np.linalg.matrix_rank(start, tol=1e-3 * np.abs(start).max()) == 3
        again = layout(points, prev_coords=prev, seed=1)
        assert within_bounds(again)
        spread = np.linalg.svd(again - again.mean(axis=0), compute_uv=False)
        assert spread[2] > 1e-3 * spread[0]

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

    def test_a_shared_constant_feature_does_not_flatten_the_map(self):
        points, _ = blobs(n_blobs=1, per_blob=6, dims=8)
        rows = np.hstack([points, np.full((len(points), 1), 1e13)])
        coords = layout(rows, seed=1)
        assert np.isclose(reach(coords), 1.0)
        assert len(np.unique(coords.round(6), axis=0)) == len(rows)

    def test_too_few_known_rows_start_fresh(self):
        points, _ = blobs()
        prev = np.full((len(points), 3), np.nan)
        prev[:2] = 1.0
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

    def test_minimums_that_fit_are_kept_when_ten_per_topic_would_not(self):
        # 3 x 10 is over the cap, but 10 + 10 + 1 fits.
        labels = np.asarray(["a"] * 100 + ["b"] * 10 + ["c"])
        picked = stratified_sample(np.zeros((len(labels), 1)), labels, cap=25)
        _, counts = np.unique(labels[picked], return_counts=True)
        assert counts.tolist() == [14, 10, 1]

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
        self.coords = rng.uniform(-1, 1, size=(len(self.points), 3)) * MAP_BOX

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

    def test_weights_fall_with_distance(self):
        # Distances 1 and 2 weigh 2/3 and 1/3, so x = 3; the nearest alone
        # would give 0 and a plain mean 4.5.
        coords = np.array([[0.0, 0.0, 0.0], [9.0, 0.0, 0.0]])
        result = place_new([[1.0]], [[0.0], [3.0]], coords, k=2)
        np.testing.assert_allclose(result.coords[0], [3.0, 0.0, 0.0])

    def test_exact_twins_outweigh_a_near_match(self):
        coords = np.array([[0.0, 0.0, 0.0], [2.0, 0.0, 0.0], [9.0, 0.0, 0.0]])
        result = place_new([[0.0]], [[0.0], [0.0], [1e-13]], coords, k=3)
        np.testing.assert_allclose(result.coords[0], [1.0, 0.0, 0.0])

    def test_near_twins_each_take_their_own_position(self):
        # 2**26 squared is 2**52, where adding 0.25 rounds away, so expanding
        # the squared distance into norms and a dot product ties both samples.
        samples = np.array([[2.0**26, 0.0], [2.0**26, 0.5]])
        coords = np.array([[5.0, 0.0, 0.0], [-5.0, 0.0, 0.0]])
        result = place_new(samples, samples, coords, k=1)
        np.testing.assert_allclose(result.coords, coords)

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
