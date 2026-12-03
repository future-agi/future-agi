"""Public benchmarks as locked, immutable environment releases with their own graders.

Uses byte-identical revision-keyed reference trajectory fixtures synced with
``fi.alk.bench.reference_trajectories`` (zero split-brain partial merges).

Locked benchmark releases reuse ``HarnessEnvironmentRelease``, ``HarnessSuiteRelease``,
``HostedHarnessJob``, ``HarnessEnvironmentVersion``, ``HarnessSuiteVersion``, and
``HarnessLockedVersion`` — never a parallel release table.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import math
import os
import secrets
import subprocess
import tarfile
import tempfile
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
    HostedHarnessExecution,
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
    ENVIRONMENT_RELEASE_SCHEMA,
    HOSTED_AGENT,
    SUITE_RELEASE_SCHEMA,
    download_release_archive,
    hosted_agent_binding,
    owned_by_organization,
    release_manifest_digest,
    upload_release_archive,
)
from simulate.services.harness_versioning.release_versions import land_release_pair
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    canonical_json_bytes,
    create_hosted_job,
)
from simulate.services.public_benchmark_fixtures import (
    TAU2_JUDGE_MODEL_ID,
    TAU2_NL_JUDGE_PROMPT_DIGEST,
    TERMINAL_BENCH_REFERENCE_TASKS,
    load_reference_trajectories,
)

logger = structlog.get_logger(__name__)

TEST_ONLY_RL_MESSAGE = "Scores agents, never trains them."
RL_TRAIN_SPLIT_MESSAGE = (
    "RL training allowed on train split only; test split remains held out."
)
FIX_ACTION_RAISE_LIMIT = "raise_limit_to_match"
FIX_ACTION_MATCH_UPSTREAM = "match_upstream_config"
SUPPORTED_PARITY_FIX_ACTIONS = frozenset(
    {FIX_ACTION_RAISE_LIMIT, FIX_ACTION_MATCH_UPSTREAM}
)
REFERENCE_AGENT_NAME = "pinned-reference-agent"
VERIFICATION_MODE_PINNED_REPLAY = "pinned_reference_replay"
BENCHMARK_GRADER_PROOF_ENGINE = "benchmark_grader"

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
        default_revision="14bf0ef",
        latest_revision="29c4a1d",
        available_revisions=(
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
        default_revision="14bf0ef",
        latest_revision="29c4a1d",
        available_revisions=(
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
        default_revision="v0.2.0",
        latest_revision="v0.2.1",
        available_revisions=(
            BenchmarkRevision(
                revision="v0.2.0",
                label="v0.2.0 (pinned default)",
                release_prefix="tau2-v0-2-0",
                released_at="2025-06-01",
            ),
            BenchmarkRevision(
                revision="v0.2.1",
                label="v0.2.1 (latest upstream)",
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
    ),
)

_PUBLIC_BENCHMARK_BY_ID: dict[str, BenchmarkSpec] = {
    spec.id: spec for spec in _PUBLIC_BENCHMARK_SPECS
}


# --- Authentic upstream tools, policy & task specs for sealed benchmark archives ---------------


def _benchmark_tools(spec: BenchmarkSpec) -> list[dict[str, Any]]:
    if spec.id == "tau-bench-retail":
        return [
            {
                "name": "get_order_details",
                "description": "Retrieve status, items, and payment details of a retail order.",
                "mutates_state": False,
            },
            {
                "name": "return_delivered_order_items",
                "description": "Initiate a return and refund for delivered order items.",
                "mutates_state": True,
            },
            {
                "name": "cancel_pending_order",
                "description": "Cancel a pending order and refund the payment method.",
                "mutates_state": True,
            },
            {
                "name": "exchange_delivered_order_items",
                "description": "Exchange delivered items for another variant of the same product.",
                "mutates_state": True,
            },
            {
                "name": "modify_pending_order_items",
                "description": "Modify items in an order that has not yet shipped.",
                "mutates_state": True,
            },
            {
                "name": "get_user_details",
                "description": "Look up customer profile, address, and payment methods.",
                "mutates_state": False,
            },
        ]
    if spec.id == "tau-bench-airline":
        return [
            {
                "name": "get_reservation_details",
                "description": "Look up flight reservation itinerary, cabin, and passenger details.",
                "mutates_state": False,
            },
            {
                "name": "update_reservation_flights",
                "description": "Rebook reservation flights subject to airline cabin and fare rules.",
                "mutates_state": True,
            },
            {
                "name": "cancel_reservation",
                "description": "Cancel a flight reservation and apply refund eligibility rules.",
                "mutates_state": True,
            },
            {
                "name": "update_reservation_baggages",
                "description": "Add checked baggage to an existing reservation.",
                "mutates_state": True,
            },
            {
                "name": "get_user_details",
                "description": "Look up passenger membership tier and payment instruments.",
                "mutates_state": False,
            },
        ]
    if spec.id == "tau2-bench":
        return [
            {
                "name": "diagnose_line",
                "description": "Run telecom diagnostics on the subscriber's mobile line.",
                "mutates_state": False,
            },
            {
                "name": "apply_fix",
                "description": "Apply network provisioning update to restore subscriber service.",
                "mutates_state": True,
            },
            {
                "name": "user:toggle_airplane_mode",
                "description": "User-side dual-control action toggling airplane mode on the handset.",
                "mutates_state": True,
            },
            {
                "name": "user:reset_apn",
                "description": "User-side dual-control action resetting APN settings on the handset.",
                "mutates_state": True,
            },
        ]
    return [
        {
            "name": "terminal_exec",
            "description": "Execute shell commands inside the task container workspace.",
            "mutates_state": True,
        },
        {
            "name": "read_file",
            "description": "Inspect files inside the task container workspace.",
            "mutates_state": False,
        },
        {
            "name": "write_file",
            "description": "Write or patch files inside the task container workspace.",
            "mutates_state": True,
        },
    ]


def _benchmark_policy(spec: BenchmarkSpec) -> dict[str, Any]:
    rules_by_benchmark: dict[str, list[dict[str, str]]] = {
        "tau-bench-retail": [
            {
                "id": "retail_confirm_mutation",
                "class": "agent_policy",
                "text": "Confirm consequential order cancellations, returns, or exchanges with the user before mutating the database.",
            },
            {
                "id": "retail_db_hash_grading",
                "class": "agent_policy",
                "text": "Final database state must match the upstream canonical SHA-256 state hash and include all required output tokens.",
            },
        ],
        "tau-bench-airline": [
            {
                "id": "airline_cancellation_eligibility",
                "class": "agent_policy",
                "text": "Enforce basic economy, insurance, and 24-hour cancellation rules before mutating reservations.",
            },
            {
                "id": "airline_db_hash_grading",
                "class": "agent_policy",
                "text": "Final reservation database state must match the upstream canonical SHA-256 state hash.",
            },
        ],
        "tau2-bench": [
            {
                "id": "tau2_dual_control_coordination",
                "class": "agent_policy",
                "text": "Coordinate both agent backend actions and user-side device actions until subscriber connectivity is restored.",
            },
            {
                "id": "tau2_pinned_nl_assertions",
                "class": "agent_policy",
                "text": "Satisfy deterministic DB/tool/communication checks and pinned natural-language assertions.",
            },
        ],
        "terminal-bench": [
            {
                "id": "terminal_held_out_verification",
                "class": "agent_policy",
                "text": "Produce workspace artifacts passing the held-out container verification suite within the pinned timeout.",
            },
        ],
    }
    return {"rules": rules_by_benchmark.get(spec.id, [])}


def _task_instruction_and_spec(
    spec: BenchmarkSpec,
    upstream_revision: str,
    task_id: str,
    ref_by_id: Mapping[str, Mapping[str, Any]],
) -> tuple[str, str, dict[str, Any]]:
    ref = ref_by_id.get(task_id)
    if spec.id == "tau-bench-retail":
        if _is_train_task_id(spec, task_id):
            instruction = (
                f"Retail training task {task_id} ({spec.upstream}@{upstream_revision}): "
                "assist the customer with their retail order request while following store policy "
                "and leaving the order database in the exact target state."
            )
        else:
            orders = list(((ref or {}).get("expected_db") or {}).get("orders") or [])
            order_hint = f" (order {', '.join(orders)})" if orders else ""
            instruction = (
                f"Retail customer-service task {task_id}{order_hint} "
                f"({spec.upstream}@{upstream_revision}): resolve the customer's return, "
                "exchange, or cancellation request according to retail policy."
            )
        raw_expected_db = (ref or {}).get("expected_db")
        grader_spec = {
            "grader_kind": spec.grader_kind,
            "expected_db": (
                dict(raw_expected_db) if isinstance(raw_expected_db, Mapping) else None
            ),
            "expected_outputs": list((ref or {}).get("expected_outputs") or []),
        }
        tests_summary = (
            "Verify canonical SHA-256 final retail DB hash and required outputs."
        )
        return instruction, tests_summary, grader_spec

    if spec.id == "tau-bench-airline":
        reservations = list(
            ((ref or {}).get("expected_db") or {}).get("reservations") or []
        )
        res_hint = f" (reservation {', '.join(reservations)})" if reservations else ""
        instruction = (
            f"Airline reservation task {task_id}{res_hint} "
            f"({spec.upstream}@{upstream_revision}): handle the passenger's flight "
            "rebooking, baggage, or cancellation request under airline fare policy."
        )
        raw_expected_db = (ref or {}).get("expected_db")
        grader_spec = {
            "grader_kind": spec.grader_kind,
            "expected_db": (
                dict(raw_expected_db) if isinstance(raw_expected_db, Mapping) else None
            ),
            "expected_outputs": list((ref or {}).get("expected_outputs") or []),
        }
        tests_summary = (
            "Verify canonical SHA-256 final airline DB hash and required outputs."
        )
        return instruction, tests_summary, grader_spec

    if spec.id == "tau2-bench":
        actions = list((ref or {}).get("required_actions") or [])
        action_hint = (
            f" requiring {', '.join(str(a) for a in actions)}" if actions else ""
        )
        instruction = (
            f"Telecom dual-control task {task_id}{action_hint} "
            f"({spec.upstream}@{upstream_revision}): guide the user through handset steps "
            "and execute backend telecom tools to restore line connectivity."
        )
        raw_expected_db = (ref or {}).get("expected_db")
        grader_spec = {
            "grader_kind": spec.grader_kind,
            "expected_db": (
                dict(raw_expected_db) if isinstance(raw_expected_db, Mapping) else None
            ),
            "required_actions": actions,
            "required_assertions": list((ref or {}).get("required_assertions") or []),
            "expected_outputs": list((ref or {}).get("expected_outputs") or []),
        }
        tests_summary = "Verify dual-control DB hash, required actions, communication checks, and pinned NL assertions."
        return instruction, tests_summary, grader_spec

    terminal_task = dict((ref or {}).get("terminal_task") or {})
    instruction = (
        f"Terminal engineering task {task_id} ({spec.upstream}@{upstream_revision}): "
        "complete the systems engineering fix in the container workspace so all held-out "
        "verification checks exit with status 0."
    )
    grader_spec = {
        "grader_kind": spec.grader_kind,
        "terminal_task": terminal_task,
    }
    tests_summary = (
        f"Run held-out container test command ({terminal_task.get('grader_cmd') or 'pytest'}) "
        "within the pinned timeout."
    )
    return instruction, tests_summary, grader_spec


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


def _test_tasks_for_spec(spec: BenchmarkSpec) -> list[str]:
    """Official held-out test task IDs for ``spec`` (never placed in TRAIN)."""
    seen: set[str] = set()
    ordered: list[str] = []
    for tid in spec.sample_tasks:
        if tid not in seen:
            seen.add(tid)
            ordered.append(tid)
    prefix = spec.domain
    idx = 1
    while len(ordered) < spec.upstream_total_tasks:
        candidate = f"{prefix}-{idx}"
        if candidate not in seen:
            seen.add(candidate)
            ordered.append(candidate)
        idx += 1
    return ordered[: spec.upstream_total_tasks]


def _train_tasks_for_spec(spec: BenchmarkSpec) -> list[str]:
    """Official train task IDs for ``spec`` (strictly disjoint from test task IDs)."""
    train_total = int(spec.default_splits.get("train", 0))
    if train_total <= 0:
        return []
    return [f"{spec.domain}-train-{index}" for index in range(1, train_total + 1)]


def _is_train_task_id(spec: BenchmarkSpec, task_id: str) -> bool:
    return task_id.startswith(f"{spec.domain}-train-")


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
    spec = _PUBLIC_BENCHMARK_BY_ID.get(normalized)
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


def list_importable_benchmarks(organization: Any = None) -> list[dict[str, Any]]:
    """List public benchmarks plus private repo benchmarks scoped strictly to ``organization``."""
    public_entries = [spec.as_catalog_dict() for spec in _PUBLIC_BENCHMARK_SPECS]
    private_entries = [
        spec.as_catalog_dict() for spec in _org_private_benchmark_specs(organization)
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
    """Resolve task IDs and splits while NEVER placing official test tasks into TRAIN."""
    test_tasks = _test_tasks_for_spec(spec)
    train_tasks = _train_tasks_for_spec(spec)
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
        chosen_all = [*train_tasks, *test_tasks]
        return (
            BenchmarkTaskSelectionMode.ALL,
            chosen_all,
            False,
            "",
            {"train": len(train_tasks), "test": len(test_tasks)},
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
        chosen_train = [tid for tid in deduped if _is_train_task_id(spec, tid)]
        chosen_test = [tid for tid in deduped if not _is_train_task_id(spec, tid)]
        if not chosen_test:
            raise HostedHarnessError(
                "invalid_task_selection",
                "Select at least one test task.",
                status_code=400,
            )
        chosen = [*chosen_train, *chosen_test]
        if len(chosen_test) >= len(test_tasks) and len(chosen_train) >= len(
            train_tasks
        ):
            return (
                BenchmarkTaskSelectionMode.ALL,
                [*train_tasks, *test_tasks],
                False,
                "",
                {"train": len(train_tasks), "test": len(test_tasks)},
            )
        splits = {"train": len(chosen_train), "test": len(chosen_test)}
        subset_label = (
            f"Subset · {len(chosen_test)} of {spec.upstream_total_tasks} {spec.task_unit_label}"
            if not chosen_train
            else f"Subset · {len(chosen)} tasks ({len(chosen_train)} train, {len(chosen_test)} test)"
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
        else min(20, spec.upstream_total_tasks)
    )
    size = int(subset_size) if subset_size is not None else default_preset_size
    max_total = len(train_tasks) + len(test_tasks)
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
            f"Subset · {preset_test} of {spec.upstream_total_tasks} {spec.task_unit_label}"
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

    if size >= spec.upstream_total_tasks and not train_tasks:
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
        f"Subset · {test_count} of {spec.upstream_total_tasks} {spec.task_unit_label}"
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
        upstream_total_tasks=spec.upstream_total_tasks,
        repeats=resolved_repeats,
        splits=splits,
        test_only=test_only,
        runtime_config=merged_runtime,
        parity_report=None,
        parity_matched=False,
        supersedes_environment=supersedes_job,
    )


# --- Authentic benchmark graders (byte-identical to ALK) ---------------------------------------


def _check_expected_outputs(
    expected_outputs: Sequence[str],
    outputs: Sequence[str],
) -> tuple[bool, list[str]]:
    """Substring output check matching ``tau_bench/envs/base.py`` and ALK."""
    normalized_outputs = [str(out).lower().replace(",", "") for out in outputs]
    missing: list[str] = []
    for expected in expected_outputs:
        needle = str(expected).lower().replace(",", "")
        if not any(needle in haystack for haystack in normalized_outputs):
            missing.append(str(expected))
    return (len(missing) == 0), missing


def _canonical_action_key(action: Any) -> str:
    if isinstance(action, str):
        return action
    return canonical_json_bytes(action).decode("utf-8")


def _grade_tau_bench_db(
    trajectory: Mapping[str, Any],
    runtime_config: Mapping[str, Any],
    spec: BenchmarkSpec,
) -> tuple[bool, str, bool]:
    """Return ``(passed, reason, timed_out)`` for τ-bench DB-hash grading."""
    max_turns = int(
        runtime_config.get(
            "max_turns", spec.default_runtime_config.get("max_turns", 30)
        )
    )
    turns_used = int(trajectory.get("turns_used") or 0)
    if turns_used > max_turns:
        return (
            False,
            f"exceeded max_turns ({turns_used} > {max_turns})",
            False,
        )
    expected_db = trajectory.get("expected_db")
    final_db = trajectory.get("final_db")
    if not isinstance(expected_db, Mapping) or not isinstance(final_db, Mapping):
        return False, "missing expected_db or final_db state", False
    expected_hash = canonical_digest(expected_db)
    final_hash = canonical_digest(final_db)
    if expected_hash != final_hash:
        return (
            False,
            f"db hash mismatch ({final_hash[:19]} != {expected_hash[:19]})",
            False,
        )
    outputs_ok, missing = _check_expected_outputs(
        trajectory.get("expected_outputs") or (),
        trajectory.get("outputs") or (),
    )
    if not outputs_ok:
        return False, f"missing required outputs: {missing}", False
    return True, "db hash and required outputs matched", False


def _grade_tau2_dual_control(
    trajectory: Mapping[str, Any],
    runtime_config: Mapping[str, Any],
    spec: BenchmarkSpec,
) -> tuple[bool, str, bool]:
    """Return ``(passed, reason, timed_out)`` for τ²-bench dual-control grading."""
    max_turns = int(
        runtime_config.get(
            "max_turns", spec.default_runtime_config.get("max_turns", 30)
        )
    )
    turns_used = int(trajectory.get("turns_used") or 0)
    if turns_used > max_turns:
        return (
            False,
            f"exceeded max_turns ({turns_used} > {max_turns})",
            False,
        )
    expected_db = trajectory.get("expected_db")
    final_db = trajectory.get("final_db")
    if not isinstance(expected_db, Mapping) or not isinstance(final_db, Mapping):
        return False, "missing expected_db or final_db state", False
    expected_hash = canonical_digest(expected_db)
    final_hash = canonical_digest(final_db)
    if expected_hash != final_hash:
        return (
            False,
            f"db hash mismatch ({final_hash[:19]} != {expected_hash[:19]})",
            False,
        )
    required_actions = trajectory.get("required_actions") or ()
    executed_keys = {
        _canonical_action_key(a) for a in (trajectory.get("executed_actions") or ())
    }
    missing_actions = [
        _canonical_action_key(req)
        for req in required_actions
        if _canonical_action_key(req) not in executed_keys
    ]
    if missing_actions:
        return False, f"missing required actions: {missing_actions}", False

    assertion_results = trajectory.get("assertion_results") or {}
    failed_assertions = [
        str(assertion)
        for assertion in (trajectory.get("required_assertions") or ())
        if not bool(assertion_results.get(str(assertion), False))
    ]
    if failed_assertions:
        return False, f"failed assertions: {failed_assertions}", False

    outputs_ok, missing = _check_expected_outputs(
        trajectory.get("expected_outputs") or (),
        trajectory.get("outputs") or (),
    )
    if not outputs_ok:
        return False, f"missing required communication outputs: {missing}", False

    return True, "db hash, actions, communication, and assertions matched", False


def _run_terminal_command_grader(
    terminal_task: Mapping[str, Any],
    candidate_files: Mapping[str, Any],
    *,
    timeout_seconds: float,
) -> tuple[bool, str, bool]:
    """Execute trusted pinned reference Terminal-Bench verification command (parity-check ONLY)."""
    grader_cmd = str(terminal_task.get("grader_cmd") or "").strip()
    grader_files = terminal_task.get("grader_files") or {}
    base_files = terminal_task.get("files") or {}
    if not grader_cmd:
        return False, "terminal task missing grader_cmd", False

    with tempfile.TemporaryDirectory(prefix="tbench-grade-") as tmpdir:
        work_dir = Path(tmpdir) / "work"
        grader_dir = Path(tmpdir) / "grader"
        work_dir.mkdir()
        grader_dir.mkdir()
        work_root = work_dir.resolve()
        grader_root = grader_dir.resolve()
        for rel_path, content in {**base_files, **candidate_files}.items():
            target = (work_root / str(rel_path)).resolve()
            if not target.is_relative_to(work_root):
                return False, f"invalid candidate file path {rel_path!r}", False
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(content), encoding="utf-8")
        for rel_path, content in grader_files.items():
            target = (grader_root / str(rel_path)).resolve()
            if not target.is_relative_to(grader_root):
                return False, f"invalid grader file path {rel_path!r}", False
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(content), encoding="utf-8")

        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GRADER_DIR": str(grader_root),
        }
        try:
            proc = subprocess.run(
                ["/bin/sh", "-c", grader_cmd],
                cwd=str(work_root),
                env=env,
                capture_output=True,
                text=True,
                timeout=max(1.0, float(timeout_seconds)),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, f"grader timed out after {timeout_seconds:g}s", True
        if proc.returncode == 0:
            return True, "container verification tests passed", False
        return (
            False,
            f"container verification exited with code {proc.returncode}",
            False,
        )


def _grade_terminal_bench_runtime(
    artifacts: Mapping[str, Any],
    runtime_config: Mapping[str, Any],
    spec: BenchmarkSpec,
) -> tuple[bool, str, bool]:
    """Evaluate structured E2B sandbox container test results (NEVER spawns subprocesses)."""
    timeout_seconds = float(
        runtime_config.get(
            "timeout_seconds",
            spec.default_runtime_config.get("timeout_seconds", 180),
        )
    )
    duration = artifacts.get("duration_seconds")
    if duration is not None and float(duration) > timeout_seconds:
        return (
            False,
            f"task timed out after {timeout_seconds:g}s (required {float(duration):g}s)",
            True,
        )

    exit_code = artifacts.get("pytest_exit_code")
    if exit_code is None:
        return False, "missing sandbox container test exit code", False

    raw_failed = artifacts.get("failed_tests")
    if isinstance(raw_failed, (list, tuple, set)):
        has_failed_tests = len(raw_failed) > 0
        failed_desc = ", ".join(str(item) for item in raw_failed)
    elif isinstance(raw_failed, int):
        has_failed_tests = raw_failed > 0
        failed_desc = str(raw_failed)
    else:
        has_failed_tests = bool(raw_failed)
        failed_desc = str(raw_failed or "")

    if int(exit_code) == 0 and not has_failed_tests:
        return True, "container verification tests passed", False
    if has_failed_tests:
        return (
            False,
            f"container verification failed tests ({failed_desc}, exit code {exit_code})",
            False,
        )
    return False, f"container verification exited with code {exit_code}", False


def _grade_terminal_bench(
    trajectory: Mapping[str, Any],
    runtime_config: Mapping[str, Any],
    spec: BenchmarkSpec,
    *,
    allow_reference_command: bool = False,
) -> tuple[bool, str, bool]:
    """Return ``(passed, reason, timed_out)`` for Terminal-Bench container test grading."""
    if not allow_reference_command:
        return _grade_terminal_bench_runtime(trajectory, runtime_config, spec)

    timeout_seconds = float(
        runtime_config.get(
            "timeout_seconds",
            spec.default_runtime_config.get("timeout_seconds", 180),
        )
    )
    duration = trajectory.get("simulated_duration_s")
    if duration is None:
        duration = trajectory.get("duration_seconds")
    if duration is not None and float(duration) > timeout_seconds:
        return (
            False,
            f"task timed out after {timeout_seconds:g}s (required {float(duration):g}s)",
            True,
        )

    terminal_task = trajectory.get("terminal_task")
    if isinstance(terminal_task, Mapping) and terminal_task.get("grader_cmd"):
        return _run_terminal_command_grader(
            terminal_task,
            trajectory.get("candidate_files") or {},
            timeout_seconds=timeout_seconds,
        )
    return _grade_terminal_bench_runtime(trajectory, runtime_config, spec)


def _execute_grader(
    spec: BenchmarkSpec,
    trajectory: Mapping[str, Any],
    runtime_config: Mapping[str, Any],
    *,
    allow_reference_command: bool = False,
) -> tuple[bool, str, bool]:
    if spec.grader_kind == "tau_bench_db_hash":
        return _grade_tau_bench_db(trajectory, runtime_config, spec)
    if spec.grader_kind == "tau2_dual_control":
        return _grade_tau2_dual_control(trajectory, runtime_config, spec)
    if spec.grader_kind == "terminal_bench_container_tests":
        return _grade_terminal_bench(
            trajectory,
            runtime_config,
            spec,
            allow_reference_command=allow_reference_command,
        )
    raise HostedHarnessError(
        "unsupported_benchmark_grader",
        f"Unsupported benchmark grader {spec.grader_kind!r}.",
        status_code=400,
    )


def _runtime_config_drift(
    spec: BenchmarkSpec,
    runtime_config: Mapping[str, Any],
) -> tuple[str, Any, Any] | None:
    """Return the first ``(config_key, current_value, upstream_value)`` that differs from upstream,
    including any extra non-upstream keys."""
    for key, upstream_value in spec.upstream_runtime_config.items():
        current_value = runtime_config.get(key)
        if current_value != upstream_value:
            return key, current_value, upstream_value
    for extra_key in sorted(set(runtime_config) - set(spec.upstream_runtime_config)):
        return extra_key, runtime_config[extra_key], None
    return None


def _evaluate_parity(
    spec: BenchmarkSpec,
    *,
    upstream_revision: str,
    runtime_config: Mapping[str, Any],
    repeats: int,
) -> dict[str, Any]:
    try:
        trajectories, fixture_digest = load_reference_trajectories(
            spec.id, upstream_revision
        )
    except (KeyError, ValueError) as exc:
        raise HostedHarnessError(
            "parity_fixture_missing",
            str(exc),
            status_code=409,
        ) from exc

    rows: list[dict[str, Any]] = []
    first_mismatch: dict[str, Any] | None = None
    drift = _runtime_config_drift(spec, runtime_config)

    for trajectory in trajectories:
        task_id = str(trajectory["task_id"])
        upstream_verdict = str(trajectory["upstream_verdict"])
        known_failure = bool(trajectory.get("known_failure"))
        hosted_passed, reason, _timed_out = _execute_grader(
            spec,
            trajectory,
            runtime_config,
            allow_reference_command=True,
        )
        hosted_verdict = "pass" if hosted_passed else "fail"
        matched = hosted_verdict == upstream_verdict

        rows.append(
            {
                "task": task_id,
                "upstream": upstream_verdict,
                "hosted": hosted_verdict,
                "match": matched,
                "known_failure": known_failure,
            }
        )
        if not matched and first_mismatch is None:
            if drift is not None:
                cfg_key, cur_val, up_val = drift
                is_lower = (
                    isinstance(cur_val, (int, float))
                    and isinstance(up_val, (int, float))
                    and cur_val < up_val
                )
                first_mismatch = {
                    "task": task_id,
                    "why": (
                        f"Hosted {cfg_key}={cur_val} differs from upstream {cfg_key}={up_val}. "
                        f"{reason}"
                    ).strip(),
                    "fix_action": (
                        FIX_ACTION_RAISE_LIMIT
                        if is_lower
                        else FIX_ACTION_MATCH_UPSTREAM
                    ),
                    "fix_label": (
                        "Raise limit to match" if is_lower else "Match upstream config"
                    ),
                    "config_key": cfg_key,
                    "current_value": cur_val,
                    "upstream_value": up_val,
                }
            else:
                first_mismatch = {
                    "task": task_id,
                    "why": reason or "Hosted grader verdict disagreed with upstream.",
                    "fix_action": FIX_ACTION_MATCH_UPSTREAM,
                    "fix_label": "Match upstream config",
                    "config_key": "",
                    "current_value": None,
                    "upstream_value": None,
                }

    if drift is not None and first_mismatch is None:
        cfg_key, cur_val, up_val = drift
        is_lower = (
            isinstance(cur_val, (int, float))
            and isinstance(up_val, (int, float))
            and cur_val < up_val
        )
        why = (
            f"Runtime config drift: unexpected key {cfg_key}={cur_val!r} is not part of "
            "upstream runtime config; scores would not be comparable."
            if up_val is None
            else (
                f"Runtime config drift: hosted {cfg_key}={cur_val} does not match "
                f"upstream {cfg_key}={up_val}; scores would not be comparable."
            )
        )
        first_mismatch = {
            "task": rows[0]["task"] if rows else spec.known_failure_task,
            "why": why,
            "fix_action": (
                FIX_ACTION_RAISE_LIMIT if is_lower else FIX_ACTION_MATCH_UPSTREAM
            ),
            "fix_label": (
                "Raise limit to match" if is_lower else "Match upstream config"
            ),
            "config_key": cfg_key,
            "current_value": cur_val,
            "upstream_value": up_val,
        }

    total = len(rows)
    matched_count = sum(1 for row in rows if row["match"])
    known_failure_rows = [row for row in rows if row["known_failure"]]
    known_failures = len(known_failure_rows)
    known_failure_matched = bool(known_failure_rows) and all(
        row["match"] and row["upstream"] == "fail" and row["hosted"] == "fail"
        for row in known_failure_rows
    )
    is_matched = (
        total > 0
        and matched_count == total
        and first_mismatch is None
        and drift is None
        and known_failure_matched
    )

    return {
        "benchmark_id": spec.id,
        "upstream_revision": upstream_revision,
        "matched": matched_count,
        "total": total,
        "is_matched": is_matched,
        "known_failures": known_failures,
        "known_failure_task": spec.known_failure_task,
        "known_failure_matched": known_failure_matched,
        "reference_agent": REFERENCE_AGENT_NAME,
        "verification_mode": VERIFICATION_MODE_PINNED_REPLAY,
        "fixture_digest": fixture_digest,
        "rows": rows,
        "mismatch": first_mismatch,
        **spec.determinism_metadata(repeats=repeats),
    }


def run_benchmark_parity_check(
    benchmark_import: HarnessBenchmarkImport,
    *,
    runtime_config: Mapping[str, Any] | None = None,
) -> HarnessBenchmarkImport:
    """Execute real reference-trajectory parity check against the benchmark grader (Step 3)."""
    if benchmark_import.status == BenchmarkImportStatus.LOCKED:
        raise HostedHarnessError(
            "benchmark_import_locked",
            "This benchmark import is already locked and immutable.",
            status_code=409,
        )

    spec = get_benchmark_spec(
        benchmark_import.benchmark_id,
        organization=benchmark_import.organization,
    )
    merged_runtime = {
        **dict(benchmark_import.runtime_config or {}),
        **(dict(runtime_config or {})),
    }
    report = _evaluate_parity(
        spec,
        upstream_revision=benchmark_import.upstream_revision,
        runtime_config=merged_runtime,
        repeats=benchmark_import.repeats,
    )
    benchmark_import.runtime_config = merged_runtime
    benchmark_import.parity_report = report
    benchmark_import.parity_matched = bool(report["is_matched"])
    benchmark_import.status = (
        BenchmarkImportStatus.PARITY_PASSED
        if report["is_matched"]
        else BenchmarkImportStatus.PARITY_FAILED
    )
    benchmark_import.save(
        update_fields=[
            "runtime_config",
            "parity_report",
            "parity_matched",
            "status",
            "updated_at",
        ]
    )
    return benchmark_import


def apply_benchmark_parity_fix(
    benchmark_import: HarnessBenchmarkImport,
    *,
    action: str,
) -> HarnessBenchmarkImport:
    """Apply an explicit runtime-limit / config-match fix (stripping extra keys) and re-run parity."""
    if benchmark_import.status == BenchmarkImportStatus.LOCKED:
        raise HostedHarnessError(
            "benchmark_import_locked",
            "This benchmark import is already locked and immutable.",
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

    spec = get_benchmark_spec(
        benchmark_import.benchmark_id,
        organization=benchmark_import.organization,
    )
    # Reset cleanly to exact upstream runtime_config (stripping extra non-upstream keys)
    benchmark_import.runtime_config = dict(spec.upstream_runtime_config)
    benchmark_import.save(update_fields=["runtime_config", "updated_at"])
    return run_benchmark_parity_check(benchmark_import)


# --- Sealed .tar.gz release archive builder (real content + honest parity_proof) ---------------


def _build_sealed_tar_gz(
    manifest_filename: str,
    manifest_core: Mapping[str, Any],
    files_map: Mapping[str, bytes],
) -> tuple[dict[str, Any], bytes]:
    """Build a reproducible sealed `.tar.gz` matching ``harness_releases._verified``."""
    ordered_paths = sorted(files_map)
    file_records = [
        {
            "path": rel_path,
            "sha256": hashlib.sha256(files_map[rel_path]).hexdigest(),
            "size": len(files_map[rel_path]),
        }
        for rel_path in ordered_paths
    ]
    manifest = {**manifest_core, "files": file_records}
    manifest["digest"] = release_manifest_digest(manifest)
    manifest_bytes = canonical_json_bytes(manifest)

    all_entries: dict[str, bytes] = {
        manifest_filename: manifest_bytes,
        **files_map,
    }
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for rel_path in sorted(all_entries):
            content = all_entries[rel_path]
            info = tarfile.TarInfo(rel_path)
            info.size = len(content)
            info.mtime = 0
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(content))
    return manifest, gzip.compress(raw.getvalue(), mtime=0)


@dataclass(frozen=True)
class _PreparedBenchmarkArchives:
    env_digest: str
    env_object_key: str
    env_manifest: dict[str, Any]
    env_archive: bytes
    tools_doc: list[dict[str, Any]]
    policy_doc: dict[str, Any]
    suite_digest: str
    suite_object_key: str
    suite_manifest: dict[str, Any]
    suite_archive: bytes
    personas: list[dict[str, Any]]
    task_docs: dict[str, tuple[str, str, dict[str, Any]]]
    parity_summary: dict[str, Any]


def _prepare_sealed_archives(
    benchmark_import: HarnessBenchmarkImport,
    spec: BenchmarkSpec,
    report: Mapping[str, Any],
) -> _PreparedBenchmarkArchives:
    organization = benchmark_import.organization
    selected_tasks = list(benchmark_import.selected_task_ids or [])
    parity_summary = {
        "is_matched": True,
        "matched": int(report["matched"]),
        "total": int(report["total"]),
        "known_failures": int(report["known_failures"]),
        "known_failure_task": str(report["known_failure_task"]),
        "known_failure_matched": True,
        "verification_mode": str(
            report.get("verification_mode") or VERIFICATION_MODE_PINNED_REPLAY
        ),
        "fixture_digest": str(report.get("fixture_digest") or ""),
    }

    tools_doc = _benchmark_tools(spec)
    policy_doc = _benchmark_policy(spec)
    grader_doc = {
        "grader_kind": spec.grader_kind,
        "grader_label": spec.grader_label,
        "metric_name": spec.metric_name,
        "repeats": benchmark_import.repeats,
        "runtime_config": dict(benchmark_import.runtime_config or {}),
        **spec.determinism_metadata(repeats=benchmark_import.repeats),
    }
    benchmark_doc = {
        "benchmark_id": spec.id,
        "benchmark_name": spec.name,
        "release_id": benchmark_import.release_id,
        "upstream": spec.upstream,
        "upstream_url": spec.upstream_url,
        "upstream_revision": benchmark_import.upstream_revision,
        "license": spec.license,
        "splits": dict(benchmark_import.splits or {}),
        "test_only": benchmark_import.test_only,
        "rl_allowed": not benchmark_import.test_only,
        "rl_message": (
            TEST_ONLY_RL_MESSAGE
            if benchmark_import.test_only
            else RL_TRAIN_SPLIT_MESSAGE
        ),
        **grader_doc,
        "parity": parity_summary,
    }
    env_files = {
        "tools.json": canonical_json_bytes(tools_doc),
        "policy.json": canonical_json_bytes(policy_doc),
        "grader.json": canonical_json_bytes(grader_doc),
        "benchmark.json": canonical_json_bytes(benchmark_doc),
    }
    env_manifest_core: dict[str, Any] = {
        "schema_version": ENVIRONMENT_RELEASE_SCHEMA,
        "name": benchmark_import.release_id,
        "source": "public_benchmark",
        "is_locked": True,
        **benchmark_doc,
        "is_subset": benchmark_import.is_subset,
        "subset_label": benchmark_import.subset_label or None,
        "metadata": {
            "public_benchmark": True,
            "benchmark_id": spec.id,
            "release_id": benchmark_import.release_id,
        },
    }
    env_manifest, env_archive = _build_sealed_tar_gz(
        "release.json", env_manifest_core, env_files
    )
    env_digest = str(env_manifest["digest"])
    env_object_key = (
        f"harness-releases/{organization.id}/environment/"
        f"{env_digest.removeprefix('sha256:')}.tar.gz"
    )

    try:
        ref_trajectories, _ = load_reference_trajectories(
            spec.id, benchmark_import.upstream_revision
        )
    except (KeyError, ValueError):
        ref_trajectories = ()
    ref_by_id = {str(t["task_id"]): t for t in ref_trajectories}

    scenarios_manifest = [
        {"key": task_id, "path": f"scenarios/{task_id}", "origin": "base"}
        for task_id in selected_tasks
    ]
    task_docs: dict[str, tuple[str, str, dict[str, Any]]] = {}
    personas: list[dict[str, Any]] = []
    runtime_max_turns = (benchmark_import.runtime_config or {}).get("max_turns")

    suite_files: dict[str, bytes] = {}
    for task_id in selected_tasks:
        instruction, tests_summary, grader_spec = _task_instruction_and_spec(
            spec, benchmark_import.upstream_revision, task_id, ref_by_id
        )
        task_docs[task_id] = (instruction, tests_summary, grader_spec)
        personas.append(
            {
                "scenario_key": task_id,
                "scenario_name": f"{spec.name} · {task_id}",
                "name": spec.name,
                "situation": instruction,
                "outcome": tests_summary,
            }
        )
        scenario_payload: dict[str, Any] = {
            "name": task_id,
            "use_case": spec.domain,
            "instruction": instruction,
            "tests": tests_summary,
            "grader_spec": grader_spec,
        }
        if runtime_max_turns is not None:
            scenario_payload["max_turns"] = int(runtime_max_turns)
        suite_files[f"scenarios/{task_id}/scenario.json"] = canonical_json_bytes(
            scenario_payload
        )

    # Honest benchmark_grader parity proof (NEVER a fabricated postgres proof)
    proofs_doc = {
        "parity_proof": {
            "engine": BENCHMARK_GRADER_PROOF_ENGINE,
            "verification_mode": parity_summary["verification_mode"],
            "fixture_digest": parity_summary["fixture_digest"],
            "parity_matched": True,
            "matched": parity_summary["matched"],
            "total": parity_summary["total"],
            "known_failure_task": parity_summary["known_failure_task"],
            "known_failure_matched": True,
        }
    }
    suite_files["provision.json"] = canonical_json_bytes({"personas": personas})
    suite_files["proofs.json"] = canonical_json_bytes(proofs_doc)

    suite_manifest_core: dict[str, Any] = {
        "schema_version": SUITE_RELEASE_SCHEMA,
        "name": f"{benchmark_import.release_id}-suite",
        "environment": {"digest": env_digest},
        "source": "public_benchmark",
        "benchmark_id": spec.id,
        "release_id": benchmark_import.release_id,
        "upstream_revision": benchmark_import.upstream_revision,
        "is_subset": benchmark_import.is_subset,
        "subset_label": benchmark_import.subset_label or None,
        "scenarios": scenarios_manifest,
        "policy_profile": {},
    }
    suite_manifest, suite_archive = _build_sealed_tar_gz(
        "suite.json", suite_manifest_core, suite_files
    )
    suite_digest = str(suite_manifest["digest"])
    suite_object_key = (
        f"harness-releases/{organization.id}/suite/"
        f"{suite_digest.removeprefix('sha256:')}.tar.gz"
    )

    return _PreparedBenchmarkArchives(
        env_digest=env_digest,
        env_object_key=env_object_key,
        env_manifest=env_manifest,
        env_archive=env_archive,
        tools_doc=tools_doc,
        policy_doc=policy_doc,
        suite_digest=suite_digest,
        suite_object_key=suite_object_key,
        suite_manifest=suite_manifest,
        suite_archive=suite_archive,
        personas=personas,
        task_docs=task_docs,
        parity_summary=parity_summary,
    )


def _assign_locked_splits(
    spec: BenchmarkSpec,
    scenarios: list[HostedHarnessScenario],
    *,
    locked_version: HarnessLockedVersion,
) -> tuple[int, int]:
    """Assign splits strictly by task pool: official test tasks NEVER enter TRAIN."""
    per_scenario: list[tuple[HostedHarnessScenario, str]] = []
    train_actual = 0
    test_actual = 0
    for row in scenarios:
        if not spec.test_only and _is_train_task_id(spec, row.scenario_key):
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


def _assert_import_ready_to_lock(locked_import: HarnessBenchmarkImport) -> None:
    if locked_import.status == BenchmarkImportStatus.LOCKED:
        raise HostedHarnessError(
            "benchmark_import_locked",
            "This benchmark import is already locked and immutable.",
            status_code=409,
        )
    report = locked_import.parity_report or {}
    if (
        not locked_import.parity_matched
        or not report.get("is_matched")
        or not report.get("known_failure_matched")
        or report.get("upstream_revision") != locked_import.upstream_revision
    ):
        raise HostedHarnessError(
            "parity_not_matched",
            (
                "Parity check must pass for this exact upstream revision "
                "(including the known failure trajectory) before locking."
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
) -> HarnessBenchmarkImport:
    """Lock a parity-verified benchmark import into sealed releases + runnable composition (Step 4).

    Builds and uploads `.tar.gz` release archives BEFORE acquiring the Postgres
    ``select_for_update`` lock so object-storage I/O never holds a DB transaction open.
    """
    _assert_import_ready_to_lock(benchmark_import)
    snapshot = (
        benchmark_import.updated_at,
        benchmark_import.upstream_revision,
        tuple(benchmark_import.selected_task_ids or ()),
        dict(benchmark_import.runtime_config or {}),
        benchmark_import.repeats,
    )
    spec = get_benchmark_spec(
        benchmark_import.benchmark_id,
        organization=benchmark_import.organization,
    )
    report = benchmark_import.parity_report or {}
    prepared = _prepare_sealed_archives(benchmark_import, spec, report)

    # Upload sealed archives outside any DB transaction/row lock (idempotent by content digest)
    if not HarnessEnvironmentRelease.no_workspace_objects.filter(
        organization=benchmark_import.organization, digest=prepared.env_digest
    ).exists():
        upload_release_archive(prepared.env_object_key, prepared.env_archive)
    if not HarnessSuiteRelease.no_workspace_objects.filter(
        organization=benchmark_import.organization, digest=prepared.suite_digest
    ).exists():
        upload_release_archive(prepared.suite_object_key, prepared.suite_archive)

    with transaction.atomic():
        locked_import = (
            HarnessBenchmarkImport.no_workspace_objects.select_for_update(of=("self",))
            .select_related("organization", "workspace", "supersedes_environment")
            .get(id=benchmark_import.id)
        )
        _assert_import_ready_to_lock(locked_import)
        current_snapshot = (
            locked_import.updated_at,
            locked_import.upstream_revision,
            tuple(locked_import.selected_task_ids or ()),
            dict(locked_import.runtime_config or {}),
            locked_import.repeats,
        )
        if current_snapshot != snapshot:
            raise HostedHarnessError(
                "benchmark_import_modified",
                "Benchmark import changed while locking; please retry.",
                status_code=409,
            )

        selected_tasks = list(locked_import.selected_task_ids or [])
        final_name = (
            str(name).strip()[:255]
            if name and str(name).strip()
            else locked_import.name
        )

        with owned_by_organization(locked_import.organization):
            env_release, _ = (
                HarnessEnvironmentRelease.no_workspace_objects.get_or_create(
                    organization=locked_import.organization,
                    digest=prepared.env_digest,
                    defaults={
                        "name": locked_import.release_id,
                        "object_key": prepared.env_object_key,
                        "manifest": prepared.env_manifest,
                        "tools": prepared.tools_doc,
                        "policy": prepared.policy_doc,
                    },
                )
            )
            suite_release, _ = HarnessSuiteRelease.no_workspace_objects.get_or_create(
                organization=locked_import.organization,
                digest=prepared.suite_digest,
                defaults={
                    "name": f"{locked_import.release_id}-suite",
                    "environment": env_release,
                    "object_key": prepared.suite_object_key,
                    "manifest": prepared.suite_manifest,
                    "personas": prepared.personas,
                },
            )

        now = timezone.now()
        agent_config = {
            "name": final_name,
            "instructions": (
                f"Public benchmark runner for {spec.name} ({locked_import.release_id})."
            ),
            "model": "vertex_ai/gemini-2.5-flash",
        }
        definition = AgentDefinition.no_workspace_objects.create(
            agent_name=final_name,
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
                name=final_name,
                personas=[
                    {k: v for k, v in persona.items() if k != "scenario_key"}
                    for persona in prepared.personas
                ],
                agent_definition=definition,
                modality="text",
            )
        except ALKSimulateIngestionError as exc:
            raise HostedHarnessError(
                "benchmark_provision_failed", str(exc), status_code=500
            ) from exc

        dataset = (
            provisioned_scenarios[0].dataset
            if len(provisioned_scenarios) == 1
            else None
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

        actual_train_count = sum(
            1
            for tid in selected_tasks
            if not spec.test_only and _is_train_task_id(spec, tid)
        )
        actual_test_count = len(selected_tasks) - actual_train_count
        actual_splits = {"train": actual_train_count, "test": actual_test_count}
        actual_test_only = spec.test_only or actual_train_count == 0
        actual_rl_allowed = not actual_test_only
        runtime_cfg = dict(locked_import.runtime_config or {})
        runtime_max_turns = runtime_cfg.get("max_turns")
        timeout_seconds = int(runtime_cfg.get("timeout_seconds", 180))

        benchmark_metadata = {
            "source": "public_benchmark",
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
            "upstream_total_tasks": locked_import.upstream_total_tasks,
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
            "parity": prepared.parity_summary,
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
            "scenario_count": len(selected_tasks),
            "seed": secrets.randbits(SEED_BITS),
            "metadata": {
                "name": final_name,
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
        job.name = final_name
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
                    instruction=prepared.task_docs[task_id][0],
                    tests=prepared.task_docs[task_id][1],
                    folder=f"scenarios/{task_id}",
                    max_turns=(
                        int(runtime_max_turns)
                        if runtime_max_turns is not None
                        else None
                    ),
                )
                for index, (task_id, dataset_row) in enumerate(
                    zip(selected_tasks, dataset_rows, strict=True), start=1
                )
            ]
        )

        landed = land_release_pair(job)
        locked_version = HarnessLockedVersion.no_workspace_objects.create(
            environment=job,
            environment_version=landed.environment,
            suite_version=landed.suite,
            label=locked_import.release_id[:32],
            locked_at=now,
            locked_by=user if getattr(user, "is_authenticated", False) else None,
            train_count=actual_train_count,
            test_count=actual_test_count,
        )
        _assign_locked_splits(spec, scenario_rows, locked_version=locked_version)

        locked_import.name = final_name
        locked_import.splits = actual_splits
        locked_import.test_only = actual_test_only
        locked_import.status = BenchmarkImportStatus.LOCKED
        locked_import.locked_environment_release = env_release
        locked_import.locked_suite_release = suite_release
        locked_import.environment_job = job
        locked_import.locked_at = now
        locked_import.save(
            update_fields=[
                "name",
                "splits",
                "test_only",
                "status",
                "locked_environment_release",
                "locked_suite_release",
                "environment_job",
                "locked_at",
                "updated_at",
            ]
        )
        return locked_import


# --- Run-time benchmark grader execution & verdict writer (P0-2 / P0-3 / P2-2) -----------------

_ALLOWED_RUNTIME_OBSERVATION_KEYS = frozenset(
    {
        "final_db",
        "executed_actions",
        "outputs",
        "assertion_results",
        "turns_used",
        "pytest_exit_code",
        "failed_tests",
        "duration_seconds",
        "errored",
        "error_reason",
    }
)


def _resolve_trial_scenario_key(
    environment_job: HostedHarnessJob,
    call_entry: Any,
    *,
    scenario_key: str | None = None,
) -> str | None:
    """Resolve the trial's scenario_key strictly from server-owned DB rows or receipt stamps."""
    if scenario_key and str(scenario_key).strip():
        return str(scenario_key).strip()
    call_id = getattr(call_entry, "pk", None)
    if call_id is not None:
        exec_key = (
            HostedHarnessExecution.no_workspace_objects.filter(
                call_execution_id=call_id
            )
            .select_related("source_scenario")
            .values_list("source_scenario__scenario_key", flat=True)
            .first()
        )
        if exec_key:
            return str(exec_key)
        direct_key = (
            HostedHarnessScenario.no_workspace_objects.filter(
                job=environment_job, call_execution_id=call_id
            )
            .values_list("scenario_key", flat=True)
            .first()
        )
        if direct_key:
            return str(direct_key)
    call_meta = getattr(call_entry, "call_metadata", None) or {}
    if isinstance(call_meta, Mapping):
        stamped = call_meta.get("harness_scenario_key")
        if stamped and str(stamped).strip():
            return str(stamped).strip()
    return None


def _load_authoritative_task_ground_truth(
    environment_job: HostedHarnessJob,
    meta: Mapping[str, Any],
    spec: BenchmarkSpec,
    scenario_key: str | None,
) -> dict[str, Any]:
    """Load authoritative task ground truth strictly from the sealed suite release or pinned fixtures.

    NEVER trusts caller-supplied ``expected_db``, ``expected_outputs``,
    ``required_actions``, ``required_assertions``, or executable commands.
    """
    if not scenario_key:
        return {}

    suite_release_id = meta.get("suite_release_id")
    if suite_release_id:
        suite_release = (
            HarnessSuiteRelease.no_workspace_objects.filter(
                id=suite_release_id,
                organization_id=environment_job.organization_id,
            )
            .only("object_key")
            .first()
        )
        if suite_release is not None and suite_release.object_key:
            try:
                archive_bytes = download_release_archive(suite_release.object_key)
                with tarfile.open(
                    fileobj=io.BytesIO(gzip.decompress(archive_bytes)), mode="r:"
                ) as suite_tar:
                    member_path = f"scenarios/{scenario_key}/scenario.json"
                    if member_path in suite_tar.getnames():
                        extracted = suite_tar.extractfile(member_path)
                        if extracted is not None:
                            scenario_doc = json.loads(extracted.read().decode("utf-8"))
                            grader_spec = scenario_doc.get("grader_spec")
                            if isinstance(grader_spec, Mapping):
                                return {
                                    "expected_db": grader_spec.get("expected_db"),
                                    "expected_outputs": list(
                                        grader_spec.get("expected_outputs") or []
                                    ),
                                    "required_actions": list(
                                        grader_spec.get("required_actions") or []
                                    ),
                                    "required_assertions": list(
                                        grader_spec.get("required_assertions") or []
                                    ),
                                }
            except Exception:  # noqa: BLE001 - fall back to pinned server fixtures
                logger.warning(
                    "benchmark_sealed_ground_truth_read_failed",
                    environment_id=str(environment_job.id),
                    scenario_key=scenario_key,
                    exc_info=True,
                )

    upstream_revision = str(meta.get("upstream_revision") or spec.default_revision)
    try:
        ref_trajectories, _ = load_reference_trajectories(spec.id, upstream_revision)
    except (KeyError, ValueError):
        return {}
    for row in ref_trajectories:
        if str(row.get("task_id") or "") == scenario_key:
            return {
                "expected_db": row.get("expected_db"),
                "expected_outputs": list(row.get("expected_outputs") or []),
                "required_actions": list(row.get("required_actions") or []),
                "required_assertions": list(row.get("required_assertions") or []),
            }
    return {}


def grade_benchmark_trial(
    environment_job: HostedHarnessJob | None,
    call_entry: Any,
    *,
    artifacts: Mapping[str, Any] | None = None,
    scenario_key: str | None = None,
    save: bool = True,
) -> dict[str, Any] | None:
    """Execute the locked benchmark's own grader on one trial and persist ``benchmark_grader``.

    Accepts ONLY validated observation fields from ``artifacts`` (or a sealed
    ``hosted_harness_receipt.benchmark_artifacts`` when re-grading a run).
    NEVER reads untrusted ``call_metadata["benchmark_trial_artifacts"]``,
    NEVER trusts caller-supplied ``expected_db`` / ground-truth keys, and
    NEVER executes shell subprocesses on the API worker.
    Never alters Future AGI's ``harness_outcome_status`` or evaluation fields.
    """
    meta = benchmark_release_metadata(environment_job)
    if meta is None or call_entry is None or environment_job is None:
        return None

    spec = _PUBLIC_BENCHMARK_BY_ID.get(str(meta.get("benchmark_id") or ""))
    if spec is None:
        return None

    call_metadata = dict(getattr(call_entry, "call_metadata", None) or {})
    trial_artifacts: Mapping[str, Any] | None = artifacts
    if trial_artifacts is None:
        receipt_body = call_metadata.get("hosted_harness_receipt")
        if isinstance(receipt_body, Mapping) and isinstance(
            receipt_body.get("benchmark_artifacts"), Mapping
        ):
            trial_artifacts = receipt_body["benchmark_artifacts"]

    if not isinstance(trial_artifacts, Mapping) or not trial_artifacts:
        return None

    # Strip everything except validated observation keys (drops expected_db, terminal_task, grader_cmd, etc.)
    sanitized_observations: dict[str, Any] = {
        key: trial_artifacts[key]
        for key in _ALLOWED_RUNTIME_OBSERVATION_KEYS
        if key in trial_artifacts
    }
    runtime_config = dict(meta.get("runtime_config") or spec.upstream_runtime_config)
    now_iso = timezone.now().isoformat()

    if bool(sanitized_observations.get("errored")):
        verdict: dict[str, Any] = {
            "grader_kind": spec.grader_kind,
            "passed": False,
            "reward": 0.0,
            "timed_out": False,
            "errored": True,
            "reason": str(
                sanitized_observations.get("error_reason") or "sandbox error"
            ),
            "release_id": str(meta["release_id"]),
            "upstream_revision": str(meta["upstream_revision"]),
            "graded_at": now_iso,
        }
    else:
        resolved_key = _resolve_trial_scenario_key(
            environment_job, call_entry, scenario_key=scenario_key
        )
        ground_truth = _load_authoritative_task_ground_truth(
            environment_job, meta, spec, resolved_key
        )
        # Authoritative server-owned ground truth always wins over any caller input
        eval_input = {**sanitized_observations, **ground_truth}
        passed, reason, timed_out = _execute_grader(
            spec,
            eval_input,
            runtime_config,
            allow_reference_command=False,
        )
        verdict = {
            "grader_kind": spec.grader_kind,
            "passed": passed,
            "reward": 1.0 if passed else 0.0,
            "timed_out": timed_out,
            "errored": False,
            "reason": reason,
            "release_id": str(meta["release_id"]),
            "upstream_revision": str(meta["upstream_revision"]),
            "graded_at": now_iso,
        }

    call_metadata["benchmark_grader"] = verdict
    call_entry.call_metadata = call_metadata
    if save and getattr(call_entry, "pk", None) is not None:
        update_fields = ["call_metadata"]
        if hasattr(call_entry, "updated_at"):
            update_fields.append("updated_at")
        call_entry.save(update_fields=update_fields)
    return verdict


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
        return dict(release)
    return None


def benchmark_release_summary_for_release(
    release: HarnessEnvironmentRelease,
) -> dict[str, Any] | None:
    """Extract benchmark release metadata from a ``HarnessEnvironmentRelease`` for Release Gallery."""
    manifest = release.manifest or {}
    if manifest.get("source") != "public_benchmark" or not manifest.get("benchmark_id"):
        return None
    return {
        "source": "public_benchmark",
        "is_locked": bool(manifest.get("is_locked", True)),
        "benchmark_id": str(manifest["benchmark_id"]),
        "benchmark_name": str(manifest.get("benchmark_name") or release.name),
        "release_id": str(manifest.get("release_id") or release.name),
        "upstream": str(manifest.get("upstream") or ""),
        "upstream_url": str(manifest.get("upstream_url") or ""),
        "upstream_revision": str(manifest.get("upstream_revision") or ""),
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
        spec = _PUBLIC_BENCHMARK_BY_ID.get(str(meta.get("benchmark_id") or ""))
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
    spec = _PUBLIC_BENCHMARK_BY_ID.get(str(meta.get("benchmark_id") or ""))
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
    NEVER reads or falls back to Future AGI's ``result_outcome``, and excludes errored/ungraded trials.
    """
    meta = benchmark_release_metadata(job)
    if meta is None:
        return None

    expected_grader_kind = str(meta["grader_kind"])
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
            f"No {meta['grader_label']} verdicts recorded yet for this run. "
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
            f"exclusively by {meta['grader_label']} — kept separate from Future AGI evaluations."
        )

    is_subset = bool(meta.get("is_subset"))
    subset_label = str(meta.get("subset_label") or "") or None
    return {
        "benchmark_id": str(meta["benchmark_id"]),
        "benchmark_name": str(meta["benchmark_name"]),
        "release_id": str(meta["release_id"]),
        "upstream_revision": str(meta["upstream_revision"]),
        "grader_kind": expected_grader_kind,
        "grader_label": str(meta["grader_label"]),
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
