"""pass^k reads the run's configured trial count, so one scenario that lost a trial
does not hide pass^k for the others; it is counted as excluded instead.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from simulate.services.run_reliability_v3 import build_reliability
from simulate.services.run_results_v3_queries import build_run_reliability
from simulate.tests import test_harness_run_compare as compare
from simulate.tests.test_harness_run_compare import (
    KEYS,
    _done,
    _trials,
    _two_scenarios,
)
from simulate.tests.test_harness_versioning_runs import _run
from simulate.tests.test_trial_comparability import _start_differs

# The compare suite's fixtures: versioning on, and a fake object store.
storage = compare.storage
versioning_on = compare.versioning_on


def _reliability(calls, trials):
    """``calls`` are ``(key, label, outcome, comparable)``, one per trial."""
    queryset = MagicMock()
    rows = queryset.order_by.return_value.annotate.return_value.values_list
    rows.return_value.iterator.return_value = iter(
        (f"call-{index}", key, label, outcome, None, comparable, None, False)
        for index, (key, label, outcome, comparable) in enumerate(calls)
    )
    return build_reliability(queryset, trials=trials)


def test_a_scenario_short_one_trial_is_excluded_not_the_whole_stat():
    calls = [("a", "A", "passed", True)] * 2 + [("a", "A", "passed", False)]
    calls += [("b", "B", "passed", True)] * 3

    result = _reliability(calls, trials=3)

    assert result["k"] == 3
    assert result["pass_hat_k"] == 100.0
    assert result["pass_hat_k_scenarios"] == 1
    assert result["pass_hat_k_excluded"] == 1


def test_a_scenario_with_fewer_trials_than_configured_is_excluded():
    calls = [("a", "A", "passed", True)] * 2 + [("b", "B", "passed", True)] * 3

    result = _reliability(calls, trials=3)

    assert result["k"] == 3
    assert result["pass_hat_k"] == 100.0
    assert result["pass_hat_k_excluded"] == 1


def test_a_single_scenario_is_labelled_with_the_configured_k():
    calls = [("a", "A", "passed", True)] * 2 + [("a", "A", "passed", False)]

    result = _reliability(calls, trials=3)

    assert result["k"] == 3
    assert result["pass_hat_k"] is None
    assert result["pass_hat_k_excluded"] == 1


@pytest.mark.django_db
def test_one_not_comparable_trial_leaves_pass_hat_k_for_the_other_scenario(
    user, workspace, storage
):
    environment = _two_scenarios(user, workspace, storage, "rel-configured-k")
    run = _run(environment, KEYS[:2], trials=3, key="configured-k")
    _trials(run, [(KEYS[0], True)] * 3 + [(KEYS[1], True)] * 3)
    _start_differs(run, 0)

    reliability = build_run_reliability(_done(run))

    assert reliability["excluded_not_comparable"] == 1
    assert reliability["k"] == 3
    assert reliability["pass_hat_k"] == 100.0
    assert reliability["pass_hat_k_scenarios"] == 1
    assert reliability["pass_hat_k_excluded"] == 1
