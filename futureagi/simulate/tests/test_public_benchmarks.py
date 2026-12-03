"""Public benchmarks as locked, immutable releases with their own graders (T26)."""

from __future__ import annotations

import gzip
import io
import json
import math
import os
import tarfile
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _viewer_client
from simulate.models import (
    AgentDefinition,
    CallExecution,
    HarnessEnvironmentRelease,
    HarnessEnvironmentVersion,
    HarnessLockedVersion,
    HarnessLockedVersionMember,
    HarnessPrivateBenchmarkListing,
    HarnessRunManifest,
    HarnessSuiteRelease,
    HarnessSuiteVersion,
    HarnessTaskSplit,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    TaskSplit,
    TestExecution,
)
from simulate.models.harness_versioning import HashKind
from simulate.serializers.alk_simulate_ingestion import ALKSimulateResultSerializer
from simulate.serializers.harness_benchmark import (
    HarnessBenchmarkTrialArtifactsSerializer,
)
from simulate.serializers.harness_job import HarnessJobCreateSerializer
from simulate.serializers.hosted_harness import HarnessResultReceiptSerializer
from simulate.services import alk_simulate_ingestion
from simulate.services import harness_releases as releases
from simulate.services.harness_scenario_actions import (
    archive_scenario,
    restore_scenario,
)
from simulate.services.harness_versioning.locked_versions import select_split
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    create_selected_harness_run,
)
from simulate.services.hosted_harness_ingestion import _apply_receipt_to_call
from simulate.services.public_benchmark_fixtures import (
    TAU2_JUDGE_MODEL_ID,
    TAU2_NL_JUDGE_PROMPT_DIGEST,
    load_reference_trajectories,
)
from simulate.services.public_benchmark_runtime import (
    VERIFICATION_MODE_LIVE_WORLD_REPLAY,
    assert_upstream_revision_matches,
    assert_upstream_source_digest_unchanged,
    check_expected_outputs,
    grade_tau2_dual_control,
    safe_task_slug,
)
from simulate.services.public_benchmarks import (
    assert_benchmark_rl_allowed,
    compute_run_official_benchmark_score,
    get_benchmark_spec,
    grade_benchmark_trial,
    register_org_private_benchmark_listing,
    superseded_latest_environment_ids,
)

pytestmark = pytest.mark.django_db

BENCHMARKS_URL = "/simulate/api/harness-benchmarks/"
IMPORTS_URL = "/simulate/api/harness-benchmarks/imports/"
ENVIRONMENTS_URL = "/simulate/api/harness-environments/"
RELEASES_URL = "/simulate/api/harness-releases/"


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


@pytest.fixture(autouse=True)
def release_archives(monkeypatch):
    """Capture uploaded `.tar.gz` release archives in memory during tests."""
    stored: dict[str, bytes] = {}
    monkeypatch.setattr(releases, "_upload", stored.__setitem__)
    monkeypatch.setattr(releases, "_download", stored.__getitem__)
    return stored


def _import_and_lock(
    auth_client,
    *,
    benchmark_id: str,
    upstream_revision: str | None = None,
    task_selection_mode: str = "all",
    subset_size: int | None = None,
    selected_task_ids: list[str] | None = None,
    repeats: int | None = None,
    apply_fix: str | None = None,
    supersedes_environment_id: str | None = None,
    name: str | None = None,
) -> dict:
    payload: dict = {
        "benchmark_id": benchmark_id,
        "task_selection_mode": task_selection_mode,
    }
    if upstream_revision is not None:
        payload["upstream_revision"] = upstream_revision
    if subset_size is not None:
        payload["subset_size"] = subset_size
    if selected_task_ids is not None:
        payload["selected_task_ids"] = selected_task_ids
    if repeats is not None:
        payload["repeats"] = repeats
    if supersedes_environment_id is not None:
        payload["supersedes_environment_id"] = supersedes_environment_id
    if name is not None:
        payload["name"] = name

    created = auth_client.post(IMPORTS_URL, payload, format="json")
    assert created.status_code == 201, created.content
    import_id = created.json()["id"]

    parity = auth_client.post(
        f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
    )
    assert parity.status_code == 200, parity.content

    if apply_fix:
        fixed = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-fix/",
            {"action": apply_fix},
            format="json",
        )
        assert fixed.status_code == 200, fixed.content

    locked = auth_client.post(f"{IMPORTS_URL}{import_id}/lock/", {}, format="json")
    assert locked.status_code == 201, locked.content
    return locked.json()


class TestBenchmarkCatalogAndOrgScopedPrivateRepos:
    def test_lists_public_benchmarks_with_unified_contract_and_determinism(
        self, auth_client
    ):
        response = auth_client.get(BENCHMARKS_URL)
        assert response.status_code == 200, response.content
        results = response.json()["results"]
        by_id = {entry["id"]: entry for entry in results}

        assert list(by_id) == [
            "tau-bench-retail",
            "tau-bench-airline",
            "tau2-bench",
            "terminal-bench",
        ]

        retail = by_id["tau-bench-retail"]
        assert retail["name"] == "τ-bench · Retail"
        assert retail["description"] == retail["summary"]
        assert retail["modality"] == "tool"
        assert retail["agent_type"] == "tool_agent"
        assert retail["upstream"] == "github.com/sierra-research/tau-bench"
        assert retail["license"] == "MIT"
        assert retail["default_revision"] == "59a200c"
        assert retail["latest_revision"] == "59a200c"
        assert [r["revision"] for r in retail["available_revisions"]] == [
            "59a200c",
            "14bf0ef",
            "29c4a1d",
        ]
        assert (
            retail["available_revisions"][0]["release_prefix"] == "tau-59a200c-retail"
        )
        assert retail["available_revisions"][0]["released_at"] == "2025-08-17"
        assert retail["available_revisions"][1]["release_prefix"] == "tau-1.0-retail"
        assert retail["available_revisions"][1]["released_at"] == "2025-02-10"
        assert retail["available_revisions"][2]["release_prefix"] == "tau-1.1-retail"
        assert retail["available_revisions"][2]["released_at"] == "2025-06-18"
        assert retail["default_runtime_config"] == {
            "max_turns": 30,
            "timeout_seconds": 120,
        }
        assert retail["upstream_runtime_config"] == {
            "max_turns": 30,
            "timeout_seconds": 120,
        }
        assert retail["grader_kind"] == "tau_bench_db_hash"
        assert retail["metric_name"] == "pass^k"
        assert retail["default_repeats"] == 4
        assert retail["upstream_total_tasks"] == 115
        if retail.get("source_mode") == "upstream_checkout":
            assert retail["default_splits"] == {
                "train": 500,
                "validation": 20,
                "test": 115,
            }
        else:
            assert retail["default_splits"] == {"train": 500, "test": 115}
        assert retail["test_only"] is False
        assert retail["rl_allowed"] is True
        assert retail["known_failure_task"] == "retail-17"
        assert len(retail["sample_tasks"]) == 20
        if retail.get("source_mode") == "upstream_checkout":
            assert retail["sample_tasks"][-1] == "retail_test_19"
        else:
            assert retail["sample_tasks"][-1] == "retail-24"
        assert retail["determinism"] == "deterministic"
        assert retail["non_deterministic_pinning"] is None

        # τ²-bench exposes authentic prompt digest & pinned non-deterministic metadata
        tau2 = by_id["tau2-bench"]
        assert tau2["determinism"] == "pinned_nondeterministic"
        assert tau2["deterministic_checks"] == [
            "database_state_hash",
            "required_tool_actions",
            "communication_assertions",
        ]
        assert tau2["llm_judged_checks"] == ["natural_language_assertions"]
        pinning = tau2["non_deterministic_pinning"]
        assert pinning is not None
        assert pinning["judge_model_id"] == TAU2_JUDGE_MODEL_ID == "gpt-4.1-2025-04-14"
        assert pinning["judge_prompt_digest"] == TAU2_NL_JUDGE_PROMPT_DIGEST
        assert pinning["temperature"] == 0.0
        assert pinning["seed"] == 42
        assert pinning["repeats"] == 4
        assert "do not claim bit-identical determinism" in tau2["determinism_note"]

        terminal = by_id["terminal-bench"]
        assert terminal["license"] == "Apache-2.0"
        assert terminal["modality"] == "coding"
        assert terminal["agent_type"] == "coding_agent"
        assert terminal["grader_label"] == "Terminal-Bench container test grader"
        assert terminal["known_failure_task"] == "build-tcc"
        assert terminal["default_runtime_config"] == {
            "timeout_seconds": 180,
            "sandbox": "subprocess",
        }
        assert terminal["upstream_runtime_config"] == {
            "timeout_seconds": 360,
            "sandbox": "subprocess",
        }
        assert terminal["subset_presets"][0]["size"] == 20
        assert terminal["subset_presets"][0]["count"] == 20

    def test_private_benchmark_listing_model_is_org_scoped_and_refuses_import(
        self, auth_client, organization
    ):
        listing = register_org_private_benchmark_listing(
            organization,
            benchmark_id="acme-private-support-bench",
            name="Acme Support Bench",
            upstream="github.com/acme-corp/internal-support-bench",
            license="Proprietary",
        )
        assert isinstance(listing, HarnessPrivateBenchmarkListing)
        # Never pollutes HarnessEnvironmentRelease
        assert HarnessEnvironmentRelease.no_workspace_objects.count() == 0

        # Org A sees its own listing and is refused 403 needs_access on import
        org_a_resp = auth_client.get(BENCHMARKS_URL)
        assert org_a_resp.status_code == 200
        org_a_by_id = {entry["id"]: entry for entry in org_a_resp.json()["results"]}
        assert "acme-private-support-bench" in org_a_by_id
        assert (
            org_a_by_id["acme-private-support-bench"]["access_status"] == "needs_access"
        )

        refused = auth_client.post(
            IMPORTS_URL,
            {"benchmark_id": "acme-private-support-bench"},
            format="json",
        )
        assert refused.status_code == 403, refused.content
        assert refused.json()["error"] == "benchmark_needs_access"

        # Even if a private listing is marked available, never falls into default grader
        listing.access_status = "available"
        listing.save(update_fields=["access_status"])
        refused_unconfigured = auth_client.post(
            IMPORTS_URL,
            {"benchmark_id": "acme-private-support-bench"},
            format="json",
        )
        assert refused_unconfigured.status_code == 403
        assert (
            refused_unconfigured.json()["error"]
            == "private_benchmark_grader_unconfigured"
        )

        # Org B NEVER sees Org A's private benchmark and gets 404 on probe
        org_b = Organization.objects.create(name="Org B")
        user_b = User.objects.create_user(
            email=f"orgb-{uuid.uuid4().hex[:8]}@example.com",
            password="Password123!",
            organization=org_b,
        )
        ws_b = Workspace.no_workspace_objects.create(
            name="Org B WS",
            organization=org_b,
            is_default=True,
            created_by=user_b,
        )
        org_b_client = APIClient()
        org_b_client.force_authenticate(user=user_b)
        org_b_client.credentials(HTTP_X_WORKSPACE_ID=str(ws_b.id))

        org_b_ids = [
            entry["id"] for entry in org_b_client.get(BENCHMARKS_URL).json()["results"]
        ]
        assert "acme-private-support-bench" not in org_b_ids
        probe = org_b_client.post(
            IMPORTS_URL,
            {"benchmark_id": "acme-private-support-bench"},
            format="json",
        )
        assert probe.status_code == 404
        assert probe.json()["error"] == "benchmark_not_found"


class TestFourStepBenchmarkFlowAndRunnableSealing:
    def test_terminal_bench_subset_parity_mismatch_fix_sealed_archives_and_runnable(
        self, auth_client, release_archives
    ):
        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "terminal-bench",
                "task_selection_mode": "subset",
                "subset_size": 20,
            },
            format="json",
        )
        assert created.status_code == 201, created.content
        imp = created.json()
        import_id = imp["id"]
        assert imp["status"] == "configured"
        assert imp["release_id"] == "tbench-v0-2-1-20"
        assert imp["is_subset"] is True
        assert imp["subset_label"] == "Subset · 20 of 80 terminal tasks"
        assert imp["parity"] is None

        # Step 3: Parity Check -> 19/20 mismatch on sqlite-recover
        parity_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        )
        assert parity_resp.status_code == 200, parity_resp.content
        parity_data = parity_resp.json()
        assert parity_data["status"] == "parity_failed"
        parity = parity_data["parity"]
        assert parity["matched"] == 19
        assert parity["total"] == 20
        assert parity["is_matched"] is False
        assert parity["known_failures"] == 1
        assert parity["known_failure_task"] == "build-tcc"
        assert parity["known_failure_matched"] is True
        assert parity["verification_mode"] == "pinned_reference_replay"
        assert parity["fixture_digest"].startswith("sha256:")
        assert len(parity["rows"]) == 20
        assert parity["mismatch"]["task"] == "sqlite-recover"
        assert parity["mismatch"]["fix_action"] == "raise_limit_to_match"
        assert parity["mismatch"]["config_key"] == "timeout_seconds"
        assert parity["mismatch"]["current_value"] == 180
        assert parity["mismatch"]["upstream_value"] == 360

        # Lock refused 409 before fix
        refused = auth_client.post(f"{IMPORTS_URL}{import_id}/lock/", {}, format="json")
        assert refused.status_code == 409
        assert refused.json()["error"] == "parity_not_matched"

        # Parity Fix -> raises timeout_seconds to 360 -> 20/20 match
        fixed_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-fix/",
            {"action": "raise_limit_to_match"},
            format="json",
        )
        assert fixed_resp.status_code == 200, fixed_resp.content
        fixed_data = fixed_resp.json()
        assert fixed_data["status"] == "parity_passed"
        assert fixed_data["parity"]["matched"] == 20
        assert fixed_data["parity"]["total"] == 20
        assert fixed_data["parity"]["is_matched"] is True
        assert fixed_data["parity"]["mismatch"] is None

        # Step 4: Lock -> uploads real sealed .tar.gz archives + provisions real RunTest
        locked_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
        )
        assert locked_resp.status_code == 201, locked_resp.content
        locked = locked_resp.json()
        env_id = locked["environment_id"]
        assert locked["locked_release"]["release_id"] == "tbench-v0-2-1-20"

        env_release = HarnessEnvironmentRelease.no_workspace_objects.get(
            id=locked["locked_environment_release_id"]
        )
        suite_release = HarnessSuiteRelease.no_workspace_objects.get(
            id=locked["locked_suite_release_id"]
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=env_id)

        # Verify BOTH real sealed .tar.gz archives were uploaded with authentic manifests & proofs
        assert env_release.object_key in release_archives
        assert suite_release.object_key in release_archives
        with tarfile.open(
            fileobj=io.BytesIO(
                gzip.decompress(release_archives[env_release.object_key])
            ),
            mode="r:",
        ) as env_tar:
            env_names = set(env_tar.getnames())
            assert {
                "release.json",
                "tools.json",
                "policy.json",
                "grader.json",
                "benchmark.json",
            } <= env_names
            manifest_in_tar = json.loads(env_tar.extractfile("release.json").read())
            assert manifest_in_tar["digest"] == env_release.digest
            tools_in_tar = json.loads(env_tar.extractfile("tools.json").read())
            assert isinstance(tools_in_tar, list) and len(tools_in_tar) > 0
            policy_in_tar = json.loads(env_tar.extractfile("policy.json").read())
            assert len(policy_in_tar["rules"]) > 0
            grader_in_tar = json.loads(env_tar.extractfile("grader.json").read())
            assert grader_in_tar["grader_kind"] == "terminal_bench_container_tests"

        with tarfile.open(
            fileobj=io.BytesIO(
                gzip.decompress(release_archives[suite_release.object_key])
            ),
            mode="r:",
        ) as suite_tar:
            suite_names = set(suite_tar.getnames())
            assert {"suite.json", "provision.json", "proofs.json"} <= suite_names
            assert "scenarios/sqlite-recover/scenario.json" in suite_names
            proofs_in_tar = json.loads(suite_tar.extractfile("proofs.json").read())
            assert "runtime" not in proofs_in_tar
            assert proofs_in_tar["parity_proof"]["engine"] == "benchmark_grader"
            assert proofs_in_tar["parity_proof"]["parity_matched"] is True
            assert proofs_in_tar["parity_proof"]["known_failure_matched"] is True
            assert proofs_in_tar["parity_proof"]["fixture_digest"].startswith("sha256:")

        # Verify real RunTest + HostedHarnessScenario + versioning rows exist & frozen runtime_config
        assert env_job.run_test_id is not None
        assert env_job.payload["metadata"]["runtime_config"] == {
            "timeout_seconds": 360,
            "sandbox": "subprocess",
        }
        assert HarnessEnvironmentVersion.no_workspace_objects.filter(
            job=env_job, hash_kind=HashKind.RELEASE
        ).exists()
        assert HarnessSuiteVersion.no_workspace_objects.filter(
            job=env_job, scenario_count=20
        ).exists()
        locked_version = HarnessLockedVersion.no_workspace_objects.get(
            environment=env_job
        )
        assert locked_version.train_count == 0
        assert locked_version.test_count == 20

        # Frozen repeats enforced server-side: repeats=1 refuses trials=2 with 400
        with pytest.raises(HostedHarnessError) as repeats_exc:
            create_selected_harness_run(
                env_job,
                scenario_keys=["sqlite-recover"],
                trials=2,
                idempotency_key=f"bench-bad-trials-{uuid.uuid4()}",
            )
        assert repeats_exc.value.status_code == 400
        assert repeats_exc.value.code == "benchmark_repeats_locked"

        run_job, created_flag = create_selected_harness_run(
            env_job,
            scenario_keys=["sqlite-recover", "build-tcc"],
            trials=1,
            idempotency_key=f"bench-run-{uuid.uuid4()}",
        )
        assert created_flag is True
        assert run_job.environment_id == env_job.id
        assert run_job.test_execution_id is not None

        # Release Gallery exposes benchmark_release metadata for locked benchmark releases
        releases_resp = auth_client.get(RELEASES_URL)
        assert releases_resp.status_code == 200, releases_resp.content
        release_rows = {row["digest"]: row for row in releases_resp.json()["results"]}
        assert env_release.digest in release_rows
        gallery_br = release_rows[env_release.digest]["benchmark_release"]
        assert gallery_br is not None
        assert gallery_br["benchmark_id"] == "terminal-bench"
        assert gallery_br["release_id"] == "tbench-v0-2-1-20"
        assert gallery_br["upstream_total_tasks"] == 80
        assert gallery_br["is_locked"] is True
        assert gallery_br["test_only"] is True
        assert gallery_br["rl_allowed"] is False

        # Detail v1 & v2 expose benchmark_release with explicit frozen_summary and parity int counts
        for query in ("", "?contract_version=2"):
            detail_resp = auth_client.get(f"{ENVIRONMENTS_URL}{env_id}/{query}")
            assert detail_resp.status_code == 200, detail_resp.content
            br = detail_resp.json()["benchmark_release"]
            assert br["parity"]["is_matched"] is True
            assert br["parity"]["matched"] == 20
            assert br["parity"]["total"] == 20
            assert "cannot change so scores stay comparable" in br["frozen_summary"]

    def test_tau2_bench_pinning_uses_actual_import_repeats(self, auth_client):
        locked = _import_and_lock(
            auth_client,
            benchmark_id="tau2-bench",
            task_selection_mode="all",
            repeats=3,
        )
        assert locked["repeats"] == 3
        assert locked["non_deterministic_pinning"]["repeats"] == 3
        assert locked["parity"]["non_deterministic_pinning"]["repeats"] == 3
        assert (
            locked["non_deterministic_pinning"]["judge_prompt_digest"]
            == TAU2_NL_JUDGE_PROMPT_DIGEST
        )
        env_release = HarnessEnvironmentRelease.no_workspace_objects.get(
            id=locked["locked_environment_release_id"]
        )
        assert env_release.manifest["non_deterministic_pinning"]["repeats"] == 3


class TestValidationConfigDriftAndSplitIntegrity:
    def test_unknown_revision_and_invalid_runtime_config_rejected_400(
        self, auth_client
    ):
        bad_rev = auth_client.post(
            IMPORTS_URL,
            {"benchmark_id": "terminal-bench", "upstream_revision": "nonexistent-sha"},
            format="json",
        )
        assert bad_rev.status_code == 400
        assert bad_rev.json()["error"] == "invalid_upstream_revision"

        bad_cfg = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "terminal-bench",
                "runtime_config": {"timeout_seconds": "not-an-int"},
            },
            format="json",
        )
        assert bad_cfg.status_code == 400

    def test_runtime_config_drift_above_upstream_fails_parity_until_matched(
        self, auth_client
    ):
        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-retail",
                "task_selection_mode": "subset",
                "subset_size": 40,
                "runtime_config": {"max_turns": 500},
            },
            format="json",
        )
        assert created.status_code == 201, created.content
        import_id = created.json()["id"]

        parity = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        )
        assert parity.status_code == 200
        body = parity.json()
        assert body["status"] == "parity_failed"
        assert body["parity"]["is_matched"] is False
        assert body["parity"]["mismatch"]["config_key"] == "max_turns"
        assert body["parity"]["mismatch"]["current_value"] == 500
        assert body["parity"]["mismatch"]["upstream_value"] == 30
        assert body["parity"]["mismatch"]["fix_action"] == "match_upstream_config"

        # Lock refused while config drifted
        assert (
            auth_client.post(
                f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
            ).status_code
            == 409
        )

        # Fix restores upstream config (and strips extra keys) -> parity passes
        fixed = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-fix/",
            {"action": "match_upstream_config"},
            format="json",
        )
        assert fixed.status_code == 200
        assert fixed.json()["parity"]["is_matched"] is True
        assert fixed.json()["runtime_config"] == {
            "max_turns": 30,
            "timeout_seconds": 120,
        }

        # Locking persists runtime_config max_turns on every HostedHarnessScenario
        locked = auth_client.post(f"{IMPORTS_URL}{import_id}/lock/", {}, format="json")
        assert locked.status_code == 201
        retail_job = HostedHarnessJob.no_workspace_objects.get(
            id=locked.json()["environment_id"]
        )
        assert retail_job.payload["metadata"]["runtime_config"] == {
            "max_turns": 30,
            "timeout_seconds": 120,
        }
        sample_scenario = HostedHarnessScenario.no_workspace_objects.filter(
            job=retail_job
        ).first()
        assert sample_scenario is not None
        assert sample_scenario.max_turns == 30

        # Non-upstream sandbox value on terminal-bench also triggers drift until matched
        tb_drift = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "terminal-bench",
                "task_selection_mode": "subset",
                "subset_size": 20,
                "runtime_config": {"timeout_seconds": 360, "sandbox": "docker"},
            },
            format="json",
        )
        assert tb_drift.status_code == 201
        tb_id = tb_drift.json()["id"]
        tb_parity = auth_client.post(
            f"{IMPORTS_URL}{tb_id}/parity-check/", {}, format="json"
        )
        assert tb_parity.status_code == 200
        assert tb_parity.json()["parity"]["is_matched"] is False
        assert tb_parity.json()["parity"]["mismatch"]["config_key"] == "sandbox"
        tb_fixed = auth_client.post(
            f"{IMPORTS_URL}{tb_id}/parity-fix/",
            {"action": "match_upstream_config"},
            format="json",
        )
        assert tb_fixed.status_code == 200
        assert tb_fixed.json()["parity"]["is_matched"] is True
        assert tb_fixed.json()["runtime_config"] == {
            "timeout_seconds": 360,
            "sandbox": "subprocess",
        }

    def test_official_test_tasks_never_assigned_to_train_split(self, auth_client):
        # Selecting a subset of official test task IDs puts 0 tasks in TRAIN -> test_only=True
        test_subset = _import_and_lock(
            auth_client,
            benchmark_id="tau-bench-retail",
            task_selection_mode="subset",
            selected_task_ids=["retail-1", "retail-2", "retail-3", "retail-4"],
        )
        assert test_subset["splits"] == {"train": 0, "test": 4}
        assert test_subset["test_only"] is True
        assert test_subset["rl_allowed"] is False

        test_job = HostedHarnessJob.no_workspace_objects.get(
            id=test_subset["environment_id"]
        )
        test_lock = HarnessLockedVersion.no_workspace_objects.get(environment=test_job)
        assert test_lock.train_count == 0
        assert test_lock.test_count == 4
        assert (
            HarnessTaskSplit.no_workspace_objects.filter(
                first_locked_version=test_lock, split=TaskSplit.TRAIN
            ).count()
            == 0
        )

        # Preset retail-40 keeps train pool (retail-train-*) strictly disjoint from test pool (retail-*)
        preset_locked = _import_and_lock(
            auth_client,
            benchmark_id="tau-bench-retail",
            task_selection_mode="subset",
            subset_size=40,
        )
        assert preset_locked["splits"] == {"train": 30, "test": 10}
        assert preset_locked["test_only"] is False
        assert preset_locked["rl_allowed"] is True

        preset_job = HostedHarnessJob.no_workspace_objects.get(
            id=preset_locked["environment_id"]
        )
        preset_lock = HarnessLockedVersion.no_workspace_objects.get(
            environment=preset_job
        )
        train_keys = list(
            HarnessLockedVersionMember.no_workspace_objects.filter(
                locked_version=preset_lock, split=TaskSplit.TRAIN
            ).values_list("scenario__scenario_key", flat=True)
        )
        test_keys = list(
            HarnessLockedVersionMember.no_workspace_objects.filter(
                locked_version=preset_lock, split=TaskSplit.TEST
            ).values_list("scenario__scenario_key", flat=True)
        )
        assert len(train_keys) == preset_lock.train_count == 30
        assert len(test_keys) == preset_lock.test_count == 10
        assert all(
            key.startswith(("retail-train-", "retail_train_")) for key in train_keys
        )
        assert all(
            not key.startswith(("retail-train-", "retail_train_")) for key in test_keys
        )
        assert_benchmark_rl_allowed(preset_job)


class TestImmutabilitySpoofingAndTestOnlyRL:
    def test_rename_delete_unlock_refused_and_reserved_metadata_blocked(
        self, auth_client
    ):
        locked = _import_and_lock(
            auth_client,
            benchmark_id="tau-bench-airline",
            task_selection_mode="all",
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])
        env_release = HarnessEnvironmentRelease.no_workspace_objects.get(
            id=locked["locked_environment_release_id"]
        )
        locked_version = HarnessLockedVersion.no_workspace_objects.get(
            environment=env_job
        )

        # Unlock refused 409
        unlock_resp = auth_client.post(
            f"{ENVIRONMENTS_URL}{env_job.id}/versions/unlock/",
            {"locked_version_id": str(locked_version.id)},
            format="json",
        )
        assert unlock_resp.status_code == 409
        assert unlock_resp.json()["error"] == "benchmark_release_immutable"

        # Rename refused 409
        rename_resp = auth_client.patch(
            f"{ENVIRONMENTS_URL}{env_job.id}/",
            {"name": "Tampered Name"},
            format="json",
        )
        assert rename_resp.status_code == 409
        assert rename_resp.json()["error"] == "benchmark_release_immutable"

        # Delete refused 409
        delete_resp = auth_client.delete(f"{ENVIRONMENTS_URL}{env_job.id}/")
        assert delete_resp.status_code == 409
        assert delete_resp.json()["error"] == "benchmark_release_immutable"

        # Scenario archive & restore refused 409 on locked benchmark environments
        first_scenario = HostedHarnessScenario.no_workspace_objects.filter(
            job=env_job
        ).first()
        assert first_scenario is not None
        with pytest.raises(HostedHarnessError) as archive_exc:
            archive_scenario(
                env_job,
                first_scenario.scenario_key,
                reason="attempt to remove benchmark task",
                user=None,
            )
        assert archive_exc.value.status_code == 409
        assert archive_exc.value.code == "benchmark_release_immutable"

        with pytest.raises(HostedHarnessError) as restore_exc:
            restore_scenario(env_job, first_scenario.scenario_key, user=None)
        assert restore_exc.value.status_code == 409
        assert restore_exc.value.code == "benchmark_release_immutable"

        # Spoofing metadata.benchmark_release via job serializer is rejected
        spoof = HarnessJobCreateSerializer(
            data={
                "agent": {"connector": "retell_chat", "mode": "provider_import"},
                "artifacts": {"level": "full"},
                "scenario_count": 1,
                "metadata": {"benchmark_release": {"benchmark_id": "terminal-bench"}},
            }
        )
        assert not spoof.is_valid()
        assert "metadata" in spoof.errors

        # RL training refused on job, release, and train split selection
        for target in (env_job, env_release):
            with pytest.raises(HostedHarnessError) as exc_info:
                assert_benchmark_rl_allowed(target)
            assert exc_info.value.status_code == 403
            assert exc_info.value.code == "benchmark_test_only"

        with pytest.raises(HostedHarnessError) as split_exc:
            select_split(env_job, None, TaskSplit.TRAIN, None)
        assert split_exc.value.status_code == 403
        assert split_exc.value.code == "benchmark_test_only"


class TestUpstreamUpdateDeduplicationAndFreshParity:
    def test_supersedes_validation_fresh_parity_and_update_dedup(self, auth_client):
        v1 = _import_and_lock(
            auth_client,
            benchmark_id="terminal-bench",
            upstream_revision="v0.2.1",
            task_selection_mode="subset",
            subset_size=20,
            apply_fix="raise_limit_to_match",
        )
        env1_id = v1["environment_id"]

        # Mismatched benchmark in supersedes_environment_id refused 400
        wrong_super = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-airline",
                "supersedes_environment_id": env1_id,
            },
            format="json",
        )
        assert wrong_super.status_code == 400
        assert wrong_super.json()["error"] == "supersedes_benchmark_mismatch"

        # Before importing v0.3.0, versions shows upstream_update
        versions_v1 = auth_client.get(f"{ENVIRONMENTS_URL}{env1_id}/versions/").json()
        assert versions_v1["upstream_update"]["upstream_revision"] == "v0.3.0"
        assert versions_v1["upstream_update"]["not_comparable"] is True

        # New import of v0.3.0 starts unverified and refuses lock before fresh parity
        v2_created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "terminal-bench",
                "upstream_revision": "v0.3.0",
                "task_selection_mode": "subset",
                "subset_size": 20,
                "supersedes_environment_id": env1_id,
            },
            format="json",
        )
        assert v2_created.status_code == 201
        v2_imp = v2_created.json()
        assert v2_imp["status"] == "configured"
        assert v2_imp["parity"] is None
        assert v2_imp["parity_matched"] is False
        assert (
            auth_client.post(
                f"{IMPORTS_URL}{v2_imp['id']}/lock/", {}, format="json"
            ).status_code
            == 409
        )

        # Fresh parity + fix + lock on v0.3.0
        assert (
            auth_client.post(
                f"{IMPORTS_URL}{v2_imp['id']}/parity-check/", {}, format="json"
            ).status_code
            == 200
        )
        assert (
            auth_client.post(
                f"{IMPORTS_URL}{v2_imp['id']}/parity-fix/",
                {"action": "raise_limit_to_match"},
                format="json",
            ).status_code
            == 200
        )
        v2_locked = auth_client.post(
            f"{IMPORTS_URL}{v2_imp['id']}/lock/", {}, format="json"
        )
        assert v2_locked.status_code == 201
        assert v2_locked.json()["release_id"] == "tbench-v0-3-0-20"

        # Deduplicated: env1 no longer prompts to import v0.3.0 again, yet stays untouched
        versions_v1_after = auth_client.get(
            f"{ENVIRONMENTS_URL}{env1_id}/versions/"
        ).json()
        assert versions_v1_after["upstream_update"] is None
        old_job = HostedHarnessJob.no_workspace_objects.get(id=env1_id)
        assert old_job.deleted is False
        assert old_job.state == HostedHarnessJob.State.COMPLETED
        assert superseded_latest_environment_ids([old_job]) == {old_job.id}

        env_list = auth_client.get(ENVIRONMENTS_URL)
        assert env_list.status_code == 200
        env_by_id = {row["id"]: row for row in env_list.json()["results"]}
        assert env_by_id[env1_id]["upstream_update"] is None


class TestOfficialBenchmarkScoreSeparationAndExactMath:
    def test_runtime_grader_executes_real_checks_and_disagrees_with_futureagi_evals(
        self, auth_client, organization, workspace
    ):
        locked = _import_and_lock(
            auth_client,
            benchmark_id="terminal-bench",
            task_selection_mode="subset",
            subset_size=20,
            apply_fix="raise_limit_to_match",
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])
        scenarios = list(
            HostedHarnessScenario.no_workspace_objects.filter(job=env_job).order_by(
                "number"
            )
        )
        scenario_keys = [row.scenario_key for row in scenarios]
        composition = env_job.payload["metadata"]["release_composition"]

        agent_def = AgentDefinition.no_workspace_objects.create(
            agent_name="BenchRunner",
            agent_type="text",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        run_test = RunTest.no_workspace_objects.create(
            name="TB-20 Run",
            organization=organization,
            workspace=workspace,
            agent_definition=agent_def,
        )
        test_exec = TestExecution.no_workspace_objects.create(
            run_test=run_test,
            status="completed",
            total_scenarios=len(scenario_keys),
        )
        run_job = HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=env_job,
            run_id=uuid.uuid4(),
            idempotency_key=f"bench-run-{uuid.uuid4()}",
            request_digest=canonical_digest({"run": str(test_exec.id)}),
            schema_version="futureagi.harness-job.v1",
            payload={
                **env_job.payload,
                "metadata": {
                    **env_job.payload["metadata"],
                    "selected_scenario_keys": scenario_keys,
                },
            },
            state=HostedHarnessJob.State.COMPLETED,
            current_stage="completed",
            seed=42,
            scenario_count=len(scenario_keys),
            artifact_level="full",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            run_test=run_test,
            test_execution=test_exec,
        )
        attempt = HostedHarnessAttempt.no_workspace_objects.create(
            job=run_job,
            attempt_number=1,
            token_hash="a" * 64,
            fence_hash="b" * 64,
            expires_at=timezone.now() + timedelta(hours=1),
            state=HostedHarnessAttempt.State.COMPLETED,
        )

        # Future AGI outcome passes 20/20 (100%), while the Terminal-Bench runtime grader
        # evaluates structured E2B sandbox container test results and passes ONLY 10/20 (50%):
        # 10 pass (exit 0), 5 fail (exit 1 + failed_tests), 5 time out (400s > 360s)!
        for idx, scenario in enumerate(scenarios):
            bench_should_pass = idx < 10
            if idx < 10:
                artifacts = {
                    "pytest_exit_code": 0,
                    "failed_tests": [],
                    "duration_seconds": 12.0,
                }
            elif idx < 15:
                artifacts = {
                    "pytest_exit_code": 1,
                    "failed_tests": ["test_recover_csv"],
                    "duration_seconds": 18.0,
                }
            else:
                artifacts = {
                    "pytest_exit_code": 0,
                    "failed_tests": [],
                    "duration_seconds": 400.0,
                }
            call = CallExecution.no_workspace_objects.create(
                test_execution=test_exec,
                scenario_id=scenario.scenario_id,
                status=CallExecution.CallStatus.COMPLETED,
                simulation_call_type=CallExecution.SimulationCallType.TEXT,
                call_metadata={
                    "harness_outcome_status": "passed",
                    "hosted_harness_receipt": {"status": "passed"},
                },
            )
            execution = HostedHarnessExecution.no_workspace_objects.create(
                job=run_job,
                source_scenario=scenario,
                execution_key=f"{scenario.scenario_key}#1",
                trial_index=1,
                call_execution=call,
            )
            receipt_body = {
                "status": "passed",
                "evaluations": [],
                "benchmark_artifacts": artifacts,
            }
            HostedHarnessReceipt.no_workspace_objects.create(
                job=run_job,
                attempt=attempt,
                scenario=scenario,
                execution=execution,
                attempt_number=1,
                digest=canonical_digest({"key": scenario.scenario_key}),
                status="passed",
                body=receipt_body,
            )
            if idx == 0:
                # Validate wire receipt serializer accepts structured benchmark_artifacts
                wire_receipt = {
                    "schema_version": "futureagi.harness-result.v1",
                    "job_id": str(run_job.id),
                    "attempt_id": str(attempt.id),
                    "attempt_number": 1,
                    "scenario_key": execution.execution_key,
                    "scenario_id": str(scenario.scenario_id),
                    "scenario_attempt": 1,
                    "world_index": 0,
                    "status": "passed",
                    "sub_goals": [],
                    "evaluations": [],
                    "call": None,
                    "failure": None,
                    "benchmark_artifacts": artifacts,
                    "digest": "sha256:" + "a" * 64,
                }
                valid_receipt = HarnessResultReceiptSerializer(data=wire_receipt)
                assert valid_receipt.is_valid(), valid_receipt.errors

                # Exercise real hosted receipt ingestion path -> automatically runs benchmark grader!
                _apply_receipt_to_call(execution, receipt_body)
                call.refresh_from_db()
                verdict = call.call_metadata["benchmark_grader"]
            else:
                verdict = grade_benchmark_trial(env_job, call, artifacts=artifacts)
            assert verdict is not None
            assert verdict["grader_kind"] == "terminal_bench_container_tests"
            assert verdict["passed"] is bench_should_pass
            assert verdict["timed_out"] is (idx >= 15)
            assert verdict["release_id"] == "tbench-v0-2-1-20"
            assert call.call_metadata["harness_outcome_status"] == "passed"

        # Wire serializers MUST reject forbidden/unknown keys (RCE & ground-truth forgery)
        for forbidden_payload in (
            {"terminal_task": {"grader_cmd": "echo pwned"}},
            {"expected_db": {"orders": {}}},
        ):
            bad_receipt = HarnessResultReceiptSerializer(
                data={
                    "schema_version": "futureagi.harness-result.v1",
                    "job_id": str(run_job.id),
                    "attempt_id": str(attempt.id),
                    "attempt_number": 1,
                    "scenario_key": f"{scenarios[0].scenario_key}#1",
                    "scenario_id": str(scenarios[0].scenario_id),
                    "scenario_attempt": 1,
                    "world_index": 0,
                    "status": "passed",
                    "sub_goals": [],
                    "evaluations": [],
                    "call": None,
                    "failure": None,
                    "benchmark_artifacts": forbidden_payload,
                    "digest": "sha256:" + "a" * 64,
                }
            )
            assert not bad_receipt.is_valid()
            assert "benchmark_artifacts" in bad_receipt.errors

            bad_sdk = ALKSimulateResultSerializer(
                data={
                    "status": "completed",
                    "benchmark_artifacts": forbidden_payload,
                }
            )
            assert not bad_sdk.is_valid()
            assert "benchmark_artifacts" in bad_sdk.errors

        # Direct call with terminal_task / grader_cmd NEVER executes shell and fails closed
        rce_call = CallExecution.no_workspace_objects.create(
            test_execution=test_exec,
            scenario_id=scenarios[0].scenario_id,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={},
        )
        rce_verdict = grade_benchmark_trial(
            env_job,
            rce_call,
            artifacts={"terminal_task": {"grader_cmd": "exit 0"}},
        )
        assert rce_verdict is not None
        assert rce_verdict["passed"] is False
        assert "missing sandbox container test exit code" in rce_verdict["reason"]
        rce_call.delete()

        manifest_doc = {
            "digest": canonical_digest({"run": str(run_job.id)}),
            "environment": composition["environment"],
            "suite": composition["suite"],
            "binding": composition["binding"],
            "agent": composition["binding"]["agent"],
            "selection": {"scenario_keys": scenario_keys, "trials": 1},
            "simulator": {},
            "scorer": {"grader_kind": "terminal_bench_container_tests"},
            "runtime": env_job.payload["runtime"],
        }
        HarnessRunManifest.no_workspace_objects.create(
            organization=organization,
            digest=manifest_doc["digest"],
            document=manifest_doc,
            job=run_job,
        )

        resp = auth_client.get(
            f"{ENVIRONMENTS_URL}{env_job.id}/runs/{test_exec.id}/report/"
        )
        assert resp.status_code == 200, resp.content
        report = resp.json()
        # Future AGI metrics stay untouched at 100%
        assert report["use_cases"][0]["pass_1"] == 1.0
        # Official benchmark score reflects ONLY the benchmark grader (50%!)
        official = report["official_benchmark_score"]
        assert official["score"] == 0.5
        assert official["passed"] == 10
        assert official["total"] == 20
        assert official["graded_tasks"] == 20
        assert official["ungraded_trials"] == 0
        assert official["errored_trials"] == 0
        assert official["grading_status"] == "graded"
        assert official["is_subset"] is True
        assert official["subset_label"] == "Subset · 20 of 80 terminal tasks"

    def test_runtime_grader_tau_bench_db_hash_mismatch_fail_closed_and_anti_forgery(
        self, auth_client, organization, workspace, monkeypatch, settings
    ):
        for env_key in (
            "HARNESS_TAU_BENCH_PATH",
            "ALK_TAU_BENCH_PATH",
            "HARNESS_TAU2_BENCH_PATH",
            "ALK_TAU2_BENCH_PATH",
        ):
            monkeypatch.delenv(env_key, raising=False)
        settings.HARNESS_TAU_BENCH_PATH = ""
        settings.HARNESS_TAU2_BENCH_PATH = ""
        retail_locked = _import_and_lock(
            auth_client,
            benchmark_id="tau-bench-retail",
            task_selection_mode="subset",
            subset_size=40,
            repeats=1,
        )
        retail_job = HostedHarnessJob.no_workspace_objects.get(
            id=retail_locked["environment_id"]
        )
        first_retail_scenario = HostedHarnessScenario.no_workspace_objects.filter(
            job=retail_job
        ).first()
        assert first_retail_scenario is not None
        test_exec = TestExecution.no_workspace_objects.create(
            run_test=retail_job.run_test,
            status="completed",
            total_scenarios=1,
        )
        call = CallExecution.no_workspace_objects.create(
            test_execution=test_exec,
            scenario_id=first_retail_scenario.scenario_id,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={"harness_outcome_status": "passed"},
        )
        # 1. Real final_db mismatch against authoritative sealed expected_db for retail-1 -> FAIL
        verdict = grade_benchmark_trial(
            retail_job,
            call,
            scenario_key="retail-1",
            artifacts={
                "final_db": {"orders": {"#W100": {"status": "pending"}}},
                "turns_used": 6,
            },
        )
        assert verdict is not None
        assert verdict["grader_kind"] == "tau_bench_db_hash"
        assert verdict["passed"] is False
        assert verdict["reward"] == 0.0
        call.refresh_from_db()
        # Future AGI outcome remains untouched while benchmark_grader records the DB-hash failure
        assert call.call_metadata["harness_outcome_status"] == "passed"
        assert call.call_metadata["benchmark_grader"]["passed"] is False
        official = compute_run_official_benchmark_score(
            retail_job,
            None,
            [{"scenario_key": "retail-1", "call_metadata": call.call_metadata}],
        )
        assert official is not None
        assert official["score"] == 0.0
        assert official["passed"] == 0
        assert official["graded_tasks"] == 1

        # 2. Fail-closed when final_db is missing (NEVER defaults both DBs to {} and passes!)
        missing_db_verdict = grade_benchmark_trial(
            retail_job,
            call,
            scenario_key="retail-1",
            artifacts={"turns_used": 3},
        )
        assert missing_db_verdict is not None
        assert missing_db_verdict["passed"] is False
        assert "missing expected_db or final_db" in missing_db_verdict["reason"]

        # 3. Caller-supplied expected_db is IGNORED (authoritative sealed expected_db always wins!)
        forged_db_verdict = grade_benchmark_trial(
            retail_job,
            call,
            scenario_key="retail-1",
            artifacts={
                "expected_db": {"forged": True},
                "final_db": {"forged": True},
                "turns_used": 2,
            },
        )
        assert forged_db_verdict is not None
        assert forged_db_verdict["passed"] is False

        # 4. SDK call_metadata forgery of benchmark_grader / benchmark_trial_artifacts is stripped!
        assert "benchmark_grader" in alk_simulate_ingestion._RESERVED_CALL_METADATA_KEYS
        assert (
            "benchmark_trial_artifacts"
            in alk_simulate_ingestion._RESERVED_CALL_METADATA_KEYS
        )
        sdk_call = CallExecution.no_workspace_objects.create(
            test_execution=test_exec,
            scenario_id=first_retail_scenario.scenario_id,
            status=CallExecution.CallStatus.PENDING,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={},
        )
        alk_simulate_ingestion._apply_payload(
            sdk_call,
            {
                "status": "completed",
                "call_metadata": {
                    "benchmark_grader": {"passed": True, "reward": 1.0},
                    "benchmark_trial_artifacts": {"final_db": {}},
                    "client_note": "ok",
                },
            },
        )
        assert "benchmark_grader" not in (sdk_call.call_metadata or {})
        assert "benchmark_trial_artifacts" not in (sdk_call.call_metadata or {})
        assert (sdk_call.call_metadata or {}).get("client_note") == "ok"

    def test_exact_pass_k_pass_at_1_errored_and_ungraded_handling(self, auth_client):
        retail_locked = _import_and_lock(
            auth_client,
            benchmark_id="tau-bench-retail",
            task_selection_mode="subset",
            subset_size=40,
            repeats=2,
        )
        retail_job = HostedHarnessJob.no_workspace_objects.get(
            id=retail_locked["environment_id"]
        )

        # Exact Sierra pass^2: errored trial counts as FAILED (NEVER dropped to inflate score!)
        # 3 passed + 1 failed + 1 errored -> n=5, c=3 -> C(3,2)/C(5,2) = 3/10 = 0.3
        pass_k = compute_run_official_benchmark_score(
            retail_job,
            None,
            [
                {
                    "scenario_key": "retail-1",
                    "benchmark_grader": {
                        "grader_kind": "tau_bench_db_hash",
                        "passed": True,
                        "errored": False,
                    },
                },
                {
                    "scenario_key": "retail-1",
                    "benchmark_grader": {
                        "grader_kind": "tau_bench_db_hash",
                        "passed": True,
                        "errored": False,
                    },
                },
                {
                    "scenario_key": "retail-1",
                    "benchmark_grader": {
                        "grader_kind": "tau_bench_db_hash",
                        "passed": True,
                        "errored": False,
                    },
                },
                {
                    "scenario_key": "retail-1",
                    "benchmark_grader": {
                        "grader_kind": "tau_bench_db_hash",
                        "passed": False,
                        "errored": False,
                    },
                },
                {
                    "scenario_key": "retail-1",
                    "benchmark_grader": {
                        "grader_kind": "tau_bench_db_hash",
                        "passed": False,
                        "errored": True,
                    },
                },
            ],
            repeats=2,
        )
        assert pass_k is not None
        assert pass_k["score"] == round(math.comb(3, 2) / math.comb(5, 2), 6)
        assert pass_k["errored_trials"] == 1
        assert pass_k["grading_status"] == "partial"

        # Anti-gaming (P1-B): a task whose trials ALL error scores 0.0 (never omitted to inflate pass^k!)
        anti_gaming = compute_run_official_benchmark_score(
            retail_job,
            None,
            [
                {
                    "scenario_key": "retail-1",
                    "benchmark_grader": {
                        "grader_kind": "tau_bench_db_hash",
                        "passed": True,
                        "errored": False,
                    },
                },
                {
                    "scenario_key": "retail-1",
                    "benchmark_grader": {
                        "grader_kind": "tau_bench_db_hash",
                        "passed": True,
                        "errored": False,
                    },
                },
                {
                    "scenario_key": "retail-2",
                    "benchmark_grader": {
                        "grader_kind": "tau_bench_db_hash",
                        "passed": False,
                        "errored": True,
                    },
                },
                {
                    "scenario_key": "retail-2",
                    "benchmark_grader": {
                        "grader_kind": "tau_bench_db_hash",
                        "passed": False,
                        "errored": True,
                    },
                },
            ],
            repeats=2,
        )
        assert anti_gaming is not None
        assert anti_gaming["graded_tasks"] == 2
        assert anti_gaming["passed"] == 1
        assert anti_gaming["errored_trials"] == 2
        assert anti_gaming["score"] == 0.5
        assert anti_gaming["grading_status"] == "partial"

        # Ungraded calls (no benchmark_grader) NEVER fall back to Future AGI result_outcome
        ungraded = compute_run_official_benchmark_score(
            retail_job,
            None,
            [{"scenario_key": "retail-1", "result_outcome": "passed"}],
            repeats=2,
        )
        assert ungraded is not None
        assert ungraded["score"] is None
        assert ungraded["grading_status"] == "ungraded"
        assert ungraded["ungraded_trials"] == 1

        # Exact pass@1: 1 pass + 1 fail on same task -> mean 0.5 (NEVER any(trials) == 1.0)
        tb_locked = _import_and_lock(
            auth_client,
            benchmark_id="terminal-bench",
            task_selection_mode="subset",
            subset_size=20,
            apply_fix="raise_limit_to_match",
        )
        tb_job = HostedHarnessJob.no_workspace_objects.get(
            id=tb_locked["environment_id"]
        )
        pass_1 = compute_run_official_benchmark_score(
            tb_job,
            None,
            [
                {
                    "scenario_key": "sqlite-recover",
                    "benchmark_grader": {
                        "grader_kind": "terminal_bench_container_tests",
                        "passed": True,
                        "errored": False,
                    },
                },
                {
                    "scenario_key": "sqlite-recover",
                    "benchmark_grader": {
                        "grader_kind": "terminal_bench_container_tests",
                        "passed": False,
                        "errored": False,
                    },
                },
            ],
        )
        assert pass_1 is not None
        assert pass_1["score"] == 0.5


class TestTenancyAndRBAC:
    def test_org_and_workspace_isolation_and_viewer_denied(
        self, auth_client, organization, workspace, user
    ):
        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "terminal-bench",
                "task_selection_mode": "subset",
                "subset_size": 20,
            },
            format="json",
        )
        assert created.status_code == 201, created.content
        import_id = created.json()["id"]

        # Org B cannot read or mutate Org A's import
        other_org = Organization.objects.create(name="Other Org")
        other_user = User.objects.create_user(
            email=f"other-{uuid.uuid4().hex[:8]}@example.com",
            password="Password123!",
            organization=other_org,
        )
        other_ws = Workspace.no_workspace_objects.create(
            name="Other WS",
            organization=other_org,
            is_default=True,
            created_by=other_user,
        )
        other_client = APIClient()
        other_client.force_authenticate(user=other_user)
        other_client.credentials(HTTP_X_WORKSPACE_ID=str(other_ws.id))

        assert other_client.get(f"{IMPORTS_URL}{import_id}/").status_code == 404
        assert (
            other_client.post(
                f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
            ).status_code
            == 404
        )
        assert (
            other_client.post(
                f"{IMPORTS_URL}{import_id}/parity-fix/",
                {"action": "raise_limit_to_match"},
                format="json",
            ).status_code
            == 404
        )
        assert (
            other_client.post(
                f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
            ).status_code
            == 404
        )

        # Workspace B inside Org A cannot read Org A / Workspace A's import
        ws_b = Workspace.no_workspace_objects.create(
            name="Workspace B",
            organization=organization,
            is_default=False,
            created_by=user,
        )
        ws_b_client = APIClient()
        ws_b_client.force_authenticate(user=user)
        ws_b_client.credentials(HTTP_X_WORKSPACE_ID=str(ws_b.id))
        assert ws_b_client.get(f"{IMPORTS_URL}{import_id}/").status_code == 404

        # Viewer can read catalog and import detail, denied 403 on all mutating endpoints
        viewer = _viewer_client(organization, workspace)
        assert viewer.get(BENCHMARKS_URL).status_code == 200
        assert viewer.get(f"{IMPORTS_URL}{import_id}/").status_code == 200
        assert (
            viewer.post(
                IMPORTS_URL, {"benchmark_id": "tau-bench-retail"}, format="json"
            ).status_code
            == 403
        )
        assert (
            viewer.post(
                f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
            ).status_code
            == 403
        )
        assert (
            viewer.post(
                f"{IMPORTS_URL}{import_id}/parity-fix/",
                {"action": "raise_limit_to_match"},
                format="json",
            ).status_code
            == 403
        )
        assert (
            viewer.post(
                f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
            ).status_code
            == 403
        )


def _resolve_local_tau_bench_checkout() -> Path | None:
    for candidate in (
        os.environ.get("HARNESS_TAU_BENCH_PATH"),
        os.environ.get("ALK_TAU_BENCH_PATH"),
    ):
        if candidate and Path(candidate).exists():
            return Path(candidate)
    return None


def _resolve_local_tau2_bench_checkout() -> Path | None:
    for candidate in (
        os.environ.get("HARNESS_TAU2_BENCH_PATH"),
        os.environ.get("ALK_TAU2_BENCH_PATH"),
    ):
        if candidate and Path(candidate).exists():
            return Path(candidate)
    return None


class TestPhaseAExecutableTauWorldsAndAntiForgery:
    def test_serializer_accepts_phase_a_observations_and_rejects_ground_truth_forgery(
        self,
    ):
        valid = HarnessBenchmarkTrialArtifactsSerializer(
            data={
                "final_db_hash": "a" * 64,
                "user_db_hash": "b" * 64,
                "db_hash_algorithm": "tau_bench_consistent_hash",
                "user_actions_taken": [
                    {"name": "toggle_airplane_mode", "arguments": {}}
                ],
                "tool_calls": [{"name": "cancel_pending_order", "arguments": {}}],
                "env_assertion_results": {"assistant:assert_connected#0": True},
                "env_assertion_checks": [
                    {
                        "key": "assistant:assert_connected#0",
                        "env_type": "assistant",
                        "func_name": "assert_connected",
                        "met": True,
                    }
                ],
                "nl_assertions_ungraded": False,
                "turns": 4,
                "turns_used": 4,
                "task_id": "retail_test_0",
                "upstream_revision": "59a200c",
                "outputs": ["refund processed"],
            }
        )
        assert valid.is_valid(), valid.errors

        for forbidden_payload in (
            {"expected_db_hash": "a" * 64, "final_db_hash": "a" * 64},
            {"expected_user_db_hash": "b" * 64, "user_db_hash": "b" * 64},
            {"expected_db": {"orders": {}}, "final_db": {"orders": {}}},
            {"expected_outputs": ["ok"], "outputs": ["ok"]},
            {"required_actions": ["cancel_pending_order"]},
            {"required_assertions": ["User confirmed"]},
            {"env_assertions": [{"func_name": "check"}]},
            {"grader_cmd": "exit 0"},
        ):
            bad = HarnessBenchmarkTrialArtifactsSerializer(data=forbidden_payload)
            assert not bad.is_valid(), f"should reject {forbidden_payload!r}"

        sdk_valid = ALKSimulateResultSerializer(
            data={
                "status": "completed",
                "benchmark_trial_artifacts": {
                    "final_db_hash": "a" * 64,
                    "turns_used": 3,
                    "outputs": ["done"],
                },
            }
        )
        assert sdk_valid.is_valid(), sdk_valid.errors

        sdk_forged = ALKSimulateResultSerializer(
            data={
                "status": "completed",
                "benchmark_trial_artifacts": {
                    "expected_db_hash": "a" * 64,
                    "final_db_hash": "a" * 64,
                },
            }
        )
        assert not sdk_forged.is_valid()
        assert "benchmark_trial_artifacts" in sdk_forged.errors

    def test_grade_benchmark_trial_anti_forgery_and_zero_leak_scenario_archive(
        self, auth_client, release_archives, monkeypatch, settings
    ):
        for env_key in (
            "HARNESS_TAU_BENCH_PATH",
            "ALK_TAU_BENCH_PATH",
            "HARNESS_TAU2_BENCH_PATH",
            "ALK_TAU2_BENCH_PATH",
        ):
            monkeypatch.delenv(env_key, raising=False)
        settings.HARNESS_TAU_BENCH_PATH = ""
        settings.HARNESS_TAU2_BENCH_PATH = ""
        retail_locked = _import_and_lock(
            auth_client,
            benchmark_id="tau-bench-retail",
            task_selection_mode="subset",
            selected_task_ids=["retail-1"],
            repeats=1,
        )
        retail_job = HostedHarnessJob.no_workspace_objects.get(
            id=retail_locked["environment_id"]
        )
        env_release = HarnessEnvironmentRelease.no_workspace_objects.get(
            id=retail_locked["locked_environment_release_id"]
        )
        suite_release = HarnessSuiteRelease.no_workspace_objects.get(
            id=retail_locked["locked_suite_release_id"]
        )

        # Environment archive contains agent-visible scenarios/ and NEVER user_simulator/ or verifier/
        with tarfile.open(
            fileobj=io.BytesIO(
                gzip.decompress(release_archives[env_release.object_key])
            ),
            mode="r:",
        ) as env_tar:
            env_names = set(env_tar.getnames())
            assert {
                "scenarios/retail-1/scenario.json",
                "scenarios/index.json",
            } <= env_names
            assert not any(
                n.startswith("user_simulator/") or n.startswith("verifier/")
                for n in env_names
            )

        # Sealed suite archive stores held-out ground truth in verifier/scenarios/<slug>.json,
        # user-simulator script in user_simulator/scenarios/<slug>.json, and NEVER leaks either into scenario.json.
        with tarfile.open(
            fileobj=io.BytesIO(
                gzip.decompress(release_archives[suite_release.object_key])
            ),
            mode="r:",
        ) as suite_tar:
            suite_names = set(suite_tar.getnames())
            assert {
                "scenarios/retail-1/scenario.json",
                "scenarios/index.json",
                "user_simulator/index.json",
                "user_simulator/scenarios/retail-1.json",
                "verifier/scenarios/retail-1.json",
                "verifier/index.json",
            } <= suite_names
            scenario_doc = json.loads(
                suite_tar.extractfile("scenarios/retail-1/scenario.json").read()
            )
            for forbidden_key in (
                "instruction",
                "persona",
                "ticket",
                "grader_spec",
                "expected_db",
                "expected_db_hash",
                "expected_user_db_hash",
                "gold_actions",
                "expected_outputs",
                "env_assertions",
            ):
                assert forbidden_key not in scenario_doc
            user_sim_doc = json.loads(
                suite_tar.extractfile("user_simulator/scenarios/retail-1.json").read()
            )
            assert user_sim_doc["task_id"] == "retail-1"
            assert user_sim_doc["instruction"]
            verifier_doc = json.loads(
                suite_tar.extractfile("verifier/scenarios/retail-1.json").read()
            )
            assert verifier_doc["task_id"] == "retail-1"
            assert verifier_doc["expected_db"] is not None

        first_scenario = HostedHarnessScenario.no_workspace_objects.filter(
            job=retail_job
        ).first()
        assert first_scenario is not None
        test_exec = TestExecution.no_workspace_objects.create(
            run_test=retail_job.run_test,
            status="completed",
            total_scenarios=1,
        )
        call = CallExecution.no_workspace_objects.create(
            test_execution=test_exec,
            scenario_id=first_scenario.scenario_id,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={"harness_outcome_status": "passed"},
        )

        # 1. Caller supplies forged expected_db_hash == caller's WRONG final_db_hash -> rejected
        wrong_hash = "f" * 64
        verdict = grade_benchmark_trial(
            retail_job,
            call,
            scenario_key="retail-1",
            artifacts={
                "expected_db_hash": wrong_hash,
                "final_db_hash": wrong_hash,
                "final_db": {"orders": {"#W100": {"status": "forged"}}},
                "turns_used": 2,
            },
        )
        assert verdict is not None
        assert verdict["passed"] is False
        assert verdict["reward"] == 0.0

        # 2. Caller supplies genuine expected_db as final_db BUT forged mismatched final_db_hash -> rejected!
        ref_rows, _ = load_reference_trajectories("tau-bench-retail", "14bf0ef")
        ref_r1 = next(row for row in ref_rows if row["task_id"] == "retail-1")
        mismatch_verdict = grade_benchmark_trial(
            retail_job,
            call,
            scenario_key="retail-1",
            artifacts={
                "final_db": ref_r1["expected_db"],
                "final_db_hash": "0" * 64,
                "outputs": list(ref_r1.get("expected_outputs") or []),
                "turns_used": 2,
            },
        )
        assert mismatch_verdict is not None
        assert mismatch_verdict["passed"] is False
        assert "final_db_hash mismatch against final_db" in mismatch_verdict["reason"]

        # 3. Fail closed (503 retryable) when sealed suite archive cannot be read (NEVER falls back!)
        monkeypatch.setattr(
            releases,
            "_download",
            lambda _key: (_ for _ in ()).throw(RuntimeError("storage unavailable")),
        )
        with pytest.raises(HostedHarnessError) as read_exc:
            grade_benchmark_trial(
                retail_job,
                call,
                scenario_key="retail-1",
                artifacts={"final_db": ref_r1["expected_db"], "turns_used": 2},
            )
        assert read_exc.value.code == "benchmark_suite_read_failed"
        assert read_exc.value.status_code == 503
        assert read_exc.value.retryable is True

    def test_tau2_nl_assertions_ungraded_and_caller_assertion_forgery_rejected(
        self, auth_client, monkeypatch, settings
    ):
        for env_key in (
            "HARNESS_TAU_BENCH_PATH",
            "ALK_TAU_BENCH_PATH",
            "HARNESS_TAU2_BENCH_PATH",
            "ALK_TAU2_BENCH_PATH",
        ):
            monkeypatch.delenv(env_key, raising=False)
        settings.HARNESS_TAU_BENCH_PATH = ""
        settings.HARNESS_TAU2_BENCH_PATH = ""
        tau2_locked = _import_and_lock(
            auth_client,
            benchmark_id="tau2-bench",
            task_selection_mode="subset",
            selected_task_ids=["telecom-1"],
            repeats=1,
        )
        tau2_job = HostedHarnessJob.no_workspace_objects.get(
            id=tau2_locked["environment_id"]
        )
        first_scenario = HostedHarnessScenario.no_workspace_objects.filter(
            job=tau2_job
        ).first()
        assert first_scenario is not None
        test_exec = TestExecution.no_workspace_objects.create(
            run_test=tau2_job.run_test,
            status="completed",
            total_scenarios=1,
        )
        call = CallExecution.no_workspace_objects.create(
            test_execution=test_exec,
            scenario_id=first_scenario.scenario_id,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={},
        )
        ref_rows, _ = load_reference_trajectories("tau2-bench", "v0.2.0")
        ref_t1 = next(row for row in ref_rows if row["task_id"] == "telecom-1")
        required_assertions = list(ref_t1.get("required_assertions") or [])
        assert required_assertions

        # 1. Explicit nl_assertions_ungraded=True fails honestly
        ungraded_verdict = grade_benchmark_trial(
            tau2_job,
            call,
            scenario_key="telecom-1",
            artifacts={
                "final_db": ref_t1["expected_db"],
                "executed_actions": list(ref_t1.get("required_actions") or []),
                "outputs": list(ref_t1.get("expected_outputs") or []),
                "turns": 4,
                "nl_assertions_ungraded": True,
            },
        )
        assert ungraded_verdict is not None
        assert ungraded_verdict["passed"] is False
        assert (
            ungraded_verdict["reason"]
            == "nl_assertions_ungraded: pinned LLM judge not configured"
        )
        assert ungraded_verdict["nl_assertions_ungraded"] is True
        assert ungraded_verdict["grading_status"] == "ungraded"

        # 2. Caller-forged assertion_results={a: True} MUST NOT pass without a Platform-side nl_judge!
        forged_nl_verdict = grade_benchmark_trial(
            tau2_job,
            call,
            scenario_key="telecom-1",
            artifacts={
                "final_db": ref_t1["expected_db"],
                "executed_actions": list(ref_t1.get("required_actions") or []),
                "outputs": list(ref_t1.get("expected_outputs") or []),
                "assertion_results": dict.fromkeys(required_assertions, True),
                "turns": 4,
            },
        )
        assert forged_nl_verdict is not None
        assert forged_nl_verdict["passed"] is False
        assert (
            forged_nl_verdict["reason"]
            == "nl_assertions_ungraded: pinned LLM judge not configured"
        )
        assert forged_nl_verdict["nl_assertions_ungraded"] is True
        assert forged_nl_verdict["grading_status"] == "ungraded"

        # 3. With a Platform-side server nl_judge callable, trial passes honestly
        judged_verdict = grade_benchmark_trial(
            tau2_job,
            call,
            scenario_key="telecom-1",
            artifacts={
                "final_db": ref_t1["expected_db"],
                "executed_actions": list(ref_t1.get("required_actions") or []),
                "outputs": list(ref_t1.get("expected_outputs") or []),
                "turns": 4,
            },
            nl_judge=lambda nl_assertions, **_kw: dict.fromkeys(nl_assertions, True),
        )
        assert judged_verdict is not None
        assert judged_verdict["passed"] is True

    def test_live_upstream_tau_bench_parity_two_archive_boot_and_bare_hash_anti_forgery(
        self, auth_client, release_archives, settings, tmp_path
    ):
        tau_bench_path = _resolve_local_tau_bench_checkout()
        if tau_bench_path is None:
            pytest.skip(
                "Set HARNESS_TAU_BENCH_PATH or ALK_TAU_BENCH_PATH to run live upstream tau-bench tests"
            )
        tau_world_runner = pytest.importorskip("fi.alk.bench.tau_world_runner")
        TauBenchWorldRunner = tau_world_runner.TauBenchWorldRunner

        settings.HARNESS_TAU_BENCH_PATH = str(tau_bench_path)

        # Catalog exposes live source_mode, world_runtime, and exact retail splits (500 train, 20 val, 115 test)
        catalog = auth_client.get(BENCHMARKS_URL)
        assert catalog.status_code == 200, catalog.content
        by_id = {entry["id"]: entry for entry in catalog.json()["results"]}
        retail_entry = by_id["tau-bench-retail"]
        assert retail_entry["source_mode"] == "upstream_checkout"
        assert retail_entry["world_runtime"] == "tau_bench_world"
        assert retail_entry["default_splits"]["train"] == 500
        assert retail_entry["default_splits"]["validation"] == 20
        assert retail_entry["default_splits"]["test"] == 115

        # Create import pinned to real upstream commit 59a200c with artificially low max_turns=1
        created = auth_client.post(
            IMPORTS_URL,
            {
                "benchmark_id": "tau-bench-retail",
                "upstream_revision": "59a200c",
                "task_selection_mode": "subset",
                "selected_task_ids": ["retail_test_0", "retail_test_1"],
                "repeats": 1,
                "runtime_config": {"max_turns": 1},
            },
            format="json",
        )
        assert created.status_code == 201, created.content
        import_id = created.json()["id"]

        # Step 3a: Live-world parity check detects genuine max_turns mismatch
        parity_fail = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-check/", {}, format="json"
        )
        assert parity_fail.status_code == 200, parity_fail.content
        fail_body = parity_fail.json()
        assert fail_body["status"] == "parity_failed"
        fail_parity = fail_body["parity"]
        assert fail_parity["verification_mode"] == "live_upstream_world_replay"
        assert fail_parity["source_mode"] == "upstream_checkout"
        assert fail_parity["world_runtime"] == "tau_bench_world"
        assert fail_parity["is_matched"] is False
        assert fail_parity["known_failures"] >= 1
        assert fail_parity["known_failure_matched"] is True
        assert fail_parity["mismatch"]["config_key"] == "max_turns"
        assert fail_parity["mismatch"]["fix_action"] == "raise_limit_to_match"
        assert fail_parity["mismatch"]["fix_label"] == "Raise limit to match"

        # Step 3b: Raise limit to match -> live-world parity matches 100%
        fixed = auth_client.post(
            f"{IMPORTS_URL}{import_id}/parity-fix/",
            {"action": "raise_limit_to_match"},
            format="json",
        )
        assert fixed.status_code == 200, fixed.content
        fixed_body = fixed.json()
        assert fixed_body["status"] == "parity_passed"
        assert fixed_body["parity"]["verification_mode"] == "live_upstream_world_replay"
        assert fixed_body["parity"]["is_matched"] is True
        assert fixed_body["parity"]["matched"] == fixed_body["parity"]["total"]
        assert fixed_body["parity"]["mismatch"] is None

        # Step 4: Lock executable release archives in MinIO
        locked_resp = auth_client.post(
            f"{IMPORTS_URL}{import_id}/lock/", {}, format="json"
        )
        assert locked_resp.status_code == 201, locked_resp.content
        locked = locked_resp.json()
        env_release = HarnessEnvironmentRelease.no_workspace_objects.get(
            id=locked["locked_environment_release_id"]
        )
        suite_release = HarnessSuiteRelease.no_workspace_objects.get(
            id=locked["locked_suite_release_id"]
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])

        # Regression: GET /simulate/api/harness-jobs/<env_id>/ must serialize upstream tools cleanly (no KeyError: 'name')
        job_detail = auth_client.get(f"/simulate/api/harness-jobs/{env_job.id}/")
        assert job_detail.status_code == 200, job_detail.content
        assert all(
            isinstance(t, dict) and t.get("name") for t in (env_release.tools or [])
        )

        env_tar_bytes = release_archives[env_release.object_key]
        suite_tar_bytes = release_archives[suite_release.object_key]

        with tarfile.open(
            fileobj=io.BytesIO(gzip.decompress(env_tar_bytes)), mode="r:"
        ) as env_tar:
            env_names = set(env_tar.getnames())
            assert {
                "release.json",
                "world/wiki.md",
                "world/rules.json",
                "world/tools_schema.json",
                "world/world_config.json",
                "world/initial_db/orders.json",
                "world/tools/cancel_pending_order.py",
                "scenarios/index.json",
                "scenarios/retail_test_0/scenario.json",
            } <= env_names
            assert not any(
                n.startswith("user_simulator/") or n.startswith("verifier/")
                for n in env_names
            )
            env_manifest = json.loads(env_tar.extractfile("release.json").read())
            assert env_manifest["world_runtime"] == "tau_bench_world"
            assert env_manifest["source_mode"] == "upstream_checkout"

        with tarfile.open(
            fileobj=io.BytesIO(gzip.decompress(suite_tar_bytes)), mode="r:"
        ) as suite_tar:
            suite_names = set(suite_tar.getnames())
            assert {
                "scenarios/retail_test_0/scenario.json",
                "scenarios/index.json",
                "user_simulator/index.json",
                "user_simulator/scenarios/retail_test_0.json",
                "verifier/scenarios/retail_test_0.json",
                "verifier/index.json",
            } <= suite_names
            scenario_doc = json.loads(
                suite_tar.extractfile("scenarios/retail_test_0/scenario.json").read()
            )
            for forbidden_secret in (
                "instruction",
                "persona",
                "ticket",
                "expected_db",
                "expected_db_hash",
                "gold_actions",
                "expected_outputs",
                "env_assertions",
                "grader_spec",
            ):
                assert forbidden_secret not in scenario_doc
            verifier_doc = json.loads(
                suite_tar.extractfile("verifier/scenarios/retail_test_0.json").read()
            )
            assert verifier_doc["db_hash_algorithm"] == "tau_bench_consistent_hash"
            assert len(verifier_doc["expected_db_hash"]) == 64

        # Boot real TauBenchWorldRunner directly from MinIO <digest>.tar.gz filenames WITHOUT renaming!
        # First verify standalone boot from environment archive ALONE (P0-2), then two-archive boot.
        env_archive_path = tmp_path / Path(env_release.object_key).name
        suite_archive_path = tmp_path / Path(suite_release.object_key).name
        env_archive_path.write_bytes(env_tar_bytes)
        suite_archive_path.write_bytes(suite_tar_bytes)
        standalone_runner = TauBenchWorldRunner.from_sealed_release(env_archive_path)
        try:
            obs = standalone_runner.reset("retail_test_0")
            assert obs["task_id"] == "retail_test_0"
        finally:
            standalone_runner.close()

        runner = TauBenchWorldRunner.from_sealed_release(
            env_archive_path, suite_path=suite_archive_path
        )
        try:
            runner.reset("retail_test_0")
            for action in verifier_doc["gold_actions"]:
                name = str(action.get("name") or "")
                if name == "respond":
                    runner.step_respond(
                        str((action.get("kwargs") or {}).get("content", ""))
                    )
                else:
                    runner.call_tool(name, dict(action.get("kwargs") or {}))
            for expected_out in verifier_doc.get("expected_outputs") or ():
                runner.record_agent_message(str(expected_out))
            trial_artifacts = runner.finalize()
        finally:
            runner.close()

        validated_artifacts = HarnessBenchmarkTrialArtifactsSerializer(
            data=trial_artifacts
        )
        assert validated_artifacts.is_valid(), validated_artifacts.errors

        first_scenario = HostedHarnessScenario.no_workspace_objects.get(
            job=env_job, scenario_key="retail_test_0"
        )
        test_exec = TestExecution.no_workspace_objects.create(
            run_test=env_job.run_test,
            status="completed",
            total_scenarios=1,
        )
        call = CallExecution.no_workspace_objects.create(
            test_execution=test_exec,
            scenario_id=first_scenario.scenario_id,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={},
        )
        verdict = grade_benchmark_trial(
            env_job,
            call,
            scenario_key="retail_test_0",
            artifacts=validated_artifacts.validated_data,
        )
        assert verdict is not None
        assert verdict["passed"] is True
        assert verdict["reward"] == 1.0

        official = compute_run_official_benchmark_score(
            env_job,
            None,
            [{"scenario_key": "retail_test_0", "call_metadata": call.call_metadata}],
        )
        assert official is not None
        assert official["score"] == 1.0
        assert official["passed"] == 1
        assert official["grading_status"] == "graded"

        # Anti-forgery 1: untrusted submission omitting tool_calls on executable world
        # (even with genuine final_db!) MUST FAIL CLOSED — cannot bypass server replay!
        omitted_calls_verdict = grade_benchmark_trial(
            env_job,
            call,
            scenario_key="retail_test_0",
            artifacts={
                "final_db": trial_artifacts["final_db"],
                "final_db_hash": verifier_doc["expected_db_hash"],
                "outputs": list(verifier_doc.get("expected_outputs") or ()),
                "turns_used": 2,
            },
            trusted_runner_receipt=False,
        )
        assert omitted_calls_verdict is not None
        assert omitted_calls_verdict["passed"] is False
        assert (
            "requires tool_calls for server-side replay verification"
            in omitted_calls_verdict["reason"]
        )

        # Anti-forgery 2: bare forged final_db_hash == authoritative expected_db_hash
        # WITHOUT final_db or server tool-call replay MUST BE REJECTED even on trusted receipt!
        bare_hash_verdict = grade_benchmark_trial(
            env_job,
            call,
            scenario_key="retail_test_0",
            artifacts={
                "final_db_hash": verifier_doc["expected_db_hash"],
                "outputs": list(verifier_doc.get("expected_outputs") or ()),
                "turns_used": 2,
            },
            trusted_runner_receipt=True,
        )
        assert bare_hash_verdict is not None
        assert bare_hash_verdict["passed"] is False
        assert "unverified bare final_db_hash rejected" in bare_hash_verdict["reason"]

        # Anti-forgery 3: mismatched final_db vs final_db_hash MUST BE REJECTED!
        mismatched_verdict = grade_benchmark_trial(
            env_job,
            call,
            scenario_key="retail_test_0",
            artifacts={
                "final_db": trial_artifacts["final_db"],
                "final_db_hash": "0" * 64,
                "tool_calls": trial_artifacts["tool_calls"],
                "outputs": list(verifier_doc.get("expected_outputs") or ()),
                "turns_used": 2,
            },
        )
        assert mismatched_verdict is not None
        assert mismatched_verdict["passed"] is False
        assert (
            "final_db_hash mismatch against server tool-call replay"
            in mismatched_verdict["reason"]
        )

    def test_tau2_reward_basis_gating_compare_args_and_env_assertion_anti_forgery(self):
        tau2_spec = get_benchmark_spec("tau2-bench")
        runtime_cfg = {"max_turns": 30}

        # 1. Telecom-style task with reward_basis=["ENV_ASSERTION"] does NOT enforce DB or ACTION
        env_only_trajectory = {
            "reward_basis": ["ENV_ASSERTION"],
            "expected_db_hash": "a" * 64,
            "required_actions": [
                {"name": "never_called_action", "requestor": "assistant"}
            ],
            "env_assertions": [
                {"env_type": "assistant", "func_name": "assert_connected"}
            ],
            "env_assertion_results": {"assistant:assert_connected#0": True},
            "turns_used": 2,
        }
        # Anti-forgery (P0-4): caller-supplied env_assertion_results rejected without server replay
        unverified_ok, unverified_reason, _ = grade_tau2_dual_control(
            env_only_trajectory,
            runtime_cfg,
            tau2_spec,
            trust_caller_env_assertions=False,
        )
        assert unverified_ok is False
        assert "unverified caller env_assertion_results rejected" in unverified_reason

        # Verified by server replay -> passes even with no final_db / no required_actions
        verified_ok, _, _ = grade_tau2_dual_control(
            env_only_trajectory,
            runtime_cfg,
            tau2_spec,
            trust_caller_env_assertions=True,
        )
        assert verified_ok is True

        # 2. Exact upstream tau2@c339866 Action.compare_with_tool_call (P1-7):
        # - matches on name + compare_args ONLY (no requestor check, does not filter errored calls)
        # - compare_args=None compares ONLY keys present in tool_call["arguments"].keys()
        wrong_arg_trajectory = {
            "reward_basis": ["ACTION"],
            "required_actions": [
                {
                    "name": "set_apn",
                    "requestor": "user",
                    "arguments": {"apn": "fast.t-mobile.com", "note": "ignored"},
                    "compare_args": ["apn"],
                }
            ],
            "tool_calls": [
                {
                    "name": "set_apn",
                    "requestor": "user",
                    "arguments": {"apn": "wrong.apn.example"},
                    "error": False,
                },
            ],
            "turns_used": 2,
        }
        wrong_arg_ok, wrong_arg_reason, _ = grade_tau2_dual_control(
            wrong_arg_trajectory, runtime_cfg, tau2_spec
        )
        assert wrong_arg_ok is False
        assert "missing required actions" in wrong_arg_reason

        # Matches upstream even if requestor differs or error=True when name + compare_args match
        upstream_exact_trajectory = {
            "reward_basis": ["ACTION"],
            "required_actions": [
                {
                    "name": "set_apn",
                    "requestor": "user",
                    "arguments": {"apn": "fast.t-mobile.com", "extra_req_only": "x"},
                    "compare_args": None,
                }
            ],
            "tool_calls": [
                {
                    "name": "set_apn",
                    "requestor": "assistant",
                    "arguments": {"apn": "fast.t-mobile.com"},
                    "error": True,
                }
            ],
            "turns_used": 2,
        }
        exact_ok, _, _ = grade_tau2_dual_control(
            upstream_exact_trajectory, runtime_cfg, tau2_spec
        )
        assert exact_ok is True

        # 3. Upstream comma handling (P1-7): strips commas from haystack only, never from needle
        ok_haystack, _ = check_expected_outputs(["1000"], ["Total is 1,000 dollars"])
        assert ok_haystack is True
        ok_needle, _ = check_expected_outputs(["1,000"], ["Total is 1,000 dollars"])
        assert ok_needle is False

    def test_cross_repo_alk_outbound_pending_grading_receipt_passes_platform_serializer(
        self,
    ):
        outbound = pytest.importorskip("fi.alk.harness.outbound")
        receipt = outbound.build_result_receipt(
            job_id=str(uuid.uuid4()),
            attempt_id=str(uuid.uuid4()),
            attempt_number=1,
            scenario_key="retail_test_0#1",
            scenario_id=str(uuid.uuid4()),
            scenario_attempt=1,
            world_index=0,
            status=outbound.ScenarioStatus.PENDING_GRADING,
            sub_goals=[],
            evaluations=[],
            call=None,
            failure=None,
            benchmark_artifacts={
                "task_id": "retail_test_0",
                "final_db_hash": "a" * 64,
                "db_hash_algorithm": "tau_bench_consistent_hash",
                "tool_calls": [{"name": "get_order_details", "arguments": {}}],
                "outputs": ["done"],
                "turns_used": 2,
            },
        )
        serializer = HarnessResultReceiptSerializer(data=receipt)
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["status"] == "pending_grading"

    def test_executable_world_untrusted_submission_without_tool_calls_fails_closed(
        self, auth_client
    ):
        tau2_locked = _import_and_lock(
            auth_client,
            benchmark_id="tau2-bench",
            task_selection_mode="subset",
            selected_task_ids=["telecom-1"],
            repeats=1,
        )
        tau2_job = HostedHarnessJob.no_workspace_objects.get(
            id=tau2_locked["environment_id"]
        )
        # Simulate an executable tau2_bench_world release metadata on the job
        payload = dict(tau2_job.payload)
        payload["metadata"] = {
            **payload["metadata"],
            "benchmark_release": {
                **payload["metadata"]["benchmark_release"],
                "world_runtime": "tau2_bench_world",
            },
        }
        tau2_job.payload = payload
        tau2_job.save(update_fields=["payload"])

        first_scenario = HostedHarnessScenario.no_workspace_objects.filter(
            job=tau2_job
        ).first()
        assert first_scenario is not None
        test_exec = TestExecution.no_workspace_objects.create(
            run_test=tau2_job.run_test,
            status="completed",
            total_scenarios=1,
        )
        call = CallExecution.no_workspace_objects.create(
            test_execution=test_exec,
            scenario_id=first_scenario.scenario_id,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={},
        )
        ref_rows, _ = load_reference_trajectories("tau2-bench", "v0.2.0")
        ref_t1 = next(row for row in ref_rows if row["task_id"] == "telecom-1")
        verdict = grade_benchmark_trial(
            tau2_job,
            call,
            scenario_key="telecom-1",
            artifacts={
                "final_db": ref_t1["expected_db"],
                "env_assertion_results": {"assistant:check#0": True},
                "outputs": list(ref_t1.get("expected_outputs") or []),
                "turns_used": 2,
            },
            trusted_runner_receipt=False,
        )
        assert verdict is not None
        assert verdict["passed"] is False
        assert (
            "requires tool_calls for server-side replay verification"
            in verdict["reason"]
        )

    def test_neutral_receipt_status_and_error_reason_ingestion(
        self, auth_client, organization, workspace
    ):
        locked = _import_and_lock(
            auth_client,
            benchmark_id="terminal-bench",
            task_selection_mode="subset",
            subset_size=20,
            apply_fix="raise_limit_to_match",
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])
        scenario = HostedHarnessScenario.no_workspace_objects.filter(
            job=env_job
        ).first()
        assert scenario is not None

        # 1. Neutral pre-grade receipt statuses are accepted by wire serializer (P1-1)
        for neutral_status in ("completed", "pending_grade", "pending_grading"):
            valid_neutral = HarnessResultReceiptSerializer(
                data={
                    "schema_version": "futureagi.harness-result.v1",
                    "job_id": str(env_job.id),
                    "attempt_id": str(uuid.uuid4()),
                    "attempt_number": 1,
                    "scenario_key": f"{scenario.scenario_key}#1",
                    "scenario_id": str(scenario.scenario_id),
                    "scenario_attempt": 1,
                    "world_index": 0,
                    "status": neutral_status,
                    "sub_goals": [],
                    "evaluations": [],
                    "call": None,
                    "failure": None,
                    "benchmark_artifacts": {
                        "pytest_exit_code": 0,
                        "failed_tests": [],
                        "duration_seconds": 10.0,
                    },
                    "digest": "sha256:" + "a" * 64,
                }
            )
            assert valid_neutral.is_valid(), valid_neutral.errors

        # 2. _apply_receipt_to_call replaces neutral status with authoritative benchmark verdict
        test_exec = TestExecution.no_workspace_objects.create(
            run_test=env_job.run_test,
            status="completed",
            total_scenarios=1,
        )
        call = CallExecution.no_workspace_objects.create(
            test_execution=test_exec,
            scenario_id=scenario.scenario_id,
            status=CallExecution.CallStatus.PENDING,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={},
        )
        execution = HostedHarnessExecution.no_workspace_objects.create(
            job=env_job,
            source_scenario=scenario,
            execution_key=f"{scenario.scenario_key}#1",
            trial_index=1,
            call_execution=call,
        )
        _apply_receipt_to_call(
            execution,
            {
                "status": "pending_grading",
                "evaluations": [],
                "benchmark_artifacts": {
                    "pytest_exit_code": 1,
                    "failed_tests": ["test_broken"],
                    "duration_seconds": 5.0,
                },
            },
        )
        call.refresh_from_db()
        assert call.call_metadata["benchmark_grader"]["passed"] is False
        assert call.call_metadata["harness_outcome_status"] == "failed"

        # 3. Non-empty error_reason causes clean failure verdict even when errored=False (P1-2)
        err_verdict = grade_benchmark_trial(
            env_job,
            call,
            scenario_key=scenario.scenario_key,
            artifacts={"error_reason": "tool runtime crashed", "turns_used": 1},
        )
        assert err_verdict is not None
        assert err_verdict["passed"] is False
        assert err_verdict["errored"] is True
        assert err_verdict["reason"] == "tool runtime crashed"

    def test_revision_pinning_source_digest_drift_and_safe_slug(self):
        class _FakeSource:
            def __init__(self, rev: str, digest: str) -> None:
                self.upstream_revision = rev
                self.source_digest = digest

        # P1-6: unpinned "local-checkout" and mismatched commit fail closed with 409
        with pytest.raises(HostedHarnessError) as unpinned_exc:
            assert_upstream_revision_matches(
                _FakeSource("local-checkout", "sha256:abc"),
                requested_revision="59a200c",
                benchmark_id="tau-bench-retail",
            )
        assert unpinned_exc.value.status_code == 409
        assert unpinned_exc.value.code == "upstream_revision_unpinned"

        with pytest.raises(HostedHarnessError) as mismatch_exc:
            assert_upstream_revision_matches(
                _FakeSource("1111111111111111111111111111111111111111", "sha256:abc"),
                requested_revision="59a200c",
                benchmark_id="tau-bench-retail",
            )
        assert mismatch_exc.value.status_code == 409
        assert mismatch_exc.value.code == "upstream_revision_mismatch"

        # Matching commit prefix succeeds
        assert_upstream_revision_matches(
            _FakeSource("59a200c6d575d595120f1cb70fea53cef0632f6b", "sha256:abc"),
            requested_revision="59a200c",
            benchmark_id="tau-bench-retail",
        )

        # P2-5: source_digest drift between parity and lock fails closed with 409
        with pytest.raises(HostedHarnessError) as digest_exc:
            assert_upstream_source_digest_unchanged(
                _FakeSource("59a200c", "sha256:newdigest"),
                {
                    "verification_mode": VERIFICATION_MODE_LIVE_WORLD_REPLAY,
                    "fixture_digest": "sha256:olddigest",
                },
                benchmark_id="tau-bench-retail",
            )
        assert digest_exc.value.status_code == 409
        assert digest_exc.value.code == "upstream_source_digest_mismatch"

        # P2-9: telecom task IDs with brackets/pipes/long lengths become safe bounded slugs
        raw_telecom_id = (
            "[mobile_data_issue]user_abroad_roaming_disabled|check_apn|reset_sim_"
            + ("x" * 180)
        )
        slug = safe_task_slug(raw_telecom_id)
        assert "[" not in slug and "]" not in slug and "|" not in slug
        assert len(slug) <= 64

    def test_real_tau2_runner_finalize_output_passes_serializer_and_grader(
        self, auth_client, release_archives, settings, tmp_path
    ):
        tau2_path = _resolve_local_tau2_bench_checkout()
        if tau2_path is None:
            pytest.skip(
                "Set HARNESS_TAU2_BENCH_PATH or ALK_TAU2_BENCH_PATH to run live upstream tau2 tests"
            )
        upstream_tau = pytest.importorskip("fi.alk.bench.upstream_tau")
        tau_world_runner = pytest.importorskip("fi.alk.bench.tau_world_runner")

        settings.HARNESS_TAU2_BENCH_PATH = str(tau2_path)
        source = upstream_tau.resolve_upstream_tau_source(
            "tau2-bench", upstream_source_path=str(tau2_path)
        )
        assert source is not None
        bundle = upstream_tau.load_upstream_tau2_domain(source, domain="telecom")
        task = bundle.tasks_by_id[bundle.base_task_ids[0]]

        # Lock a 1-task tau2 release pinned to c339866 and verify world_init.json in env archive
        locked = _import_and_lock(
            auth_client,
            benchmark_id="tau2-bench",
            upstream_revision="c339866",
            task_selection_mode="subset",
            selected_task_ids=[task.task_id],
            repeats=1,
        )
        env_release = HarnessEnvironmentRelease.no_workspace_objects.get(
            id=locked["locked_environment_release_id"]
        )
        suite_release = HarnessSuiteRelease.no_workspace_objects.get(
            id=locked["locked_suite_release_id"]
        )
        env_job = HostedHarnessJob.no_workspace_objects.get(id=locked["environment_id"])
        slug = safe_task_slug(task.task_id)

        with tarfile.open(
            fileobj=io.BytesIO(
                gzip.decompress(release_archives[env_release.object_key])
            ),
            mode="r:",
        ) as env_tar:
            env_names = set(env_tar.getnames())
            assert f"scenarios/{slug}/scenario.json" in env_names
            assert "scenarios/index.json" in env_names
            if task.initial_state is not None:
                assert f"scenarios/{slug}/world_init.json" in env_names
            # Ensure Platform did NOT mutate world/* after ALK's world/manifest_checksums.json
            if "world/manifest_checksums.json" in env_names:
                checksums = json.loads(
                    env_tar.extractfile("world/manifest_checksums.json").read()
                )
                world_files = {
                    n
                    for n in env_names
                    if n.startswith("world/") and n != "world/manifest_checksums.json"
                }
                assert world_files == set(checksums.keys())

        # Boot Tau2BenchWorldRunner directly from MinIO <digest>.tar.gz archives, run finalize(),
        # validate via HarnessBenchmarkTrialArtifactsSerializer, and grade via grade_benchmark_trial!
        env_archive_path = tmp_path / Path(env_release.object_key).name
        suite_archive_path = tmp_path / Path(suite_release.object_key).name
        env_archive_path.write_bytes(release_archives[env_release.object_key])
        suite_archive_path.write_bytes(release_archives[suite_release.object_key])
        runner = tau_world_runner.Tau2BenchWorldRunner.from_sealed_release(
            env_archive_path, suite_path=suite_archive_path
        )
        try:
            runner.reset(task.task_id)
            artifacts = runner.finalize()
        finally:
            runner.close()

        serializer = HarnessBenchmarkTrialArtifactsSerializer(data=artifacts)
        assert serializer.is_valid(), serializer.errors
        assert isinstance(serializer.validated_data.get("env_assertion_results"), dict)
        assert isinstance(serializer.validated_data.get("env_assertion_checks"), list)

        scenario = HostedHarnessScenario.no_workspace_objects.get(
            job=env_job, scenario_key=task.task_id
        )
        test_exec = TestExecution.no_workspace_objects.create(
            run_test=env_job.run_test,
            status="completed",
            total_scenarios=1,
        )
        call = CallExecution.no_workspace_objects.create(
            test_execution=test_exec,
            scenario_id=scenario.scenario_id,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={},
        )
        verdict = grade_benchmark_trial(
            env_job,
            call,
            scenario_key=task.task_id,
            artifacts=serializer.validated_data,
        )
        assert verdict is not None
        assert verdict["grader_kind"] == "tau2_dual_control"
        assert verdict["errored"] is False

    def test_blank_output_accepted_by_trial_artifacts_serializer(self):
        """P2: Blank agent messages (e.g. '') are accepted by HarnessBenchmarkTrialArtifactsSerializer."""
        serializer = HarnessBenchmarkTrialArtifactsSerializer(
            data={
                "task_id": "retail_test_0",
                "outputs": ["", "Order cancelled."],
                "turns_used": 1,
                "tool_calls": [],
            }
        )
        assert serializer.is_valid(), serializer.errors
        assert serializer.validated_data["outputs"] == ["", "Order cancelled."]

    def test_replay_infra_unavailable_marks_errored_ungraded_and_excludes_from_score(
        self,
        organization,
        monkeypatch,
    ):
        """P0-C: Unavailable replay infra marks errored/ungraded and routes to ungraded_trials (never 0.0)."""
        from simulate.services.hosted_harness_ingestion import (
            _authoritative_benchmark_status,
        )
        from simulate.services.public_benchmark_runtime import grading as grading_mod

        monkeypatch.setattr(grading_mod, "_resolve_alk_runner_python", lambda: None)
        real_import = __import__

        def _block_alk_import(name, *args, **kwargs):
            if name == "fi.alk.bench.tau_world_runner":
                raise ImportError("fi.alk not installed in web backend")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr("builtins.__import__", _block_alk_import)

        class _FakeJob:
            id = uuid.uuid4()
            organization_id = organization.id

        class _FakeCall:
            pk = None
            call_metadata: dict[str, Any] = {}

        spec = get_benchmark_spec("tau-bench-retail")
        verdict = grading_mod.grade_benchmark_trial_impl(
            _FakeJob(),
            _FakeCall(),
            meta={
                "benchmark_id": "tau-bench-retail",
                "release_id": "tau-retail-live",
                "upstream_revision": "59a200c",
                "world_runtime": "tau_bench_world",
                "runtime_config": {"max_turns": 30},
            },
            spec=spec,
            scenario_key="retail_test_0",
            artifacts={"tool_calls": [], "turns_used": 1, "outputs": [""]},
            save=False,
            trusted_runner_receipt=False,
        )
        assert verdict is not None
        assert verdict["errored"] is True
        assert verdict["grading_status"] == "ungraded"
        assert _authoritative_benchmark_status(verdict) == "errored"
        assert (
            _authoritative_benchmark_status(
                {
                    "passed": False,
                    "errored": False,
                    "nl_assertions_ungraded": True,
                    "grading_status": "ungraded",
                }
            )
            == "errored"
        )

        fake_env_job = type(
            "_EnvJob",
            (),
            {
                "payload": {
                    "metadata": {
                        "benchmark_release": {
                            "benchmark_id": "tau-bench-retail",
                            "benchmark_name": "τ-bench · Retail",
                            "release_id": "tau-retail-live",
                            "upstream_revision": "59a200c",
                            "grader_kind": "tau_bench_db_hash",
                            "grader_label": "τ-bench DB-hash grader",
                            "metric_name": "pass@1",
                            "repeats": 1,
                        }
                    }
                }
            },
        )()
        score_infra = compute_run_official_benchmark_score(
            fake_env_job,
            None,
            call_rows=[
                {
                    "scenario_key": "retail_test_0",
                    "call_metadata": {"benchmark_grader": verdict},
                }
            ],
        )
        assert score_infra is not None
        assert score_infra["score"] is None
        assert score_infra["grading_status"] == "ungraded"
        assert score_infra["ungraded_trials"] == 1
        assert score_infra["graded_tasks"] == 0

    def test_alk_subprocess_replay_uses_isolated_python_and_minimal_env(
        self,
        monkeypatch,
    ):
        """P2: _run_replay_via_alk_subprocess invokes [alk_python, '-I', '-c', ...] with minimal env."""
        from simulate.services.public_benchmark_runtime import grading as grading_mod

        captured_cmd: dict[str, Any] = {}

        def _fake_subproc_run(cmd, **kwargs):
            captured_cmd["cmd"] = cmd
            captured_cmd["env"] = kwargs.get("env")
            return type(
                "_Proc",
                (),
                {
                    "returncode": 0,
                    "stdout": json.dumps({"final_db_hash": "a" * 64}),
                    "stderr": "",
                },
            )()

        monkeypatch.setattr(grading_mod.subprocess, "run", _fake_subproc_run)
        replayed = grading_mod._run_replay_via_alk_subprocess(
            alk_python="/opt/alk-venv/bin/python",
            env_path=Path("/tmp/env.tar.gz"),
            suite_path=Path("/tmp/suite.tar.gz"),
            world_runtime="tau_bench_world",
            scenario_key="retail_test_0",
            tool_calls=[],
            outputs=[],
        )
        assert captured_cmd["cmd"][:3] == ["/opt/alk-venv/bin/python", "-I", "-c"]
        assert set(captured_cmd["env"].keys()) == {"PATH", "HOME"}
        assert replayed["final_db_hash"] == "a" * 64

    def test_r2_dirty_tree_unresolved_tasks_ground_truth_wrap_and_no_regrade_trust_upgrade(
        self,
        organization,
        monkeypatch,
    ):
        """Regression tests for R2 P1-C (dirty tree + pinned defaults), P2-1, P2-5, and P2-12."""
        from simulate.services.public_benchmark_runtime import (
            grading as grading_mod,
        )
        from simulate.services.public_benchmark_runtime import (
            sealing as sealing_mod,
        )
        from simulate.services.public_benchmark_runtime import (
            upstream_bridge as bridge_mod,
        )

        # 1. P1-C: Default revisions are pinned upstream commits AND bundled fixtures resolve both
        assert get_benchmark_spec("tau-bench-retail").default_revision == "59a200c"
        assert get_benchmark_spec("tau-bench-airline").default_revision == "59a200c"
        assert get_benchmark_spec("tau2-bench").default_revision == "c339866"
        for bench_id, rev in (
            ("tau-bench-retail", "59a200c"),
            ("tau-bench-retail", "14bf0ef"),
            ("tau-bench-airline", "59a200c"),
            ("tau2-bench", "c339866"),
            ("tau2-bench", "v0.2.0"),
        ):
            rows, digest = load_reference_trajectories(bench_id, rev)
            assert len(rows) > 0
            assert digest.startswith("sha256:")

        # 2. P1-C: Dirty upstream checkout fails closed with 409 upstream_benchmark_source_dirty
        class _DirtySource:
            upstream_revision = "59a200c6d575d595120f1cb70fea53cef0632f6b"
            source_digest = "sha256:abc"
            is_dirty = True

        with pytest.raises(HostedHarnessError) as dirty_exc:
            assert_upstream_revision_matches(
                _DirtySource(),
                requested_revision="59a200c",
                benchmark_id="tau-bench-retail",
            )
        assert dirty_exc.value.status_code == 409
        assert dirty_exc.value.code == "upstream_benchmark_source_dirty"

        # 3. P2-1: Sealing an upstream domain with unresolved selected_task_ids fails loud (409)
        class _CleanSource:
            upstream_revision = "59a200c6d575d595120f1cb70fea53cef0632f6b"
            source_digest = "sha256:clean"
            source_mode = "upstream_checkout"
            is_dirty = False

        class _FakeTask:
            task_id = "retail_test_0"
            split = "test"
            user_id = "u_1"

        class _FakeBundle:
            tasks = [_FakeTask()]
            task_aliases: dict[str, str] = {}

        target_org = organization

        class _FakeImport:
            id = uuid.uuid4()
            organization = target_org
            upstream_revision = "59a200c"
            release_id = "tau-59a200c-retail-1"
            selected_task_ids = ["nonexistent_task_id"]
            runtime_config = {"max_turns": 30}
            repeats = 1
            splits = {"train": 0, "test": 1}
            test_only = True
            is_subset = True
            subset_label = "Subset"
            upstream_total_tasks = 115

        monkeypatch.setattr(
            sealing_mod,
            "load_platform_upstream_domain",
            lambda _spec: (_CleanSource(), _FakeBundle()),
        )
        with pytest.raises(HostedHarnessError) as unresolved_exc:
            sealing_mod.prepare_sealed_archives(
                _FakeImport(),
                get_benchmark_spec("tau-bench-retail"),
                {
                    "verification_mode": VERIFICATION_MODE_LIVE_WORLD_REPLAY,
                    "fixture_digest": "sha256:clean",
                    "matched": 1,
                    "total": 1,
                    "known_failures": 1,
                    "known_failure_task": "retail_test_0",
                },
                is_train_task_id_fn=lambda _s, _tid: False,
                is_validation_task_id_fn=lambda _s, _tid: False,
                test_only_rl_message="test only",
                rl_train_split_message="rl ok",
            )
        assert unresolved_exc.value.status_code == 409
        assert unresolved_exc.value.code == "unresolved_benchmark_tasks"
        assert "nonexistent_task_id" in unresolved_exc.value.message

        # 4. P2-12: build_upstream_verifier_doc wraps expected_ground_truth error in 409 HostedHarnessError
        class _BrokenRunner:
            def expected_ground_truth(self, _task_id: str) -> dict[str, Any]:
                raise RuntimeError("boom in upstream gold replay")

        with pytest.raises(HostedHarnessError) as gt_exc:
            bridge_mod.build_upstream_verifier_doc(
                get_benchmark_spec("tau2-bench"),
                "telecom-0",
                _FakeTask(),
                _FakeBundle(),
                None,
                tau2_runner=_BrokenRunner(),
            )
        assert gt_exc.value.status_code == 409
        assert gt_exc.value.code == "benchmark_ground_truth_failed"

        # 5. P2-5: Re-reading artifacts from call_metadata['hosted_harness_receipt'] NEVER upgrades trust!
        observed_trusted_flags: list[bool] = []

        def _spy_replay(
            _job,
            _meta,
            _key,
            _obs,
            *,
            db_hash_algorithm=None,
            trusted_runner_receipt=False,
        ):
            del db_hash_algorithm
            observed_trusted_flags.append(bool(trusted_runner_receipt))
            return False, "replay required", False, False

        monkeypatch.setattr(
            grading_mod,
            "verify_observations_via_sealed_world_replay",
            _spy_replay,
        )
        monkeypatch.setattr(
            grading_mod,
            "load_authoritative_task_ground_truth",
            lambda *_a, **_kw: {"expected_db_hash": "a" * 64},
        )

        class _RegradeJob:
            id = uuid.uuid4()
            organization_id = organization.id

        class _RegradeCall:
            pk = None
            call_metadata = {
                "hosted_harness_receipt": {
                    "benchmark_artifacts": {
                        "final_db_hash": "a" * 64,
                        "turns_used": 1,
                    }
                }
            }

        regrade_verdict = grading_mod.grade_benchmark_trial_impl(
            _RegradeJob(),
            _RegradeCall(),
            meta={
                "benchmark_id": "tau-bench-retail",
                "release_id": "tau-59a200c-retail",
                "upstream_revision": "59a200c",
                "world_runtime": "tau_bench_world",
                "runtime_config": {"max_turns": 30},
            },
            spec=get_benchmark_spec("tau-bench-retail"),
            scenario_key="retail_test_0",
            artifacts=None,
            save=False,
            trusted_runner_receipt=False,
        )
        assert regrade_verdict is not None
        assert regrade_verdict["passed"] is False
        assert observed_trusted_flags == [False]
