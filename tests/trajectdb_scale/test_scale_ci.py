"""The scale suites at ``ci`` size, one test per suite, against a real server.

    python3 -m pytest tests/trajectdb_scale

Set ``TRAJECTDB_BIN`` if the binary is not at ``../bin/trajectdb``. Without a
binary the tests are skipped, unless ``TRAJECTDB_SCALE_REQUIRED=1``.
``TRAJECTDB_SCALE_PROFILE=scale`` runs the large sizes instead.
"""

from __future__ import annotations

import os

import pytest

import harness
import runner
import scenarios

PROFILE = os.environ.get("TRAJECTDB_SCALE_PROFILE", "ci")


@pytest.fixture(scope="session")
def binary():
    try:
        found = harness.find_binary()
    except harness.HarnessError as exc:
        if os.environ.get("TRAJECTDB_SCALE_REQUIRED") == "1":
            raise
        pytest.skip(str(exc))
    yield found
    harness.stop_everything()


@pytest.fixture(scope="session")
def running(binary, tmp_path_factory):
    """Every suite, started once; each test waits for its own."""
    return runner.start_suites(sorted(scenarios.SUITES), PROFILE, binary, {}, tmp_path_factory.mktemp("results"))


@pytest.mark.parametrize("suite", sorted(scenarios.SUITES))
def test_suite(suite, running):
    outcome = running[suite].result()
    assert outcome["error"] is None, outcome["error"]
    failed = [gate for gate in outcome["gates"] if not gate["ok"]]
    assert outcome["gates"] and not failed, failed


def test_nothing_is_left_behind(running):
    """Every suite must have removed its server and data directory."""
    for future in running.values():
        future.exception()
    own = f"-{os.getpid()}-"
    left = [p.name for p in harness.TMP_ROOT.glob(harness.TMP_PREFIX + "*") if own in p.name and "template" not in p.name]
    assert left == []


def test_reference_search_matches_a_hand_checked_case():
    """The ground truth itself: cosine distance, order, ties, skipped rows."""
    import datagen

    index = datagen.ReferenceIndex(2)
    for name, vector in (("east", [1, 0]), ("north", [0, 2]), ("west", [-3, 0]), ("northeast", [1, 1])):
        index.add(name, datagen.array("f", vector))
    top = index.top(datagen.array("f", [2, 0]), 4)
    assert [name for _, name in top] == ["east", "northeast", "north", "west"]
    assert [round(distance, 6) for distance, _ in top] == [0.0, round(1 - 2**-0.5, 6), 1.0, 2.0]
    assert index.top(datagen.array("f", [2, 0]), 1, {"east"})[0][1] == "northeast"
    assert datagen.recall_at(top[:2], top[:2], 2) == 1.0
    assert datagen.recall_at([(2.0, "west"), top[0]], top[:2], 2) == 0.5


def test_percentiles_are_observed_values():
    values = list(range(1, 101))
    assert [harness.percentile(values, p) for p in (0.5, 0.95, 0.99, 1.0)] == [50, 95, 99, 100]
    assert harness.percentile([7], 0.99) == 7
