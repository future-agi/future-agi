"""A re-score of a pass/fail eval counts the rows whose verdict flipped.

The fixtures are the re-score tests' own: four sessions a side scored by Tone
v3 and Tone v4."""

import math

import pytest

from tracer.services.why import rescore_results
from tracer.tests.test_why_rescore import (  # noqa: F401
    billed,
    jev_key_saved,
    rescored,
    retained_sources,
    started,
    tone,
)


@pytest.mark.django_db
def test_a_pass_fail_rescore_counts_the_rows_whose_verdict_flipped(rescored):  # noqa: F811
    found = rescore_results.read(rescored, "PASS_FAIL")
    # Seven sessions both versions answered: two pass under Tone v3 and fail
    # under Tone v4, none the other way, and five keep their verdict. The
    # session v4 has not scored yet is not counted.
    flips = found["flips"]
    assert flips == {
        "worse": 2,
        "better": 0,
        "same": 5,
        "matched_on": "the same sessions, scored by both versions",
    }
    assert flips["worse"] + flips["better"] + flips["same"] == found["answered"]
    # A session has no one trace to open, so it gives no example.
    assert found["example"] is None
    # Two flips, both worse: as likely as not by chance alone.
    odds = found["odds"]
    assert (odds["p"], odds["bucket"]) == (0.5, "1 in 2")
    assert odds["range"] == pytest.approx(1.96 * math.sqrt(2 / 7 * 5 / 7 / 7) * 100)


@pytest.mark.django_db
def test_a_score_has_no_verdict_to_flip(rescored):  # noqa: F811
    found = rescore_results.read(rescored, "SCORE")
    assert found["flips"] is None and found["odds"] is None


def test_the_sign_test_on_the_designs_re_score():
    # 300 sessions re-scored, 36 fail only under the new version and none
    # only under the old: far from chance, about ±3.7 points.
    odds = rescore_results.sign_odds({"worse": 36, "better": 0, "same": 264})
    assert odds["p"] == pytest.approx(2 * 0.5**36)
    assert odds["bucket"] == "< 1 in 10,000"
    assert odds["range"] == pytest.approx(3.677, abs=0.001)
    # An even split of the rows that flipped is no sign at all.
    even = rescore_results.sign_odds({"worse": 5, "better": 5, "same": 90})
    assert even["p"] == 1.0
    # Two-sided and exact: 8 worse against 1 better.
    tail = (math.comb(9, 8) + math.comb(9, 9)) / 2**9
    uneven = rescore_results.sign_odds({"worse": 8, "better": 1, "same": 0})
    assert uneven["p"] == pytest.approx(2 * tail)
    assert rescore_results.sign_odds({"worse": 0, "better": 0, "same": 4})["p"] == 1.0
    assert rescore_results.sign_odds(None) is None
    assert rescore_results.sign_odds({"worse": 0, "better": 0, "same": 0}) is None


def test_the_example_is_a_trace_the_new_version_failed():
    def row(row_id, side, old, new):
        return {"row_id": row_id, "side": side, "old": old, "new": new}

    both = [
        row("t1", "before", 100.0, 0.0),
        row("t9", "after", 100.0, 0.0),
        row("t5", "after", 100.0, 0.0),
        row("t2", "after", 0.0, 100.0),
        row("t3", "after", 100.0, 100.0),
    ]
    # After the change first, then the lowest id: the same scores give the
    # same example.
    assert rescore_results._example(both, "PASS_FAIL", "traces") == {
        "trace_id": "t5",
        "side": "after",
    }
    assert rescore_results._example(both[:1], "PASS_FAIL", "traces") == {
        "trace_id": "t1",
        "side": "before",
    }
    # None with no such trace, for a score, or for rows that are not traces.
    assert rescore_results._example(both[3:], "PASS_FAIL", "traces") is None
    assert rescore_results._example(both, "SCORE", "traces") is None
    assert rescore_results._example(both, "PASS_FAIL", "sessions") is None


def test_flips_need_rows_both_versions_answered():
    assert rescore_results._flips([], "PASS_FAIL", "sessions") is None
    both = [{"old": 0.0, "new": 100.0}, {"old": 100.0, "new": 100.0}]
    assert rescore_results._flips(both, "PASS_FAIL", "widgets") == {
        "worse": 0,
        "better": 1,
        "same": 1,
        "matched_on": "the same rows, scored by both versions",
    }
    assert rescore_results._flips(both, "SCORE", "sessions") is None
