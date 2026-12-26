"""The arithmetic of the Annotation scores page (``score_stats``), no database."""

import pytest

from tracer.services.score_stats import (
    mean_change,
    mean_gap,
    moments,
    reviewer_agreement,
    share_change,
)

pytestmark = pytest.mark.unit


class TestChange:
    def test_a_large_difference_of_large_shares_is_clear(self):
        change = share_change(760, 1000, 680, 1000)
        assert change["delta"] == pytest.approx(0.08)
        assert change["clear"] is True

    def test_the_same_difference_of_few_answers_is_not(self):
        change = share_change(38, 50, 34, 50)
        assert change["delta"] == pytest.approx(0.08)
        assert change["clear"] is False

    def test_too_few_answers_are_never_clear(self):
        # Ten of ten against none of ten: large, and still only ten answers.
        assert share_change(10, 10, 0, 10)["clear"] is False

    def test_a_rare_answer_needs_enough_of_its_kind(self):
        # Four in a thousand against none: under five expected in each period.
        assert share_change(4, 1000, 0, 1000)["clear"] is False

    def test_no_answers_on_a_side_is_no_change(self):
        assert share_change(0, 0, 5, 10) is None
        assert share_change(5, 10, 0, 0) is None

    def test_mean_change_against_the_spread_of_the_answers(self):
        tight = moments([(3.0, 50), (4.0, 50)])
        higher = moments([(4.0, 50), (5.0, 50)])
        change = mean_change(higher, tight)
        assert change["delta"] == pytest.approx(1.0)
        assert change["clear"] is True
        wide = moments([(1.0, 11), (5.0, 10)])
        nudged = moments([(1.0, 10), (5.0, 11)])
        assert mean_change(nudged, wide)["clear"] is False

    def test_mean_change_of_constant_answers(self):
        three, four = moments([(3.0, 30)]), moments([(4.0, 30)])
        assert mean_change(four, three) == {"delta": 1.0, "clear": True}
        assert mean_change(three, three) == {"delta": 0.0, "clear": False}

    def test_moments_of_answers_too_large_for_a_float(self):
        result = moments([(1e308, 30)])
        assert result == {"n": 30, "mean": None, "variance": None}
        assert mean_change(result, moments([(1.0, 30)])) is None
        assert moments([]) == {"n": 0, "mean": None, "variance": None}


class TestReviewers:
    def test_two_reviewers_agree_more_than_chance(self):
        groups = [["up", "up"]] * 41 + [["down", "down"]] * 41 + [["up", "down"]] * 18
        result = reviewer_agreement(groups, numeric=False)
        assert result["n"] == 100
        assert result["agreed"] == 82
        # Half the answers are up, so two drawn at random match half the time.
        assert result["expected"] == pytest.approx(50, abs=0.5)
        # Nominal alpha: 1 - 0.18 / (2 * 100 * 100 / (200 * 199)).
        assert result["alpha"] == pytest.approx(1 - 0.18 / (20000 / 39800))
        assert result["typical_gap"] is None

    def test_answers_dealt_at_random_have_no_agreement(self):
        groups = [["a", "b"], ["b", "a"], ["a", "a"], ["b", "b"]] * 25
        result = reviewer_agreement(groups, numeric=False)
        assert result["agreed"] == 50
        assert result["expected"] == pytest.approx(50, abs=0.5)
        assert result["alpha"] == pytest.approx(0, abs=0.01)

    def test_everyone_gave_the_one_answer(self):
        result = reviewer_agreement([["up", "up"]] * 12, numeric=False)
        assert result["agreed"] == 12
        assert result["expected"] == pytest.approx(12)
        # Nothing to compare it with: no measure, not a perfect one.
        assert result["alpha"] is None

    def test_three_people_must_all_agree(self):
        result = reviewer_agreement(
            [["up", "up", "down"], ["up", "up", "up"]], numeric=False
        )
        assert result["agreed"] == 1
        # 5 up, 1 down: three drawn without replacement are all up in
        # 5/6 * 4/5 * 3/4 of the draws.
        assert result["expected"] == pytest.approx(2 * 0.5)

    def test_numbers_are_a_distance_apart(self):
        groups = [[4.0, 5.0], [1.0, 1.0], [2.0, 4.0]]
        result = reviewer_agreement(groups, numeric=True)
        assert result["agreed"] == 1
        assert result["typical_gap"] == pytest.approx(1.0)
        assert result["random_gap"] == pytest.approx(
            mean_gap([4.0, 5.0, 1.0, 1.0, 2.0, 4.0])
        )
        assert result["alpha"] is not None and result["alpha"] < 1

    def test_mean_gap_is_the_mean_of_every_pair(self):
        values = [1.0, 4.0, 6.0, 9.0]
        pairs = [
            abs(a - b) for i, a in enumerate(values) for b in values[i + 1 :]
        ]
        assert mean_gap(values) == pytest.approx(sum(pairs) / len(pairs))
        assert mean_gap([3.0]) is None

    def test_nothing_shared(self):
        result = reviewer_agreement([], numeric=True)
        assert result["n"] == 0
        assert result["expected"] is None and result["alpha"] is None
