"""Tests for ALK simulate ingestion Idempotency-Key and concurrent usage admission."""

from __future__ import annotations

import threading
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connections, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization, User, Workspace
from simulate.models import (
    HostedHarnessJob,
    HostedHarnessScenario,
    RunTest,
    TestExecution,
)
from simulate.services.alk_simulate_ingestion import (
    ALKSimulateIdempotencyConflictError,
    create_alk_sim_test_execution,
    provision_alk_sim_run_test,
)
from simulate.services.harness_usage import admit_harness_call_run
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_selected_harness_run,
)


def _make_org(prefix: str) -> tuple[Organization, Workspace, User]:
    uid = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"{prefix}-org-{uid}")
    user = User.objects.create(
        email=f"{prefix}-{uid}@example.com",
        organization=org,
    )
    ws = Workspace.objects.create(
        name=f"{prefix}-ws-{uid}", organization=org, created_by=user
    )
    return org, ws, user


@pytest.mark.django_db
class TestALKSimulateIdempotencyKey:
    def test_provision_same_key_and_payload_replays_without_duplicate(self):
        org, ws, _ = _make_org("idemp-prov")
        personas = [{"name": "Caller A", "prompt": "Ask about order status"}]

        rt1, sc1, ad1 = provision_alk_sim_run_test(
            org,
            workspace=ws,
            name="Retry Suite",
            personas=personas,
            idempotency_key="prov-key-1",
        )
        rt2, sc2, ad2 = provision_alk_sim_run_test(
            org,
            workspace=ws,
            name="Retry Suite",
            personas=personas,
            idempotency_key="prov-key-1",
        )

        assert rt1.id == rt2.id
        assert ad1.id == ad2.id
        assert [s.id for s in sc1] == [s.id for s in sc2]
        assert RunTest._base_manager.filter(organization=org).count() == 1

    def test_provision_same_key_with_different_payload_conflicts(self):
        org, ws, _ = _make_org("idemp-prov-conflict")
        provision_alk_sim_run_test(
            org,
            workspace=ws,
            name="Suite One",
            personas=[{"name": "Caller A", "prompt": "Hello"}],
            idempotency_key="prov-key-conflict",
        )

        with pytest.raises(ALKSimulateIdempotencyConflictError):
            provision_alk_sim_run_test(
                org,
                workspace=ws,
                name="Suite Two",
                personas=[{"name": "Caller A", "prompt": "Hello"}],
                idempotency_key="prov-key-conflict",
            )
        assert RunTest._base_manager.filter(organization=org).count() == 1

    def test_provision_key_is_scoped_per_organization(self):
        org_a, ws_a, _ = _make_org("idemp-org-a")
        org_b, ws_b, _ = _make_org("idemp-org-b")
        personas = [{"name": "Caller", "prompt": "Hi"}]

        rt_a, _, _ = provision_alk_sim_run_test(
            org_a,
            workspace=ws_a,
            name="Shared Key Suite",
            personas=personas,
            idempotency_key="shared-key",
        )
        rt_b, _, _ = provision_alk_sim_run_test(
            org_b,
            workspace=ws_b,
            name="Shared Key Suite",
            personas=personas,
            idempotency_key="shared-key",
        )

        assert rt_a.id != rt_b.id

    def test_start_execution_same_key_replays_and_conflict_raises(self):
        org, ws, _ = _make_org("idemp-start")
        rt1, sc1, _ = provision_alk_sim_run_test(
            org,
            workspace=ws,
            name="Start Suite 1",
            personas=[{"name": "Caller 1", "prompt": "Hi"}],
        )
        rt2, _, _ = provision_alk_sim_run_test(
            org,
            workspace=ws,
            name="Start Suite 2",
            personas=[{"name": "Caller 2", "prompt": "Hello"}],
        )

        te1 = create_alk_sim_test_execution(
            rt1,
            scenario_ids=[str(sc1[0].id)],
            idempotency_key="start-key-1",
        )
        te2 = create_alk_sim_test_execution(
            rt1,
            scenario_ids=[str(sc1[0].id)],
            idempotency_key="start-key-1",
        )

        assert te1.id == te2.id
        assert TestExecution._base_manager.filter(run_test=rt1).count() == 1

        # Different run_test_id with same key in same org conflicts.
        with pytest.raises(ALKSimulateIdempotencyConflictError):
            create_alk_sim_test_execution(rt2, idempotency_key="start-key-1")

    def test_http_endpoints_replay_200_and_return_409_on_conflict(self):
        org, ws, user = _make_org("idemp-http")
        ws.is_default = True
        ws.save(update_fields=["is_default"])
        client = APIClient()
        client.force_authenticate(user=user)

        body = {
            "name": "HTTP Provision Suite",
            "personas": [{"name": "Caller", "prompt": "Check order"}],
        }
        with (
            patch(
                "simulate.views.alk_simulate_ingestion.ALKSimulateIngestionViewSet._resolve_organization",
                return_value=org,
            ),
            patch(
                "simulate.views.alk_simulate_ingestion.run_test_workspace_filter",
                return_value=Q(),
            ),
        ):
            r1 = client.post(
                "/simulate/api/alk-simulate/run-tests/provision/",
                data=body,
                format="json",
                HTTP_IDEMPOTENCY_KEY="http-prov-1",
                HTTP_X_WORKSPACE_ID=str(ws.id),
            )
            r2 = client.post(
                "/simulate/api/alk-simulate/run-tests/provision/",
                data=body,
                format="json",
                HTTP_IDEMPOTENCY_KEY="http-prov-1",
                HTTP_X_WORKSPACE_ID=str(ws.id),
            )
            r_conflict = client.post(
                "/simulate/api/alk-simulate/run-tests/provision/",
                data={**body, "name": "Different Name"},
                format="json",
                HTTP_IDEMPOTENCY_KEY="http-prov-1",
                HTTP_X_WORKSPACE_ID=str(ws.id),
            )

            assert r1.status_code == 200, r1.content
            assert r2.status_code == 200, r2.content
            assert (
                r1.json()["result"]["run_test_id"] == r2.json()["result"]["run_test_id"]
            )
            assert r_conflict.status_code == 409, r_conflict.content

            run_test_id = r1.json()["result"]["run_test_id"]
            start_url = (
                f"/simulate/api/alk-simulate/run-tests/{run_test_id}/test-executions/"
            )
            s1 = client.post(
                start_url,
                data={},
                format="json",
                HTTP_IDEMPOTENCY_KEY="http-start-1",
                HTTP_X_WORKSPACE_ID=str(ws.id),
            )
            s2 = client.post(
                start_url,
                data={},
                format="json",
                HTTP_IDEMPOTENCY_KEY="http-start-1",
                HTTP_X_WORKSPACE_ID=str(ws.id),
            )
            s_conflict = client.post(
                start_url,
                data={"harness_job_id": str(uuid.uuid4())},
                format="json",
                HTTP_IDEMPOTENCY_KEY="http-start-1",
                HTTP_X_WORKSPACE_ID=str(ws.id),
            )

            assert s1.status_code == 200, s1.content
            assert s2.status_code == 200, s2.content
            assert (
                s1.json()["result"]["test_execution_id"]
                == s2.json()["result"]["test_execution_id"]
            )
            assert s_conflict.status_code == 409, s_conflict.content


@pytest.mark.django_db(transaction=True)
class TestConcurrentUsageAdmission:
    def _make_ready_environment(self):
        org, ws, _ = _make_org("usage-conc")
        run_test, scenarios, _ = provision_alk_sim_run_test(
            org,
            workspace=ws,
            name="Env RunTest",
            personas=[{"name": "Caller 1", "prompt": "Check order"}],
        )
        env = HostedHarnessJob.no_workspace_objects.create(
            run_id=uuid.uuid4(),
            seed=1,
            scenario_count=1,
            max_artifact_bytes=1024 * 1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            organization=org,
            workspace=ws,
            run_test=run_test,
            state=HostedHarnessJob.State.COMPLETED,
            idempotency_key=f"env-{uuid.uuid4().hex}",
            payload={
                "agent": {"connector": "http"},
                "runtime": {"max_duration_seconds": 300, "parallelism": 1},
                "artifacts": {"level": "minimal", "max_artifact_bytes": 1024 * 1024},
                "metadata": {
                    "modality": "text",
                    "authoring_object_key": "s3://bucket/snap.tar.gz",
                },
            },
        )
        HostedHarnessScenario.no_workspace_objects.create(
            job=env,
            scenario=scenarios[0],
            scenario_key="sc-1",
            name="Scenario 1",
        )
        return org, ws, env

    def test_concurrent_starts_beyond_limit_are_refused(self):
        """With a hard limit of 1 call remaining, two simultaneous run starts
        serialize on the per-org advisory lock: exactly 1 succeeds and 1 is refused."""
        org, ws, env = self._make_ready_environment()

        def fake_check_action(org_id: str, action: str, *, amount: float = 0) -> dict:
            needed = amount if amount else 1.0
            if needed <= 1.0:
                return {"allowed": True, "dimension": "text_sim_tokens"}
            return {
                "allowed": False,
                "error_code": "FREE_TIER_LIMIT",
                "reason": "usage limit reached",
                "dimension": "text_sim_tokens",
            }

        barrier = threading.Barrier(2)
        results: list[tuple[str, object]] = []
        results_lock = threading.Lock()

        def worker(idx: int) -> None:
            try:
                barrier.wait(timeout=10)
                child, created = create_selected_harness_run(
                    env,
                    scenario_keys=["sc-1"],
                    trials=1,
                    idempotency_key=f"conc-start-{idx}",
                )
                with results_lock:
                    results.append(("ok", (child.id, created)))
            except HostedHarnessError as exc:
                with results_lock:
                    results.append(("err", (exc.code, exc.status_code)))
            finally:
                connections.close_all()

        with (
            patch(
                "simulate.services.harness_usage.is_oss",
                return_value=False,
            ),
            patch(
                "simulate.services.harness_usage._per_call_amount",
                return_value=1.0,
            ),
            patch(
                "simulate.services.harness_usage.check_harness_action",
                side_effect=fake_check_action,
            ),
        ):
            t1 = threading.Thread(target=worker, args=(1,))
            t2 = threading.Thread(target=worker, args=(2,))
            t1.start()
            t2.start()
            t1.join(timeout=20)
            t2.join(timeout=20)

        assert len(results) == 2
        oks = [r for r in results if r[0] == "ok"]
        errs = [r for r in results if r[0] == "err"]
        assert len(oks) == 1, f"Expected 1 admitted start, got {results}"
        assert len(errs) == 1, f"Expected 1 refused start, got {results}"
        assert errs[0][1] == ("usage_limit", 402)

    def test_in_flight_run_blocks_second_admission_until_terminal(self):
        org, ws, env = self._make_ready_environment()

        def fake_check_action(org_id: str, action: str, *, amount: float = 0) -> dict:
            needed = amount if amount else 1.0
            if needed <= 1.0:
                return {"allowed": True, "dimension": "text_sim_tokens"}
            return {
                "allowed": False,
                "error_code": "FREE_TIER_LIMIT",
                "reason": "usage limit reached",
                "dimension": "text_sim_tokens",
            }

        active_job = HostedHarnessJob.no_workspace_objects.create(
            run_id=uuid.uuid4(),
            seed=1,
            scenario_count=1,
            max_artifact_bytes=1024 * 1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            organization=org,
            workspace=ws,
            environment=env,
            run_test=env.run_test,
            state=HostedHarnessJob.State.RUNNING,
            idempotency_key=f"active-{uuid.uuid4().hex}",
            payload={"agent": {"connector": "http"}, "metadata": {"modality": "text"}},
        )

        with (
            patch("simulate.services.harness_usage.is_oss", return_value=False),
            patch("simulate.services.harness_usage._per_call_amount", return_value=1.0),
            patch(
                "simulate.services.harness_usage.check_harness_action",
                side_effect=fake_check_action,
            ),
        ):
            with pytest.raises(HostedHarnessError) as exc_info:
                with transaction.atomic():
                    admit_harness_call_run(env, as_harness_error=True)
            assert exc_info.value.code == "usage_limit"
            assert exc_info.value.status_code == 402

            # Once the in-flight job settles, admission succeeds again.
            HostedHarnessJob.no_workspace_objects.filter(id=active_job.id).update(
                state=HostedHarnessJob.State.COMPLETED
            )
            with transaction.atomic():
                admit_harness_call_run(env, as_harness_error=True)

    def test_voice_child_run_counts_against_voice_rail_not_text_rail(self):
        """A child voice run has empty stage_outputs; its modality comes from its
        environment so concurrent voice starts reserve on voice_call (not text_call)."""
        org, ws, env = self._make_ready_environment()
        HostedHarnessJob.no_workspace_objects.filter(id=env.id).update(
            stage_outputs=[{"kind": "contract", "data": {"modality": "voice"}}]
        )
        env.refresh_from_db()

        # Active child run has empty stage_outputs (as created by create_selected_harness_run).
        HostedHarnessJob.no_workspace_objects.create(
            run_id=uuid.uuid4(),
            seed=1,
            scenario_count=1,
            max_artifact_bytes=1024 * 1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            organization=org,
            workspace=ws,
            environment=env,
            run_test=env.run_test,
            state=HostedHarnessJob.State.RUNNING,
            idempotency_key=f"voice-active-{uuid.uuid4().hex}",
            stage_outputs=[],
            payload={"agent": {"connector": "http"}, "metadata": {"modality": "voice"}},
        )

        seen_calls: list[tuple[str, float]] = []

        def fake_check_action(org_id: str, action: str, *, amount: float = 0) -> dict:
            needed = amount if amount else 1.0
            seen_calls.append((action, needed))
            if needed <= 1.0:
                return {"allowed": True, "dimension": "voice_sim_minutes"}
            return {
                "allowed": False,
                "error_code": "FREE_TIER_LIMIT",
                "reason": "voice usage limit reached",
                "dimension": "voice_sim_minutes",
            }

        with (
            patch("simulate.services.harness_usage.is_oss", return_value=False),
            patch("simulate.services.harness_usage._per_call_amount", return_value=1.0),
            patch(
                "simulate.services.harness_usage.check_harness_action",
                side_effect=fake_check_action,
            ),
        ):
            with pytest.raises(HostedHarnessError) as exc_info:
                with transaction.atomic():
                    admit_harness_call_run(env, as_harness_error=True)
            assert exc_info.value.code == "usage_limit"
            assert exc_info.value.status_code == 402
            assert seen_calls == [("voice_call", 2.0)]
