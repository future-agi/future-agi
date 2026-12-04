"""Public benchmarks as locked, immutable environment releases with their own graders.

Platform acts as a thin control plane: parity verification, release sealing, and
world-backed trial grading execute inside isolated E2B sandboxes via ALK
(``fi.alk.bench.hosted_benchmark_entrypoint`` and ``hosted_entrypoint``).

Locked benchmark releases reuse ``HarnessEnvironmentRelease``, ``HarnessSuiteRelease``,
``HostedHarnessJob``, ``HarnessEnvironmentVersion``, ``HarnessSuiteVersion``, and
``HarnessLockedVersion`` — never a parallel release table.
"""

from __future__ import annotations

import math
import secrets
import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal

import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    BenchmarkAccessStatus,
    BenchmarkImportStatus,
    BenchmarkTaskSelectionMode,
    CallExecution,
    HarnessBenchmarkImport,
    HarnessEnvironmentRelease,
    HarnessLockedVersion,
    HarnessLockedVersionMember,
    HarnessPrivateBenchmarkListing,
    HarnessSuiteRelease,
    HarnessTaskSplit,
    HostedHarnessJob,
    HostedHarnessScenario,
    TaskSplit,
)
from simulate.models.hosted_harness import SEED_BITS
from simulate.selectors.agent_environments import in_scope
from simulate.services.alk_simulate_ingestion import (
    ALKSimulateIngestionError,
    provision_alk_sim_run_test,
)
from simulate.services.harness_releases import (
    HOSTED_AGENT,
    hosted_agent_binding,
    owned_by_organization,
)
from simulate.services.harness_versioning.release_versions import land_release_pair
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
)
from simulate.services.public_benchmark_fixtures import (
    TAU2_JUDGE_MODEL_ID,
    TAU2_NL_JUDGE_PROMPT_DIGEST,
    TERMINAL_BENCH_REFERENCE_TASKS,
)
from simulate.services.public_benchmark_runtime import (
    BENCHMARK_GRADER_PROOF_ENGINE as BENCHMARK_GRADER_PROOF_ENGINE,
)
from simulate.services.public_benchmark_runtime import (
    DB_HASH_ALGO_CANONICAL_JSON as DB_HASH_ALGO_CANONICAL_JSON,
)
from simulate.services.public_benchmark_runtime import (
    FIX_ACTION_MATCH_UPSTREAM as FIX_ACTION_MATCH_UPSTREAM,
)
from simulate.services.public_benchmark_runtime import (
    FIX_ACTION_RAISE_LIMIT as FIX_ACTION_RAISE_LIMIT,
)
from simulate.services.public_benchmark_runtime import (
    REFERENCE_AGENT_NAME as REFERENCE_AGENT_NAME,
)
from simulate.services.public_benchmark_runtime import (
    SOURCE_MODE_BUNDLED_FIXTURES,
    SUPPORTED_PARITY_FIX_ACTIONS,
    VALID_VERIFICATION_MODES,
    benchmark_job_payload,
    grade_benchmark_trial_impl,
    safe_task_slug,
)
from simulate.services.public_benchmark_runtime import (
    SOURCE_MODE_BUNDLED_SUITE as SOURCE_MODE_BUNDLED_SUITE,
)
from simulate.services.public_benchmark_runtime import (
    SOURCE_MODE_PINNED_ARCHIVE as SOURCE_MODE_PINNED_ARCHIVE,
)
from simulate.services.public_benchmark_runtime import (
    SOURCE_MODE_UPSTREAM_CHECKOUT as SOURCE_MODE_UPSTREAM_CHECKOUT,
)
from simulate.services.public_benchmark_runtime import (
    VERIFICATION_MODE_BUNDLED_SUITE as VERIFICATION_MODE_BUNDLED_SUITE,
)
from simulate.services.public_benchmark_runtime import (
    VERIFICATION_MODE_LIVE_WORLD_REPLAY as VERIFICATION_MODE_LIVE_WORLD_REPLAY,
)
from simulate.services.public_benchmark_runtime import (
    VERIFICATION_MODE_PINNED_REPLAY as VERIFICATION_MODE_PINNED_REPLAY,
)
from simulate.services.public_benchmark_runtime import (
    WORLD_RUNTIME_CONTAINER_SHELL as WORLD_RUNTIME_CONTAINER_SHELL,
)
from simulate.services.public_benchmark_runtime import (
    WORLD_RUNTIME_FUNCTION_CALLING as WORLD_RUNTIME_FUNCTION_CALLING,
)
from simulate.services.public_benchmark_runtime import (
    WORLD_RUNTIME_SWE_REPO_PATCH as WORLD_RUNTIME_SWE_REPO_PATCH,
)
from simulate.services.public_benchmark_runtime import (
    WORLD_RUNTIME_TAU2_BENCH as WORLD_RUNTIME_TAU2_BENCH,
)
from simulate.services.public_benchmark_runtime import (
    WORLD_RUNTIME_TAU_BENCH as WORLD_RUNTIME_TAU_BENCH,
)
from simulate.services.public_benchmark_runtime import (
    WORLD_RUNTIME_VERIFIABLE_REASONING as WORLD_RUNTIME_VERIFIABLE_REASONING,
)

logger = structlog.get_logger(__name__)

TEST_ONLY_RL_MESSAGE = "Scores agents, never trains them."
RL_TRAIN_SPLIT_MESSAGE = (
    "RL training allowed on train split only; test split remains held out."
)

_DETERMINISTIC_NOTE = "Grader is fully deterministic with exact parity across runs."
_TAU2_DETERMINISM_NOTE = (
    "Database state hash, required tool actions, and communication assertions are "
    "deterministic with exact parity. Natural-language rubric assertions use a "
    "pinned LLM judge configuration (exact judge_model_id, temperature=0.0, seed, "
    "judge_prompt_digest, and repeats) and do not claim bit-identical determinism."
)
_TAU2_BASE_PINNING: dict[str, Any] = {
    "component": "nl_assertions",
    "judge_model_id": TAU2_JUDGE_MODEL_ID,
    "judge_model_pin": TAU2_JUDGE_MODEL_ID,
    "temperature": 0.0,
    "seed": 42,
    "judge_prompt_digest": TAU2_NL_JUDGE_PROMPT_DIGEST,
    "repeats": 4,
}


@dataclass(frozen=True)
class BenchmarkRevision:
    revision: str
    label: str
    release_prefix: str
    released_at: str
    pinned_archive_url: str | None = None
    expected_sha256: str | None = None

    def as_dict(self) -> dict[str, str]:
        return {
            "revision": self.revision,
            "label": self.label,
            "release_prefix": self.release_prefix,
            "released_at": self.released_at,
        }


@dataclass(frozen=True)
class SubsetPreset:
    id: str
    label: str
    size: int
    splits: dict[str, int]

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "size": self.size,
            "count": self.size,
            "splits": dict(self.splits),
        }


@dataclass(frozen=True)
class BenchmarkSpec:
    id: str
    name: str
    family: str
    domain: str
    modality: str
    agent_type: str
    description: str
    upstream: str
    upstream_url: str
    license: str
    default_revision: str
    latest_revision: str
    available_revisions: tuple[BenchmarkRevision, ...]
    grader_kind: str
    grader_label: str
    metric_name: str
    default_repeats: int
    upstream_total_tasks: int
    task_unit_label: str
    default_splits: dict[str, int]
    test_only: bool
    rl_allowed: bool
    rl_message: str | None
    known_failure_task: str
    sample_tasks: tuple[str, ...]
    default_runtime_config: dict[str, Any]
    upstream_runtime_config: dict[str, Any]
    subset_presets: tuple[SubsetPreset, ...]
    access_status: str
    access_label: str
    access_note: str | None
    determinism: str = "deterministic"
    deterministic_checks: tuple[str, ...] = ()
    llm_judged_checks: tuple[str, ...] = ()
    non_deterministic_pinning: dict[str, Any] | None = None
    determinism_note: str = _DETERMINISTIC_NOTE
    category: str = "customer_service"
    runner_kind: str = "stateful_tool_world"
    world_runtime: str | None = None

    def revision_info(self, revision: str) -> BenchmarkRevision | None:
        for entry in self.available_revisions:
            if entry.revision == revision:
                return entry
        return None

    def pinning_for_repeats(self, repeats: int) -> dict[str, Any] | None:
        if self.non_deterministic_pinning is None:
            return None
        return {**self.non_deterministic_pinning, "repeats": int(repeats)}

    def determinism_metadata(self, *, repeats: int | None = None) -> dict[str, Any]:
        resolved_repeats = self.default_repeats if repeats is None else int(repeats)
        return {
            "determinism": self.determinism,
            "deterministic_checks": list(self.deterministic_checks),
            "llm_judged_checks": list(self.llm_judged_checks),
            "determinism_note": self.determinism_note,
            "non_deterministic_pinning": self.pinning_for_repeats(resolved_repeats),
        }

    def as_catalog_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "family": self.family,
            "domain": self.domain,
            "category": self.category,
            "runner_kind": self.runner_kind,
            "world_runtime": self.world_runtime,
            "modality": self.modality,
            "agent_type": self.agent_type,
            "description": self.description,
            "summary": self.description,
            "upstream": self.upstream,
            "upstream_url": self.upstream_url,
            "license": self.license,
            "default_revision": self.default_revision,
            "latest_revision": self.latest_revision,
            "available_revisions": [r.as_dict() for r in self.available_revisions],
            "grader_kind": self.grader_kind,
            "grader_label": self.grader_label,
            "metric_name": self.metric_name,
            "default_repeats": self.default_repeats,
            "upstream_total_tasks": self.upstream_total_tasks,
            "default_splits": dict(self.default_splits),
            "test_only": self.test_only,
            "rl_allowed": self.rl_allowed,
            "rl_message": self.rl_message,
            "access_status": self.access_status,
            "access_label": self.access_label,
            "access_note": self.access_note,
            "default_runtime_config": dict(self.default_runtime_config),
            "upstream_runtime_config": dict(self.upstream_runtime_config),
            "known_failure_task": self.known_failure_task,
            "sample_tasks": list(self.sample_tasks),
            "subset_presets": [preset.as_dict() for preset in self.subset_presets],
            **self.determinism_metadata(),
        }


_PUBLIC_BENCHMARK_SPECS: tuple[BenchmarkSpec, ...] = (
    BenchmarkSpec(
        id="tau-bench-retail",
        name="τ-bench · Retail",
        family="tau-bench",
        domain="retail",
        modality="tool",
        agent_type="tool_agent",
        description=(
            "Multi-turn retail customer service benchmark graded by deterministic "
            "final database-state hash equality."
        ),
        upstream="github.com/sierra-research/tau-bench",
        upstream_url="https://github.com/sierra-research/tau-bench",
        license="MIT",
        default_revision="59a200c",
        latest_revision="59a200c",
        available_revisions=(
            BenchmarkRevision(
                revision="59a200c",
                label="upstream (59a200c)",
                release_prefix="tau-59a200c-retail",
                released_at="2025-08-17",
            ),
            BenchmarkRevision(
                revision="14bf0ef",
                label="v1.0 (14bf0ef)",
                release_prefix="tau-1.0-retail",
                released_at="2025-02-10",
            ),
            BenchmarkRevision(
                revision="29c4a1d",
                label="v1.1 (29c4a1d)",
                release_prefix="tau-1.1-retail",
                released_at="2025-06-18",
            ),
        ),
        grader_kind="tau_bench_db_hash",
        grader_label="τ-bench DB-hash grader",
        metric_name="pass^k",
        default_repeats=4,
        upstream_total_tasks=115,
        task_unit_label="retail test tasks",
        default_splits={"train": 500, "test": 115},
        test_only=False,
        rl_allowed=True,
        rl_message=RL_TRAIN_SPLIT_MESSAGE,
        known_failure_task="retail-17",
        sample_tasks=(*(f"retail-{idx}" for idx in range(1, 20)), "retail-24"),
        default_runtime_config={"max_turns": 30, "timeout_seconds": 120},
        upstream_runtime_config={"max_turns": 30, "timeout_seconds": 120},
        subset_presets=(
            SubsetPreset(
                id="retail-40",
                label="40 retail tasks (30 train, 10 test)",
                size=40,
                splits={"train": 30, "test": 10},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=(
            "database_state_hash",
            "communication_outputs",
            "turn_limit",
        ),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="customer_service",
        runner_kind="stateful_tool_world",
        world_runtime=WORLD_RUNTIME_TAU_BENCH,
    ),
    BenchmarkSpec(
        id="tau-bench-airline",
        name="τ-bench · Airline",
        family="tau-bench",
        domain="airline",
        modality="tool",
        agent_type="tool_agent",
        description=(
            "Airline reservation and cancellation benchmark graded by deterministic "
            "final database-state hash equality under pass^k."
        ),
        upstream="github.com/sierra-research/tau-bench",
        upstream_url="https://github.com/sierra-research/tau-bench",
        license="MIT",
        default_revision="59a200c",
        latest_revision="59a200c",
        available_revisions=(
            BenchmarkRevision(
                revision="59a200c",
                label="upstream (59a200c)",
                release_prefix="tau-59a200c-airline",
                released_at="2025-08-17",
            ),
            BenchmarkRevision(
                revision="14bf0ef",
                label="v1.0 (14bf0ef)",
                release_prefix="tau-1.0-airline",
                released_at="2025-02-10",
            ),
            BenchmarkRevision(
                revision="29c4a1d",
                label="v1.1 (29c4a1d)",
                release_prefix="tau-1.1-airline",
                released_at="2025-06-18",
            ),
        ),
        grader_kind="tau_bench_db_hash",
        grader_label="τ-bench DB-hash grader",
        metric_name="pass^k",
        default_repeats=4,
        upstream_total_tasks=50,
        task_unit_label="airline test tasks",
        default_splits={"train": 0, "test": 50},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task="airline-9",
        sample_tasks=tuple(f"airline-{idx}" for idx in range(1, 21)),
        default_runtime_config={"max_turns": 30, "timeout_seconds": 120},
        upstream_runtime_config={"max_turns": 30, "timeout_seconds": 120},
        subset_presets=(
            SubsetPreset(
                id="airline-20",
                label="20 airline test tasks",
                size=20,
                splits={"train": 0, "test": 20},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=(
            "database_state_hash",
            "communication_outputs",
            "turn_limit",
        ),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="customer_service",
        runner_kind="stateful_tool_world",
        world_runtime=WORLD_RUNTIME_TAU_BENCH,
    ),
    BenchmarkSpec(
        id="tau2-bench",
        name="τ²-bench",
        family="tau2-bench",
        domain="telecom",
        modality="tool",
        agent_type="dual_control_agent",
        description=(
            "Dual-control conversational benchmark verifying final DB state, "
            "required tool actions, and pinned natural-language assertions."
        ),
        upstream="github.com/sierra-research/tau2-bench",
        upstream_url="https://github.com/sierra-research/tau2-bench",
        license="MIT",
        default_revision="c339866",
        latest_revision="c339866",
        available_revisions=(
            BenchmarkRevision(
                revision="c339866",
                label="upstream (c339866)",
                release_prefix="tau2-c339866",
                released_at="2025-08-17",
            ),
            BenchmarkRevision(
                revision="v0.2.0",
                label="v0.2.0 (legacy fixture)",
                release_prefix="tau2-v0-2-0",
                released_at="2025-06-01",
            ),
            BenchmarkRevision(
                revision="v0.2.1",
                label="v0.2.1 (legacy fixture)",
                release_prefix="tau2-v0-2-1",
                released_at="2025-09-15",
            ),
        ),
        grader_kind="tau2_dual_control",
        grader_label="τ²-bench dual-control grader",
        metric_name="pass^k",
        default_repeats=4,
        upstream_total_tasks=114,
        task_unit_label="dual-control tasks",
        default_splits={"train": 0, "test": 114},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task="telecom-19",
        sample_tasks=tuple(f"telecom-{idx}" for idx in range(1, 21)),
        default_runtime_config={"max_turns": 30, "timeout_seconds": 180},
        upstream_runtime_config={"max_turns": 30, "timeout_seconds": 180},
        subset_presets=(
            SubsetPreset(
                id="tau2-25",
                label="25 dual-control tasks",
                size=25,
                splits={"train": 0, "test": 25},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="pinned_nondeterministic",
        deterministic_checks=(
            "database_state_hash",
            "required_tool_actions",
            "communication_assertions",
        ),
        llm_judged_checks=("natural_language_assertions",),
        non_deterministic_pinning=dict(_TAU2_BASE_PINNING),
        determinism_note=_TAU2_DETERMINISM_NOTE,
        category="customer_service",
        runner_kind="stateful_tool_world",
        world_runtime=WORLD_RUNTIME_TAU2_BENCH,
    ),
    BenchmarkSpec(
        id="terminal-bench",
        name="Terminal-Bench",
        family="terminal-bench",
        domain="terminal",
        modality="coding",
        agent_type="coding_agent",
        description=(
            "Containerized command-line & systems engineering benchmark scored "
            "by held-out task verification tests."
        ),
        upstream="github.com/laude-institute/terminal-bench",
        upstream_url="https://github.com/laude-institute/terminal-bench",
        license="Apache-2.0",
        default_revision="v0.2.1",
        latest_revision="v0.3.0",
        available_revisions=(
            BenchmarkRevision(
                revision="v0.2.1",
                label="v0.2.1 (pinned default)",
                release_prefix="tbench-v0-2-1",
                released_at="2025-05-15",
            ),
            BenchmarkRevision(
                revision="v0.3.0",
                label="v0.3.0 (latest upstream)",
                release_prefix="tbench-v0-3-0",
                released_at="2025-10-01",
            ),
        ),
        grader_kind="terminal_bench_container_tests",
        grader_label="Terminal-Bench container test grader",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=80,
        task_unit_label="terminal tasks",
        default_splits={"train": 0, "test": 80},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task="build-tcc",
        sample_tasks=TERMINAL_BENCH_REFERENCE_TASKS,
        default_runtime_config={"timeout_seconds": 180, "sandbox": "subprocess"},
        upstream_runtime_config={"timeout_seconds": 360, "sandbox": "subprocess"},
        subset_presets=(
            SubsetPreset(
                id="terminal-20",
                label="20 terminal tasks",
                size=20,
                splits={"train": 0, "test": 20},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=("container_test_suite", "timeout_enforcement"),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="terminal_cli",
        runner_kind="legacy_fixture",
        world_runtime=None,
    ),
    BenchmarkSpec(
        id="tau2-bench-retail",
        name="τ²-bench · Retail",
        family="tau2-bench",
        domain="retail",
        modality="tool",
        agent_type="dual_control_agent",
        description=(
            "Dual-control retail customer service benchmark verifying final DB state, "
            "required tool actions, and pinned natural-language assertions."
        ),
        upstream="github.com/sierra-research/tau2-bench",
        upstream_url="https://github.com/sierra-research/tau2-bench",
        license="MIT",
        default_revision="c339866",
        latest_revision="c339866",
        available_revisions=(
            BenchmarkRevision(
                revision="c339866",
                label="upstream (c339866)",
                release_prefix="tau2-c339866-retail",
                released_at="2025-08-17",
            ),
        ),
        grader_kind="tau2_dual_control",
        grader_label="τ²-bench dual-control grader",
        metric_name="pass^k",
        default_repeats=4,
        upstream_total_tasks=114,
        task_unit_label="retail dual-control tasks",
        default_splits={"train": 74, "test": 40},
        test_only=False,
        rl_allowed=True,
        rl_message=RL_TRAIN_SPLIT_MESSAGE,
        known_failure_task="tau2-retail-kf",
        sample_tasks=(
            "tau2-retail-1",
            "tau2-retail-2",
            "tau2-retail-3",
            "tau2-retail-4",
            "tau2-retail-5",
            "tau2-retail-kf",
        ),
        default_runtime_config={"max_turns": 30, "timeout_seconds": 180},
        upstream_runtime_config={"max_turns": 30, "timeout_seconds": 180},
        subset_presets=(
            SubsetPreset(
                id="tau2-retail-20",
                label="20 retail dual-control tasks (10 train, 10 test)",
                size=20,
                splits={"train": 10, "test": 10},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="pinned_nondeterministic",
        deterministic_checks=(
            "database_state_hash",
            "required_tool_actions",
            "communication_assertions",
        ),
        llm_judged_checks=("natural_language_assertions",),
        non_deterministic_pinning=dict(_TAU2_BASE_PINNING),
        determinism_note=_TAU2_DETERMINISM_NOTE,
        category="customer_service",
        runner_kind="stateful_tool_world",
        world_runtime=WORLD_RUNTIME_TAU2_BENCH,
    ),
    BenchmarkSpec(
        id="tau2-bench-airline",
        name="τ²-bench · Airline",
        family="tau2-bench",
        domain="airline",
        modality="tool",
        agent_type="dual_control_agent",
        description=(
            "Dual-control airline customer service benchmark verifying final DB state, "
            "required tool actions, and pinned natural-language assertions."
        ),
        upstream="github.com/sierra-research/tau2-bench",
        upstream_url="https://github.com/sierra-research/tau2-bench",
        license="MIT",
        default_revision="c339866",
        latest_revision="c339866",
        available_revisions=(
            BenchmarkRevision(
                revision="c339866",
                label="upstream (c339866)",
                release_prefix="tau2-c339866-airline",
                released_at="2025-08-17",
            ),
        ),
        grader_kind="tau2_dual_control",
        grader_label="τ²-bench dual-control grader",
        metric_name="pass^k",
        default_repeats=4,
        upstream_total_tasks=50,
        task_unit_label="airline dual-control tasks",
        default_splits={"train": 30, "test": 20},
        test_only=False,
        rl_allowed=True,
        rl_message=RL_TRAIN_SPLIT_MESSAGE,
        known_failure_task="tau2-airline-kf",
        sample_tasks=(
            "tau2-airline-1",
            "tau2-airline-2",
            "tau2-airline-3",
            "tau2-airline-4",
            "tau2-airline-5",
            "tau2-airline-kf",
        ),
        default_runtime_config={"max_turns": 30, "timeout_seconds": 180},
        upstream_runtime_config={"max_turns": 30, "timeout_seconds": 180},
        subset_presets=(
            SubsetPreset(
                id="tau2-airline-20",
                label="20 airline dual-control tasks (10 train, 10 test)",
                size=20,
                splits={"train": 10, "test": 10},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="pinned_nondeterministic",
        deterministic_checks=(
            "database_state_hash",
            "required_tool_actions",
            "communication_assertions",
        ),
        llm_judged_checks=("natural_language_assertions",),
        non_deterministic_pinning=dict(_TAU2_BASE_PINNING),
        determinism_note=_TAU2_DETERMINISM_NOTE,
        category="customer_service",
        runner_kind="stateful_tool_world",
        world_runtime=WORLD_RUNTIME_TAU2_BENCH,
    ),
    BenchmarkSpec(
        id="tau2-bench-banking-knowledge",
        name="τ²-bench · Banking Knowledge",
        family="tau2-bench",
        domain="banking_knowledge",
        modality="tool",
        agent_type="dual_control_agent",
        description=(
            "Banking policy & knowledge-retrieval dual-control benchmark where all "
            "97 tasks are graded deterministically via DB state and action criteria."
        ),
        upstream="github.com/sierra-research/tau2-bench",
        upstream_url="https://github.com/sierra-research/tau2-bench",
        license="MIT",
        default_revision="c339866",
        latest_revision="c339866",
        available_revisions=(
            BenchmarkRevision(
                revision="c339866",
                label="upstream (c339866)",
                release_prefix="tau2-c339866-banking",
                released_at="2025-08-17",
            ),
        ),
        grader_kind="tau2_dual_control",
        grader_label="τ²-bench dual-control grader",
        metric_name="pass^k",
        default_repeats=4,
        upstream_total_tasks=97,
        task_unit_label="banking knowledge tasks",
        default_splits={"train": 0, "test": 97},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task="tau2-banking-kf",
        sample_tasks=(
            "tau2-banking-1",
            "tau2-banking-2",
            "tau2-banking-3",
            "tau2-banking-4",
            "tau2-banking-5",
            "tau2-banking-kf",
        ),
        default_runtime_config={"max_turns": 30, "timeout_seconds": 180},
        upstream_runtime_config={"max_turns": 30, "timeout_seconds": 180},
        subset_presets=(
            SubsetPreset(
                id="tau2-banking-25",
                label="25 banking knowledge tasks",
                size=25,
                splits={"train": 0, "test": 25},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=(
            "database_state_hash",
            "required_tool_actions",
            "communication_assertions",
        ),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="customer_service",
        runner_kind="stateful_tool_world",
        world_runtime=WORLD_RUNTIME_TAU2_BENCH,
    ),
    BenchmarkSpec(
        id="bfcl-v3-simple",
        name="BFCL v3 · Simple",
        family="bfcl-v3",
        domain="simple",
        modality="tool",
        agent_type="tool_agent",
        description=(
            "Berkeley Function Calling Leaderboard v3 single-function invocation "
            "benchmark graded deterministically via AST schema matching."
        ),
        upstream="github.com/ShishirPatil/gorilla",
        upstream_url="https://github.com/ShishirPatil/gorilla",
        license="Apache-2.0",
        default_revision="bfcl-v3.0",
        latest_revision="bfcl-v3.0",
        available_revisions=(
            BenchmarkRevision(
                revision="bfcl-v3.0",
                label="v3.0 (bfcl-v3.0)",
                release_prefix="bfcl-v3-simple",
                released_at="2025-05-01",
            ),
        ),
        grader_kind="bfcl_ast",
        grader_label="BFCL AST grader",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=400,
        task_unit_label="simple function-calling tasks",
        default_splits={"train": 0, "test": 400},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task="bfcl-simple-kf",
        sample_tasks=(
            "bfcl-simple-1",
            "bfcl-simple-2",
            "bfcl-simple-3",
            "bfcl-simple-4",
            "bfcl-simple-5",
            "bfcl-simple-kf",
        ),
        default_runtime_config={"max_turns": 4, "timeout_seconds": 60},
        upstream_runtime_config={"max_turns": 4, "timeout_seconds": 60},
        subset_presets=(
            SubsetPreset(
                id="bfcl-simple-50",
                label="50 simple function-calling tasks",
                size=50,
                splits={"train": 0, "test": 50},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=(
            "function_name_match",
            "ast_argument_match",
            "schema_type_validation",
        ),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="function_calling",
        runner_kind="function_calling",
        world_runtime=WORLD_RUNTIME_FUNCTION_CALLING,
    ),
    BenchmarkSpec(
        id="bfcl-v3-multiple",
        name="BFCL v3 · Multiple",
        family="bfcl-v3",
        domain="multiple",
        modality="tool",
        agent_type="tool_agent",
        description=(
            "Berkeley Function Calling Leaderboard v3 multi-candidate tool selection "
            "benchmark graded deterministically via AST argument matching."
        ),
        upstream="github.com/ShishirPatil/gorilla",
        upstream_url="https://github.com/ShishirPatil/gorilla",
        license="Apache-2.0",
        default_revision="bfcl-v3.0",
        latest_revision="bfcl-v3.0",
        available_revisions=(
            BenchmarkRevision(
                revision="bfcl-v3.0",
                label="v3.0 (bfcl-v3.0)",
                release_prefix="bfcl-v3-multiple",
                released_at="2025-05-01",
            ),
        ),
        grader_kind="bfcl_ast",
        grader_label="BFCL AST grader",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=200,
        task_unit_label="multiple-choice function-calling tasks",
        default_splits={"train": 0, "test": 200},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task="bfcl-multiple-kf",
        sample_tasks=(
            "bfcl-multiple-1",
            "bfcl-multiple-2",
            "bfcl-multiple-3",
            "bfcl-multiple-4",
            "bfcl-multiple-5",
            "bfcl-multiple-kf",
        ),
        default_runtime_config={"max_turns": 4, "timeout_seconds": 60},
        upstream_runtime_config={"max_turns": 4, "timeout_seconds": 60},
        subset_presets=(
            SubsetPreset(
                id="bfcl-multiple-40",
                label="40 multiple function-calling tasks",
                size=40,
                splits={"train": 0, "test": 40},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=(
            "function_selection_match",
            "ast_argument_match",
            "schema_type_validation",
        ),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="function_calling",
        runner_kind="function_calling",
        world_runtime=WORLD_RUNTIME_FUNCTION_CALLING,
    ),
    BenchmarkSpec(
        id="bfcl-v3-parallel",
        name="BFCL v3 · Parallel",
        family="bfcl-v3",
        domain="parallel",
        modality="tool",
        agent_type="tool_agent",
        description=(
            "Berkeley Function Calling Leaderboard v3 parallel multi-call benchmark "
            "graded deterministically via order-invariant AST matching."
        ),
        upstream="github.com/ShishirPatil/gorilla",
        upstream_url="https://github.com/ShishirPatil/gorilla",
        license="Apache-2.0",
        default_revision="bfcl-v3.0",
        latest_revision="bfcl-v3.0",
        available_revisions=(
            BenchmarkRevision(
                revision="bfcl-v3.0",
                label="v3.0 (bfcl-v3.0)",
                release_prefix="bfcl-v3-parallel",
                released_at="2025-05-01",
            ),
        ),
        grader_kind="bfcl_ast",
        grader_label="BFCL AST grader",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=400,
        task_unit_label="parallel function-calling tasks",
        default_splits={"train": 0, "test": 400},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task="bfcl-parallel-kf",
        sample_tasks=(
            "bfcl-parallel-1",
            "bfcl-parallel-2",
            "bfcl-parallel-3",
            "bfcl-parallel-4",
            "bfcl-parallel-5",
            "bfcl-parallel-kf",
        ),
        default_runtime_config={"max_turns": 8, "timeout_seconds": 60},
        upstream_runtime_config={"max_turns": 8, "timeout_seconds": 60},
        subset_presets=(
            SubsetPreset(
                id="bfcl-parallel-50",
                label="50 parallel function-calling tasks",
                size=50,
                splits={"train": 0, "test": 50},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=(
            "parallel_call_set_match",
            "ast_argument_match",
            "schema_type_validation",
        ),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="function_calling",
        runner_kind="function_calling",
        world_runtime=WORLD_RUNTIME_FUNCTION_CALLING,
    ),
    BenchmarkSpec(
        id="bfcl-v3-multi-turn",
        name="BFCL v3 · Multi-Turn",
        family="bfcl-v3",
        domain="multi_turn",
        modality="tool",
        agent_type="tool_agent",
        description=(
            "Berkeley Function Calling Leaderboard v3 stateful multi-turn tool "
            "execution benchmark graded by final environment state equivalence."
        ),
        upstream="github.com/ShishirPatil/gorilla",
        upstream_url="https://github.com/ShishirPatil/gorilla",
        license="Apache-2.0",
        default_revision="bfcl-v3.0",
        latest_revision="bfcl-v3.0",
        available_revisions=(
            BenchmarkRevision(
                revision="bfcl-v3.0",
                label="v3.0 (bfcl-v3.0)",
                release_prefix="bfcl-v3-mt",
                released_at="2025-05-01",
            ),
        ),
        grader_kind="bfcl_multi_turn_state",
        grader_label="BFCL multi-turn state grader",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=200,
        task_unit_label="multi-turn tool state tasks",
        default_splits={"train": 0, "test": 200},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task="bfcl-mt-kf",
        sample_tasks=(
            "bfcl-mt-1",
            "bfcl-mt-2",
            "bfcl-mt-3",
            "bfcl-mt-4",
            "bfcl-mt-5",
            "bfcl-mt-kf",
        ),
        default_runtime_config={"max_turns": 20, "timeout_seconds": 120},
        upstream_runtime_config={"max_turns": 20, "timeout_seconds": 120},
        subset_presets=(
            SubsetPreset(
                id="bfcl-mt-40",
                label="40 multi-turn tool state tasks",
                size=40,
                splits={"train": 0, "test": 40},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=(
            "final_environment_state",
            "tool_execution_trace",
            "turn_limit",
        ),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="function_calling",
        runner_kind="function_calling",
        world_runtime=WORLD_RUNTIME_FUNCTION_CALLING,
    ),
    BenchmarkSpec(
        id="toolbench-g1-g3",
        name="ToolBench · G1–G3",
        family="toolbench",
        domain="toolbench",
        modality="tool",
        agent_type="tool_agent",
        description=(
            "Multi-API planning and execution benchmark across G1–G3 tool graphs "
            "graded deterministically against sandboxed API execution outcomes."
        ),
        upstream="github.com/OpenBMB/ToolBench",
        upstream_url="https://github.com/OpenBMB/ToolBench",
        license="Apache-2.0",
        default_revision="v1.0.0",
        latest_revision="v1.0.0",
        available_revisions=(
            BenchmarkRevision(
                revision="v1.0.0",
                label="v1.0.0",
                release_prefix="toolbench-v1-0-0",
                released_at="2025-05-01",
            ),
        ),
        grader_kind="toolbench_exec",
        grader_label="ToolBench API execution grader",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=180,
        task_unit_label="multi-API tool tasks",
        default_splits={"train": 120, "test": 60},
        test_only=False,
        rl_allowed=True,
        rl_message=RL_TRAIN_SPLIT_MESSAGE,
        known_failure_task="toolbench-kf",
        sample_tasks=(
            "toolbench-1",
            "toolbench-2",
            "toolbench-3",
            "toolbench-4",
            "toolbench-5",
            "toolbench-kf",
        ),
        default_runtime_config={"max_turns": 15, "timeout_seconds": 120},
        upstream_runtime_config={"max_turns": 15, "timeout_seconds": 120},
        subset_presets=(
            SubsetPreset(
                id="toolbench-40",
                label="40 ToolBench tasks (25 train, 15 test)",
                size=40,
                splits={"train": 25, "test": 15},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=(
            "api_call_execution",
            "final_answer_verification",
            "turn_limit",
        ),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="function_calling",
        runner_kind="function_calling",
        world_runtime=WORLD_RUNTIME_FUNCTION_CALLING,
    ),
    BenchmarkSpec(
        id="reasoning-core-symbolic",
        name="Reasoning Core · Symbolic",
        family="reasoning-core",
        domain="symbolic_reasoning",
        modality="text",
        agent_type="chat",
        description=(
            "Formal symbolic logic, deduction, and algorithmic reasoning suite "
            "verified deterministically by exact symbolic verifiers."
        ),
        upstream="github.com/sileod/reasoning-core",
        upstream_url="https://github.com/sileod/reasoning-core",
        license="MIT",
        default_revision="v1.0.0",
        latest_revision="v1.0.0",
        available_revisions=(
            BenchmarkRevision(
                revision="v1.0.0",
                label="v1.0.0",
                release_prefix="rc-sym-v1-0-0",
                released_at="2025-06-01",
            ),
        ),
        grader_kind="symbolic_verifier",
        grader_label="Symbolic verifier",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=200,
        task_unit_label="symbolic reasoning tasks",
        default_splits={"train": 100, "test": 100},
        test_only=False,
        rl_allowed=True,
        rl_message=RL_TRAIN_SPLIT_MESSAGE,
        known_failure_task="rc-symbolic-kf",
        sample_tasks=(
            "rc-symbolic-1",
            "rc-symbolic-2",
            "rc-symbolic-3",
            "rc-symbolic-4",
            "rc-symbolic-5",
            "rc-symbolic-kf",
        ),
        default_runtime_config={"max_turns": 4, "timeout_seconds": 60},
        upstream_runtime_config={"max_turns": 4, "timeout_seconds": 60},
        subset_presets=(
            SubsetPreset(
                id="rc-symbolic-40",
                label="40 symbolic reasoning tasks (20 train, 20 test)",
                size=40,
                splits={"train": 20, "test": 20},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=("symbolic_equivalence", "formal_proof_check"),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="reasoning_math",
        runner_kind="verifiable_reasoning",
        world_runtime=WORLD_RUNTIME_VERIFIABLE_REASONING,
    ),
    BenchmarkSpec(
        id="gsm8k",
        name="GSM8K",
        family="gsm8k",
        domain="grade_school_math",
        modality="text",
        agent_type="chat",
        description=(
            "Grade-school multi-step arithmetic word problems graded by canonical "
            "numeric extraction and exact equality."
        ),
        upstream="github.com/openai/grade-school-math",
        upstream_url="https://github.com/openai/grade-school-math",
        license="MIT",
        default_revision="v1.0.0",
        latest_revision="v1.0.0",
        available_revisions=(
            BenchmarkRevision(
                revision="v1.0.0",
                label="v1.0.0",
                release_prefix="gsm8k-v1-0-0",
                released_at="2025-01-01",
            ),
        ),
        grader_kind="numeric_exact",
        grader_label="Canonical numeric verifier",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=1319,
        task_unit_label="grade-school math test tasks",
        default_splits={"train": 7473, "test": 1319},
        test_only=False,
        rl_allowed=True,
        rl_message=RL_TRAIN_SPLIT_MESSAGE,
        known_failure_task="gsm8k-kf",
        sample_tasks=(
            "gsm8k-1",
            "gsm8k-2",
            "gsm8k-3",
            "gsm8k-4",
            "gsm8k-5",
            "gsm8k-kf",
        ),
        default_runtime_config={"max_turns": 4, "timeout_seconds": 60},
        upstream_runtime_config={"max_turns": 4, "timeout_seconds": 60},
        subset_presets=(
            SubsetPreset(
                id="gsm8k-100",
                label="100 GSM8K tasks (50 train, 50 test)",
                size=100,
                splits={"train": 50, "test": 50},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=("canonical_numeric_match",),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="reasoning_math",
        runner_kind="verifiable_reasoning",
        world_runtime=WORLD_RUNTIME_VERIFIABLE_REASONING,
    ),
    BenchmarkSpec(
        id="math-500",
        name="MATH-500",
        family="math-500",
        domain="competition_math",
        modality="text",
        agent_type="chat",
        description=(
            "Competition mathematics benchmark graded deterministically by "
            "symbolic LaTeX and algebraic equivalence."
        ),
        upstream="github.com/hendrycks/math",
        upstream_url="https://github.com/hendrycks/math",
        license="MIT",
        default_revision="v1.0.0",
        latest_revision="v1.0.0",
        available_revisions=(
            BenchmarkRevision(
                revision="v1.0.0",
                label="v1.0.0",
                release_prefix="math500-v1-0-0",
                released_at="2025-01-01",
            ),
        ),
        grader_kind="math_symbolic",
        grader_label="Symbolic math verifier",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=500,
        task_unit_label="competition math test tasks",
        default_splits={"train": 0, "test": 500},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task="math500-kf",
        sample_tasks=(
            "math500-1",
            "math500-2",
            "math500-3",
            "math500-4",
            "math500-5",
            "math500-kf",
        ),
        default_runtime_config={"max_turns": 4, "timeout_seconds": 60},
        upstream_runtime_config={"max_turns": 4, "timeout_seconds": 60},
        subset_presets=(
            SubsetPreset(
                id="math500-50",
                label="50 MATH-500 test tasks",
                size=50,
                splits={"train": 0, "test": 50},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=(
            "latex_boxed_extraction",
            "symbolic_math_equivalence",
        ),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="reasoning_math",
        runner_kind="verifiable_reasoning",
        world_runtime=WORLD_RUNTIME_VERIFIABLE_REASONING,
    ),
    BenchmarkSpec(
        id="humaneval-plus",
        name="HumanEval+",
        family="evalplus",
        domain="code_generation",
        modality="coding",
        agent_type="coding_agent",
        description=(
            "EvalPlus-augmented Python code generation benchmark graded in an "
            "isolated code test harness with expanded edge-case assertions."
        ),
        upstream="github.com/evalplus/evalplus",
        upstream_url="https://github.com/evalplus/evalplus",
        license="Apache-2.0",
        default_revision="v0.1.10",
        latest_revision="v0.1.10",
        available_revisions=(
            BenchmarkRevision(
                revision="v0.1.10",
                label="v0.1.10",
                release_prefix="humaneval-p-0-1-10",
                released_at="2025-03-01",
            ),
        ),
        grader_kind="code_sandbox_tests",
        grader_label="Isolated code test harness",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=164,
        task_unit_label="Python coding tasks",
        default_splits={"train": 0, "test": 164},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task="humaneval-kf",
        sample_tasks=(
            "humaneval-1",
            "humaneval-2",
            "humaneval-3",
            "humaneval-4",
            "humaneval-5",
            "humaneval-kf",
        ),
        default_runtime_config={"max_turns": 8, "timeout_seconds": 60},
        upstream_runtime_config={"max_turns": 8, "timeout_seconds": 60},
        subset_presets=(
            SubsetPreset(
                id="humaneval-40",
                label="40 HumanEval+ tasks",
                size=40,
                splits={"train": 0, "test": 40},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=("isolated_unit_tests", "timeout_enforcement"),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="coding_swe",
        runner_kind="verifiable_reasoning",
        world_runtime=WORLD_RUNTIME_VERIFIABLE_REASONING,
    ),
    BenchmarkSpec(
        id="mbpp-plus",
        name="MBPP+",
        family="evalplus",
        domain="code_generation",
        modality="coding",
        agent_type="coding_agent",
        description=(
            "EvalPlus-augmented Mostly Basic Python Problems benchmark verified "
            "by an isolated Python unit-test harness."
        ),
        upstream="github.com/evalplus/evalplus",
        upstream_url="https://github.com/evalplus/evalplus",
        license="Apache-2.0",
        default_revision="v0.2.0",
        latest_revision="v0.2.0",
        available_revisions=(
            BenchmarkRevision(
                revision="v0.2.0",
                label="v0.2.0",
                release_prefix="mbpp-p-0-2-0",
                released_at="2025-03-01",
            ),
        ),
        grader_kind="code_sandbox_tests",
        grader_label="Isolated code test harness",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=378,
        task_unit_label="Python programming tasks",
        default_splits={"train": 0, "test": 378},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task="mbpp-kf",
        sample_tasks=(
            "mbpp-1",
            "mbpp-2",
            "mbpp-3",
            "mbpp-4",
            "mbpp-5",
            "mbpp-kf",
        ),
        default_runtime_config={"max_turns": 8, "timeout_seconds": 60},
        upstream_runtime_config={"max_turns": 8, "timeout_seconds": 60},
        subset_presets=(
            SubsetPreset(
                id="mbpp-50",
                label="50 MBPP+ tasks",
                size=50,
                splits={"train": 0, "test": 50},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=("isolated_unit_tests", "timeout_enforcement"),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="coding_swe",
        runner_kind="verifiable_reasoning",
        world_runtime=WORLD_RUNTIME_VERIFIABLE_REASONING,
    ),
    BenchmarkSpec(
        id="terminal-bench-2",
        name="Terminal-Bench 2.0",
        family="terminal-bench-2",
        domain="cli_systems",
        modality="coding",
        agent_type="coding_agent",
        description=(
            "Next-generation command-line, DevOps, and systems engineering suite "
            "graded deterministically by held-out terminal verification tests."
        ),
        upstream="github.com/harbor-framework/terminal-bench-2",
        upstream_url="https://github.com/harbor-framework/terminal-bench-2",
        license="Apache-2.0",
        default_revision="v2.0.0",
        latest_revision="v2.0.0",
        available_revisions=(
            BenchmarkRevision(
                revision="v2.0.0",
                label="v2.0.0",
                release_prefix="tb2-v2-0-0",
                released_at="2025-10-01",
            ),
        ),
        grader_kind="terminal_bench_container_tests",
        grader_label="Terminal test suite",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=89,
        task_unit_label="terminal tasks",
        default_splits={"train": 0, "test": 89},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task="tb2-kf",
        sample_tasks=(
            "tb2-1",
            "tb2-2",
            "tb2-3",
            "tb2-4",
            "tb2-5",
            "tb2-kf",
        ),
        default_runtime_config={"max_turns": 25, "timeout_seconds": 60},
        upstream_runtime_config={"max_turns": 25, "timeout_seconds": 60},
        subset_presets=(
            SubsetPreset(
                id="tb2-20",
                label="20 Terminal-Bench 2.0 tasks",
                size=20,
                splits={"train": 0, "test": 20},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=("container_test_suite", "timeout_enforcement"),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="terminal_cli",
        runner_kind="container_shell",
        world_runtime=WORLD_RUNTIME_CONTAINER_SHELL,
    ),
    BenchmarkSpec(
        id="endless-terminals",
        name="Endless Terminals",
        family="endless-terminals",
        domain="terminal_ops",
        modality="coding",
        agent_type="coding_agent",
        description=(
            "Procedural Linux shell & automation environments with disjoint train "
            "and test splits graded by held-out terminal test suites."
        ),
        upstream="github.com/kanishkg/endless-terminals",
        upstream_url="https://github.com/kanishkg/endless-terminals",
        license="Apache-2.0",
        default_revision="v1.0.0",
        latest_revision="v1.0.0",
        available_revisions=(
            BenchmarkRevision(
                revision="v1.0.0",
                label="v1.0.0",
                release_prefix="endless-v1-0-0",
                released_at="2025-09-01",
            ),
        ),
        grader_kind="terminal_bench_container_tests",
        grader_label="Terminal test suite",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=100,
        task_unit_label="procedural terminal tasks",
        default_splits={"train": 60, "test": 40},
        test_only=False,
        rl_allowed=True,
        rl_message=RL_TRAIN_SPLIT_MESSAGE,
        known_failure_task="endless-kf",
        sample_tasks=(
            "endless-1",
            "endless-2",
            "endless-3",
            "endless-4",
            "endless-5",
            "endless-kf",
        ),
        default_runtime_config={"max_turns": 25, "timeout_seconds": 60},
        upstream_runtime_config={"max_turns": 25, "timeout_seconds": 60},
        subset_presets=(
            SubsetPreset(
                id="endless-30",
                label="30 Endless Terminals tasks (15 train, 15 test)",
                size=30,
                splits={"train": 15, "test": 15},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=("container_test_suite", "timeout_enforcement"),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="terminal_cli",
        runner_kind="container_shell",
        world_runtime=WORLD_RUNTIME_CONTAINER_SHELL,
    ),
    BenchmarkSpec(
        id="ctf-security-bench",
        name="CTF Security Bench",
        family="ctf-security-bench",
        domain="security_ctf",
        modality="coding",
        agent_type="coding_agent",
        description=(
            "Sandboxed capture-the-flag forensics, cryptography, and binary "
            "challenges graded deterministically via SHA-256 flag verification."
        ),
        upstream="github.com/future-agi/ctf-security-bench",
        upstream_url="https://github.com/future-agi/ctf-security-bench",
        license="MIT",
        default_revision="v1.0.0",
        latest_revision="v1.0.0",
        available_revisions=(
            BenchmarkRevision(
                revision="v1.0.0",
                label="v1.0.0",
                release_prefix="ctf-sec-v1-0-0",
                released_at="2025-10-01",
            ),
        ),
        grader_kind="ctf_flag_verifier",
        grader_label="CTF flag verifier",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=40,
        task_unit_label="security CTF challenges",
        default_splits={"train": 0, "test": 40},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task="ctf-kf",
        sample_tasks=(
            "ctf-1",
            "ctf-2",
            "ctf-3",
            "ctf-4",
            "ctf-5",
            "ctf-kf",
        ),
        default_runtime_config={"max_turns": 20, "timeout_seconds": 60},
        upstream_runtime_config={"max_turns": 20, "timeout_seconds": 60},
        subset_presets=(
            SubsetPreset(
                id="ctf-15",
                label="15 security CTF challenges",
                size=15,
                splits={"train": 0, "test": 15},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=("flag_sha256_match", "timeout_enforcement"),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="terminal_cli",
        runner_kind="container_shell",
        world_runtime=WORLD_RUNTIME_CONTAINER_SHELL,
    ),
    BenchmarkSpec(
        id="swe-bench-verified",
        name="SWE-bench Verified",
        family="swe-bench",
        domain="software_engineering",
        modality="coding",
        agent_type="coding_agent",
        description=(
            "Human-verified real-world repository issue resolution benchmark "
            "graded deterministically by held-out FAIL_TO_PASS and PASS_TO_PASS tests."
        ),
        upstream="github.com/SWE-bench/SWE-bench",
        upstream_url="https://github.com/SWE-bench/SWE-bench",
        license="MIT",
        default_revision="v1.0.0",
        latest_revision="v1.0.0",
        available_revisions=(
            BenchmarkRevision(
                revision="v1.0.0",
                label="v1.0.0",
                release_prefix="swe-ver-v1-0-0",
                released_at="2025-04-01",
            ),
        ),
        grader_kind="swe_repo_patch_tests",
        grader_label="SWE FAIL_TO_PASS / PASS_TO_PASS",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=500,
        task_unit_label="repository patch issues",
        default_splits={"train": 0, "test": 500},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task="swe-verified-kf",
        sample_tasks=(
            "swe-verified-1",
            "swe-verified-2",
            "swe-verified-3",
            "swe-verified-4",
            "swe-verified-5",
            "swe-verified-kf",
        ),
        default_runtime_config={"max_turns": 30, "timeout_seconds": 120},
        upstream_runtime_config={"max_turns": 30, "timeout_seconds": 120},
        subset_presets=(
            SubsetPreset(
                id="swe-verified-25",
                label="25 SWE-bench Verified issues",
                size=25,
                splits={"train": 0, "test": 25},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=(
            "patch_application",
            "fail_to_pass_tests",
            "pass_to_pass_tests",
        ),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="coding_swe",
        runner_kind="repo_patch_swe",
        world_runtime=WORLD_RUNTIME_SWE_REPO_PATCH,
    ),
    BenchmarkSpec(
        id="swe-rebench-v2",
        name="SWE-rebench v2",
        family="swe-rebench",
        domain="software_engineering",
        modality="coding",
        agent_type="coding_agent",
        description=(
            "Continuously refreshed software engineering patch benchmark with "
            "train and held-out test splits graded by FAIL_TO_PASS / PASS_TO_PASS tests."
        ),
        upstream="github.com/SWE-rebench/SWE-bench-fork",
        upstream_url="https://github.com/SWE-rebench/SWE-bench-fork",
        license="MIT",
        default_revision="v2.0.0",
        latest_revision="v2.0.0",
        available_revisions=(
            BenchmarkRevision(
                revision="v2.0.0",
                label="v2.0.0",
                release_prefix="swe-reb-v2-0-0",
                released_at="2025-10-01",
            ),
        ),
        grader_kind="swe_repo_patch_tests",
        grader_label="SWE FAIL_TO_PASS / PASS_TO_PASS",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=300,
        task_unit_label="repository patch issues",
        default_splits={"train": 100, "test": 200},
        test_only=False,
        rl_allowed=True,
        rl_message=RL_TRAIN_SPLIT_MESSAGE,
        known_failure_task="swe-rebench-kf",
        sample_tasks=(
            "swe-rebench-1",
            "swe-rebench-2",
            "swe-rebench-3",
            "swe-rebench-4",
            "swe-rebench-5",
            "swe-rebench-kf",
        ),
        default_runtime_config={"max_turns": 30, "timeout_seconds": 120},
        upstream_runtime_config={"max_turns": 30, "timeout_seconds": 120},
        subset_presets=(
            SubsetPreset(
                id="swe-rebench-30",
                label="30 SWE-rebench v2 issues (10 train, 20 test)",
                size=30,
                splits={"train": 10, "test": 20},
            ),
        ),
        access_status=BenchmarkAccessStatus.AVAILABLE,
        access_label="Available",
        access_note=None,
        determinism="deterministic",
        deterministic_checks=(
            "patch_application",
            "fail_to_pass_tests",
            "pass_to_pass_tests",
        ),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=_DETERMINISTIC_NOTE,
        category="coding_swe",
        runner_kind="repo_patch_swe",
        world_runtime=WORLD_RUNTIME_SWE_REPO_PATCH,
    ),
)

_PUBLIC_BENCHMARK_BY_ID: dict[str, BenchmarkSpec] = {
    spec.id: spec for spec in _PUBLIC_BENCHMARK_SPECS
}

_BENCHMARK_ID_ALIASES: dict[str, str] = {
    "tau2-bench-telecom": "tau2-bench",
}


def _resolve_public_benchmark_spec(benchmark_id: str) -> BenchmarkSpec | None:
    normalized = str(benchmark_id or "").strip()
    canonical = _BENCHMARK_ID_ALIASES.get(normalized, normalized)
    return _PUBLIC_BENCHMARK_BY_ID.get(canonical)


# --- Org-scoped private benchmark repository listings ------------------------------------------


def _private_spec_from_listing(row: HarnessPrivateBenchmarkListing) -> BenchmarkSpec:
    upstream_url = row.upstream_url or (
        row.upstream if row.upstream.startswith("http") else f"https://{row.upstream}"
    )
    revision = row.default_revision or "v1.0.0"
    total_tasks = max(1, int(row.upstream_total_tasks or 60))
    return BenchmarkSpec(
        id=row.benchmark_id,
        name=row.name,
        family="private",
        domain=row.domain,
        modality="text",
        agent_type="chat",
        description=(
            "Private team repository benchmark requiring repository access before import."
        ),
        upstream=row.upstream,
        upstream_url=upstream_url,
        license=row.license,
        default_revision=revision,
        latest_revision=revision,
        available_revisions=(
            BenchmarkRevision(
                revision=revision,
                label=revision,
                release_prefix=row.benchmark_id[:20],
                released_at="",
            ),
        ),
        grader_kind="custom_private",
        grader_label="Private repository grader",
        metric_name="pass@1",
        default_repeats=1,
        upstream_total_tasks=total_tasks,
        task_unit_label=f"{row.domain} tasks",
        default_splits={"train": 0, "test": total_tasks},
        test_only=True,
        rl_allowed=False,
        rl_message=TEST_ONLY_RL_MESSAGE,
        known_failure_task=f"{row.domain}-1",
        sample_tasks=(),
        default_runtime_config={"timeout_seconds": 180},
        upstream_runtime_config={"timeout_seconds": 180},
        subset_presets=(),
        access_status=row.access_status or BenchmarkAccessStatus.NEEDS_ACCESS,
        access_label=(
            "Listed · Needs access"
            if (row.access_status or BenchmarkAccessStatus.NEEDS_ACCESS)
            == BenchmarkAccessStatus.NEEDS_ACCESS
            else "Available"
        ),
        access_note=row.access_note
        or "Private repository benchmark. Connect repository access before importing.",
        determinism="deterministic",
        deterministic_checks=("repository_grader",),
        llm_judged_checks=(),
        non_deterministic_pinning=None,
        determinism_note=(
            "Graded by the private repository's pinned test harness once repository "
            "access is connected."
        ),
        category="custom",
        runner_kind="custom_private",
        world_runtime=None,
    )


def register_org_private_benchmark_listing(
    organization: Any,
    *,
    benchmark_id: str,
    name: str,
    upstream: str,
    license: str = "Proprietary",
    upstream_revision: str = "v1.0.0",
    upstream_total_tasks: int = 60,
    domain: str = "support",
    access_status: str = BenchmarkAccessStatus.NEEDS_ACCESS,
    access_note: str | None = None,
) -> HarnessPrivateBenchmarkListing:
    """Register an org-scoped private benchmark repo listing in ``HarnessPrivateBenchmarkListing``."""
    upstream_url = upstream if upstream.startswith("http") else f"https://{upstream}"
    row, _ = HarnessPrivateBenchmarkListing.no_workspace_objects.update_or_create(
        organization=organization,
        benchmark_id=benchmark_id,
        defaults={
            "name": name[:255],
            "upstream": upstream[:255],
            "upstream_url": upstream_url[:512],
            "license": license[:64],
            "default_revision": upstream_revision[:128],
            "upstream_total_tasks": max(1, int(upstream_total_tasks)),
            "domain": domain[:64],
            "access_status": access_status[:32],
            "access_note": (
                access_note
                or "Private repository benchmark. Connect repository access before importing."
            )[:512],
            "deleted": False,
        },
    )
    return row


def _org_private_benchmark_specs(organization: Any) -> list[BenchmarkSpec]:
    """Return private benchmark repo listings visible ONLY to ``organization``."""
    if organization is None:
        return []
    rows = HarnessPrivateBenchmarkListing.no_workspace_objects.filter(
        organization=organization,
        deleted=False,
    ).order_by("created_at", "id")
    return [_private_spec_from_listing(row) for row in rows]


# --- Task pools & split discipline -------------------------------------------------------------


def _default_source_mode(spec: BenchmarkSpec) -> str:
    if spec.id in (
        "tau-bench-retail",
        "tau-bench-airline",
        "tau2-bench",
        "tau2-bench-retail",
        "tau2-bench-airline",
        "tau2-bench-banking-knowledge",
    ):
        return SOURCE_MODE_PINNED_ARCHIVE
    if spec.id == "terminal-bench" or spec.family == "private":
        return SOURCE_MODE_BUNDLED_FIXTURES
    return SOURCE_MODE_BUNDLED_SUITE


def _default_world_runtime(spec: BenchmarkSpec) -> str | None:
    return spec.world_runtime


def _test_tasks_for_spec(spec: BenchmarkSpec) -> list[str]:
    """Official held-out test task IDs for ``spec`` (never placed in TRAIN)."""
    test_total = int(spec.default_splits.get("test") or spec.upstream_total_tasks)
    seen: set[str] = set()
    ordered: list[str] = []
    for tid in spec.sample_tasks:
        if tid not in seen:
            seen.add(tid)
            ordered.append(tid)
    prefix = spec.domain
    idx = 1
    while len(ordered) < test_total:
        candidate = f"{prefix}-{idx}"
        if candidate not in seen:
            seen.add(candidate)
            ordered.append(candidate)
        idx += 1
    return ordered[:test_total]


def _train_tasks_for_spec(spec: BenchmarkSpec) -> list[str]:
    """Official train task IDs for ``spec`` (strictly disjoint from test task IDs)."""
    if spec.test_only:
        return []
    train_total = int(spec.default_splits.get("train", 0))
    if train_total <= 0:
        return []
    return [f"{spec.domain}-train-{index}" for index in range(1, train_total + 1)]


def _is_train_task_id(spec: BenchmarkSpec, task_id: str) -> bool:
    return task_id.startswith(f"{spec.domain}-train-") or task_id.startswith(
        f"{spec.domain}_train_"
    )


def _is_validation_task_id(spec: BenchmarkSpec, task_id: str) -> bool:
    return (
        task_id.startswith(f"{spec.domain}-dev-")
        or task_id.startswith(f"{spec.domain}_dev_")
        or task_id.startswith(f"{spec.domain}-val-")
        or task_id.startswith(f"{spec.domain}_val_")
        or task_id.startswith(f"{spec.domain}_validation_")
    )


def _compute_release_id(
    spec: BenchmarkSpec,
    upstream_revision: str,
    *,
    is_subset: bool,
    selected_count: int,
) -> str:
    rev_info = spec.revision_info(upstream_revision)
    prefix = (
        rev_info.release_prefix
        if rev_info is not None
        else f"{spec.id[:16]}-{upstream_revision.lstrip('v')[:8]}"
    )
    return f"{prefix}-{selected_count}" if is_subset else prefix


def _preset_for_size(spec: BenchmarkSpec, size: int) -> SubsetPreset | None:
    for preset in spec.subset_presets:
        if preset.size == size:
            return preset
    return None


def _frozen_summary(
    spec: BenchmarkSpec,
    benchmark_import: HarnessBenchmarkImport,
) -> str:
    return (
        f"Locked release: tasks, splits, upstream pin ({benchmark_import.upstream_revision}), "
        f"grader ({spec.grader_label}), repeats ({benchmark_import.repeats}), and license "
        f"({spec.license}) cannot change so scores stay comparable with upstream. "
        "Copy it to edit; the copy isn't comparable."
    )


def get_benchmark_spec(benchmark_id: str, *, organization: Any = None) -> BenchmarkSpec:
    normalized = str(benchmark_id or "").strip()
    spec = _resolve_public_benchmark_spec(normalized)
    if spec is not None:
        return spec
    if organization is not None:
        for private_spec in _org_private_benchmark_specs(organization):
            if private_spec.id == normalized:
                return private_spec
    raise HostedHarnessError(
        "benchmark_not_found",
        f"Public benchmark {benchmark_id!r} was not found.",
        status_code=404,
    )


def _catalog_entry_for_spec(spec: BenchmarkSpec) -> dict[str, Any]:
    entry = spec.as_catalog_dict()
    entry["source_mode"] = _default_source_mode(spec)
    entry["world_runtime"] = _default_world_runtime(spec)
    return entry


def list_importable_benchmarks(organization: Any = None) -> list[dict[str, Any]]:
    """List public benchmarks plus private repo benchmarks scoped strictly to ``organization``."""
    public_entries = [_catalog_entry_for_spec(spec) for spec in _PUBLIC_BENCHMARK_SPECS]
    private_entries = [
        _catalog_entry_for_spec(spec)
        for spec in _org_private_benchmark_specs(organization)
    ]
    return [*public_entries, *private_entries]


def get_scoped_benchmark_import(
    organization: Any,
    workspace: Any,
    import_id: Any,
) -> HarnessBenchmarkImport:
    """Resolve a benchmark import strictly within the caller's org and workspace."""
    try:
        parsed_id = uuid.UUID(str(import_id))
    except (AttributeError, TypeError, ValueError) as exc:
        raise HostedHarnessError(
            "benchmark_import_not_found",
            "Benchmark import not found.",
            status_code=404,
        ) from exc

    row = (
        HarnessBenchmarkImport.no_workspace_objects.filter(
            in_scope(workspace),
            id=parsed_id,
            organization=organization,
            deleted=False,
        )
        .select_related(
            "organization",
            "locked_environment_release",
            "locked_suite_release",
            "environment_job",
            "supersedes_environment",
            "parity_job",
            "lock_job",
        )
        .first()
    )
    if row is None:
        raise HostedHarnessError(
            "benchmark_import_not_found",
            "Benchmark import not found.",
            status_code=404,
        )
    return row


def _locked_release_summary(
    benchmark_import: HarnessBenchmarkImport,
) -> dict[str, Any] | None:
    if (
        benchmark_import.status != BenchmarkImportStatus.LOCKED
        or not benchmark_import.locked_environment_release_id
        or not benchmark_import.locked_suite_release_id
    ):
        return None
    env_release = benchmark_import.locked_environment_release
    suite_release = benchmark_import.locked_suite_release
    return {
        "release_id": benchmark_import.release_id,
        "environment_release_id": str(benchmark_import.locked_environment_release_id),
        "environment_release_digest": env_release.digest if env_release else None,
        "suite_release_id": str(benchmark_import.locked_suite_release_id),
        "suite_release_digest": suite_release.digest if suite_release else None,
        "environment_id": (
            str(benchmark_import.environment_job_id)
            if benchmark_import.environment_job_id
            else None
        ),
        "locked_at": (
            benchmark_import.locked_at.isoformat()
            if benchmark_import.locked_at
            else None
        ),
    }


def serialize_benchmark_import(
    benchmark_import: HarnessBenchmarkImport,
) -> dict[str, Any]:
    """Serialize a ``HarnessBenchmarkImport`` into the unified canonical API shape."""
    spec = get_benchmark_spec(
        benchmark_import.benchmark_id,
        organization=benchmark_import.organization,
    )
    rl_allowed = not benchmark_import.test_only
    parity = benchmark_import.parity_report or {}
    env_manifest = (
        (benchmark_import.locked_environment_release.manifest or {})
        if benchmark_import.locked_environment_release_id
        and benchmark_import.locked_environment_release
        else {}
    )
    source_mode = (
        parity.get("source_mode")
        or env_manifest.get("source_mode")
        or _default_source_mode(spec)
    )
    world_runtime = (
        parity.get("world_runtime")
        or env_manifest.get("world_runtime")
        or _default_world_runtime(spec)
    )
    parity_job = benchmark_import.parity_job if benchmark_import.parity_job_id else None
    lock_job = benchmark_import.lock_job if benchmark_import.lock_job_id else None
    job_failure = benchmark_import.job_failure
    if job_failure is None:
        for linked_job in (lock_job, parity_job):
            if (
                linked_job is not None
                and linked_job.state
                in (HostedHarnessJob.State.FAILED, HostedHarnessJob.State.CANCELED)
                and isinstance(linked_job.failure, Mapping)
            ):
                job_failure = {
                    "code": str(
                        linked_job.failure.get("code") or "benchmark_job_failed"
                    ),
                    "message": str(
                        linked_job.failure.get("message")
                        or "Benchmark worker job failed."
                    ),
                    "stage": str(linked_job.failure.get("stage") or "running"),
                }
                break
    return {
        "id": str(benchmark_import.id),
        "benchmark_id": benchmark_import.benchmark_id,
        "benchmark_name": spec.name,
        "upstream": spec.upstream,
        "upstream_url": spec.upstream_url,
        "license": spec.license,
        "upstream_revision": benchmark_import.upstream_revision,
        "latest_revision": spec.latest_revision,
        "release_id": benchmark_import.release_id,
        "name": benchmark_import.name,
        "status": benchmark_import.status,
        "grader_kind": spec.grader_kind,
        "grader_label": spec.grader_label,
        "metric_name": spec.metric_name,
        "agent_type": spec.agent_type,
        "category": spec.category,
        "runner_kind": spec.runner_kind,
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        **spec.determinism_metadata(repeats=benchmark_import.repeats),
        "task_selection_mode": benchmark_import.task_selection_mode,
        "is_subset": benchmark_import.is_subset,
        "subset_label": benchmark_import.subset_label or None,
        "selected_task_ids": list(benchmark_import.selected_task_ids or []),
        "selected_task_count": len(benchmark_import.selected_task_ids or []),
        "upstream_total_tasks": benchmark_import.upstream_total_tasks,
        "repeats": benchmark_import.repeats,
        "splits": dict(benchmark_import.splits or {}),
        "test_only": benchmark_import.test_only,
        "rl_allowed": rl_allowed,
        "rl_message": (
            TEST_ONLY_RL_MESSAGE
            if benchmark_import.test_only
            else RL_TRAIN_SPLIT_MESSAGE
        ),
        "runtime_config": dict(benchmark_import.runtime_config or {}),
        "parity": benchmark_import.parity_report,
        "parity_matched": benchmark_import.parity_matched,
        "parity_job_id": (
            str(benchmark_import.parity_job_id)
            if benchmark_import.parity_job_id
            else None
        ),
        "parity_job_status": parity_job.state if parity_job is not None else None,
        "lock_job_id": (
            str(benchmark_import.lock_job_id) if benchmark_import.lock_job_id else None
        ),
        "lock_job_status": lock_job.state if lock_job is not None else None,
        "job_failure": job_failure,
        "locked_release": _locked_release_summary(benchmark_import),
        "locked_environment_release_id": (
            str(benchmark_import.locked_environment_release_id)
            if benchmark_import.locked_environment_release_id
            else None
        ),
        "locked_suite_release_id": (
            str(benchmark_import.locked_suite_release_id)
            if benchmark_import.locked_suite_release_id
            else None
        ),
        "environment_id": (
            str(benchmark_import.environment_job_id)
            if benchmark_import.environment_job_id
            else None
        ),
        "supersedes_environment_id": (
            str(benchmark_import.supersedes_environment_id)
            if benchmark_import.supersedes_environment_id
            else None
        ),
        "locked_at": (
            benchmark_import.locked_at.isoformat()
            if benchmark_import.locked_at
            else None
        ),
        "created_at": (
            benchmark_import.created_at.isoformat()
            if benchmark_import.created_at
            else None
        ),
    }


def _resolve_task_selection(
    spec: BenchmarkSpec,
    *,
    task_selection_mode: str,
    subset_size: int | None,
    selected_task_ids: list[str] | None,
) -> tuple[str, list[str], bool, str, dict[str, int]]:
    """Resolve task IDs and splits while NEVER placing official test/validation tasks into TRAIN."""
    test_tasks = _test_tasks_for_spec(spec)
    train_tasks = _train_tasks_for_spec(spec)
    val_tasks: list[str] = []
    upstream_test_total = len(test_tasks) if test_tasks else spec.upstream_total_tasks
    valid_task_set = set(test_tasks) | set(train_tasks)

    mode = str(task_selection_mode or BenchmarkTaskSelectionMode.ALL).strip().lower()
    if mode not in (BenchmarkTaskSelectionMode.ALL, BenchmarkTaskSelectionMode.SUBSET):
        raise HostedHarnessError(
            "invalid_task_selection_mode",
            "task_selection_mode must be 'all' or 'subset'.",
            status_code=400,
        )

    if (
        mode == BenchmarkTaskSelectionMode.ALL
        and not selected_task_ids
        and subset_size is None
    ):
        chosen_all = [*train_tasks, *val_tasks, *test_tasks]
        splits: dict[str, int] = {"train": len(train_tasks), "test": len(test_tasks)}
        return (
            BenchmarkTaskSelectionMode.ALL,
            chosen_all,
            False,
            "",
            splits,
        )

    if selected_task_ids:
        deduped = list(
            dict.fromkeys(
                str(task_id).strip()
                for task_id in selected_task_ids
                if str(task_id).strip()
            )
        )
        if not deduped:
            raise HostedHarnessError(
                "invalid_task_selection",
                "Select at least one benchmark task.",
                status_code=400,
            )
        unknown = [task_id for task_id in deduped if task_id not in valid_task_set]
        if unknown:
            raise HostedHarnessError(
                "invalid_task_ids",
                f"Unknown benchmark task IDs: {', '.join(unknown[:5])}.",
                status_code=400,
            )
        chosen_train = [
            tid
            for tid in deduped
            if not spec.test_only and _is_train_task_id(spec, tid)
        ]
        chosen_val = [
            tid
            for tid in deduped
            if not spec.test_only
            and not _is_train_task_id(spec, tid)
            and _is_validation_task_id(spec, tid)
        ]
        chosen_test = [
            tid
            for tid in deduped
            if tid not in set(chosen_train) and tid not in set(chosen_val)
        ]
        if not chosen_test and not chosen_val:
            raise HostedHarnessError(
                "invalid_task_selection",
                "Select at least one test task.",
                status_code=400,
            )
        chosen = [*chosen_train, *chosen_val, *chosen_test]
        if (
            len(chosen_test) >= len(test_tasks)
            and len(chosen_train) >= len(train_tasks)
            and len(chosen_val) >= len(val_tasks)
        ):
            all_splits: dict[str, int] = {
                "train": len(train_tasks),
                "test": len(test_tasks),
            }
            if val_tasks:
                all_splits["validation"] = len(val_tasks)
            return (
                BenchmarkTaskSelectionMode.ALL,
                [*train_tasks, *val_tasks, *test_tasks],
                False,
                "",
                all_splits,
            )
        splits = {"train": len(chosen_train), "test": len(chosen_test)}
        if chosen_val:
            splits["validation"] = len(chosen_val)
        if not chosen_train and not chosen_val:
            subset_label = f"Subset · {len(chosen_test)} of {upstream_test_total} {spec.task_unit_label}"
        elif chosen_val:
            subset_label = (
                f"Subset · {len(chosen)} tasks "
                f"({len(chosen_train)} train, {len(chosen_val)} validation, {len(chosen_test)} test)"
            )
        else:
            subset_label = (
                f"Subset · {len(chosen)} tasks "
                f"({len(chosen_train)} train, {len(chosen_test)} test)"
            )
        return (
            BenchmarkTaskSelectionMode.SUBSET,
            chosen,
            True,
            subset_label,
            splits,
        )

    default_preset_size = (
        spec.subset_presets[0].size
        if spec.subset_presets
        else min(20, upstream_test_total)
    )
    size = int(subset_size) if subset_size is not None else default_preset_size
    max_total = len(train_tasks) + len(val_tasks) + len(test_tasks)
    if size < 1 or size > max_total:
        raise HostedHarnessError(
            "invalid_subset_size",
            f"subset_size must be between 1 and {max_total}.",
            status_code=400,
        )

    preset = _preset_for_size(spec, size)
    if preset is not None:
        preset_train = min(int(preset.splits.get("train", 0)), len(train_tasks))
        preset_test = min(int(preset.splits.get("test", size)), len(test_tasks))
        chosen = [*train_tasks[:preset_train], *test_tasks[:preset_test]]
        splits = {"train": preset_train, "test": preset_test}
        subset_label = (
            f"Subset · {preset_test} of {upstream_test_total} {spec.task_unit_label}"
            if preset_train == 0
            else f"Subset · {len(chosen)} tasks ({preset_train} train, {preset_test} test)"
        )
        return (
            BenchmarkTaskSelectionMode.SUBSET,
            chosen,
            True,
            subset_label,
            splits,
        )

    if size >= upstream_test_total and not train_tasks and not val_tasks:
        return (
            BenchmarkTaskSelectionMode.ALL,
            test_tasks,
            False,
            "",
            {"train": 0, "test": len(test_tasks)},
        )
    test_count = min(size, len(test_tasks))
    chosen = test_tasks[:test_count]
    splits = {"train": 0, "test": test_count}
    subset_label = (
        f"Subset · {test_count} of {upstream_test_total} {spec.task_unit_label}"
    )
    return (
        BenchmarkTaskSelectionMode.SUBSET,
        chosen,
        True,
        subset_label,
        splits,
    )


def create_benchmark_import(
    organization: Any,
    workspace: Any,
    user: Any,
    *,
    benchmark_id: str,
    upstream_revision: str | None = None,
    task_selection_mode: str = BenchmarkTaskSelectionMode.ALL,
    subset_size: int | None = None,
    selected_task_ids: list[str] | None = None,
    repeats: int | None = None,
    runtime_config: Mapping[str, Any] | None = None,
    name: str | None = None,
    supersedes_environment_id: Any = None,
) -> HarnessBenchmarkImport:
    """Create a configured benchmark import (Steps 1–2)."""
    spec = get_benchmark_spec(benchmark_id, organization=organization)
    if spec.access_status == BenchmarkAccessStatus.NEEDS_ACCESS:
        raise HostedHarnessError(
            "benchmark_needs_access",
            spec.access_note
            or "Private repository benchmark. Connect repository access before importing.",
            status_code=403,
        )
    if spec.family == "private":
        raise HostedHarnessError(
            "private_benchmark_grader_unconfigured",
            "Private repository benchmark requires a verified repository grader configuration before importing.",
            status_code=403,
        )

    revision = str(upstream_revision or spec.default_revision).strip()
    if not revision:
        revision = spec.default_revision
    if spec.revision_info(revision) is None:
        known = [r.revision for r in spec.available_revisions]
        raise HostedHarnessError(
            "invalid_upstream_revision",
            f"Unknown upstream revision {revision!r} for {spec.id}; available: {', '.join(known)}.",
            status_code=400,
        )

    supersedes_job: HostedHarnessJob | None = None
    if supersedes_environment_id is not None:
        try:
            superseded_uuid = uuid.UUID(str(supersedes_environment_id))
        except (AttributeError, TypeError, ValueError) as exc:
            raise HostedHarnessError(
                "environment_not_found",
                "Superseded environment not found.",
                status_code=404,
            ) from exc
        supersedes_job = HostedHarnessJob.no_workspace_objects.filter(
            in_scope(workspace),
            id=superseded_uuid,
            organization=organization,
            environment__isnull=True,
            deleted=False,
        ).first()
        if supersedes_job is None:
            raise HostedHarnessError(
                "environment_not_found",
                "Superseded environment not found.",
                status_code=404,
            )
        superseded_meta = benchmark_release_metadata(supersedes_job)
        if superseded_meta is None or superseded_meta.get("benchmark_id") != spec.id:
            raise HostedHarnessError(
                "supersedes_benchmark_mismatch",
                "Superseded environment must be a locked release of the same benchmark.",
                status_code=400,
            )

    resolved_mode, chosen_tasks, is_subset, subset_label, splits = (
        _resolve_task_selection(
            spec,
            task_selection_mode=task_selection_mode,
            subset_size=subset_size,
            selected_task_ids=selected_task_ids,
        )
    )
    upstream_total_tasks = spec.upstream_total_tasks

    resolved_repeats = spec.default_repeats if repeats is None else int(repeats)
    if resolved_repeats < 1 or resolved_repeats > 16:
        raise HostedHarnessError(
            "invalid_repeats",
            "repeats must be between 1 and 16.",
            status_code=400,
        )

    merged_runtime = {**spec.default_runtime_config, **(dict(runtime_config or {}))}
    release_id = _compute_release_id(
        spec,
        revision,
        is_subset=is_subset,
        selected_count=len(chosen_tasks),
    )
    resolved_name = (str(name).strip() if name else "") or f"{spec.name} ({release_id})"
    test_only = spec.test_only or int(splits.get("train", 0)) == 0

    return HarnessBenchmarkImport.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user if getattr(user, "is_authenticated", False) else None,
        benchmark_id=spec.id,
        upstream_revision=revision,
        release_id=release_id,
        name=resolved_name[:255],
        status=BenchmarkImportStatus.CONFIGURED,
        task_selection_mode=resolved_mode,
        is_subset=is_subset,
        subset_label=subset_label,
        selected_task_ids=chosen_tasks,
        upstream_total_tasks=upstream_total_tasks,
        repeats=resolved_repeats,
        splits=splits,
        test_only=test_only,
        runtime_config=merged_runtime,
        parity_report=None,
        parity_matched=False,
        supersedes_environment=supersedes_job,
    )


# --- E2B parity check & release sealing dispatch (thin control plane) --------------------------


def _resolve_dispatch_base_url(endpoint_base_url: str | None) -> str:
    if endpoint_base_url and str(endpoint_base_url).strip():
        return str(endpoint_base_url).strip()
    from simulate.services.hosted_harness_ingress import public_base_url

    return public_base_url(None)


_TERMINAL_JOB_STATES = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)


_ORPHANED_QUEUED_GRACE = timedelta(minutes=5)


def _is_job_actively_in_flight(job: HostedHarnessJob | None) -> bool:
    """True when a linked worker job exists and is actively running or freshly queued."""
    if job is None or job.state in _TERMINAL_JOB_STATES:
        return False
    if (
        job.state == HostedHarnessJob.State.QUEUED
        and job.current_attempt_number == 0
        and job.created_at is not None
        and (timezone.now() - job.created_at) > _ORPHANED_QUEUED_GRACE
    ):
        return False
    return True


def _dispatch_benchmark_worker_job(
    benchmark_import: HarnessBenchmarkImport,
    *,
    action: Literal["parity", "seal"],
    endpoint_base_url: str | None = None,
    runtime_config: Mapping[str, Any] | None = None,
    reset_runtime_to_upstream: bool = False,
    name: str | None = None,
) -> HarnessBenchmarkImport:
    """Create and dispatch an E2B ``HostedHarnessJob`` for parity verification or sealing."""
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    base_url = _resolve_dispatch_base_url(endpoint_base_url)

    with transaction.atomic():
        locked_import = (
            HarnessBenchmarkImport.no_workspace_objects.select_for_update(of=("self",))
            .select_related(
                "organization",
                "workspace",
                "parity_job",
                "lock_job",
                "locked_environment_release",
                "locked_suite_release",
                "environment_job",
                "supersedes_environment",
            )
            .get(id=benchmark_import.id)
        )
        spec = get_benchmark_spec(
            locked_import.benchmark_id,
            organization=locked_import.organization,
        )
        previous_status = locked_import.status
        previous_runtime_config = dict(locked_import.runtime_config or {})
        previous_name = locked_import.name
        previous_parity_job_id = locked_import.parity_job_id
        previous_lock_job_id = locked_import.lock_job_id
        if action == "parity":
            if locked_import.status == BenchmarkImportStatus.LOCKED:
                raise HostedHarnessError(
                    "benchmark_import_locked",
                    "This benchmark import is already locked and immutable.",
                    status_code=409,
                )
            if (
                locked_import.status == BenchmarkImportStatus.CHECKING_PARITY
                and _is_job_actively_in_flight(locked_import.parity_job)
            ):
                raise HostedHarnessError(
                    "parity_check_in_progress",
                    "A parity check is already running for this benchmark import.",
                    status_code=409,
                )
            if (
                locked_import.status == BenchmarkImportStatus.LOCKING
                and _is_job_actively_in_flight(locked_import.lock_job)
            ):
                raise HostedHarnessError(
                    "benchmark_lock_in_progress",
                    "This benchmark import is currently locking.",
                    status_code=409,
                )
            if reset_runtime_to_upstream:
                locked_import.runtime_config = dict(spec.upstream_runtime_config)
            elif runtime_config is not None:
                locked_import.runtime_config = {
                    **dict(locked_import.runtime_config or {}),
                    **dict(runtime_config),
                }
        else:
            assert_import_ready_to_lock(locked_import)
            if name and str(name).strip():
                locked_import.name = str(name).strip()[:255]

        payload = benchmark_job_payload(
            locked_import.organization,
            benchmark_import=locked_import,
            spec=spec,
            action=action,
            name=locked_import.name,
        )
        job, _ = create_hosted_job(
            locked_import.organization,
            payload,
            idempotency_key=f"benchmark-{action}:{locked_import.id}:{uuid.uuid4()}",
            workspace=locked_import.workspace,
        )
        if action == "parity":
            locked_import.parity_job = job
            locked_import.status = BenchmarkImportStatus.CHECKING_PARITY
            locked_import.job_failure = None
            locked_import.save(
                update_fields=[
                    "runtime_config",
                    "parity_job",
                    "status",
                    "job_failure",
                    "updated_at",
                ]
            )
        else:
            locked_import.lock_job = job
            locked_import.status = BenchmarkImportStatus.LOCKING
            locked_import.job_failure = None
            locked_import.save(
                update_fields=[
                    "name",
                    "lock_job",
                    "status",
                    "job_failure",
                    "updated_at",
                ]
            )

    retry_cfg = job.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(job.id),
            base_url,
            retry_cfg["max_infrastructure_attempts"],
            retry_cfg["initial_backoff_seconds"],
            retry_cfg["max_backoff_seconds"],
        )
    except HostedHarnessError as exc:
        _revert_failed_dispatch(
            locked_import.id,
            job.id,
            action=action,
            previous_status=previous_status,
            previous_runtime_config=previous_runtime_config,
            previous_name=previous_name,
            previous_job_id=(
                previous_parity_job_id if action == "parity" else previous_lock_job_id
            ),
            code=exc.code,
            message=exc.message,
            stage="checking_parity" if action == "parity" else "locking",
        )
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "benchmark_worker_dispatch_failed",
            import_id=str(locked_import.id),
            job_id=str(job.id),
            action=action,
            error_type=type(exc).__name__,
        )
        _revert_failed_dispatch(
            locked_import.id,
            job.id,
            action=action,
            previous_status=previous_status,
            previous_runtime_config=previous_runtime_config,
            previous_name=previous_name,
            previous_job_id=(
                previous_parity_job_id if action == "parity" else previous_lock_job_id
            ),
            code="benchmark_scheduler_unavailable",
            message="Hosted harness scheduler is unavailable",
            stage="checking_parity" if action == "parity" else "locking",
        )
        raise HostedHarnessError(
            "benchmark_scheduler_unavailable",
            "Hosted harness scheduler is unavailable",
            status_code=503,
            retryable=True,
        ) from exc

    return locked_import


def _revert_failed_dispatch(
    import_id: uuid.UUID,
    job_id: uuid.UUID,
    *,
    action: Literal["parity", "seal"],
    previous_status: str,
    previous_runtime_config: dict[str, Any],
    previous_name: str,
    previous_job_id: uuid.UUID | None,
    code: str,
    message: str,
    stage: str,
) -> None:
    """Roll back an unscheduled dispatch without clobbering an already-running worker job."""
    now = timezone.now()
    failure = {
        "domain": "infrastructure",
        "stage": stage,
        "code": code,
        "message": message,
    }
    with transaction.atomic():
        updated = HostedHarnessJob.no_workspace_objects.filter(
            id=job_id,
            state=HostedHarnessJob.State.QUEUED,
        ).update(
            state=HostedHarnessJob.State.FAILED,
            current_stage=HostedHarnessJob.State.FAILED,
            failure=failure,
            terminal_at=now,
            content_updated_at=now,
            updated_at=now,
        )
        if not updated:
            return
        restore_fields: dict[str, Any] = {
            "status": previous_status,
            "job_failure": {"code": code, "message": message, "stage": stage},
            "updated_at": now,
        }
        if action == "parity":
            restore_fields["parity_job_id"] = previous_job_id
            restore_fields["runtime_config"] = previous_runtime_config
            HarnessBenchmarkImport.no_workspace_objects.filter(
                id=import_id, parity_job_id=job_id
            ).update(**restore_fields)
        else:
            restore_fields["lock_job_id"] = previous_job_id
            restore_fields["name"] = previous_name
            HarnessBenchmarkImport.no_workspace_objects.filter(
                id=import_id, lock_job_id=job_id
            ).update(**restore_fields)


def run_benchmark_parity_check(
    benchmark_import: HarnessBenchmarkImport,
    *,
    runtime_config: Mapping[str, Any] | None = None,
    endpoint_base_url: str | None = None,
) -> HarnessBenchmarkImport:
    """Dispatch E2B reference-trajectory parity check for ``benchmark_import`` (Step 3)."""
    return _dispatch_benchmark_worker_job(
        benchmark_import,
        action="parity",
        endpoint_base_url=endpoint_base_url,
        runtime_config=runtime_config,
    )


def apply_benchmark_parity_fix(
    benchmark_import: HarnessBenchmarkImport,
    *,
    action: str,
    endpoint_base_url: str | None = None,
) -> HarnessBenchmarkImport:
    """Reset runtime_config cleanly to upstream and dispatch a fresh E2B parity check."""
    if benchmark_import.status == BenchmarkImportStatus.LOCKED:
        raise HostedHarnessError(
            "benchmark_import_locked",
            "This benchmark import is already locked and immutable.",
            status_code=409,
        )
    if (
        benchmark_import.status == BenchmarkImportStatus.CHECKING_PARITY
        and _is_job_actively_in_flight(benchmark_import.parity_job)
    ) or (
        benchmark_import.status == BenchmarkImportStatus.LOCKING
        and _is_job_actively_in_flight(benchmark_import.lock_job)
    ):
        raise HostedHarnessError(
            "benchmark_job_in_progress",
            "A benchmark worker job is already in progress for this import.",
            status_code=409,
        )
    if action not in SUPPORTED_PARITY_FIX_ACTIONS:
        raise HostedHarnessError(
            "unsupported_parity_fix",
            f"Unsupported parity fix action {action!r}.",
            status_code=400,
        )
    report = benchmark_import.parity_report or {}
    mismatch = report.get("mismatch")
    if not isinstance(mismatch, dict) or not mismatch.get("config_key"):
        raise HostedHarnessError(
            "no_parity_fix_available",
            "No parity mismatch fix is available for this benchmark import.",
            status_code=409,
        )

    return _dispatch_benchmark_worker_job(
        benchmark_import,
        action="parity",
        endpoint_base_url=endpoint_base_url,
        reset_runtime_to_upstream=True,
    )


# --- Release finalization & split assignment ---------------------------------------------------


def _task_split_map_from_sealed(
    suite_manifest: Mapping[str, Any],
    personas: list[dict[str, Any]],
) -> dict[str, str]:
    split_map: dict[str, str] = {}
    for entry in suite_manifest.get("scenarios") or ():
        if isinstance(entry, Mapping):
            key = str(entry.get("key") or entry.get("task_id") or "").strip()
            split = str(entry.get("split") or "").strip().lower()
            if key and split in ("train", "validation", "test"):
                split_map[key] = split
    for persona in personas:
        if isinstance(persona, Mapping):
            key = str(persona.get("scenario_key") or persona.get("name") or "").strip()
            split = str(persona.get("split") or "").strip().lower()
            if (
                key
                and key not in split_map
                and split in ("train", "validation", "test")
            ):
                split_map[key] = split
    return split_map


def _assign_locked_splits(
    spec: BenchmarkSpec,
    scenarios: list[HostedHarnessScenario],
    *,
    locked_version: HarnessLockedVersion,
    task_splits: Mapping[str, str] | None = None,
) -> tuple[int, int]:
    """Assign splits strictly by task pool: official test tasks NEVER enter TRAIN."""
    split_lookup = dict(task_splits or {})
    per_scenario: list[tuple[HostedHarnessScenario, str]] = []
    train_actual = 0
    test_actual = 0
    for row in scenarios:
        declared = split_lookup.get(row.scenario_key)
        is_train = not spec.test_only and (
            declared == "train"
            or (declared is None and _is_train_task_id(spec, row.scenario_key))
        )
        if is_train:
            per_scenario.append((row, TaskSplit.TRAIN))
            train_actual += 1
        else:
            per_scenario.append((row, TaskSplit.TEST))
            test_actual += 1

    HarnessTaskSplit.no_workspace_objects.bulk_create(
        [
            HarnessTaskSplit(
                scenario=row,
                split=split_value,
                first_locked_version=locked_version,
            )
            for row, split_value in per_scenario
        ]
    )
    HarnessLockedVersionMember.no_workspace_objects.bulk_create(
        [
            HarnessLockedVersionMember(
                locked_version=locked_version,
                scenario=row,
                split=split_value,
            )
            for row, split_value in per_scenario
        ]
    )
    return train_actual, test_actual


def assert_import_ready_to_lock(
    locked_import: HarnessBenchmarkImport,
    *,
    allow_locking_status: bool = False,
) -> None:
    if locked_import.status == BenchmarkImportStatus.LOCKED:
        raise HostedHarnessError(
            "benchmark_import_locked",
            "This benchmark import is already locked and immutable.",
            status_code=409,
        )
    if (
        locked_import.status == BenchmarkImportStatus.CHECKING_PARITY
        and _is_job_actively_in_flight(locked_import.parity_job)
    ):
        raise HostedHarnessError(
            "parity_check_in_progress",
            "Wait for the active parity check to complete before locking.",
            status_code=409,
        )
    if (
        not allow_locking_status
        and locked_import.status == BenchmarkImportStatus.LOCKING
        and _is_job_actively_in_flight(locked_import.lock_job)
    ):
        raise HostedHarnessError(
            "benchmark_lock_in_progress",
            "A lock job is already running for this benchmark import.",
            status_code=409,
        )
    report = locked_import.parity_report or {}
    verification_mode = str(report.get("verification_mode") or "").strip()
    if (
        not locked_import.parity_matched
        or not report.get("is_matched")
        or not report.get("known_failure_matched")
        or report.get("upstream_revision") != locked_import.upstream_revision
        or verification_mode not in VALID_VERIFICATION_MODES
    ):
        raise HostedHarnessError(
            "parity_not_matched",
            (
                "Parity check must pass for this exact upstream revision "
                "(including the known failure trajectory and a valid verification mode) "
                "before locking."
            ),
            status_code=409,
        )
    if not (locked_import.selected_task_ids or []):
        raise HostedHarnessError(
            "invalid_task_selection",
            "Benchmark import has no selected tasks to lock.",
            status_code=400,
        )


def lock_benchmark_import(
    benchmark_import: HarnessBenchmarkImport,
    *,
    user: Any = None,
    name: str | None = None,
    endpoint_base_url: str | None = None,
) -> HarnessBenchmarkImport:
    """Dispatch the E2B sealing worker job for a parity-verified benchmark import (Step 4)."""
    del user
    return _dispatch_benchmark_worker_job(
        benchmark_import,
        action="seal",
        endpoint_base_url=endpoint_base_url,
        name=name,
    )


def finalize_locked_benchmark_import(
    locked_import: HarnessBenchmarkImport,
    *,
    env_digest: str,
    env_object_key: str,
    env_manifest: dict[str, Any],
    tools_doc: list[dict[str, Any]],
    policy_doc: dict[str, Any],
    suite_digest: str,
    suite_object_key: str,
    suite_manifest: dict[str, Any],
    personas: list[dict[str, Any]],
    task_docs: Mapping[str, tuple[str, str]],
    selected_tasks: list[str],
    parity_summary: dict[str, Any],
    final_name: str | None = None,
    user: Any = None,
) -> HarnessBenchmarkImport:
    """Register sealed E2B benchmark releases and create the locked environment composition.

    Caller holds the DB transaction and row lock on ``locked_import``, and has already
    verified and uploaded both `.tar.gz` release archives outside the transaction.
    """
    spec = get_benchmark_spec(
        locked_import.benchmark_id,
        organization=locked_import.organization,
    )
    resolved_name = (
        str(final_name).strip()[:255]
        if final_name and str(final_name).strip()
        else locked_import.name
    )

    with owned_by_organization(locked_import.organization):
        env_release, _ = HarnessEnvironmentRelease.no_workspace_objects.get_or_create(
            organization=locked_import.organization,
            digest=env_digest,
            defaults={
                "name": locked_import.release_id,
                "object_key": env_object_key,
                "manifest": env_manifest,
                "tools": tools_doc,
                "policy": policy_doc,
            },
        )
        suite_release, _ = HarnessSuiteRelease.no_workspace_objects.get_or_create(
            organization=locked_import.organization,
            digest=suite_digest,
            defaults={
                "name": f"{locked_import.release_id}-suite",
                "environment": env_release,
                "object_key": suite_object_key,
                "manifest": suite_manifest,
                "personas": personas,
            },
        )

    now = timezone.now()
    agent_config = {
        "name": resolved_name,
        "instructions": (
            f"Public benchmark runner for {spec.name} ({locked_import.release_id})."
        ),
        "model": "vertex_ai/gemini-2.5-flash",
    }
    definition = AgentDefinition.no_workspace_objects.create(
        agent_name=resolved_name,
        agent_type="text",
        inbound=True,
        description=agent_config["instructions"],
        model=agent_config["model"],
        organization=locked_import.organization,
        workspace=locked_import.workspace,
    )
    agent_version = definition.create_version(
        description=f"Public benchmark runner ({locked_import.release_id})",
        commit_message=(
            f"Locked public benchmark {spec.id}@{locked_import.upstream_revision}"
        ),
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    binding = hosted_agent_binding(agent_version, agent_config, env_release.digest)

    try:
        run_test, provisioned_scenarios, _def = provision_alk_sim_run_test(
            locked_import.organization,
            workspace=locked_import.workspace,
            name=resolved_name,
            personas=[
                {k: v for k, v in persona.items() if k != "scenario_key"}
                for persona in personas
            ],
            agent_definition=definition,
            modality="text",
        )
    except ALKSimulateIngestionError as exc:
        raise HostedHarnessError(
            "benchmark_provision_failed", str(exc), status_code=500
        ) from exc

    dataset = (
        provisioned_scenarios[0].dataset if len(provisioned_scenarios) == 1 else None
    )
    dataset_rows = (
        list(dataset.row_set.filter(deleted=False).order_by("order", "id"))
        if dataset is not None
        else []
    )
    if dataset is None or len(dataset_rows) != len(selected_tasks):
        raise HostedHarnessError(
            "scenario_provision_count_mismatch",
            "Benchmark task rows were not provisioned.",
            status_code=500,
        )
    run_test.agent_version = agent_version
    run_test.save(update_fields=["agent_version", "updated_at"])

    task_splits = _task_split_map_from_sealed(suite_manifest, personas)
    actual_train_count = 0
    actual_val_count = 0
    for tid in selected_tasks:
        if spec.test_only:
            continue
        declared = task_splits.get(tid)
        if declared == "train" or (declared is None and _is_train_task_id(spec, tid)):
            actual_train_count += 1
        elif declared == "validation" or (
            declared is None and _is_validation_task_id(spec, tid)
        ):
            actual_val_count += 1
    actual_test_count = len(selected_tasks) - actual_train_count - actual_val_count
    actual_held_out_count = len(selected_tasks) - actual_train_count
    actual_splits: dict[str, int] = {
        "train": actual_train_count,
        "test": actual_test_count,
    }
    if actual_val_count > 0:
        actual_splits["validation"] = actual_val_count
    actual_test_only = spec.test_only or actual_train_count == 0
    actual_rl_allowed = not actual_test_only
    runtime_cfg = dict(locked_import.runtime_config or {})
    runtime_max_turns = runtime_cfg.get("max_turns")
    timeout_seconds = int(runtime_cfg.get("timeout_seconds", 180))

    source_mode = (
        parity_summary.get("source_mode")
        or env_manifest.get("source_mode")
        or _default_source_mode(spec)
    )
    world_runtime = (
        parity_summary.get("world_runtime")
        or env_manifest.get("world_runtime")
        or _default_world_runtime(spec)
    )

    benchmark_metadata = {
        "source": "public_benchmark",
        "category": spec.category,
        "runner_kind": spec.runner_kind,
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "import_id": str(locked_import.id),
        "benchmark_id": spec.id,
        "benchmark_name": spec.name,
        "release_id": locked_import.release_id,
        "upstream": spec.upstream,
        "upstream_url": spec.upstream_url,
        "upstream_revision": locked_import.upstream_revision,
        "license": spec.license,
        "grader_kind": spec.grader_kind,
        "grader_label": spec.grader_label,
        "metric_name": spec.metric_name,
        "repeats": locked_import.repeats,
        "task_count": len(selected_tasks),
        "upstream_total_tasks": (
            actual_test_count
            if not locked_import.is_subset and actual_test_count > 0
            else locked_import.upstream_total_tasks
        ),
        "task_selection_mode": locked_import.task_selection_mode,
        "is_subset": locked_import.is_subset,
        "subset_label": locked_import.subset_label or None,
        "splits": actual_splits,
        "test_only": actual_test_only,
        "rl_allowed": actual_rl_allowed,
        "rl_message": (
            TEST_ONLY_RL_MESSAGE if actual_test_only else RL_TRAIN_SPLIT_MESSAGE
        ),
        "agent_type": spec.agent_type,
        "is_locked": True,
        "immutable": True,
        "runtime_config": runtime_cfg,
        **spec.determinism_metadata(repeats=locked_import.repeats),
        "parity": parity_summary,
        "environment_release_id": str(env_release.id),
        "environment_release_digest": env_release.digest,
        "suite_release_id": str(suite_release.id),
        "suite_release_digest": suite_release.digest,
        "supersedes_environment_id": (
            str(locked_import.supersedes_environment_id)
            if locked_import.supersedes_environment_id
            else None
        ),
        "locked_at": now.isoformat(),
        "frozen_summary": _frozen_summary(spec, locked_import),
    }

    from simulate.serializers.harness_job import HarnessJobCreateSerializer

    canonical_retry = dict(
        HarnessJobCreateSerializer().fields["retry"].run_validation({})
    )
    payload = {
        "source": {
            "kind": "public_benchmark",
            "repository": spec.upstream,
            "ref": locked_import.upstream_revision,
        },
        "agent": {"connector": HOSTED_AGENT, "config": agent_config},
        "artifacts": {
            "level": "full",
            "max_artifact_bytes": settings.HARNESS_MAX_ARTIFACT_BYTES,
        },
        "runtime": {
            "parallelism": 1,
            "max_duration_seconds": max(timeout_seconds, 360),
        },
        "retry": canonical_retry,
        "scenario_count": len(selected_tasks),
        "seed": secrets.randbits(SEED_BITS),
        "metadata": {
            "name": resolved_name,
            "domain": spec.domain,
            "runtime_config": runtime_cfg,
            "release_composition": {
                "environment": [
                    {
                        "digest": env_release.digest,
                        "name": env_release.name,
                        "object_key": env_release.object_key,
                    }
                ],
                "suite": {
                    "digest": suite_release.digest,
                    "name": suite_release.name,
                    "object_key": suite_release.object_key,
                },
                "binding": binding,
                "alignment": None,
                "binding_proof": None,
                "trajectories": {},
            },
            "benchmark_release": benchmark_metadata,
        },
    }

    job, _ = create_hosted_job(
        locked_import.organization,
        payload,
        idempotency_key=f"benchmark-import:{locked_import.id}",
        workspace=locked_import.workspace,
        state=HostedHarnessJob.State.COMPLETED,
    )
    job.name = resolved_name
    job.run_test = run_test
    job.current_stage = "completed"
    job.terminal_at = now
    job.content_updated_at = now
    job.save(
        update_fields=[
            "name",
            "run_test",
            "current_stage",
            "terminal_at",
            "content_updated_at",
            "updated_at",
        ]
    )

    scenario_rows = HostedHarnessScenario.no_workspace_objects.bulk_create(
        [
            HostedHarnessScenario(
                job=job,
                scenario_key=task_id,
                scenario=provisioned_scenarios[0],
                dataset_row=dataset_row,
                number=index,
                name=task_id,
                use_case=spec.domain,
                instruction=task_docs.get(task_id, ("", ""))[0],
                tests=task_docs.get(task_id, ("", ""))[1],
                folder=f"scenarios/{safe_task_slug(task_id)}",
                max_turns=(
                    int(runtime_max_turns) if runtime_max_turns is not None else None
                ),
            )
            for index, (task_id, dataset_row) in enumerate(
                zip(selected_tasks, dataset_rows, strict=True), start=1
            )
        ]
    )

    landed = land_release_pair(job)
    job.agent_version = agent_version
    job.environment_version = landed.environment
    job.suite_version = landed.suite
    job.save(
        update_fields=[
            "agent_version",
            "environment_version",
            "suite_version",
            "updated_at",
        ]
    )
    locked_version = HarnessLockedVersion.no_workspace_objects.create(
        environment=job,
        environment_version=landed.environment,
        suite_version=landed.suite,
        label=locked_import.release_id[:32],
        locked_at=now,
        locked_by=user if getattr(user, "is_authenticated", False) else None,
        train_count=actual_train_count,
        test_count=actual_held_out_count,
    )
    _assign_locked_splits(
        spec,
        scenario_rows,
        locked_version=locked_version,
        task_splits=task_splits,
    )

    locked_import.name = resolved_name
    locked_import.selected_task_ids = list(selected_tasks)
    locked_import.splits = actual_splits
    locked_import.test_only = actual_test_only
    if not locked_import.is_subset and actual_test_count > 0:
        locked_import.upstream_total_tasks = actual_test_count
    locked_import.status = BenchmarkImportStatus.LOCKED
    locked_import.locked_environment_release = env_release
    locked_import.locked_suite_release = suite_release
    locked_import.environment_job = job
    locked_import.locked_at = now
    locked_import.job_failure = None
    locked_import.save(
        update_fields=[
            "name",
            "selected_task_ids",
            "splits",
            "test_only",
            "upstream_total_tasks",
            "status",
            "locked_environment_release",
            "locked_suite_release",
            "environment_job",
            "locked_at",
            "job_failure",
            "updated_at",
        ]
    )
    return locked_import


# --- Run-time benchmark verdict validator & writer (delegated to public_benchmark_runtime) ----


def grade_benchmark_trial(
    environment_job: HostedHarnessJob | None,
    call_entry: Any,
    *,
    verdict: Mapping[str, Any] | None = None,
    artifacts: Mapping[str, Any] | None = None,
    scenario_key: str | None = None,
    save: bool = True,
    trusted_runner_receipt: bool = False,
) -> dict[str, Any] | None:
    """Validate and store a hosted benchmark trial verdict on ``call_metadata['benchmark_grader']``.

    Platform NEVER runs ALK graders or spawns subprocesses in-process.
    """
    meta = benchmark_release_metadata(environment_job)
    spec = (
        _resolve_public_benchmark_spec(str(meta.get("benchmark_id") or ""))
        if meta is not None
        else None
    )
    return grade_benchmark_trial_impl(
        environment_job,
        call_entry,
        meta=meta,
        spec=spec,
        verdict=verdict,
        artifacts=artifacts,
        scenario_key=scenario_key,
        save=save,
        trusted_runner_receipt=trusted_runner_receipt,
    )


def grade_benchmark_run(
    environment_job: HostedHarnessJob,
    run_job: HostedHarnessJob,
) -> int:
    """Grade every trial of ``run_job`` with ``environment_job``'s locked benchmark grader."""
    if not is_public_benchmark_environment(environment_job):
        return 0
    if run_job.test_execution_id is None:
        return 0
    graded_count = 0
    calls = CallExecution.no_workspace_objects.filter(
        test_execution_id=run_job.test_execution_id,
        deleted=False,
    )
    for call in calls:
        verdict = grade_benchmark_trial(environment_job, call)
        if verdict is not None:
            graded_count += 1
    return graded_count


# --- Read, immutability, release gallery & RL enforcement helpers ------------------------------


def benchmark_release_metadata(job: HostedHarnessJob | None) -> dict[str, Any] | None:
    """Extract structured ``benchmark_release`` metadata from a locked benchmark environment."""
    if job is None:
        return None
    metadata = (job.payload or {}).get("metadata") or {}
    release = metadata.get("benchmark_release")
    if isinstance(release, dict) and release.get("benchmark_id"):
        copied = dict(release)
        spec = _resolve_public_benchmark_spec(str(copied["benchmark_id"]))
        raw_parity = copied.get("parity")
        parity: Mapping[str, Any] = (
            raw_parity if isinstance(raw_parity, Mapping) else {}
        )
        copied.setdefault(
            "category",
            spec.category if spec is not None else "",
        )
        copied.setdefault(
            "runner_kind",
            spec.runner_kind if spec is not None else "",
        )
        copied.setdefault(
            "source_mode",
            parity.get("source_mode") or SOURCE_MODE_BUNDLED_FIXTURES,
        )
        copied.setdefault("world_runtime", parity.get("world_runtime"))
        return copied
    return None


def benchmark_release_summary_for_release(
    release: HarnessEnvironmentRelease,
) -> dict[str, Any] | None:
    """Extract benchmark release metadata from a ``HarnessEnvironmentRelease`` for Release Gallery."""
    manifest = release.manifest or {}
    if manifest.get("source") != "public_benchmark" or not manifest.get("benchmark_id"):
        return None
    raw_parity = manifest.get("parity")
    parity: Mapping[str, Any] = raw_parity if isinstance(raw_parity, Mapping) else {}
    benchmark_id = str(manifest["benchmark_id"])
    spec = _resolve_public_benchmark_spec(benchmark_id)
    raw_upstream_total = manifest.get("upstream_total_tasks")
    if raw_upstream_total is None:
        raw_upstream_total = spec.upstream_total_tasks if spec is not None else None
    return {
        "source": "public_benchmark",
        "category": str(
            manifest.get("category") or (spec.category if spec is not None else "")
        ),
        "runner_kind": str(
            manifest.get("runner_kind")
            or (spec.runner_kind if spec is not None else "")
        ),
        "source_mode": manifest.get("source_mode")
        or parity.get("source_mode")
        or SOURCE_MODE_BUNDLED_FIXTURES,
        "world_runtime": manifest.get("world_runtime") or parity.get("world_runtime"),
        "is_locked": bool(manifest.get("is_locked", True)),
        "benchmark_id": benchmark_id,
        "benchmark_name": str(manifest.get("benchmark_name") or release.name),
        "release_id": str(manifest.get("release_id") or release.name),
        "upstream": str(manifest.get("upstream") or ""),
        "upstream_url": str(manifest.get("upstream_url") or ""),
        "upstream_revision": str(manifest.get("upstream_revision") or ""),
        "upstream_total_tasks": (
            int(raw_upstream_total) if raw_upstream_total is not None else None
        ),
        "license": str(manifest.get("license") or ""),
        "grader_kind": str(manifest.get("grader_kind") or ""),
        "grader_label": str(manifest.get("grader_label") or ""),
        "metric_name": str(manifest.get("metric_name") or ""),
        "repeats": int(manifest.get("repeats") or 1),
        "is_subset": bool(manifest.get("is_subset")),
        "subset_label": manifest.get("subset_label") or None,
        "splits": dict(manifest.get("splits") or {}),
        "test_only": bool(manifest.get("test_only")),
        "rl_allowed": bool(manifest.get("rl_allowed", not manifest.get("test_only"))),
        "rl_message": manifest.get("rl_message"),
        "determinism": str(manifest.get("determinism") or "deterministic"),
        "determinism_note": str(manifest.get("determinism_note") or ""),
        "non_deterministic_pinning": manifest.get("non_deterministic_pinning"),
        "parity": manifest.get("parity"),
    }


def is_public_benchmark_environment(job: HostedHarnessJob | None) -> bool:
    return benchmark_release_metadata(job) is not None


def assert_benchmark_mutable(job: HostedHarnessJob | None) -> None:
    """Refuse rename, delete, scenario archive/restore, draft edits, or composition edits."""
    if is_public_benchmark_environment(job):
        raise HostedHarnessError(
            "benchmark_release_immutable",
            "Public benchmark releases are locked and immutable.",
            status_code=409,
        )


def enforce_benchmark_run_repeats(
    environment: HostedHarnessJob, trials: int | None
) -> int:
    """Enforce frozen ``repeats`` on a locked public benchmark run."""
    meta = benchmark_release_metadata(environment)
    if meta is None:
        return int(trials or 1)
    frozen_repeats = int(meta.get("repeats") or 1)
    if trials is None:
        return frozen_repeats
    if int(trials) != frozen_repeats:
        raise HostedHarnessError(
            "benchmark_repeats_locked",
            (
                f"This locked benchmark release requires exactly {frozen_repeats} "
                f"repeat(s) so scores stay comparable with upstream (got {trials})."
            ),
            status_code=400,
        )
    return frozen_repeats


def superseded_latest_environment_ids(
    jobs: Iterable[HostedHarnessJob],
) -> set[uuid.UUID]:
    """Batch-fetch environment IDs whose latest upstream revision is already locked (avoids N+1)."""
    candidate_pairs: dict[uuid.UUID, tuple[str, str]] = {}
    org_ids: set[Any] = set()
    for job in jobs:
        meta = benchmark_release_metadata(job)
        if meta is None:
            continue
        spec = _resolve_public_benchmark_spec(str(meta.get("benchmark_id") or ""))
        if (
            spec is None
            or str(meta.get("upstream_revision") or "") == spec.latest_revision
        ):
            continue
        candidate_pairs[job.id] = (spec.id, spec.latest_revision)
        org_ids.add(job.organization_id)

    if not candidate_pairs:
        return set()

    rows = HarnessBenchmarkImport.no_workspace_objects.filter(
        organization_id__in=org_ids,
        supersedes_environment_id__in=list(candidate_pairs),
        status=BenchmarkImportStatus.LOCKED,
        deleted=False,
    ).values_list("supersedes_environment_id", "benchmark_id", "upstream_revision")

    superseded: set[uuid.UUID] = set()
    for env_id, bench_id, rev in rows:
        expected = candidate_pairs.get(env_id)
        if expected == (bench_id, rev):
            superseded.add(env_id)
    return superseded


def benchmark_upstream_update(
    job: HostedHarnessJob | None,
    *,
    superseded_ids: Collection[uuid.UUID] | None = None,
) -> dict[str, Any] | None:
    """Return a single upstream update notice when a newer revision exists and is not yet imported."""
    meta = benchmark_release_metadata(job)
    if meta is None or job is None:
        return None
    spec = _resolve_public_benchmark_spec(str(meta.get("benchmark_id") or ""))
    if spec is None:
        return None
    current_revision = str(meta.get("upstream_revision") or "")
    if not current_revision or current_revision == spec.latest_revision:
        return None

    if superseded_ids is not None:
        if job.id in superseded_ids:
            return None
    else:
        already_imported = HarnessBenchmarkImport.no_workspace_objects.filter(
            organization_id=job.organization_id,
            supersedes_environment_id=job.id,
            benchmark_id=spec.id,
            upstream_revision=spec.latest_revision,
            status=BenchmarkImportStatus.LOCKED,
            deleted=False,
        ).exists()
        if already_imported:
            return None

    next_release_id = _compute_release_id(
        spec,
        spec.latest_revision,
        is_subset=bool(meta.get("is_subset")),
        selected_count=int(meta.get("task_count") or spec.upstream_total_tasks),
    )
    return {
        "available": True,
        "benchmark_id": spec.id,
        "benchmark_name": spec.name,
        "current_revision": current_revision,
        "upstream_revision": spec.latest_revision,
        "release_id": next_release_id,
        "not_comparable": True,
        "not_comparable_label": "Not comparable",
        "action_label": "Import new release",
        "summary": (
            f"Upstream {spec.name} updated from {current_revision} to "
            f"{spec.latest_revision}. Import as a new locked release; scores are not "
            "comparable across upstream revisions."
        ),
    }


def _extract_benchmark_meta(job_or_release: Any) -> Mapping[str, Any] | None:
    if isinstance(job_or_release, HostedHarnessJob):
        return benchmark_release_metadata(job_or_release)
    if isinstance(job_or_release, HarnessEnvironmentRelease):
        manifest = job_or_release.manifest or {}
        if manifest.get("source") == "public_benchmark":
            return manifest
        return None
    if isinstance(job_or_release, HarnessBenchmarkImport):
        return {
            "benchmark_id": job_or_release.benchmark_id,
            "test_only": job_or_release.test_only,
            "rl_allowed": not job_or_release.test_only,
        }
    if isinstance(job_or_release, Mapping):
        return job_or_release
    return None


def assert_benchmark_rl_allowed(job_or_release: Any) -> None:
    """Refuse RL training on test-only public benchmark releases."""
    meta = _extract_benchmark_meta(job_or_release)
    if meta is None:
        return
    if bool(meta.get("test_only")) or meta.get("rl_allowed") is False:
        raise HostedHarnessError(
            "benchmark_test_only",
            TEST_ONLY_RL_MESSAGE,
            status_code=403,
        )


# --- Official benchmark score computation (strictly separate from Future AGI evals) ------------


def _extract_grader_verdict(
    row: Any, expected_grader_kind: str
) -> Mapping[str, Any] | None:
    """Extract dedicated benchmark grader verdict from a trial row; NEVER read Future AGI result_outcome."""
    if not expected_grader_kind:
        return None
    candidates: list[Any] = []
    if isinstance(row, Mapping):
        if "benchmark_grader" in row:
            candidates.append(row.get("benchmark_grader"))
        if isinstance(row.get("call_metadata"), Mapping):
            candidates.append(row["call_metadata"].get("benchmark_grader"))
        if isinstance(row.get("receipt_body"), Mapping):
            candidates.append(row["receipt_body"].get("benchmark_grader"))
        if isinstance(row.get("evaluator_results"), Mapping):
            candidates.append(row["evaluator_results"].get(expected_grader_kind))
        if row.get("grader_kind") == expected_grader_kind and (
            "passed" in row or "errored" in row
        ):
            candidates.append(row)
    else:
        call_meta = getattr(row, "call_metadata", None)
        if isinstance(call_meta, Mapping):
            candidates.append(call_meta.get("benchmark_grader"))
        eval_results = getattr(row, "evaluator_results", None)
        if isinstance(eval_results, Mapping):
            candidates.append(eval_results.get(expected_grader_kind))

    for candidate in candidates:
        if not isinstance(candidate, Mapping):
            continue
        kind = candidate.get("grader_kind")
        if kind is not None and str(kind) != expected_grader_kind:
            continue
        if "passed" in candidate or "errored" in candidate:
            return candidate
    return None


def compute_run_official_benchmark_score(
    job: HostedHarnessJob,
    run_job: HostedHarnessJob | None,
    call_rows: Iterable[Any] | None = None,
    *,
    selected_keys: Iterable[str] | None = None,
    repeats: int | None = None,
) -> dict[str, Any] | None:
    """Compute official ``pass^k`` / ``pass@1`` strictly from recorded benchmark grader verdicts.

    Uses the frozen benchmark release's ``repeats`` (unless explicitly overridden for unit math),
    NEVER reads or falls back to Future AGI's ``result_outcome``, counts errored trials as failed
    (NEVER drops errored trials so crashing agents cannot inflate scores), and excludes ungraded trials.
    """
    meta = benchmark_release_metadata(job)
    if meta is None:
        return None

    expected_grader_kind = str(meta.get("grader_kind") or "").strip()
    grader_label = str(meta.get("grader_label") or "benchmark grader")
    metric_name = str(meta.get("metric_name") or "pass@1")
    k = int(repeats if repeats is not None else meta.get("repeats") or 1)

    grouped_verdicts: dict[str, list[bool]] = {}
    ungraded_trials = 0
    errored_trials = 0
    seen_keys: list[str] = []

    for row in call_rows or ():
        key = (
            str(row.get("scenario_key") or row.get("task_id") or "")
            if isinstance(row, Mapping)
            else str(
                getattr(row, "scenario_key", None)
                or getattr(getattr(row, "scenario", None), "scenario_key", None)
                or ""
            )
        )
        if not key:
            continue
        if key not in seen_keys:
            seen_keys.append(key)
        verdict = _extract_grader_verdict(row, expected_grader_kind)
        if verdict is None:
            ungraded_trials += 1
            continue
        if bool(verdict.get("errored")):
            errored_trials += 1
            grouped_verdicts.setdefault(key, []).append(False)
            continue
        if str(verdict.get("grading_status") or "") == "ungraded" or bool(
            verdict.get("nl_assertions_ungraded")
        ):
            ungraded_trials += 1
            continue
        if not isinstance(verdict.get("passed"), bool):
            ungraded_trials += 1
            continue
        grouped_verdicts.setdefault(key, []).append(verdict["passed"])

    all_task_keys = list(selected_keys) if selected_keys is not None else seen_keys
    total_tasks = len(all_task_keys) if all_task_keys else len(grouped_verdicts)

    task_scores: list[float] = []
    passed_tasks = 0
    graded_tasks = 0

    for key in all_task_keys or list(grouped_verdicts):
        trials = grouped_verdicts.get(key)
        if not trials:
            continue
        n = len(trials)
        c = sum(1 for passed in trials if passed)
        if metric_name == "pass^k":
            if n < k:
                continue
            task_score = math.comb(c, k) / math.comb(n, k)
            task_passed = c == n if n == k else c >= k
        else:
            task_score = c / n
            task_passed = c == n if n == 1 else (c / n) >= 1.0
        graded_tasks += 1
        task_scores.append(task_score)
        if task_passed:
            passed_tasks += 1

    if graded_tasks == 0:
        score: float | None = None
        grading_status = "ungraded"
        note = (
            f"No {grader_label} verdicts recorded yet for this run. "
            "Official benchmark scores never fall back to Future AGI evaluations."
        )
    else:
        score = round(sum(task_scores) / graded_tasks, 6)
        grading_status = (
            "graded"
            if ungraded_trials == 0
            and errored_trials == 0
            and graded_tasks == total_tasks
            else "partial"
        )
        note = (
            f"Official {meta['benchmark_name']} {metric_name} (k={k}) score computed "
            f"exclusively by {grader_label} — kept separate from Future AGI evaluations."
        )

    is_subset = bool(meta.get("is_subset"))
    subset_label = str(meta.get("subset_label") or "") or None
    return {
        "benchmark_id": str(meta["benchmark_id"]),
        "benchmark_name": str(meta["benchmark_name"]),
        "release_id": str(meta["release_id"]),
        "upstream_revision": str(meta["upstream_revision"]),
        "grader_kind": expected_grader_kind,
        "grader_label": grader_label,
        "metric_name": metric_name,
        "repeats": k,
        "score": score,
        "passed": passed_tasks,
        "total": total_tasks,
        "graded_tasks": graded_tasks,
        "ungraded_trials": ungraded_trials,
        "errored_trials": errored_trials,
        "grading_status": grading_status,
        "is_subset": is_subset,
        "subset_label": subset_label,
        "note": note,
    }
