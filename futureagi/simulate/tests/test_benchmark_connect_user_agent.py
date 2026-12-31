"""Tests for connecting real user agents onto locked public benchmark releases.

Covers:
1. Scenario path normalization (`scenarios/<slug>` and `scenarios/<slug>/scenario.json`)
   in `scenario_documents()`, `_check_entries()`, `harness_run_report._scenario()`, and
   `ready_splits.suite_splits()`.
2. `POST /simulate/api/harness-releases/fit/` on locked `public_benchmark` suites
   (tool-using and tool-less benchmarks, unread vs tool-less code agents).
3. `POST /simulate/api/harness-adaptations/` direct canonical composition for
   `public_benchmark` suites (`mode="review"` and `mode="run"`):
   - No E2B `adaptation` job queued; composition created synchronously in `COMPLETED`.
   - Binds the user's real `AgentDefinition`, `AgentVersion`, and credentials.
   - Populates full `benchmark_release` metadata, `HarnessLockedVersion`, and splits.
   - Enforces `assert_benchmark_rl_allowed`, `assert_benchmark_mutable`, and
     `enforce_benchmark_run_repeats`.
   - `mode="run"` starts a run with `trials == repeats` and populates
     `metadata["adaptation_result"]`.
   - Idempotency replay does not re-dispatch a completed composition.
4. `GET /simulate/agent-definitions/` excludes placeholder `public_benchmark` runner
   agents while keeping real code/hosted/unattached user agents even after adapting
   onto a public benchmark.
"""

from __future__ import annotations

import copy
import gzip
import hashlib
import io
import json
import tarfile
from typing import Any

import pytest

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessLockedVersion,
    HarnessLockedVersionMember,
    HarnessTaskSplit,
    HostedHarnessJob,
    TaskSplit,
)
from simulate.models.agent_setup import AgentTool, AgentVersionSetup
from simulate.services import (
    harness_agent_versions,
    harness_releases,
    harness_run_report,
)
from simulate.services.harness_releases import (
    CODE_AGENT,
    ENVIRONMENT_RELEASE_SCHEMA,
    MCP_CLIENT,
    SUITE_RELEASE_SCHEMA,
    _check_entries,
    is_public_benchmark_suite,
    release_manifest_digest,
    scenario_document_path,
    scenario_documents,
    scenario_folder,
)
from simulate.services.harness_versioning.ready_splits import suite_splits
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_json_bytes,
)
from simulate.services.hosted_harness_gateway import PlatformSecretResolver
from simulate.services.public_benchmark_runtime import (
    BENCHMARK_GRADER_PROOF_ENGINE,
    SOURCE_MODE_PINNED_ARCHIVE,
    VERIFICATION_MODE_LIVE_WORLD_REPLAY,
    safe_task_slug,
)
from simulate.services.public_benchmarks import (
    assert_benchmark_mutable,
    assert_benchmark_rl_allowed,
    benchmark_release_metadata,
    create_benchmark_import,
    enforce_benchmark_run_repeats,
    finalize_locked_benchmark_import,
    get_benchmark_spec,
)

pytestmark = pytest.mark.django_db

FIT_URL = "/simulate/api/harness-releases/fit/"
ADAPTATIONS_URL = "/simulate/api/harness-adaptations/"
AGENT_DEFINITIONS_URL = "/simulate/agent-definitions/"

CODE_AGENT_RUNTIME = {
    "language": "python",
    "command": ["python", "app.py"],
    "requirements_files": ["requirements.txt"],
    "interface": {
        "kind": "http",
        "path": "/chat",
        "port": 8000,
        "protocol": "json_template",
        "request_template": {
            "message": "{{new_message_content}}",
            "session_id": "{{thread_id}}",
        },
        "response_path": "reply",
    },
}

CODE_AGENT_CONTRACT = {
    "agent": "retail-code-agent",
    "system_prompt_excerpt": "You are a helpful retail customer support agent.",
    "tools": [
        {
            "name": "lookup_order",
            "description": "Find an order by its id.",
            "args": ["order_id"],
            "arg_types": {"order_id": "string"},
            "arg_required": ["order_id"],
        },
        {
            "name": "cancel_pending_order",
            "description": "Cancel a pending order.",
            "args": ["order_id", "reason"],
            "arg_types": {"order_id": "string", "reason": "string"},
            "arg_required": ["order_id"],
        },
    ],
    "runtime": CODE_AGENT_RUNTIME,
    "tool_entrypoints": [
        {
            "mode": "import",
            "tool": "lookup_order",
            "module": "tools",
            "callable": "lookup_order",
        },
        {
            "mode": "import",
            "tool": "cancel_pending_order",
            "module": "tools",
            "callable": "cancel_pending_order",
        },
    ],
    "runtime_dependencies": [{"kind": "inference", "name": "openai"}],
}

TOOLLESS_AGENT_CONTRACT = {
    "agent": "math-code-agent",
    "system_prompt_excerpt": "Solve math problems step by step.",
    "tools": [],
    "runtime": CODE_AGENT_RUNTIME,
    "tool_entrypoints": [],
    "runtime_dependencies": [{"kind": "inference", "name": "openai"}],
}

CODE_AGENT_SECRETS = {
    "OPENAI_API_KEY": "sk-test-bench-agent",
}


def _build_sealed_archive(
    manifest_name: str,
    manifest_core: dict[str, Any],
    files: dict[str, bytes],
) -> tuple[dict[str, Any], bytes]:
    records = [
        {
            "path": rel,
            "sha256": hashlib.sha256(body).hexdigest(),
            "size": len(body),
        }
        for rel, body in sorted(files.items())
    ]
    manifest = {**manifest_core, "files": records}
    manifest["digest"] = release_manifest_digest(manifest)

    raw_tar = io.BytesIO()
    with tarfile.open(fileobj=raw_tar, mode="w") as tar:
        for rel, body in sorted(
            {manifest_name: canonical_json_bytes(manifest), **files}.items()
        ):
            info = tarfile.TarInfo(name=rel)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz:
        gz.write(raw_tar.getvalue())
    return manifest, buf.getvalue()


def _create_locked_benchmark_release(
    organization,
    workspace,
    user,
    storage,
    *,
    benchmark_id: str = "tau-bench-retail",
    repeats: int = 4,
    task_ids: list[str] | None = None,
    tools_doc: list[dict[str, Any]] | None = None,
    use_file_path_in_manifest: bool = True,
):
    """Create a sealed, locked public benchmark import + releases in-memory via `storage`."""
    spec = get_benchmark_spec(benchmark_id, organization=organization)
    selected_tasks = task_ids or list(spec.sample_tasks[:2])
    benchmark_import = create_benchmark_import(
        organization,
        workspace,
        user,
        benchmark_id=spec.id,
        task_selection_mode="subset",
        selected_task_ids=selected_tasks,
        repeats=repeats,
    )
    parity_summary = {
        "is_matched": True,
        "matched": len(selected_tasks),
        "total": len(selected_tasks),
        "known_failures": 1,
        "known_failure_task": spec.known_failure_task,
        "known_failure_matched": True,
        "verification_mode": VERIFICATION_MODE_LIVE_WORLD_REPLAY,
        "source_mode": SOURCE_MODE_PINNED_ARCHIVE,
        "world_runtime": spec.world_runtime,
        "fixture_digest": "sha256:" + "a" * 64,
    }
    benchmark_import.parity_report = parity_summary
    benchmark_import.parity_matched = True
    benchmark_import.save(update_fields=["parity_report", "parity_matched"])

    resolved_tools = (
        [
            {
                "name": "lookup_order",
                "description": "Look up an order",
                "mutates_state": False,
                "parameters": {
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                },
            },
            {
                "name": "cancel_pending_order",
                "description": "Cancel a pending order",
                "mutates_state": True,
                "parameters": {
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                },
            },
        ]
        if tools_doc is None
        else list(tools_doc)
    )
    policy_doc = {
        "rules": [{"id": "policy-1", "text": "Verify order before canceling."}]
    }
    env_files = {
        "tools.json": canonical_json_bytes(resolved_tools),
        "policy.json": canonical_json_bytes(policy_doc),
    }
    env_manifest, env_archive = _build_sealed_archive(
        "release.json",
        {
            "schema_version": ENVIRONMENT_RELEASE_SCHEMA,
            "name": benchmark_import.release_id,
            "source": "public_benchmark",
            "source_mode": SOURCE_MODE_PINNED_ARCHIVE,
            "world_runtime": spec.world_runtime,
            "is_locked": True,
            "benchmark_id": spec.id,
            "benchmark_name": spec.name,
            "release_id": benchmark_import.release_id,
            "upstream": spec.upstream,
            "upstream_url": spec.upstream_url,
            "upstream_revision": benchmark_import.upstream_revision,
            "upstream_total_tasks": benchmark_import.upstream_total_tasks,
            "license": spec.license,
            "grader_kind": spec.grader_kind,
            "grader_label": spec.grader_label,
            "metric_name": spec.metric_name,
            "repeats": repeats,
            "splits": dict(benchmark_import.splits or {}),
            "test_only": benchmark_import.test_only,
            "rl_allowed": not benchmark_import.test_only,
            "is_subset": benchmark_import.is_subset,
            "subset_label": benchmark_import.subset_label or None,
            **spec.determinism_metadata(repeats=repeats),
            "parity": parity_summary,
            "metadata": {"public_benchmark": True, "benchmark_id": spec.id},
        },
        env_files,
    )

    personas: list[dict[str, Any]] = []
    scenarios_manifest: list[dict[str, Any]] = []
    suite_files: dict[str, bytes] = {}
    task_docs: dict[str, tuple[str, str]] = {}
    for task_id in selected_tasks:
        slug = safe_task_slug(task_id)
        folder = f"scenarios/{slug}"
        scenario_rel = f"{folder}/scenario.json"
        instruction = f"Complete benchmark task {task_id}."
        tests_summary = f"Grade {task_id} via {spec.grader_label}"
        personas.append(
            {
                "scenario_key": task_id,
                "scenario_name": f"{spec.name} · {task_id}",
                "name": spec.name,
                "situation": instruction,
                "outcome": tests_summary,
                "split": "test",
            }
        )
        suite_files[scenario_rel] = canonical_json_bytes(
            {
                "task_id": task_id,
                "slug": slug,
                "name": task_id,
                "domain": spec.domain,
                "use_case": spec.domain,
                "split": "test",
                "tests": tests_summary,
            }
        )
        scenarios_manifest.append(
            {
                "key": task_id,
                "name": task_id,
                # Real public benchmark releases store file path in `path` and folder in `folder`.
                "path": scenario_rel if use_file_path_in_manifest else folder,
                "folder": folder,
                "origin": "base",
                "use_case": spec.domain,
                "split": "test",
            }
        )
        task_docs[task_id] = (instruction, tests_summary)

    suite_files["provision.json"] = canonical_json_bytes({"personas": personas})
    suite_files["proofs.json"] = canonical_json_bytes(
        {
            "parity_proof": {
                "engine": BENCHMARK_GRADER_PROOF_ENGINE,
                "parity_matched": True,
                "known_failure_matched": True,
                "fixture_digest": parity_summary["fixture_digest"],
            }
        }
    )
    suite_manifest, suite_archive = _build_sealed_archive(
        "suite.json",
        {
            "schema_version": SUITE_RELEASE_SCHEMA,
            "name": f"{benchmark_import.release_id}-suite",
            "environment": {"digest": env_manifest["digest"]},
            "source": "public_benchmark",
            "source_mode": SOURCE_MODE_PINNED_ARCHIVE,
            "world_runtime": spec.world_runtime,
            "benchmark_id": spec.id,
            "release_id": benchmark_import.release_id,
            "upstream_revision": benchmark_import.upstream_revision,
            "is_subset": benchmark_import.is_subset,
            "subset_label": benchmark_import.subset_label or None,
            "scenarios": scenarios_manifest,
            "policy_profile": {},
        },
        suite_files,
    )

    env_object_key = (
        f"harness-releases/{organization.id}/environment/"
        f"{env_manifest['digest'].removeprefix('sha256:')}.tar.gz"
    )
    suite_object_key = (
        f"harness-releases/{organization.id}/suite/"
        f"{suite_manifest['digest'].removeprefix('sha256:')}.tar.gz"
    )
    harness_releases.upload_release_archive(env_object_key, env_archive)
    harness_releases.upload_release_archive(suite_object_key, suite_archive)

    locked_import = finalize_locked_benchmark_import(
        benchmark_import,
        env_digest=env_manifest["digest"],
        env_object_key=env_object_key,
        env_manifest=env_manifest,
        tools_doc=resolved_tools,
        policy_doc=policy_doc,
        suite_digest=suite_manifest["digest"],
        suite_object_key=suite_object_key,
        suite_manifest=suite_manifest,
        personas=personas,
        task_docs=task_docs,
        selected_tasks=selected_tasks,
        parity_summary=parity_summary,
        user=user,
    )
    return locked_import


def _make_code_agent(
    organization,
    workspace,
    monkeypatch,
    *,
    name: str = "My Retail Code Agent",
    contract: dict[str, Any] | None = CODE_AGENT_CONTRACT,
    secrets: dict[str, str] | None = CODE_AGENT_SECRETS,
):
    definition = AgentDefinition.no_workspace_objects.create(
        agent_name=name,
        agent_type="text",
        provider="",
        inbound=True,
        organization=organization,
        workspace=workspace,
        description="User uploaded code agent",
    )
    version = AgentVersion.no_workspace_objects.create(
        agent_definition=definition,
        version_number=1,
        version_name="v1",
        organization=organization,
        workspace=workspace,
        description="",
        commit_message="",
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=definition,
        organization=organization,
        workspace=workspace,
        hash="sha256:" + "d" * 64,
        source_kind="archive",
        trigger="connect",
        source={"archive_artifact_id": "6b0c2a4e-5d1f-4c1a-9e7b-1f2a3b4c5d6e"},
        preflight_status=(
            HarnessAgentVersionRuntime.PreflightStatus.PASSED
            if contract
            else HarnessAgentVersionRuntime.PreflightStatus.PENDING
        ),
    )
    setup = AgentVersionSetup.no_workspace_objects.create(
        agent_version=version,
        status=AgentVersionSetup.Status.STORED,
        agent_type="text",
        agent_kind="source",
        name=name,
        raw_setup={"framework": {"name": "openai_agents", "version": "0.1.0"}},
    )
    if contract and contract.get("tools"):
        for idx, tool in enumerate(contract["tools"]):
            AgentTool.no_workspace_objects.create(
                setup=setup,
                position=idx,
                name=tool["name"],
                description=tool.get("description") or "",
                kind="custom",
                parameters={"type": "object", "properties": {}},
            )

    from simulate.services import agent_contracts

    previous_contract = agent_contracts.stored_version_contract
    monkeypatch.setattr(
        agent_contracts,
        "stored_version_contract",
        lambda version_id: (
            copy.deepcopy(contract)
            if str(version_id) == str(version.id)
            else previous_contract(version_id)
        ),
    )
    previous_values = harness_agent_versions._version_values
    monkeypatch.setattr(
        harness_agent_versions,
        "_version_values",
        lambda org_id, version_id: (
            dict(secrets or {})
            if str(version_id) == str(version.id)
            else previous_values(org_id, version_id)
        ),
    )
    return version


# ---------------------------------------------------------------------------
# 1. Scenario path normalization across all readers
# ---------------------------------------------------------------------------


class TestScenarioPathNormalization:
    def test_helpers_handle_folder_and_file_paths(self):
        std_entry = {"key": "refund", "path": "scenarios/refund", "origin": "base"}
        bench_entry = {
            "key": "retail-1",
            "name": "retail-1",
            "path": "scenarios/retail-1/scenario.json",
            "folder": "scenarios/retail-1",
            "origin": "base",
        }
        bench_no_folder = {
            "key": "retail-2",
            "path": "scenarios/retail-2/scenario.json",
            "origin": "base",
        }

        assert scenario_document_path(std_entry) == "scenarios/refund/scenario.json"
        assert scenario_folder(std_entry) == "scenarios/refund"

        assert scenario_document_path(bench_entry) == "scenarios/retail-1/scenario.json"
        assert scenario_folder(bench_entry) == "scenarios/retail-1"

        assert (
            scenario_document_path(bench_no_folder)
            == "scenarios/retail-2/scenario.json"
        )
        assert scenario_folder(bench_no_folder) == "scenarios/retail-2"

    def test_scenario_documents_check_entries_run_report_and_splits(self):
        files = {
            "scenarios/refund/scenario.json": json.dumps(
                {"name": "refund", "use_case": "returns"}
            ).encode(),
            "scenarios/retail-1/scenario.json": json.dumps(
                {"name": "retail-1", "use_case": "retail"}
            ).encode(),
        }
        suite = {
            "files": [{"path": path} for path in files],
            "scenarios": [
                {"key": "refund", "path": "scenarios/refund", "origin": "base"},
                {
                    "key": "retail-1",
                    "name": "retail-1",
                    "path": "scenarios/retail-1/scenario.json",
                    "folder": "scenarios/retail-1",
                    "origin": "base",
                },
            ],
        }

        # _check_entries accepts both folder and file paths
        _check_entries(suite)

        # scenario_documents reads both cleanly without KeyError
        docs = scenario_documents(suite, files.__getitem__)
        assert [(d["scenario_key"], d["folder"], d["name"]) for d in docs] == [
            ("refund", "scenarios/refund", "refund"),
            ("retail-1", "scenarios/retail-1", "retail-1"),
        ]

        # harness_run_report._scenario never displays "scenario.json"
        std_row = harness_run_report._scenario(
            "refund",
            suite["scenarios"][0],
            {"scenario_name": "Refund"},
            {1: "passed"},
            1,
        )
        bench_row = harness_run_report._scenario(
            "retail-1",
            suite["scenarios"][1],
            {"scenario_name": "Retail · retail-1"},
            {1: "passed"},
            1,
        )
        bench_without_name_row = harness_run_report._scenario(
            "retail-1",
            {
                "key": "retail-1",
                "path": "scenarios/retail-1/scenario.json",
                "origin": "base",
            },
            {"scenario_name": "Retail · retail-1"},
            {1: "passed"},
            1,
        )
        assert std_row["name"] == "refund"
        assert bench_row["name"] == "retail-1"
        assert bench_without_name_row["name"] == "retail-1"

        # ready_splits.suite_splits reads both path formats cleanly
        splits = suite_splits("mixed-suite", suite, files.get)
        assert set(splits) == {"refund", "retail-1"}


# ---------------------------------------------------------------------------
# 2. POST /simulate/api/harness-releases/fit/ on public benchmark suites
# ---------------------------------------------------------------------------


class TestPublicBenchmarkReleaseFit:
    def test_fit_succeeds_for_public_benchmark_suite_with_file_paths(
        self, auth_client, organization, workspace, user, storage, monkeypatch
    ):
        locked_import = _create_locked_benchmark_release(
            organization,
            workspace,
            user,
            storage,
            benchmark_id="tau-bench-retail",
            repeats=4,
            use_file_path_in_manifest=True,
        )
        suite = locked_import.locked_suite_release
        assert is_public_benchmark_suite(suite)
        code_agent = _make_code_agent(organization, workspace, monkeypatch)

        response = auth_client.post(
            FIT_URL,
            {"suite_id": str(suite.id), "agent_version_id": str(code_agent.id)},
            format="json",
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["total"] == len(locked_import.selected_task_ids)
        assert body["unmeasured"] == []
        assert sorted(t["name"] for t in body["agent_tools"]) == [
            "cancel_pending_order",
            "lookup_order",
        ]
        assert {row["world"]: row["kind"] for row in body["rows"]} == {
            "lookup_order": "matched",
            "cancel_pending_order": "matched",
        }

    def test_fit_allows_toolless_code_agent_on_toolless_benchmark(
        self, auth_client, organization, workspace, user, storage, monkeypatch
    ):
        locked_import = _create_locked_benchmark_release(
            organization,
            workspace,
            user,
            storage,
            benchmark_id="tau-bench-retail",
            repeats=1,
            tools_doc=[],
            use_file_path_in_manifest=True,
        )
        suite = locked_import.locked_suite_release
        toolless_agent = _make_code_agent(
            organization,
            workspace,
            monkeypatch,
            name="Math Solver",
            contract=TOOLLESS_AGENT_CONTRACT,
        )

        response = auth_client.post(
            FIT_URL,
            {"suite_id": str(suite.id), "agent_version_id": str(toolless_agent.id)},
            format="json",
        )

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["agent_tools"] == []
        assert body["rows"] == []
        assert body["total"] == len(locked_import.selected_task_ids)
        assert body["unmeasured"] == []

    def test_fit_still_rejects_unread_code_agent_on_toolless_benchmark(
        self,
        auth_client,
        organization,
        workspace,
        user,
        storage,
        monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        from simulate.tasks import harness_agent_versions as tasks

        locked_import = _create_locked_benchmark_release(
            organization,
            workspace,
            user,
            storage,
            benchmark_id="tau-bench-retail",
            repeats=1,
            tools_doc=[],
            use_file_path_in_manifest=True,
        )
        suite = locked_import.locked_suite_release
        unread_agent = _make_code_agent(
            organization,
            workspace,
            monkeypatch,
            name="Unread Agent",
            contract=None,
        )

        assert (
            unread_agent.harness_runtime.preflight_status
            == HarnessAgentVersionRuntime.PreflightStatus.PENDING
        )
        scheduled = []
        monkeypatch.setattr(
            tasks,
            "schedule_agent_contract_reading",
            lambda version_id, **kwargs: scheduled.append(version_id),
        )
        with django_capture_on_commit_callbacks(execute=True):
            response = auth_client.post(
                FIT_URL,
                {"suite_id": str(suite.id), "agent_version_id": str(unread_agent.id)},
                format="json",
            )

        assert response.status_code == 409, response.content
        body = response.json()
        assert body["error"] == "agent_reading_pending"
        assert body["retryable"] is True
        assert scheduled == []


# ---------------------------------------------------------------------------
# 3. Direct canonical composition in POST /simulate/api/harness-adaptations/
# ---------------------------------------------------------------------------


class TestPublicBenchmarkDirectAdaptation:
    def test_review_mode_composes_directly_without_e2b_adaptation_job(
        self, auth_client, organization, workspace, user, storage, monkeypatch
    ):
        from simulate.temporal import client as temporal_client

        started_workflows: list[str] = []
        monkeypatch.setattr(
            temporal_client,
            "start_hosted_harness_gateway_workflow",
            lambda job_id, *args: started_workflows.append(str(job_id)),
        )

        locked_import = _create_locked_benchmark_release(
            organization,
            workspace,
            user,
            storage,
            benchmark_id="tau-bench-retail",
            repeats=4,
            use_file_path_in_manifest=True,
        )
        suite = locked_import.locked_suite_release
        code_agent = _make_code_agent(organization, workspace, monkeypatch)

        payload = {
            "suite_id": str(suite.id),
            "agent_version_id": str(code_agent.id),
            "name": "tau-bench Retail · My Retail Code Agent",
            "idempotency_key": "bench-review-1",
            "mode": "review",
        }
        response = auth_client.post(ADAPTATIONS_URL, payload, format="json")

        assert response.status_code == 202, response.content
        assert started_workflows == []

        body = response.json()
        composition_id = body["job"]["job_id"]
        assert body["status"]["state"] == HostedHarnessJob.State.COMPLETED

        composed = HostedHarnessJob.no_workspace_objects.get(id=composition_id)
        assert composed.state == HostedHarnessJob.State.COMPLETED
        assert composed.payload["agent"]["connector"] == MCP_CLIENT
        assert composed.payload["metadata"][CODE_AGENT]["runtime"] == CODE_AGENT_RUNTIME
        assert "adaptation" not in composed.payload["metadata"]
        assert composed.run_test is not None
        assert composed.run_test.agent_definition_id == code_agent.agent_definition_id
        assert composed.run_test.agent_version_id == code_agent.id
        assert PlatformSecretResolver().resolve(composed) == CODE_AGENT_SECRETS

        # Canonical binding invariants
        binding = composed.payload["metadata"]["release_composition"]["binding"]
        assert binding["mode"] == "canonical"
        assert binding["agent"]["agent_definition_id"] == str(
            code_agent.agent_definition_id
        )
        assert binding["agent"]["agent_version_id"] == str(code_agent.id)
        assert binding["agent"]["provider_target_id"] == str(
            code_agent.agent_definition_id
        )
        assert binding["agent"]["provider_digest"].startswith("sha256:")

        # Full locked benchmark_release metadata
        bench_meta = benchmark_release_metadata(composed)
        assert bench_meta is not None
        assert bench_meta["is_locked"] is True
        assert bench_meta["immutable"] is True
        assert bench_meta["repeats"] == 4
        assert bench_meta["test_only"] is True
        assert bench_meta["rl_allowed"] is False
        assert bench_meta["benchmark_id"] == "tau-bench-retail"
        assert bench_meta["release_id"] == locked_import.release_id
        assert bench_meta["grader_kind"] == "tau_bench_db_hash"
        assert bench_meta["environment_release_id"] == str(
            locked_import.locked_environment_release_id
        )
        assert bench_meta["environment_release_digest"] == (
            locked_import.locked_environment_release.digest
        )
        assert bench_meta["suite_release_id"] == str(suite.id)
        assert bench_meta["suite_release_digest"] == suite.digest
        assert bench_meta["frozen_summary"]

        # Locked version + task splits exist and enforce RL / immutability / repeats
        locked_version = HarnessLockedVersion.no_workspace_objects.get(
            environment=composed
        )
        assert locked_version.test_count == len(locked_import.selected_task_ids)
        assert locked_version.train_count == 0
        assert HarnessTaskSplit.no_workspace_objects.filter(
            first_locked_version=locked_version, split=TaskSplit.TEST
        ).count() == len(locked_import.selected_task_ids)
        assert HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=locked_version, split=TaskSplit.TEST
        ).count() == len(locked_import.selected_task_ids)

        with pytest.raises(HostedHarnessError) as rl_err:
            assert_benchmark_rl_allowed(composed)
        assert rl_err.value.code == "benchmark_test_only"
        assert rl_err.value.status_code == 403

        with pytest.raises(HostedHarnessError) as mut_err:
            assert_benchmark_mutable(composed)
        assert mut_err.value.code == "benchmark_release_immutable"
        assert mut_err.value.status_code == 409

        assert enforce_benchmark_run_repeats(composed, 4) == 4
        with pytest.raises(HostedHarnessError) as rep_err:
            enforce_benchmark_run_repeats(composed, 1)
        assert rep_err.value.code == "benchmark_repeats_locked"
        assert rep_err.value.status_code == 400

        # Idempotent replay returns the same composition and dispatches no workflow
        replay = auth_client.post(ADAPTATIONS_URL, payload, format="json")
        assert replay.status_code == 202, replay.content
        assert replay.json()["job"]["job_id"] == composition_id
        assert started_workflows == []

    def test_run_mode_starts_run_with_locked_repeats_and_records_adaptation_result(
        self, auth_client, organization, workspace, user, storage, monkeypatch
    ):
        from simulate.services import harness_usage
        from simulate.temporal import client as temporal_client

        started_workflows: list[str] = []
        monkeypatch.setattr(
            temporal_client,
            "start_hosted_harness_gateway_workflow",
            lambda job_id, *args: started_workflows.append(str(job_id)),
        )
        monkeypatch.setattr(
            harness_usage, "require_harness_call_usage", lambda *args, **kwargs: None
        )

        locked_import = _create_locked_benchmark_release(
            organization,
            workspace,
            user,
            storage,
            benchmark_id="tau-bench-retail",
            repeats=4,
            use_file_path_in_manifest=True,
        )
        suite = locked_import.locked_suite_release
        code_agent = _make_code_agent(organization, workspace, monkeypatch)

        response = auth_client.post(
            ADAPTATIONS_URL,
            {
                "suite_id": str(suite.id),
                "agent_version_id": str(code_agent.id),
                "name": "tau-bench Retail · Run Mode",
                "idempotency_key": "bench-run-1",
                "mode": "run",
            },
            format="json",
        )

        assert response.status_code == 202, response.content
        body = response.json()
        composition_id = body["job"]["job_id"]
        result = body["job"]["metadata"]["adaptation_result"]
        assert result["composition_id"] == composition_id
        assert "run" in result, result
        run_info = result["run"]
        assert run_info["job_id"]
        assert run_info["run_test_id"]
        assert run_info["test_execution_id"]

        # Only the started run job was dispatched to Temporal, never an adaptation job.
        assert started_workflows == [run_info["job_id"]]

        run_job = HostedHarnessJob.no_workspace_objects.get(id=run_info["job_id"])
        assert str(run_job.environment_id) == composition_id
        assert run_job.payload["metadata"]["trials"] == 4
        assert run_job.payload["metadata"]["run_manifest"]["selection"]["trials"] == 4
        assert run_job.test_execution is not None
        assert run_job.test_execution.trials == 4
        assert (
            run_job.test_execution.agent_definition_id == code_agent.agent_definition_id
        )
        assert run_job.test_execution.agent_version_id == code_agent.id

        # Release launch includes --source /work/source for code agent composition
        launch = harness_releases.release_launch_for(run_job)
        assert launch is not None
        assert "--source /work/source" in launch.bundle_command

    def test_toolless_benchmark_allows_toolless_code_agent_adaptation(
        self, auth_client, organization, workspace, user, storage, monkeypatch
    ):
        from simulate.temporal import client as temporal_client

        started_workflows: list[str] = []
        monkeypatch.setattr(
            temporal_client,
            "start_hosted_harness_gateway_workflow",
            lambda job_id, *args: started_workflows.append(str(job_id)),
        )
        locked_import = _create_locked_benchmark_release(
            organization,
            workspace,
            user,
            storage,
            benchmark_id="tau-bench-retail",
            repeats=1,
            tools_doc=[],
            use_file_path_in_manifest=True,
        )
        suite = locked_import.locked_suite_release
        toolless_agent = _make_code_agent(
            organization,
            workspace,
            monkeypatch,
            name="Math Code Agent",
            contract=TOOLLESS_AGENT_CONTRACT,
        )

        response = auth_client.post(
            ADAPTATIONS_URL,
            {
                "suite_id": str(suite.id),
                "agent_version_id": str(toolless_agent.id),
                "name": "Toolless Bench · Math Code Agent",
                "idempotency_key": "bench-toolless-1",
                "mode": "review",
            },
            format="json",
        )

        assert response.status_code == 202, response.content
        assert started_workflows == []
        composed = HostedHarnessJob.no_workspace_objects.get(
            id=response.json()["job"]["job_id"]
        )
        assert composed.state == HostedHarnessJob.State.COMPLETED
        assert composed.payload["agent"]["config"]["tools"] == []


# ---------------------------------------------------------------------------
# 4. GET /simulate/agent-definitions/ excludes public_benchmark placeholder
# ---------------------------------------------------------------------------


class TestAgentDefinitionListExcludesBenchmarkStub:
    def test_excludes_placeholder_benchmark_runner_but_keeps_real_user_agents(
        self, auth_client, organization, workspace, user, storage, monkeypatch
    ):
        # Locking a benchmark creates a placeholder AgentDefinition with
        # provider=None and source.kind="public_benchmark".
        locked_import = _create_locked_benchmark_release(
            organization,
            workspace,
            user,
            storage,
            benchmark_id="tau-bench-retail",
            repeats=4,
            use_file_path_in_manifest=True,
        )
        placeholder_agent_id = str(
            locked_import.environment_job.run_test.agent_definition_id
        )

        # Real code agent (adapted onto the public benchmark!)
        code_agent_version = _make_code_agent(
            organization, workspace, monkeypatch, name="Real Uploaded Agent"
        )
        adapt_response = auth_client.post(
            ADAPTATIONS_URL,
            {
                "suite_id": str(locked_import.locked_suite_release_id),
                "agent_version_id": str(code_agent_version.id),
                "name": "Retail · Real Uploaded Agent",
                "idempotency_key": "bench-keep-real-agent",
                "mode": "review",
            },
            format="json",
        )
        assert adapt_response.status_code == 202, adapt_response.content

        # Real hosted provider agent (Retell)
        retell_agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Real Retell Agent",
            agent_type="text",
            provider="retell",
            assistant_id="agent_retell_123",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )

        # Unattached agent with provider=None and no environments (_source is NULL)
        unattached_agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Fresh Unattached Agent",
            agent_type="text",
            provider=None,
            inbound=True,
            organization=organization,
            workspace=workspace,
        )

        response = auth_client.get(AGENT_DEFINITIONS_URL)
        assert response.status_code == 200, response.content
        returned_ids = {row["id"] for row in response.json()["results"]}

        assert placeholder_agent_id not in returned_ids
        assert str(code_agent_version.agent_definition_id) in returned_ids
        assert str(retell_agent.id) in returned_ids
        assert str(unattached_agent.id) in returned_ids


# ---------------------------------------------------------------------------
# 5. Security, ALK digest parity, workspace isolation, race & edge-case tests
# ---------------------------------------------------------------------------


class TestBenchmarkAdaptationSecurityAndParity:
    def test_mcp_client_canonical_binding_matches_alk_declared_profile_digest_exactly(
        self, organization, workspace, monkeypatch
    ):
        from simulate.services.harness_releases import (
            canonical_agent_binding,
            declared_agent_digest,
            declared_agent_profile,
        )

        code_agent = _make_code_agent(
            organization, workspace, monkeypatch, name="τ-bench Retail Agent"
        )
        env_digest = "sha256:" + "e" * 64

        # Case 1: explicit agent_id present
        config_with_id = {
            "name": "τ-bench Retail Agent",
            "instructions": "Be helpful · follow policy.",
            "tools": [
                {
                    "name": "lookup_order",
                    "description": "Find an order.",
                    "parameters": {
                        "type": "object",
                        "properties": {"order_id": {"type": "string"}},
                        "required": ["order_id"],
                    },
                }
            ],
            "agent_id": str(code_agent.agent_definition_id),
        }
        expected_profile_with_id = {
            "provider": "declared",
            "source_target_id": str(code_agent.agent_definition_id),
            "name": "τ-bench Retail Agent",
            "modality": "chat",
            "instructions": "Be helpful · follow policy.",
            "tools": config_with_id["tools"],
            "agent_id": str(code_agent.agent_definition_id),
        }
        expected_digest_with_id = (
            "sha256:"
            + hashlib.sha256(
                json.dumps(
                    expected_profile_with_id,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()
        )
        assert declared_agent_profile(config_with_id) == expected_profile_with_id
        assert declared_agent_digest(config_with_id) == expected_digest_with_id
        binding = canonical_agent_binding(
            code_agent, MCP_CLIENT, config_with_id, env_digest
        )
        assert binding["agent"]["provider_target_id"] == str(
            code_agent.agent_definition_id
        )
        assert binding["agent"]["provider_digest"] == expected_digest_with_id

        # Case 2: empty agent_id falls back to ALK _slug(name) and omits agent_id key
        config_no_id = {
            "name": "Northwind Retail Bot!",
            "instructions": "",
            "tools": [],
            "agent_id": "",
        }
        expected_profile_no_id = {
            "provider": "declared",
            "source_target_id": "northwind-retail-bot",
            "name": "Northwind Retail Bot!",
            "modality": "chat",
            "instructions": "",
            "tools": [],
        }
        expected_digest_no_id = (
            "sha256:"
            + hashlib.sha256(
                json.dumps(
                    expected_profile_no_id,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()
        )
        binding_no_id = canonical_agent_binding(
            code_agent, MCP_CLIENT, config_no_id, env_digest
        )
        assert binding_no_id["agent"]["provider_target_id"] == "northwind-retail-bot"
        assert binding_no_id["agent"]["provider_digest"] == expected_digest_no_id

    def test_e2b_compose_step_env_sets_isolation_without_granting_capabilities(self):
        from simulate.services.hosted_sandbox.base import SandboxCommandStep
        from simulate.services.hosted_sandbox.e2b import E2BProcess

        process = E2BProcess(object(), "svc-control")
        compose_step = SandboxCommandStep(
            "python -m fi.alk.harness.releases compose --source /work/source",
            harness=False,
            env=(("ALK_PROCESS_ISOLATION", "required"),),
        )
        entrypoint_step = SandboxCommandStep(
            "python -m fi.alk.harness.hosted_entrypoint /work/job.json",
            harness=True,
        )
        script = process._isolated_command(
            (compose_step, entrypoint_step),
            "/run/futureagi/provider-commands/test.log",
            "/run/futureagi/provider-commands/test.exit",
        )
        # Split into the two setpriv invocations
        parts = script.split("setpriv ")[1:]
        assert len(parts) == 2
        compose_cmd, entrypoint_cmd = parts

        # Compose step gets ALK_PROCESS_ISOLATION=required with ZERO capabilities
        assert "--inh-caps=-all --ambient-caps=-all" in compose_cmd
        assert "+chown" not in compose_cmd
        assert "+setuid" not in compose_cmd
        assert "ALK_PROCESS_ISOLATION=required" in compose_cmd

        # Harness entrypoint step still gets capabilities and ALK_PROCESS_ISOLATION=required
        assert "+chown,+dac_override,+fowner,+kill,+setgid,+setuid" in entrypoint_cmd
        assert "ALK_PROCESS_ISOLATION=required" in entrypoint_cmd

    def test_code_agent_adaptation_ignores_caller_credential_values_and_strips_port(
        self, auth_client, organization, workspace, user, storage, monkeypatch
    ):
        locked_import = _create_locked_benchmark_release(
            organization,
            workspace,
            user,
            storage,
            benchmark_id="tau-bench-retail",
            repeats=4,
            use_file_path_in_manifest=True,
        )
        suite = locked_import.locked_suite_release
        code_agent = _make_code_agent(
            organization,
            workspace,
            monkeypatch,
            secrets={**CODE_AGENT_SECRETS, "PORT": "8000"},
        )

        response = auth_client.post(
            ADAPTATIONS_URL,
            {
                "suite_id": str(suite.id),
                "agent_version_id": str(code_agent.id),
                "name": "Retail · Secret Isolation",
                "idempotency_key": "bench-secret-isolation",
                "mode": "review",
                "credential_values": {
                    "OPENAI_API_KEY": "sk-attacker-override",
                    "PORT": "9999",
                    "INJECTED_KEY": "evil",
                },
            },
            format="json",
        )
        assert response.status_code == 202, response.content
        composed = HostedHarnessJob.no_workspace_objects.get(
            id=response.json()["job"]["job_id"]
        )
        resolved = PlatformSecretResolver().resolve(composed)
        assert resolved == CODE_AGENT_SECRETS
        assert "PORT" not in resolved
        assert "INJECTED_KEY" not in resolved

    def test_benchmark_release_metadata_is_scoped_per_workspace(
        self, organization, workspace, user, storage
    ):
        from accounts.models.workspace import Workspace
        from simulate.services.public_benchmarks import (
            benchmark_release_metadata_for_suite,
        )

        workspace_a = Workspace.objects.create(
            organization=organization,
            name="Workspace A",
            is_default=False,
            created_by=user,
        )
        workspace_b = Workspace.objects.create(
            organization=organization,
            name="Workspace B",
            is_default=False,
            created_by=user,
        )
        locked_import = _create_locked_benchmark_release(
            organization,
            workspace_a,
            user,
            storage,
            benchmark_id="tau-bench-retail",
            repeats=4,
            use_file_path_in_manifest=True,
        )
        suite = locked_import.locked_suite_release

        meta_a, *_ = benchmark_release_metadata_for_suite(
            organization, suite, workspace=workspace_a
        )
        meta_b, *_ = benchmark_release_metadata_for_suite(
            organization, suite, workspace=workspace_b
        )

        assert meta_a["import_id"] == str(locked_import.id)
        assert meta_b["import_id"] is None
        assert meta_b["supersedes_environment_id"] is None
        assert meta_b["benchmark_id"] == "tau-bench-retail"
        assert meta_b["repeats"] == 4

    def test_missing_benchmark_id_fails_loud_and_null_json_falls_back(
        self, organization, workspace, user, storage
    ):
        from simulate.services.public_benchmarks import (
            benchmark_release_metadata_for_suite,
        )

        locked_import = _create_locked_benchmark_release(
            organization,
            workspace,
            user,
            storage,
            benchmark_id="tau-bench-retail",
            repeats=4,
            use_file_path_in_manifest=True,
        )
        suite = locked_import.locked_suite_release
        env = locked_import.locked_environment_release

        # Explicit JSON null in suite_manifest["is_subset"] falls back to env_manifest["is_subset"]
        suite.manifest = {**suite.manifest, "is_subset": None}
        suite.save(update_fields=["manifest"])
        meta, *_ = benchmark_release_metadata_for_suite(
            organization, suite, workspace=workspace
        )
        assert meta["is_subset"] is True

        # Missing benchmark_id across suite/env/import raises 422 fail-loud
        locked_import.delete()
        suite.manifest = {**suite.manifest, "benchmark_id": ""}
        suite.save(update_fields=["manifest"])
        env.manifest = {**env.manifest, "benchmark_id": ""}
        env.save(update_fields=["manifest"])

        with pytest.raises(HostedHarnessError) as exc:
            benchmark_release_metadata_for_suite(
                organization, suite, workspace=workspace
            )
        assert exc.value.code == "benchmark_release_invalid"
        assert exc.value.status_code == 422

    def test_check_entries_rejects_mismatched_or_traversal_folder(self):
        base_files = [{"path": "scenarios/retail-1/scenario.json"}]
        for bad_folder in ("../escape", "/scenarios/retail-1", "scenarios/other", ""):
            with pytest.raises(HostedHarnessError) as exc:
                _check_entries(
                    {
                        "files": base_files,
                        "scenarios": [
                            {
                                "key": "retail-1",
                                "path": "scenarios/retail-1/scenario.json",
                                "folder": bad_folder,
                                "origin": "base",
                            }
                        ],
                    }
                )
            assert exc.value.code == "release_invalid"

    def test_run_measurable_never_overwrites_recorded_run_with_late_failure(
        self, auth_client, organization, workspace, user, storage, monkeypatch
    ):
        from simulate.services import harness_usage

        locked_import = _create_locked_benchmark_release(
            organization,
            workspace,
            user,
            storage,
            benchmark_id="tau-bench-retail",
            repeats=4,
            use_file_path_in_manifest=True,
        )
        suite = locked_import.locked_suite_release
        code_agent = _make_code_agent(organization, workspace, monkeypatch)

        response = auth_client.post(
            ADAPTATIONS_URL,
            {
                "suite_id": str(suite.id),
                "agent_version_id": str(code_agent.id),
                "name": "Retail · Race Check",
                "idempotency_key": "bench-race-1",
                "mode": "review",
            },
            format="json",
        )
        assert response.status_code == 202
        composed = HostedHarnessJob.no_workspace_objects.get(
            id=response.json()["job"]["job_id"]
        )
        # Simulate another racing worker having already recorded a started run in DB
        recorded_run = {
            "job_id": "11111111-1111-1111-1111-111111111111",
            "run_test_id": "22222222-2222-2222-2222-222222222222",
            "test_execution_id": "33333333-3333-3333-3333-333333333333",
        }
        stale_copy = HostedHarnessJob.no_workspace_objects.get(id=composed.id)
        composed.payload["metadata"]["adaptation_result"] = {
            "composition_id": str(composed.id),
            "run": recorded_run,
        }
        composed.save(update_fields=["payload", "updated_at"])

        # Racing caller fails during usage check on stale_copy
        def fail_usage(*_args, **_kwargs):
            raise HostedHarnessError("usage_denied", "limit reached", status_code=402)

        monkeypatch.setattr(harness_usage, "require_harness_call_usage", fail_usage)
        updated = harness_releases._run_measurable(stale_copy, str(composed.id))
        result = updated.payload["metadata"]["adaptation_result"]
        assert result["run"] == recorded_run
        assert "run_failure" not in result

    def test_manifest_release_name_normalizes_hyphenated_benchmark_slugs(self):
        assert (
            harness_releases._manifest_release_name("tau-59a200c-retail-2")
            == "tau_59a200c_retail_2"
        )
        assert harness_releases._manifest_release_name("gsm8k-v1") == "gsm8k_v1"
        assert harness_releases._manifest_release_name("retail_world") == "retail_world"
        assert harness_releases._manifest_release_name("123-bench") == "env_123_bench"

    def test_zero_tool_agent_fits_and_adapts_on_benchmark_with_world_tools(
        self, auth_client, organization, workspace, user, storage, monkeypatch
    ):
        locked_import = _create_locked_benchmark_release(
            organization,
            workspace,
            user,
            storage,
            benchmark_id="gsm8k",
            repeats=1,
            tools_doc=[
                {
                    "name": "submit_answer",
                    "description": "Submit numeric answer",
                    "parameters": {
                        "type": "object",
                        "properties": {"answer": {"type": "string"}},
                    },
                }
            ],
            use_file_path_in_manifest=True,
        )
        suite = locked_import.locked_suite_release
        zero_tool_agent = _make_code_agent(
            organization,
            workspace,
            monkeypatch,
            name="Zero-Tool Reasoning Agent",
            contract=TOOLLESS_AGENT_CONTRACT,
        )

        fit_resp = auth_client.post(
            FIT_URL,
            {"suite_id": str(suite.id), "agent_version_id": str(zero_tool_agent.id)},
            format="json",
        )
        assert fit_resp.status_code == 200, fit_resp.content

        adapt_resp = auth_client.post(
            ADAPTATIONS_URL,
            {
                "suite_id": str(suite.id),
                "agent_version_id": str(zero_tool_agent.id),
                "name": "GSM8K · Zero-Tool Agent",
                "idempotency_key": "bench-zero-tool-1",
                "mode": "review",
            },
            format="json",
        )
        assert adapt_resp.status_code == 202, adapt_resp.content

    def test_benchmark_job_payload_includes_subset_size_for_subsets(
        self, organization, workspace, user
    ):
        from simulate.services.public_benchmark_runtime.e2b_jobs import (
            benchmark_job_payload,
        )
        from simulate.services.public_benchmarks import (
            create_benchmark_import,
            get_benchmark_spec,
        )

        spec = get_benchmark_spec("gsm8k", organization=organization)
        imp = create_benchmark_import(
            organization,
            workspace,
            user,
            benchmark_id="gsm8k",
            upstream_revision=spec.default_revision,
            task_selection_mode="subset",
            selected_task_ids=["gsm8k-1", "gsm8k-2"],
            repeats=1,
        )
        payload = benchmark_job_payload(
            organization, benchmark_import=imp, spec=spec, action="seal"
        )
        assert payload["metadata"]["benchmark_job"]["subset_size"] == 2

    def test_connected_benchmark_one_liner_uses_benchmark_name_without_connector_id(
        self, auth_client, organization, workspace, user, storage, monkeypatch
    ):
        locked_import = _create_locked_benchmark_release(
            organization,
            workspace,
            user,
            storage,
            benchmark_id="tau-bench-retail",
            repeats=1,
            use_file_path_in_manifest=True,
        )
        suite = locked_import.locked_suite_release
        agent = _make_code_agent(
            organization,
            workspace,
            monkeypatch,
            name="Gemini Retail Agent",
            contract=TOOLLESS_AGENT_CONTRACT,
        )
        adapt_resp = auth_client.post(
            ADAPTATIONS_URL,
            {
                "suite_id": str(suite.id),
                "agent_version_id": str(agent.id),
                "name": "τ-bench · Retail · Gemini Retail Agent",
                "idempotency_key": "bench-one-liner-1",
                "mode": "review",
            },
            format="json",
        )
        assert adapt_resp.status_code == 202, adapt_resp.content
        job_id = adapt_resp.json()["job"]["job_id"]
        job = HostedHarnessJob.objects.get(id=job_id)
        outputs = harness_releases.composition_stage_outputs(job)
        contract = next(o for o in outputs if o["id"] == "release-contract")
        one_liner = contract["data"]["one_liner"]
        assert "Gemini Retail Agent" in one_liner
        assert "τ-bench" in one_liner
        assert "(mcp_client)" not in one_liner
        assert locked_import.release_id not in one_liner

    def test_catalogue_entry_uses_benchmark_display_name_and_public_benchmark_source(
        self, organization, workspace, user, storage
    ):
        from simulate.services.harness_catalogue import list_catalogue

        locked_import = _create_locked_benchmark_release(
            organization,
            workspace,
            user,
            storage,
            benchmark_id="gsm8k",
            repeats=1,
            use_file_path_in_manifest=True,
        )
        result = list_catalogue(organization, workspace, user)
        entry = next(
            (
                item
                for item in result["results"]
                if item.get("release", {}).get("name") == locked_import.release_id
            ),
            None,
        )
        assert entry is not None
        assert entry["name"] == "GSM8K"
        assert entry["source_kind"] == "public_benchmark"
        assert entry["source_label"] == "Public benchmark"

    def test_official_benchmark_score_note_is_compact_and_omits_user_simulator(
        self, organization, workspace, user, storage
    ):
        from simulate.services.public_benchmarks import (
            compute_run_official_benchmark_score,
        )

        locked_import = _create_locked_benchmark_release(
            organization,
            workspace,
            user,
            storage,
            benchmark_id="gsm8k",
            repeats=1,
            use_file_path_in_manifest=True,
        )
        env_job = locked_import.environment_job
        score = compute_run_official_benchmark_score(
            env_job,
            None,
            [
                {
                    "scenario_key": "gsm8k-1",
                    "benchmark_grader": {
                        "grader_kind": "numeric_exact",
                        "passed": True,
                        "errored": False,
                    },
                }
            ],
            selected_keys=["gsm8k-1"],
            repeats=1,
        )
        assert score is not None
        assert score["note"] == (
            "Scored only by Canonical numeric verifier, separate from Future AGI "
            "evaluations. Not comparable to official leaderboard scores."
        )
        assert "user simulator" not in score["note"]


class TestEnvPackageCodeAgentConnect:
    """P2 + P3: imported `env_package` suites allow zero-tool code agents on Fit and Create."""

    def _create_env_package_suite(self, organization, workspace, storage):
        from simulate.models import HarnessEnvironmentRelease, HarnessSuiteRelease

        scenario_doc = {
            "key": "reverse-0",
            "name": "Reverse text 0",
            "persona": {"name": "Evaluator", "instructions": "Reverse: hello"},
            "goal": "Return olleh",
            "criteria": [],
        }
        suite_manifest = {
            "schema_version": SUITE_RELEASE_SCHEMA,
            "source": "env_package",
            "world_runtime": "env_package_world",
            "name": "verifiers-reverse-text",
            "scenarios": [
                {
                    "key": "reverse-0",
                    "path": "scenarios/reverse-0",
                    "origin": "base",
                }
            ],
            "files": [],
        }
        suite_manifest["digest"] = release_manifest_digest(suite_manifest)
        env_manifest = {
            "schema_version": ENVIRONMENT_RELEASE_SCHEMA,
            "source": "env_package",
            "world_runtime": "env_package_world",
            "name": "verifiers-reverse-text",
            "files": [],
        }
        env_manifest["digest"] = release_manifest_digest(env_manifest)

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            raw = canonical_json_bytes(scenario_doc)
            info = tarfile.TarInfo(name="scenarios/reverse-0/scenario.json")
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
        suite_key = f"harness-releases/test/{suite_manifest['digest']}.tar.gz"
        env_key = f"harness-releases/test/{env_manifest['digest']}.tar.gz"
        storage.objects[suite_key] = buf.getvalue()
        storage.objects[env_key] = buf.getvalue()

        env_rel = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            digest=env_manifest["digest"],
            name="verifiers-reverse-text",
            object_key=env_key,
            manifest=env_manifest,
            tools=[],
            policy={},
        )
        suite_rel = HarnessSuiteRelease.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=env_rel,
            digest=suite_manifest["digest"],
            name="verifiers-reverse-text",
            object_key=suite_key,
            manifest=suite_manifest,
            personas=[
                {
                    "scenario_key": "reverse-0",
                    "name": "Reverse text 0",
                    "folder": "scenarios/reverse-0",
                }
            ],
        )
        return env_rel, suite_rel

    def test_fit_and_adaptation_allow_zero_tool_code_agent_on_env_package_suite(
        self, auth_client, organization, workspace, storage, monkeypatch
    ):
        _env_rel, suite = self._create_env_package_suite(
            organization, workspace, storage
        )
        assert harness_releases.is_env_package_suite(suite) is True
        assert is_public_benchmark_suite(suite) is False

        version = _make_code_agent(
            organization,
            workspace,
            monkeypatch,
            name="Zero-Tool Reverse Agent",
            contract=TOOLLESS_AGENT_CONTRACT,
        )

        # P3: Fit accepts zero-tool code agent on env_package suite without 409 agent_has_no_tools.
        fit_resp = auth_client.post(
            FIT_URL,
            {"suite_id": str(suite.id), "agent_version_id": str(version.id)},
            format="json",
        )
        assert fit_resp.status_code == 200, fit_resp.content

        # P2: Create adaptation routes to direct canonical composition (no Postgres adaptation job).
        dispatched_runs: list[str] = []
        monkeypatch.setattr(
            harness_releases,
            "_run_measurable",
            lambda job, comp_id: (dispatched_runs.append(comp_id) or job),
        )
        adapt_resp = auth_client.post(
            ADAPTATIONS_URL,
            {
                "suite_id": str(suite.id),
                "agent_version_id": str(version.id),
                "name": "Reverse Agent on Verifiers",
                "idempotency_key": "p2-env-pkg-zero-tool",
                "mode": "run",
            },
            format="json",
        )
        assert adapt_resp.status_code == 202, adapt_resp.content
        job_id = adapt_resp.json()["job"]["job_id"]
        job = HostedHarnessJob.objects.get(id=job_id)
        assert job.state == HostedHarnessJob.State.COMPLETED
        assert harness_releases.composition_of(job) is not None
        assert harness_releases.adaptation_of(job) is None
        assert isinstance((job.payload.get("metadata") or {}).get(CODE_AGENT), dict)
        assert job.payload["agent"]["connector"] == MCP_CLIENT
        assert dispatched_runs == [str(job.id)]
