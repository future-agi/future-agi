"""A run's verdict, as every run and summary payload reports it."""

from __future__ import annotations

from typing import Literal

OutcomeStatus = Literal["running", "cancelled", "passed", "failed", "no_score"]
OUTCOME_STATUSES: tuple[OutcomeStatus, ...] = (
    "running",
    "cancelled",
    "passed",
    "failed",
    "no_score",
)

# A scenario's result over all of its trials (``run_reliability_v3.scenario_result``).
ScenarioResult = Literal["passed", "flaky", "failed", "running", "not_scored"]
SCENARIO_RESULTS: tuple[ScenarioResult, ...] = (
    "passed",
    "flaky",
    "failed",
    "running",
    "not_scored",
)
