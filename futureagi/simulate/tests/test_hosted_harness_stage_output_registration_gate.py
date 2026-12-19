"""Durable scenario registration gate for hosted harness stage outputs."""

import io
import json
import tarfile
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.db import DatabaseError
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from simulate.models import (
    HostedHarnessJob,
    HostedHarnessScenario,
    HostedHarnessStageOutput,
)
from simulate.services.harness_scenarios import index_scenarios
from simulate.services.hosted_harness import create_hosted_job, register_attempt
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    _persist_bundle_stage_outputs,
    store_authoring_archive,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload
from simulate.tests.sandbox_reads import reading_exec
from tfc.middleware.workspace_context import clear_workspace_context

LOGIN_PATH = "/accounts/token/"
TEST_PASSWORD = "testpassword123"

pytestmark = pytest.mark.django_db


def _login_jwt_token(
    client: APIClient,
    email: str,
    password: str = TEST_PASSWORD,
) -> str:
    clear_workspace_context()
    response = client.post(
        LOGIN_PATH,
        {"email": email, "password": password},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    access_token = response.json()["access"]
    assert isinstance(access_token, str) and access_token
    return access_token


def _get_job_detail(
    client: APIClient,
    access_token: str,
    job: HostedHarnessJob,
    workspace,
) -> tuple[dict[str, Any], str]:
    clear_workspace_context()
    response = client.get(
        f"/simulate/api/harness-jobs/{job.id}/",
        HTTP_AUTHORIZATION=f"Bearer {access_token}",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json(), response.content.decode("utf-8")


def _sandbox_with_files(files: dict[str, bytes]) -> Any:
    def _download(path: str, timeout: int | None = None) -> bytes:
        del timeout
        if path not in files:
            raise FileNotFoundError(path)
        return files[path]

    return SimpleNamespace(
        fs=SimpleNamespace(download_file=_download),
        process=SimpleNamespace(exec=reading_exec(files)),
    )


def _archive_bytes(documents: dict[str, Any]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, document in documents.items():
            raw = json.dumps(document).encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            archive.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def _create_job(organization, workspace, key: str, *, scenario_count: int = 2):
    payload = hosted_job_payload()
    payload["scenario_count"] = scenario_count
    job, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=key,
        workspace=workspace,
    )
    return job


@pytest.mark.integration
@pytest.mark.api
class TestHostedHarnessStageOutputRegistrationGate:
    """Real HTTP + JWT + DB tests gating scenario stage outputs on registration."""

    @pytest.fixture(autouse=True)
    def _hosted_provider_and_clean_cache(self, settings):
        settings.HARNESS_PROVIDER = "hosted"
        cache.clear()
        clear_workspace_context()
        yield
        cache.clear()
        clear_workspace_context()

    def test_failed_indexing_omits_stage_output_scenarios_until_recovery(
        self, organization, workspace, user
    ):
        """Poll 1 indexing failure leaves no scenario exposed; Poll 2 recovery registers
        the row before job detail ever returns the scenario document."""
        job = _create_job(
            organization,
            workspace,
            "stage-gate-fail-then-recover",
            scenario_count=1,
        )
        attempt = register_attempt(
            job.id, endpoint_base_url="https://harness.example.test"
        ).attempt

        scenario_doc = {
            "scenario_key": "billing-refund-escalation",
            "name": "Billing refund escalation",
            "instruction": "SECRET-SCENARIO-PROMPT-001",
            "use_case": "billing",
        }
        sandbox = _sandbox_with_files(
            {
                "/work/authoring/contract.json": json.dumps(
                    {"modality": "voice", "one_liner": "Handles billing"}
                ).encode("utf-8"),
                "/work/authoring/environment-bundle/environment-plan.json": json.dumps(
                    {"services": ["billing-api"]}
                ).encode("utf-8"),
                "/work/authoring/scenarios.json": json.dumps([scenario_doc]).encode(
                    "utf-8"
                ),
            }
        )

        client = APIClient()
        token = _login_jwt_token(client, user.email)

        with patch(
            "simulate.services.harness_scenarios.index_scenarios",
            side_effect=DatabaseError("transient indexing outage"),
        ):
            HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)

        job.refresh_from_db()
        assert not HostedHarnessScenario.all_objects.filter(job=job).exists()
        saved_kinds = [
            item.get("kind")
            for item in (job.stage_outputs or [])
            if isinstance(item, dict)
        ]
        assert "contract" in saved_kinds
        assert "environment" in saved_kinds
        assert "scenarios" not in saved_kinds

        detail_before, raw_before = _get_job_detail(client, token, job, workspace)
        before_kinds = [item.get("kind") for item in detail_before["stage_outputs"]]
        assert "contract" in before_kinds
        assert "environment" in before_kinds
        assert "scenarios" not in before_kinds
        assert detail_before["scenarios"] == []
        assert "SECRET-SCENARIO-PROMPT-001" not in raw_before
        assert "billing-refund-escalation" not in raw_before

        # Indexing recovers on the next poll tick.
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        read_at = timezone.now()

        row = HostedHarnessScenario.all_objects.get(
            job=job, scenario_key="billing-refund-escalation"
        )
        assert row.created_at <= read_at

        detail_after, raw_after = _get_job_detail(client, token, job, workspace)
        scenario_outputs = [
            item
            for item in detail_after["stage_outputs"]
            if item.get("kind") == "scenarios"
        ]
        assert len(scenario_outputs) == 1
        assert [doc["scenario_key"] for doc in scenario_outputs[0]["data"]] == [
            "billing-refund-escalation"
        ]
        assert "SECRET-SCENARIO-PROMPT-001" in raw_after
        assert [item["scenario_key"] for item in detail_after["scenarios"]] == [
            "billing-refund-escalation"
        ]

    def test_mid_suite_indexing_failure_rolls_back_and_keeps_registered_only(
        self, organization, workspace, user
    ):
        """A mid-suite failure rolls back partial rows and leaves only previously
        registered scenarios visible until indexing recovers."""
        job = _create_job(
            organization,
            workspace,
            "stage-gate-incremental",
            scenario_count=2,
        )
        attempt = register_attempt(
            job.id, endpoint_base_url="https://harness.example.test"
        ).attempt

        case_a = {
            "scenario_key": "case-alpha",
            "name": "Case alpha",
            "instruction": "PROMPT-ALPHA-101",
            "use_case": "support",
        }
        case_b = {
            "scenario_key": "case-beta",
            "name": "Case beta",
            "instruction": "PROMPT-BETA-202",
            "use_case": "support",
        }
        files = {
            "/work/authoring/contract.json": json.dumps(
                {"modality": "text", "one_liner": "Support bot"}
            ).encode("utf-8"),
            "/work/authoring/scenarios.json": json.dumps([case_a]).encode("utf-8"),
        }
        sandbox = _sandbox_with_files(files)

        client = APIClient()
        token = _login_jwt_token(client, user.email)

        # Tick 1: case_a indexes cleanly and becomes visible.
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        detail_t1, raw_t1 = _get_job_detail(client, token, job, workspace)
        assert "PROMPT-ALPHA-101" in raw_t1
        assert [item["scenario_key"] for item in detail_t1["scenarios"]] == [
            "case-alpha"
        ]

        # Tick 2: case_b appears, indexing writes then raises inside atomic block.
        files["/work/authoring/scenarios.json"] = json.dumps([case_a, case_b]).encode(
            "utf-8"
        )

        def _partial_then_fail(target_job, docs, **kwargs):
            index_scenarios(target_job, docs, **kwargs)
            raise DatabaseError("mid-suite failure after partial write")

        with patch(
            "simulate.services.harness_scenarios.index_scenarios",
            side_effect=_partial_then_fail,
        ):
            HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)

        registered_keys = list(
            HostedHarnessScenario.all_objects.filter(job=job).values_list(
                "scenario_key", flat=True
            )
        )
        assert registered_keys == ["case-alpha"]

        detail_t2, raw_t2 = _get_job_detail(client, token, job, workspace)
        scenario_outputs_t2 = [
            item
            for item in detail_t2["stage_outputs"]
            if item.get("kind") == "scenarios"
        ]
        assert len(scenario_outputs_t2) == 1
        assert [doc["scenario_key"] for doc in scenario_outputs_t2[0]["data"]] == [
            "case-alpha"
        ]
        assert "PROMPT-BETA-202" not in raw_t2
        assert "case-beta" not in raw_t2

        # Tick 3: indexing recovers and exposes both durably registered scenarios.
        HostedHarnessGateway._sync_authoring_progress(attempt, sandbox)
        read_at = timezone.now()
        row_b = HostedHarnessScenario.all_objects.get(job=job, scenario_key="case-beta")
        assert row_b.created_at <= read_at

        detail_t3, raw_t3 = _get_job_detail(client, token, job, workspace)
        scenario_outputs_t3 = [
            item
            for item in detail_t3["stage_outputs"]
            if item.get("kind") == "scenarios"
        ]
        assert {doc["scenario_key"] for doc in scenario_outputs_t3[0]["data"]} == {
            "case-alpha",
            "case-beta",
        }
        assert "PROMPT-BETA-202" in raw_t3

    def test_job_detail_http_filters_unregistered_stage_outputs_until_indexed(
        self, organization, workspace, user
    ):
        """Reader defense-in-depth: pre-existing stage_outputs (JSON or row model)
        never expose scenarios lacking durable HostedHarnessScenario rows."""
        job_json = _create_job(
            organization,
            workspace,
            "stage-gate-reader-json",
            scenario_count=2,
        )
        job_rows = _create_job(
            organization,
            workspace,
            "stage-gate-reader-rows",
            scenario_count=2,
        )

        case_a = {
            "scenario_key": "registered-case",
            "name": "Shared Title",
            "instruction": "PROMPT-REGISTERED-301",
        }
        case_b = {
            "scenario_key": "unregistered-case",
            "name": "Shared Title",
            "instruction": "PROMPT-UNREGISTERED-402",
        }

        job_json.stage_outputs = [
            {"kind": "contract", "data": {"modality": "text"}},
            {"kind": "scenarios", "data": [case_a, case_b]},
        ]
        job_json.save(update_fields=["stage_outputs"])

        HostedHarnessStageOutput.no_workspace_objects.create(
            job=job_rows,
            title="Contract",
            summary="contract",
            kind="contract",
            data={"modality": "text"},
        )
        HostedHarnessStageOutput.no_workspace_objects.create(
            job=job_rows,
            title="Scenarios",
            summary="2 pre-authored scenarios",
            kind="scenarios",
            data=[case_a, case_b],
        )

        client = APIClient()
        token = _login_jwt_token(client, user.email)

        for target_job in (job_json, job_rows):
            detail, raw = _get_job_detail(client, token, target_job, workspace)
            kinds = [item.get("kind") for item in detail["stage_outputs"]]
            assert kinds == ["contract"]
            assert "PROMPT-REGISTERED-301" not in raw
            assert "PROMPT-UNREGISTERED-402" not in raw

        # Register only case_a: case_b stays hidden even with the same display name.
        index_scenarios(job_json, [case_a])
        detail_partial, raw_partial = _get_job_detail(
            client, token, job_json, workspace
        )
        scenario_outputs = [
            item
            for item in detail_partial["stage_outputs"]
            if item.get("kind") == "scenarios"
        ]
        assert len(scenario_outputs) == 1
        assert [doc["scenario_key"] for doc in scenario_outputs[0]["data"]] == [
            "registered-case"
        ]
        assert "PROMPT-REGISTERED-301" in raw_partial
        assert "PROMPT-UNREGISTERED-402" not in raw_partial

        # Registering case_b makes both visible with durable created_at <= read_at.
        index_scenarios(job_json, [case_a, case_b])
        read_at = timezone.now()
        row_b = HostedHarnessScenario.all_objects.get(
            job=job_json, scenario_key="unregistered-case"
        )
        assert row_b.created_at <= read_at

        detail_full, raw_full = _get_job_detail(client, token, job_json, workspace)
        scenario_outputs_full = [
            item
            for item in detail_full["stage_outputs"]
            if item.get("kind") == "scenarios"
        ]
        assert {doc["scenario_key"] for doc in scenario_outputs_full[0]["data"]} == {
            "registered-case",
            "unregistered-case",
        }
        assert "PROMPT-UNREGISTERED-402" in raw_full

    def test_run_job_detail_keeps_scenarios_registered_on_parent_environment(
        self, organization, workspace, user
    ):
        """A run job linked to an environment still serves scenarios registered on its
        parent environment (including soft-deleted rows), while filtering unregistered
        ones."""
        env_job = _create_job(
            organization,
            workspace,
            "stage-gate-parent-env",
            scenario_count=2,
        )
        case_live = {
            "scenario_key": "env-live-case",
            "name": "Live case",
            "instruction": "PROMPT-ENV-LIVE",
        }
        case_pruned = {
            "scenario_key": "env-pruned-case",
            "name": "Pruned case",
            "instruction": "PROMPT-ENV-PRUNED",
        }
        case_unregistered = {
            "scenario_key": "env-ghost-case",
            "name": "Ghost case",
            "instruction": "PROMPT-ENV-GHOST",
        }
        index_scenarios(env_job, [case_live, case_pruned])
        HostedHarnessScenario.no_workspace_objects.filter(
            job=env_job, scenario_key="env-pruned-case"
        ).update(deleted=True, deleted_at=timezone.now())

        run_job = _create_job(
            organization,
            workspace,
            "stage-gate-child-run",
            scenario_count=2,
        )
        run_job.environment = env_job
        run_job.stage_outputs = [
            {
                "kind": "scenarios",
                "data": [case_live, case_pruned, case_unregistered],
            }
        ]
        run_job.save(update_fields=["environment", "stage_outputs"])

        client = APIClient()
        token = _login_jwt_token(client, user.email)
        detail, raw = _get_job_detail(client, token, run_job, workspace)
        scenario_outputs = [
            item for item in detail["stage_outputs"] if item.get("kind") == "scenarios"
        ]
        assert len(scenario_outputs) == 1
        assert [doc["scenario_key"] for doc in scenario_outputs[0]["data"]] == [
            "env-live-case",
            "env-pruned-case",
        ]
        assert "PROMPT-ENV-LIVE" in raw
        assert "PROMPT-ENV-PRUNED" in raw
        assert "PROMPT-ENV-GHOST" not in raw

    def test_bundle_stage_outputs_require_durable_scenario_registration(
        self, organization, workspace, user, tmp_path, settings
    ):
        """_persist_bundle_stage_outputs persists scenario rows only once indexing
        succeeds."""
        settings.ALK_HOSTED_BUNDLE_DIR = str(tmp_path)
        job = _create_job(
            organization,
            workspace,
            "stage-gate-bundle-outputs",
            scenario_count=1,
        )

        bundle_root = tmp_path / "future-agi__reference-agent"
        scenario_dir = bundle_root / "scenarios" / "bundle-case-1"
        scenario_dir.mkdir(parents=True)
        (bundle_root / "contract.json").write_text(
            json.dumps({"one_liner": "Bundle agent"}), encoding="utf-8"
        )
        (scenario_dir / "scenario.json").write_text(
            json.dumps(
                {
                    "scenario_key": "bundle-case-1",
                    "name": "Bundle case one",
                    "instruction": "SECRET-BUNDLE-PROMPT-501",
                }
            ),
            encoding="utf-8",
        )
        manifest = {"name": "bundle-agent", "processes": []}

        client = APIClient()
        token = _login_jwt_token(client, user.email)

        with patch(
            "simulate.services.harness_scenarios.index_scenarios",
            side_effect=DatabaseError("bundle index unavailable"),
        ):
            _persist_bundle_stage_outputs(job, manifest)

        assert not HostedHarnessScenario.all_objects.filter(job=job).exists()
        assert not HostedHarnessStageOutput.no_workspace_objects.filter(
            job=job, kind="scenarios"
        ).exists()
        detail_before, raw_before = _get_job_detail(client, token, job, workspace)
        assert "scenarios" not in [
            item.get("kind") for item in detail_before["stage_outputs"]
        ]
        assert "SECRET-BUNDLE-PROMPT-501" not in raw_before

        # Recovery persists both HostedHarnessScenario and HostedHarnessStageOutput.
        _persist_bundle_stage_outputs(job, manifest)
        assert HostedHarnessScenario.all_objects.filter(
            job=job, scenario_key="bundle-case-1"
        ).exists()
        assert HostedHarnessStageOutput.no_workspace_objects.filter(
            job=job, kind="scenarios"
        ).exists()
        detail_after, raw_after = _get_job_detail(client, token, job, workspace)
        scenario_outputs = [
            item
            for item in detail_after["stage_outputs"]
            if item.get("kind") == "scenarios"
        ]
        assert len(scenario_outputs) == 1
        assert [doc["scenario_key"] for doc in scenario_outputs[0]["data"]] == [
            "bundle-case-1"
        ]
        assert "SECRET-BUNDLE-PROMPT-501" in raw_after

    def test_persist_bundle_stage_outputs_overwrites_draft_rows_without_duplicating(
        self, organization, workspace, tmp_path, settings
    ):
        """Verified bundle stage outputs replace earlier draft rows in place."""
        settings.ALK_HOSTED_BUNDLE_DIR = str(tmp_path)
        job = _create_job(
            organization,
            workspace,
            "stage-gate-bundle-overwrite",
            scenario_count=1,
        )
        HostedHarnessStageOutput.no_workspace_objects.bulk_create(
            [
                HostedHarnessStageOutput(
                    job=job,
                    title="Environment",
                    summary="draft",
                    kind="environment",
                    data={
                        "runtime": {"kind": "compose"},
                        "services": [],
                        "readiness": [],
                        "configuration_names": [],
                        "capabilities": {},
                    },
                ),
                HostedHarnessStageOutput(
                    job=job,
                    title="Contract",
                    summary="draft contract",
                    kind="contract",
                    data={"one_liner": "draft contract"},
                ),
                HostedHarnessStageOutput(
                    job=job,
                    title="Scenarios",
                    summary="0 draft scenarios",
                    kind="scenarios",
                    data=[],
                ),
                HostedHarnessStageOutput(
                    job=job,
                    title="Sub-goal catalogue",
                    summary="0 draft sub-goals",
                    kind="sub_goals",
                    data={"sub_goals": []},
                ),
                HostedHarnessStageOutput(
                    job=job,
                    title="Actors",
                    summary="0 draft actors",
                    kind="call_actors",
                    data={"call_actors": []},
                ),
            ]
        )

        bundle_root = tmp_path / "future-agi__reference-agent"
        scenario_dir = bundle_root / "scenarios" / "verified-case-1"
        scenario_dir.mkdir(parents=True)
        (bundle_root / "contract.json").write_text(
            json.dumps({"one_liner": "Verified agent contract"}), encoding="utf-8"
        )
        (bundle_root / "sub_goals.json").write_text(
            json.dumps(
                {
                    "sub_goals": [
                        {
                            "name": "identity_verified",
                            "what": "Verified caller identity",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        (bundle_root / "actors.json").write_text(
            json.dumps(
                {
                    "actors": [
                        {
                            "id": "caller-1",
                            "name": "Maya",
                            "permitted_actions": ["account.lookup"],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        (scenario_dir / "scenario.json").write_text(
            json.dumps(
                {
                    "scenario_key": "verified-case-1",
                    "name": "Verified case one",
                    "instruction": "Handle verified flow",
                }
            ),
            encoding="utf-8",
        )
        manifest = {
            "name": "verified-bundle",
            "runtime": {"kind": "process", "control_service": "agent"},
            "processes": [{"name": "world-db"}, {"name": "agent"}],
            "readiness": [{"name": "world_db"}],
            "capabilities": {
                "livekit": {
                    "configuration_name": "LIVEKIT_URL",
                    "protocol": "wss",
                }
            },
        }

        _persist_bundle_stage_outputs(job, manifest)
        _persist_bundle_stage_outputs(job, manifest)

        env_rows = list(
            HostedHarnessStageOutput.no_workspace_objects.filter(
                job=job, kind="environment"
            )
        )
        assert len(env_rows) == 1
        assert env_rows[0].data["runtime"] == {
            "kind": "process",
            "control_service": "agent",
        }
        assert env_rows[0].data["services"] == ["world-db", "agent"]
        assert env_rows[0].data["readiness"] == [{"name": "world_db"}]
        assert env_rows[0].data["configuration_names"] == ["LIVEKIT_URL"]

        contract_rows = list(
            HostedHarnessStageOutput.no_workspace_objects.filter(
                job=job, kind="contract"
            )
        )
        assert len(contract_rows) == 1
        assert contract_rows[0].data == {"one_liner": "Verified agent contract"}

        scenario_rows = list(
            HostedHarnessStageOutput.no_workspace_objects.filter(
                job=job, kind="scenarios"
            )
        )
        assert len(scenario_rows) == 1
        assert [doc["scenario_key"] for doc in scenario_rows[0].data] == [
            "verified-case-1"
        ]

        sub_goal_rows = list(
            HostedHarnessStageOutput.no_workspace_objects.filter(
                job=job, kind="sub_goals"
            )
        )
        assert len(sub_goal_rows) == 1
        assert sub_goal_rows[0].summary == "1 sub-goals"
        assert sub_goal_rows[0].data["sub_goals"][0]["name"] == "identity_verified"

        actor_rows = list(
            HostedHarnessStageOutput.no_workspace_objects.filter(
                job=job, kind="call_actors"
            )
        )
        assert len(actor_rows) == 1
        assert actor_rows[0].summary == "1 actor"
        assert actor_rows[0].data["call_actors"][0]["id"] == "caller-1"

    def test_store_authoring_archive_gates_scenario_stage_outputs_on_indexing(
        self, organization, workspace, user
    ):
        """store_authoring_archive(advance_lifecycle=True) omits scenario stage outputs
        when indexing fails and publishes them once indexing succeeds."""
        job = _create_job(
            organization,
            workspace,
            "stage-gate-archive-store",
            scenario_count=1,
        )
        archive = _archive_bytes(
            {
                "contract.json": {"modality": "text", "one_liner": "Archive agent"},
                "environment.json": {"services": ["api"]},
                "scenarios.json": [
                    {
                        "scenario_key": "archive-case-1",
                        "name": "Archive case one",
                        "instruction": "SECRET-ARCHIVE-PROMPT-601",
                    }
                ],
            }
        )

        client = APIClient()
        token = _login_jwt_token(client, user.email)
        storage = MagicMock()

        with (
            patch(
                "simulate.services.hosted_harness_gateway.get_storage_client",
                return_value=storage,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.ensure_bucket",
                return_value=None,
            ),
            patch(
                "simulate.services.harness_scenarios.index_scenarios",
                side_effect=DatabaseError("archive index outage"),
            ),
        ):
            store_authoring_archive(job, archive, advance_lifecycle=True)

        assert not HostedHarnessScenario.all_objects.filter(job=job).exists()
        detail_before, raw_before = _get_job_detail(client, token, job, workspace)
        before_kinds = [item.get("kind") for item in detail_before["stage_outputs"]]
        assert "contract" in before_kinds
        assert "environment" in before_kinds
        assert "scenarios" not in before_kinds
        assert "SECRET-ARCHIVE-PROMPT-601" not in raw_before

        with (
            patch(
                "simulate.services.hosted_harness_gateway.get_storage_client",
                return_value=storage,
            ),
            patch(
                "simulate.services.hosted_harness_gateway.ensure_bucket",
                return_value=None,
            ),
        ):
            store_authoring_archive(job, archive, advance_lifecycle=True)

        assert HostedHarnessScenario.all_objects.filter(
            job=job, scenario_key="archive-case-1"
        ).exists()
        detail_after, raw_after = _get_job_detail(client, token, job, workspace)
        scenario_outputs = [
            item
            for item in detail_after["stage_outputs"]
            if item.get("kind") == "scenarios"
        ]
        assert len(scenario_outputs) == 1
        assert [doc["scenario_key"] for doc in scenario_outputs[0]["data"]] == [
            "archive-case-1"
        ]
        assert "SECRET-ARCHIVE-PROMPT-601" in raw_after
