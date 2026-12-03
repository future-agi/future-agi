"""Byte-identical loader for pinned upstream reference trajectory JSON fixtures.

The 8 revision-keyed JSON files in this package are synced directly with
``fi.alk.bench.reference_trajectories`` so ``fixture_digest``, ``TAU2_NL_JUDGE_PROMPT``,
and ``TAU2_NL_JUDGE_PROMPT_DIGEST`` are byte-identical across ALK and Platform.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_FIXTURES_DIR = Path(__file__).resolve().parent

# Exact canonical NL assertion rubric judge system prompt from upstream
# sierra-research/tau2-bench (src/tau2/evaluator/evaluator_nl_assertions.py),
# byte-identical to fi.alk.bench.public_benchmarks.TAU2_NL_JUDGE_PROMPT.
TAU2_NL_JUDGE_PROMPT = (
    "\n"
    "        TASK\n"
    "        - You will be given a list of expected outcomes and a conversation "
    "that was collected during a test case run.\n"
    "        - The conversation is between an agent and a customer.\n"
    "        - Your job is to evaluate whether the agent satisfies each of "
    "the expected outcomes.\n"
    "        - Grade each expected outcome individually.\n"
    "\n"
    "        FORMAT\n"
    "        - Your response should be a JSON object with the following fields:\n"
    "        - `reasoning`: a short explanation for your classification\n"
    "        - `metExpectation`: `true` if the agent satisfies the expected "
    "outcomes, `false` otherwise\n"
    "        - `expectedOutcome`: repeat the expectation from the input that "
    "you are grading\n"
    "        \n"
    "        Example response structure:\n"
    "        {\n"
    '            "results": [\n'
    "                {\n"
    '                    "expectedOutcome": "<one of the expected outcomes from the input>",\n'
    '                    "reasoning": "<reasoning trace>",\n'
    '                    "metExpectation": <false or true>,\n'
    "                }\n"
    "            ]\n"
    "        }\n"
    "        "
)

TAU2_NL_JUDGE_PROMPT_DIGEST = (
    "sha256:" + hashlib.sha256(TAU2_NL_JUDGE_PROMPT.encode("utf-8")).hexdigest()
)

TAU2_JUDGE_MODEL_ID = "gpt-4.1-2025-04-14"

TERMINAL_BENCH_REFERENCE_TASKS: tuple[str, ...] = (
    "git-bisect-fix",
    "nginx-tls-config",
    "openssl-cert-chain",
    "cron-log-rotate",
    "tar-symlink-audit",
    "awk-csv-pivot",
    "sed-ini-patch",
    "make-parallel-race",
    "cmake-rpath-fix",
    "systemd-unit-lint",
    "sqlite-recover",
    "jq-ndjson-merge",
    "python-venv-pin",
    "bash-trap-cleanup",
    "build-tcc",
    "grep-utf8-bom",
    "patch-fuzz-apply",
    "diff-stat-report",
    "find-mtime-prune",
    "xargs-null-safe",
)


_REVISION_FIXTURE_ALIASES: dict[tuple[str, str], str] = {
    ("tau-bench-retail", "59a200c"): "14bf0ef",
    ("tau-bench-airline", "59a200c"): "14bf0ef",
    ("tau2-bench", "c339866"): "v0.2.0",
}


def load_reference_trajectories(
    benchmark_id: str, upstream_revision: str
) -> tuple[tuple[dict[str, Any], ...], str]:
    """Load pinned reference trajectories for ``(benchmark_id, upstream_revision)`` and SHA-256 digest."""
    fixture_path = _FIXTURES_DIR / f"{benchmark_id}__{upstream_revision}.json"
    aliased_rev: str | None = None
    if not fixture_path.is_file():
        aliased_rev = _REVISION_FIXTURE_ALIASES.get((benchmark_id, upstream_revision))
        if aliased_rev is not None:
            fixture_path = _FIXTURES_DIR / f"{benchmark_id}__{aliased_rev}.json"
    if not fixture_path.is_file():
        raise KeyError(
            f"No pinned reference trajectory fixture for {benchmark_id}@{upstream_revision}"
        )
    raw_bytes = fixture_path.read_bytes()
    payload = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError(f"Fixture {fixture_path.name} must be a JSON object")
    if payload.get("benchmark_id") != benchmark_id:
        raise ValueError(
            f"Fixture {fixture_path.name} benchmark_id {payload.get('benchmark_id')!r} "
            f"does not match {benchmark_id!r}"
        )
    expected_revs = {upstream_revision}
    if aliased_rev is not None:
        expected_revs.add(aliased_rev)
    if payload.get("upstream_revision") not in expected_revs:
        raise ValueError(
            f"Fixture {fixture_path.name} upstream_revision "
            f"{payload.get('upstream_revision')!r} does not match {upstream_revision!r}"
        )
    trajectories = payload.get("trajectories")
    if not isinstance(trajectories, list) or not trajectories:
        raise ValueError(f"Fixture {fixture_path.name} contains no trajectories")
    fixture_digest = "sha256:" + hashlib.sha256(raw_bytes).hexdigest()
    return tuple(dict(row) for row in trajectories), fixture_digest
