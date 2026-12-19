"""A re-score of a pass/fail eval counts the rows whose verdict flipped.

The fixtures are the re-score tests' own: four sessions a side scored by Tone
v3 and Tone v4."""

import pytest

from tracer.services.why import rescore_results
from tracer.tests.test_why_rescore import billed, rescored, started, tone  # noqa: F401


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


@pytest.mark.django_db
def test_a_score_has_no_verdict_to_flip(rescored):  # noqa: F811
    assert rescore_results.read(rescored, "SCORE")["flips"] is None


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
