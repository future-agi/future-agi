"""What one v2 run says about itself: ``AgentLoop.run_info``, one event, counters.

Names, counts, codes and IDs. Never text of a question, a tool result or a reply.
``info`` is filled while the run goes on, so that a stopped run is recorded too.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import structlog

from ee.agent_runtime.contracts import EngineChoice, Surface

logger = structlog.get_logger(__name__)

RUNS_METRIC = "agent_runtime.runs"
TAKEOVERS_METRIC = "agent_runtime.takeovers"
BREACHES_METRIC = "agent_runtime.breaches"
_METER_NAME = "futureagi.agent_runtime"
_DESCRIPTIONS = {
    RUNS_METRIC: "Agent runs on the v2 host, by engine and outcome.",
    TAKEOVERS_METRIC: "Runs the Python loop finished because the engine was lost.",
    BREACHES_METRIC: "Runs in which the engine asked for a step out of order.",
}

_lock = threading.Lock()
_counters: dict[str, Any] = {}
_provider_id: int | None = None


def _count(name: str, labels: dict[str, str]) -> None:
    """Add one, without ever raising: telemetry must not break a run."""
    global _provider_id  # noqa: PLW0603 - the counters belong to one metrics provider
    try:
        from opentelemetry import metrics

        provider = id(metrics.get_meter_provider())
        with _lock:
            if provider != _provider_id:
                _counters.clear()
                _provider_id = provider
            if name not in _counters:
                _counters[name] = metrics.get_meter(_METER_NAME).create_counter(
                    name=name, unit="1", description=_DESCRIPTIONS[name]
                )
            counter = _counters[name]
        counter.add(1, labels)
    except Exception:  # noqa: BLE001
        return


class RunRecord:
    def __init__(self, choice: EngineChoice, *, surface: Surface, organization_id: Any):
        self._started = time.monotonic()
        self._organization_id = str(organization_id) if organization_id else None
        self._closed = False
        self.info: dict[str, Any] = {
            "surface": surface,
            "engine": choice.name,
            "engine_version": None,
            "profile": choice.profile,
            "reason": choice.reason,
            "takeover": None,
            # Why the final answer was asked for: a reason of ``policy``,
            # ``turn_limit``, or a judge's ``empty_reply``. None when the model
            # finished by itself.
            "finish": None,
            "model_calls": 0,
            "steps": 0,
            "trimmed_results": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cost": 0.0,
            "seconds": 0.0,
            "engine_wait_seconds": 0.0,
            "outcome": "running",
            "error": None,
        }

    def add_driver(self, record: dict[str, Any]) -> None:
        """The record that ``drive_with_takeover`` fills."""
        self.info["engine_version"] = record.get("version")
        self.info["takeover"] = record.get("takeover")
        self.info["engine_wait_seconds"] = round(
            float(record.get("engine_wait_seconds") or 0.0), 3
        )

    def close(self, outcome: str, error: str | None = None) -> None:
        """The one event of the run, on success, on failure and on Stop."""
        if self._closed:
            return
        self._closed = True
        info = self.info
        info["outcome"] = outcome
        info["error"] = error
        info["seconds"] = round(time.monotonic() - self._started, 3)
        event = {key: value for key, value in info.items() if key != "memory"}
        if memory := info.get("memory"):
            event["memories_used"] = len(memory["used"])
            event["memories_ranked_by"] = memory["ranked_by"]
        logger.info(
            "agent_run_finished", organization_id=self._organization_id, **event
        )

        labels = {"surface": info["surface"], "engine": info["engine"]}
        _count(RUNS_METRIC, {**labels, "outcome": outcome})
        if takeover := info["takeover"]:
            code = str(takeover.get("code") or "unknown")
            _count(TAKEOVERS_METRIC, {**labels, "code": code})
            if code == "breach":
                _count(BREACHES_METRIC, labels)
