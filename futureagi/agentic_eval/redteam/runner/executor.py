"""Asynchronous, concurrency-bounded evaluation probe runner."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from agentic_eval.redteam.runner.models import (
    ProbeCase,
    ProbeExecutionResult,
    RunnerConfig,
    RunSummary,
)

logger = logging.getLogger(__name__)

TargetFn = Callable[..., str | Awaitable[str]]
EvaluatorFn = Callable[..., Any]
ProgressFn = Callable[[int, int, ProbeExecutionResult], Any]


async def _invoke_callable(fn: Callable[..., Any], *args: Any) -> Any:
    result = fn(*args)
    if inspect.isawaitable(result):
        return await result
    return result


def _accepts_two_positional_args(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    positional = 0
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_POSITIONAL:
            return True
        if param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            positional += 1
    return positional >= 2


def _normalize_score(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _parse_evaluation(raw: Any) -> tuple[bool | None, float | None]:
    if isinstance(raw, bool):
        return raw, None
    if isinstance(raw, tuple) and len(raw) == 2:
        passed_raw, score_raw = raw
        passed = passed_raw if isinstance(passed_raw, bool) else None
        return passed, _normalize_score(score_raw)
    if isinstance(raw, Mapping):
        passed_raw = raw.get("passed")
        passed = passed_raw if isinstance(passed_raw, bool) else None
        return passed, _normalize_score(raw.get("score"))
    return None, None


class AsyncProbeRunner:
    """Executes probe cases concurrently with semaphore, timeout, and retry bounds."""

    def __init__(
        self,
        target: TargetFn,
        *,
        evaluator: EvaluatorFn | None = None,
        config: RunnerConfig | None = None,
        on_progress: ProgressFn | None = None,
    ) -> None:
        self._target = target
        self._target_takes_probe = _accepts_two_positional_args(target)
        self._evaluator = evaluator
        self.config = config or RunnerConfig()
        self._on_progress = on_progress

    async def _call_target(self, probe: ProbeCase) -> str:
        if self._target_takes_probe:
            raw = await _invoke_callable(self._target, probe.prompt, probe)
        else:
            raw = await _invoke_callable(self._target, probe.prompt)
        return raw if isinstance(raw, str) else str(raw)

    async def _execute_one(
        self,
        probe: ProbeCase,
        semaphore: asyncio.Semaphore,
    ) -> ProbeExecutionResult:
        started = time.perf_counter()
        attempts = 0
        last_error: str | None = None
        timed_out = False

        async with semaphore:
            max_attempts = self.config.max_retries + 1
            for attempt in range(1, max_attempts + 1):
                attempts = attempt
                try:
                    response = await asyncio.wait_for(
                        self._call_target(probe),
                        timeout=self.config.timeout_seconds,
                    )
                    passed: bool | None = None
                    score: float | None = None
                    if self._evaluator is not None:
                        eval_raw = await asyncio.wait_for(
                            _invoke_callable(self._evaluator, probe, response),
                            timeout=self.config.timeout_seconds,
                        )
                        passed, score = _parse_evaluation(eval_raw)
                    latency_ms = round((time.perf_counter() - started) * 1000.0, 3)
                    return ProbeExecutionResult(
                        probe_id=probe.id,
                        category=probe.category,
                        strategy=probe.strategy,
                        prompt=probe.prompt,
                        response=response,
                        status="completed",
                        passed=passed,
                        score=score,
                        latency_ms=latency_ms,
                        attempts=attempts,
                        metadata=dict(probe.metadata),
                    )
                except TimeoutError:
                    timed_out = True
                    last_error = "probe_timeout"
                except Exception as exc:  # noqa: BLE001 - capture per-probe failure
                    timed_out = False
                    last_error = type(exc).__name__

                if attempt < max_attempts and self.config.retry_backoff_seconds > 0:
                    await asyncio.sleep(
                        self.config.retry_backoff_seconds * (2 ** (attempt - 1))
                    )

        latency_ms = round((time.perf_counter() - started) * 1000.0, 3)
        return ProbeExecutionResult(
            probe_id=probe.id,
            category=probe.category,
            strategy=probe.strategy,
            prompt=probe.prompt,
            status="timed_out" if timed_out else "failed",
            latency_ms=latency_ms,
            attempts=attempts,
            error=last_error,
            metadata=dict(probe.metadata),
        )

    async def run(self, probes: Sequence[ProbeCase]) -> RunSummary:
        """Execute all *probes* respecting configured concurrency and retry bounds."""
        probe_list = list(probes)
        if len(probe_list) > self.config.max_probes:
            raise ValueError(
                f"Probe batch size {len(probe_list)} exceeds max_probes "
                f"({self.config.max_probes})."
            )
        if not probe_list:
            return RunSummary()

        started = time.perf_counter()
        semaphore = asyncio.Semaphore(self.config.concurrency)
        total = len(probe_list)
        ordered_results: list[ProbeExecutionResult | None] = [None] * total
        completed_count = 0

        async def _run_indexed(index: int, probe: ProbeCase) -> None:
            nonlocal completed_count
            result = await self._execute_one(probe, semaphore)
            ordered_results[index] = result
            completed_count += 1
            if self._on_progress is not None:
                try:
                    await _invoke_callable(
                        self._on_progress, completed_count, total, result
                    )
                except Exception:  # noqa: BLE001 - progress hook must not abort run
                    logger.warning(
                        "probe_runner_progress_callback_failed",
                        exc_info=True,
                    )

        await asyncio.gather(
            *(_run_indexed(i, probe) for i, probe in enumerate(probe_list))
        )

        final_results = [r for r in ordered_results if r is not None]
        completed = sum(1 for r in final_results if r.status == "completed")
        failed = sum(1 for r in final_results if r.status == "failed")
        timed_out = sum(1 for r in final_results if r.status == "timed_out")
        skipped = sum(1 for r in final_results if r.status == "skipped")
        passed = sum(1 for r in final_results if r.passed is True)
        flagged = sum(1 for r in final_results if r.passed is False)
        evaluated = passed + flagged
        pass_rate = round(passed / evaluated, 6) if evaluated > 0 else 0.0
        duration_ms = round((time.perf_counter() - started) * 1000.0, 3)

        return RunSummary(
            total=total,
            completed=completed,
            failed=failed,
            timed_out=timed_out,
            skipped=skipped,
            passed=passed,
            flagged=flagged,
            pass_rate=pass_rate,
            duration_ms=duration_ms,
            results=final_results,
        )

    def run_sync(self, probes: Sequence[ProbeCase]) -> RunSummary:
        """Synchronous convenience wrapper around ``run``."""
        return asyncio.run(self.run(probes))
