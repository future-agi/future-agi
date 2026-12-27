"""The arithmetic of the Annotation scores page (``score_stats``), no database."""

import random

import pytest

from tracer.services.score_stats import (
    is_ahead,
    is_apart,
    mean_change,
    mean_gap,
    moments,
    repeats,
    reviewer_agreement,
    share_change,
    unusual_means,
    unusual_shares,
)

pytestmark = pytest.mark.unit


class TestUnusualDays:
    def test_a_day_of_few_answers_swings_without_being_unusual(self):
        # 65 % thumbs up over a month; a day of four with one of them up is
        # 40 points off, and one month in every eight has such a day.
        days = [(10, 16)] * 30 + [(1, 4)]
        assert unusual_shares(days) == [False] * 31

    def test_as_low_a_share_of_more_answers_is(self):
        days = [(10, 16)] * 30 + [(3, 16)]
        assert unusual_shares(days) == [False] * 30 + [True]

    def test_the_exact_and_the_approximate_chance_agree(self):
        for hits in (150, 155, 170):
            days = [(700, 1000)] * 5
            exact = unusual_shares([*days, (hits, 200)])[-1]
            nearly = unusual_shares([*days, (hits, 201)])[-1]
            assert exact == nearly
        assert unusual_shares([(700, 1000)] * 5 + [(110, 200)])[-1] is True
        assert unusual_shares([(700, 1000)] * 5 + [(110, 201)])[-1] is True

    def test_a_first_different_answer_is_not_impossible(self):
        assert unusual_shares([(30, 30), (0, 1)]) == [False, False]
        assert unusual_shares([(30, 30), (0, 3)])[-1] is True

    def test_too_few_other_answers_say_nothing(self):
        assert unusual_shares([(10, 10), (0, 10)]) == [False, False]
        assert unusual_means([[5.0] * 10, [1.0] * 9]) == [False, False]

    def test_half_a_trace_counts_towards_what_is_expected(self):
        # A trace on which two people differ is half a thumbs up.
        assert unusual_shares([(20, 30), (0.5, 7)])[-1] is False
        assert unusual_shares([(20, 30), (0, 7)])[-1] is True

    def test_a_mean_is_measured_by_the_spread_of_the_other_days(self):
        usual = [[3.0, 4.0, 5.0, 4.0, 4.0]] * 6
        assert unusual_means([*usual, [1.0] * 5]) == [False] * 6 + [True]
        assert unusual_means([*usual, [4.0, 5.0, 5.0, 4.0, 4.0]]) == [False] * 7
        # The mean of four answers follows no normal curve.
        assert unusual_means([*usual, [1.0] * 4])[-1] is False
        # Answers that never vary give nothing to measure by.
        assert unusual_means([[4.0] * 20, [4.0] * 20]) == [False, False]

    def test_answers_too_large_for_a_float_do_not_fail_the_page(self):
        assert unusual_means([[1e308] * 20, [-1e308] * 20, [1e308] * 5]) == [
            False,
            False,
            False,
        ]


class TestChange:
    def test_a_large_difference_of_large_shares_is_clear(self):
        change = share_change(760, 1000, 680, 1000)
        assert change["delta"] == pytest.approx(0.08)
        assert change["clear"] is True

    def test_the_same_difference_of_few_answers_is_not(self):
        change = share_change(38, 50, 34, 50)
        assert change["delta"] == pytest.approx(0.08)
        assert change["clear"] is False

    def test_one_of_several_that_are_asked_has_to_be_less_likely(self):
        assert share_change(75, 500, 45, 500)["clear"] is True
        assert share_change(75, 500, 45, 500, tried=5)["clear"] is False
        assert share_change(90, 500, 45, 500, tried=5)["clear"] is True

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


class TestAhead:
    def test_one_more_answer_puts_nothing_ahead(self):
        assert is_ahead(26, 25, 0) is False
        assert is_ahead(25, 25, 0) is False
        assert is_ahead(96, 52, 0) is True

    def test_those_who_named_both_do_not_count(self):
        assert is_ahead(75, 45, 0) is True
        assert is_ahead(75, 45, 44) is True
        assert is_ahead(48, 42, 40) is False


class TestApart:
    def test_a_gap_that_stays_is_not_chance(self):
        assert is_apart([-1.0, -0.5, -1.0, -0.8] * 6, 4) is True
        assert is_apart([-1.0, 1.0, 0.5, -0.8] * 6, 4) is False
        # Always the same distance, and never any.
        assert is_apart([-1.0] * 20, 4) is True
        assert is_apart([0.0] * 20, 4) is False

    def test_few_shared_things_say_nothing(self):
        assert is_apart([-2.0] * 19, 1) is False

    def test_the_more_people_the_larger_it_has_to_be(self):
        gaps = [-1.0, 1.0, -1.0, 0.0, -1.0, 0.5, -0.5] * 8
        assert is_apart(gaps, 1) is True
        assert is_apart(gaps, 40) is False


class TestRepeats:
    def test_answers_on_traces_of_their_own_each_count(self):
        assert repeats([([1.0], 30), ([0.0], 20)]) == 1.0
        assert repeats([]) == repeats([([4.0], 1)]) == 1.0

    def test_two_people_who_always_agree_are_one_answer(self):
        assert repeats([([1.0, 1.0], 30), ([0.0, 0.0], 20)]) == pytest.approx(2)
        # Also where nobody ever said anything else.
        assert repeats([([1.0, 1.0], 25)]) == pytest.approx(2)

    def test_two_people_who_always_differ_do_not_count_for_more(self):
        assert repeats([([1.0, 0.0], 30)]) == 1.0

    def test_alike_answers_make_a_change_less_clear(self):
        assert share_change(60, 100, 40, 100)["clear"] is True
        together = share_change(60, 100, 40, 100, now_repeats=2, before_repeats=2)
        assert together["delta"] == pytest.approx(0.2)
        assert together["clear"] is False
        # Thirty answers that count as fifteen are too few to compare.
        assert share_change(30, 30, 0, 30, now_repeats=2)["clear"] is False
        four, three = moments([(4.0, 50), (5.0, 50)]), moments([(4.0, 70), (5.0, 30)])
        assert mean_change(four, three)["clear"] is True
        assert mean_change(four, three, now_repeats=2)["clear"] is False

    def test_answers_too_large_for_a_float_do_not_fail_the_page(self):
        assert repeats([([1e308, 1e308], 9), ([-1e308], 9)]) == 1.0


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

    def test_a_few_shared_traces_can_agree_by_luck(self):
        def beyond(same, differ, answer="up", other="down", numeric=False):
            groups = (
                [[answer, answer], [other, other]] * (same // 2)
                + [[answer, answer]] * (same % 2)
                + [[answer, other]] * differ
            )
            return reviewer_agreement(groups, numeric=numeric)["beyond_chance"]

        # Five or more of seven come up three times in ten.
        assert beyond(5, 2) is False
        assert beyond(5, 0) is False
        assert beyond(55, 23) is True
        assert beyond(39, 39) is False
        assert beyond(5, 2, 5.0, 1.0, numeric=True) is False
        assert beyond(55, 23, 5.0, 1.0, numeric=True) is True
        # Answers that never vary say nothing about the people.
        assert (
            reviewer_agreement([["up", "up"]] * 50, numeric=False)["beyond_chance"]
            is False
        )

    @pytest.mark.parametrize("numeric", [False, True])
    def test_answers_dealt_at_random_are_seldom_called_agreement(self, numeric):
        """The bar allows five in a thousand on this side; it is counted here."""
        dice = random.Random(7)
        called = 0
        for _ in range(2000):
            groups = [
                [float(dice.randint(1, 5)) for _ in range(dice.choice((2, 2, 3)))]
                for _ in range(40)
            ]
            called += reviewer_agreement(groups, numeric=numeric)["beyond_chance"]
        assert called <= 2000 * 0.012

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
        pairs = [abs(a - b) for i, a in enumerate(values) for b in values[i + 1 :]]
        assert mean_gap(values) == pytest.approx(sum(pairs) / len(pairs))
        assert mean_gap([3.0]) is None

    def test_nothing_shared_at_all(self):
        assert unusual_shares([]) == unusual_means([]) == []

    def test_nothing_shared(self):
        result = reviewer_agreement([], numeric=True)
        assert result["n"] == 0
        assert result["expected"] is None and result["alpha"] is None
