"""Sealed `.tar.gz` benchmark archive builder with strict three-way isolation.

Isolation guarantee (P0-2 / P1-8 / P2-9 / P2-12):
- Environment release archive contains ONLY world runtime assets (leaving
  ``world/`` and ``world/manifest_checksums.json`` untouched after ALK builds them),
  non-secret ``scenarios/<slug>/world_init.json`` setup for τ²-bench, and
  agent-visible ``scenarios/index.json`` + ``scenarios/<slug>/scenario.json``
  (ZERO user-simulator scripts and ZERO held-out verifier ground truth).
- Suite release archive contains ``scenarios/*``, ``user_simulator/index.json``,
  ``user_simulator/scenarios/<slug>.json``, ``verifier/index.json``,
  ``verifier/scenarios/<slug>.json``, ``provision.json``, and ``proofs.json``.
"""

from __future__ import annotations

import gzip
import hashlib
import inspect
import io
import tarfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from simulate.services.harness_releases import (
    ENVIRONMENT_RELEASE_SCHEMA,
    SUITE_RELEASE_SCHEMA,
    release_manifest_digest,
)
from simulate.services.hosted_harness import HostedHarnessError, canonical_json_bytes
from simulate.services.public_benchmark_fixtures import load_reference_trajectories
from simulate.services.public_benchmark_runtime.upstream_bridge import (
    DB_HASH_ALGO_CANONICAL_JSON,
    SOURCE_MODE_BUNDLED_FIXTURES,
    VERIFICATION_MODE_PINNED_REPLAY,
    assert_upstream_revision_matches,
    assert_upstream_source_digest_unchanged,
    build_upstream_verifier_doc,
    import_alk_upstream_modules,
    load_platform_upstream_domain,
    safe_task_slug,
    source_mode_for_spec,
    upstream_task_id,
    upstream_task_instruction,
    upstream_tasks_by_split,
    upstream_tools_and_policy,
)

BENCHMARK_GRADER_PROOF_ENGINE = "benchmark_grader"


def benchmark_tools(spec: Any) -> list[dict[str, Any]]:
    """Fallback static tool schemas for offline bundled-fixture benchmark releases."""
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


def benchmark_policy(spec: Any) -> dict[str, Any]:
    """Fallback static policy rules for offline bundled-fixture benchmark releases."""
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


def task_instruction_and_spec(
    spec: Any,
    upstream_revision: str,
    task_id: str,
    ref_by_id: Mapping[str, Mapping[str, Any]],
    *,
    is_train_task_id_fn: Callable[[Any, str], bool],
) -> tuple[str, str, dict[str, Any]]:
    """Build instruction, test summary, and held-out grader spec for bundled-fixture tasks."""
    ref = ref_by_id.get(task_id)
    if spec.id == "tau-bench-retail":
        if is_train_task_id_fn(spec, task_id):
            instruction = (
                f"Retail training task {task_id} ({spec.upstream}@{upstream_revision}): "
                "assist the customer with their retail order request while following store policy."
            )
        else:
            instruction = (
                f"Retail customer-service task {task_id} "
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
        instruction = (
            f"Airline reservation task {task_id} "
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
        instruction = (
            f"Telecom dual-control task {task_id} "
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
        "Run held-out container verification suite within the pinned timeout."
    )
    return instruction, tests_summary, grader_spec


def build_sealed_tar_gz(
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
class PreparedBenchmarkArchives:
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


def _build_world_files_from_alk(
    tau_world_runner: Any,
    domain_bundle: Any,
    selected_task_objs: list[Any],
) -> tuple[str | None, dict[str, bytes]]:
    build_fn = tau_world_runner.build_executable_world_files
    sig = inspect.signature(build_fn)
    if "selected_tasks" in sig.parameters and selected_task_objs:
        world_runtime, raw_world_files = build_fn(
            domain_bundle, selected_tasks=selected_task_objs
        )
    else:
        world_runtime, raw_world_files = build_fn(domain_bundle)
    cleaned = {
        str(rel_path).lstrip("/"): (
            content if isinstance(content, bytes) else bytes(content)
        )
        for rel_path, content in (raw_world_files or {}).items()
        if str(rel_path).lstrip("/") != "release.json"
    }
    return world_runtime, cleaned


def prepare_sealed_archives(
    benchmark_import: Any,
    spec: Any,
    report: Mapping[str, Any],
    *,
    is_train_task_id_fn: Callable[[Any, str], bool],
    is_validation_task_id_fn: Callable[[Any, str], bool],
    test_only_rl_message: str,
    rl_train_split_message: str,
) -> PreparedBenchmarkArchives:
    """Build reproducible environment and suite `.tar.gz` archives with strict isolation."""
    organization = benchmark_import.organization
    selected_tasks = list(benchmark_import.selected_task_ids or [])
    source, domain_bundle = load_platform_upstream_domain(spec)

    # P1-6 & P2-5: fail closed at lock time if revision doesn't match or checkout drifted since parity
    if source is not None:
        assert_upstream_revision_matches(
            source,
            requested_revision=benchmark_import.upstream_revision,
            benchmark_id=spec.id,
        )
    assert_upstream_source_digest_unchanged(source, report, benchmark_id=spec.id)

    upstream_task_index: dict[str, tuple[str, Any]] = {}
    selected_task_objs: list[Any] = []
    if domain_bundle is not None:
        for split_name, tasks in upstream_tasks_by_split(spec, domain_bundle).items():
            for task_obj in tasks:
                tid = upstream_task_id(task_obj)
                if tid and tid not in upstream_task_index:
                    upstream_task_index[tid] = (split_name, task_obj)
        aliases = dict(getattr(domain_bundle, "task_aliases", None) or {})
        unresolved_tasks: list[str] = []
        for task_id in selected_tasks:
            resolved_tid = (
                task_id
                if task_id in upstream_task_index
                else aliases.get(task_id, task_id)
            )
            entry = upstream_task_index.get(resolved_tid)
            if entry is None:
                unresolved_tasks.append(str(task_id))
            else:
                if task_id not in upstream_task_index:
                    upstream_task_index[task_id] = entry
                selected_task_objs.append(entry[1])
        if unresolved_tasks:
            raise HostedHarnessError(
                "unresolved_benchmark_tasks",
                (
                    f"Selected benchmark task IDs could not be resolved against upstream "
                    f"{spec.id}: {', '.join(unresolved_tasks[:10])}"
                    + (
                        f" (+{len(unresolved_tasks) - 10} more)"
                        if len(unresolved_tasks) > 10
                        else ""
                    )
                ),
                status_code=409,
            )

    executable_world_files: dict[str, bytes] = {}
    upstream_tau: Any = None
    tau2_runner: Any = None
    if domain_bundle is not None:
        upstream_tau, tau_world_runner = import_alk_upstream_modules()
        world_runtime, executable_world_files = _build_world_files_from_alk(
            tau_world_runner, domain_bundle, selected_task_objs
        )
        source_mode = str(
            report.get("source_mode") or source_mode_for_spec(spec, source)
        )
        if spec.id == "tau2-bench":
            tau2_runner = tau_world_runner.Tau2BenchWorldRunner.from_domain_bundle(
                domain_bundle
            )
    else:
        world_runtime = None
        source_mode = str(report.get("source_mode") or SOURCE_MODE_BUNDLED_FIXTURES)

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
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "fixture_digest": str(report.get("fixture_digest") or ""),
    }

    if domain_bundle is not None:
        tools_doc, policy_doc = upstream_tools_and_policy(
            spec,
            domain_bundle,
            executable_world_files,
            fallback_tools=benchmark_tools(spec),
            fallback_policy=benchmark_policy(spec),
        )
    else:
        tools_doc = benchmark_tools(spec)
        policy_doc = benchmark_policy(spec)

    if domain_bundle is None:
        try:
            ref_trajectories, _ = load_reference_trajectories(
                spec.id, benchmark_import.upstream_revision
            )
        except (KeyError, ValueError):
            ref_trajectories = ()
        ref_by_id = {str(t["task_id"]): t for t in ref_trajectories}
    else:
        ref_by_id = {}

    scenarios_manifest: list[dict[str, str]] = []
    scenario_index: dict[str, str] = {}
    user_sim_index: dict[str, str] = {}
    verifier_index: dict[str, str] = {}
    task_docs: dict[str, tuple[str, str, dict[str, Any]]] = {}
    personas: list[dict[str, Any]] = []
    runtime_max_turns = (benchmark_import.runtime_config or {}).get("max_turns")
    policy_ref = (
        "world/wiki.md"
        if "world/wiki.md" in executable_world_files
        else (
            "world/policy.md"
            if "world/policy.md" in executable_world_files
            else "policy.json"
        )
    )

    env_scenario_files: dict[str, bytes] = {}
    suite_files: dict[str, bytes] = {}

    for task_id in selected_tasks:
        slug = safe_task_slug(task_id)
        scenario_rel = f"scenarios/{slug}/scenario.json"
        user_sim_rel = f"user_simulator/scenarios/{slug}.json"
        verifier_rel = f"verifier/scenarios/{slug}.json"
        scenarios_manifest.append(
            {"key": task_id, "path": f"scenarios/{slug}", "origin": "base"}
        )
        scenario_index[task_id] = scenario_rel
        user_sim_index[task_id] = user_sim_rel
        verifier_index[task_id] = verifier_rel

        user_sim_extra: dict[str, Any] = {}
        initial_state: Any = None
        if domain_bundle is not None:
            split_name, task_obj = upstream_task_index[task_id]
            instruction = upstream_task_instruction(
                spec, benchmark_import.upstream_revision, task_id, task_obj
            )
            tests_summary, verifier_doc = build_upstream_verifier_doc(
                spec,
                task_id,
                task_obj,
                domain_bundle,
                upstream_tau,
                tau2_runner=tau2_runner,
            )
            user_id_val = getattr(task_obj, "user_id", None)
            persona_val = getattr(task_obj, "persona", None)
            ticket_val = getattr(task_obj, "ticket", None)
            if user_id_val is not None:
                user_sim_extra["user_id"] = str(user_id_val)
            if persona_val is not None:
                user_sim_extra["persona"] = persona_val
            if ticket_val is not None:
                user_sim_extra["ticket"] = ticket_val
            initial_state = getattr(task_obj, "initial_state", None)
        else:
            if not spec.test_only and is_train_task_id_fn(spec, task_id):
                split_name = "train"
            elif not spec.test_only and is_validation_task_id_fn(spec, task_id):
                split_name = "validation"
            else:
                split_name = "test"
            instruction, tests_summary, grader_spec = task_instruction_and_spec(
                spec,
                benchmark_import.upstream_revision,
                task_id,
                ref_by_id,
                is_train_task_id_fn=is_train_task_id_fn,
            )
            verifier_doc = {
                "task_id": task_id,
                "grader_kind": spec.grader_kind,
                "db_hash_algorithm": (
                    DB_HASH_ALGO_CANONICAL_JSON
                    if spec.grader_kind in ("tau_bench_db_hash", "tau2_dual_control")
                    else None
                ),
                **grader_spec,
            }

        task_docs[task_id] = (instruction, tests_summary, verifier_doc)
        personas.append(
            {
                "scenario_key": task_id,
                "scenario_name": f"{spec.name} · {task_id}",
                "name": spec.name,
                "situation": instruction,
                "outcome": tests_summary,
            }
        )

        # P0-2 / P1-8: Agent-visible scenario.json contains ZERO user-simulator script
        # (instruction/persona/ticket) and ZERO held-out verifier ground truth!
        scenario_payload: dict[str, Any] = {
            "task_id": task_id,
            "slug": slug,
            "name": task_id,
            "domain": spec.domain,
            "use_case": spec.domain,
            "split": split_name,
            "tests": tests_summary,
            "policy_ref": policy_ref,
        }
        if runtime_max_turns is not None:
            scenario_payload["max_turns"] = int(runtime_max_turns)
        scenario_bytes = canonical_json_bytes(scenario_payload)
        env_scenario_files[scenario_rel] = scenario_bytes
        suite_files[scenario_rel] = scenario_bytes

        # P0-2 / P2-12: Non-secret tau2 world setup (initial_state ONLY, never ground truth)
        # placed strictly in scenarios/<slug>/world_init.json (never mutating world/*
        # after ALK computes world/manifest_checksums.json!).
        if spec.id == "tau2-bench" and initial_state is not None:
            init_payload = canonical_json_bytes(
                {
                    "task_id": task_id,
                    "slug": slug,
                    "domain": spec.domain,
                    "initial_state": initial_state,
                }
            )
            env_scenario_files[f"scenarios/{slug}/world_init.json"] = init_payload

        # User-simulator brief kept STRICTLY in suite tarball at canonical ALK path
        suite_files[user_sim_rel] = canonical_json_bytes(
            {
                "task_id": task_id,
                "slug": slug,
                "domain": spec.domain,
                "split": split_name,
                "instruction": instruction,
                **user_sim_extra,
            }
        )

        # Authoritative held-out verifier ground truth kept STRICTLY in the suite release tarball
        suite_files[verifier_rel] = canonical_json_bytes(verifier_doc)

    scenario_index_bytes = canonical_json_bytes(scenario_index)
    env_scenario_files["scenarios/index.json"] = scenario_index_bytes
    suite_files["scenarios/index.json"] = scenario_index_bytes
    suite_files["user_simulator/index.json"] = canonical_json_bytes(user_sim_index)
    suite_files["verifier/index.json"] = canonical_json_bytes(verifier_index)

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
        "upstream_total_tasks": benchmark_import.upstream_total_tasks,
        "license": spec.license,
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "splits": dict(benchmark_import.splits or {}),
        "test_only": benchmark_import.test_only,
        "rl_allowed": not benchmark_import.test_only,
        "rl_message": (
            test_only_rl_message
            if benchmark_import.test_only
            else rl_train_split_message
        ),
        **grader_doc,
        "parity": parity_summary,
    }
    env_files: dict[str, bytes] = {
        "tools.json": canonical_json_bytes(tools_doc),
        "policy.json": canonical_json_bytes(policy_doc),
        "grader.json": canonical_json_bytes(grader_doc),
        "benchmark.json": canonical_json_bytes(benchmark_doc),
        **executable_world_files,
        **env_scenario_files,
    }
    env_manifest_core: dict[str, Any] = {
        "schema_version": ENVIRONMENT_RELEASE_SCHEMA,
        "name": benchmark_import.release_id,
        "source": "public_benchmark",
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "is_locked": True,
        **benchmark_doc,
        "is_subset": benchmark_import.is_subset,
        "subset_label": benchmark_import.subset_label or None,
        "metadata": {
            "public_benchmark": True,
            "benchmark_id": spec.id,
            "release_id": benchmark_import.release_id,
            "source_mode": source_mode,
            "world_runtime": world_runtime,
        },
    }
    env_manifest, env_archive = build_sealed_tar_gz(
        "release.json", env_manifest_core, env_files
    )
    env_digest = str(env_manifest["digest"])
    env_object_key = (
        f"harness-releases/{organization.id}/environment/"
        f"{env_digest.removeprefix('sha256:')}.tar.gz"
    )

    # Honest benchmark_grader parity proof (NEVER a fabricated postgres proof)
    proofs_doc = {
        "parity_proof": {
            "engine": BENCHMARK_GRADER_PROOF_ENGINE,
            "verification_mode": parity_summary["verification_mode"],
            "source_mode": parity_summary["source_mode"],
            "world_runtime": parity_summary["world_runtime"],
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
        "source_mode": source_mode,
        "world_runtime": world_runtime,
        "benchmark_id": spec.id,
        "release_id": benchmark_import.release_id,
        "upstream_revision": benchmark_import.upstream_revision,
        "is_subset": benchmark_import.is_subset,
        "subset_label": benchmark_import.subset_label or None,
        "scenarios": scenarios_manifest,
        "policy_profile": {},
    }
    suite_manifest, suite_archive = build_sealed_tar_gz(
        "suite.json", suite_manifest_core, suite_files
    )
    suite_digest = str(suite_manifest["digest"])
    suite_object_key = (
        f"harness-releases/{organization.id}/suite/"
        f"{suite_digest.removeprefix('sha256:')}.tar.gz"
    )

    return PreparedBenchmarkArchives(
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
