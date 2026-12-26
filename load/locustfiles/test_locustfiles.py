"""Deterministic unit tests for load/locustfiles/."""

from __future__ import annotations

import ast
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from contextlib import contextmanager
from typing import Any, Self
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SCALE_CHECK_DIR = REPO_ROOT / "load" / "scale_check"
for p in (str(REPO_ROOT), str(SCALE_CHECK_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import scale_inputs

from load.locustfiles import (
    common,
    j1_sandbox_queuing,
    j2_epoch_fanout,
    j3_scenario_generation,
    j4_debug_and_error_feed,
    j5_auth_list_polling,
    j6_gateway_and_tracer,
    j7_rl_trainer_sessions,
    smoke,
)


class _FakeResponse:
    def __init__(
        self,
        status_code: int,
        body: bytes | str | dict[str, Any] = b"{}",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        if isinstance(body, dict):
            self.content = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            self.content = body.encode("utf-8")
        else:
            self.content = body
        self.headers = headers or {}
        self.marked_success = False
        self.failure_msg: str | None = None

    def success(self) -> None:
        self.marked_success = True

    def failure(self, msg: str) -> None:
        self.failure_msg = msg


class _FakeClient:
    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    @contextmanager
    def request(
        self,
        method: str,
        url: str,
        *,
        name: str | None = None,
        headers: Any = None,
        json: Any = None,
        catch_response: bool = False,
        allow_redirects: bool = True,
    ):
        kwargs: dict[str, Any] = {
            "name": name,
            "headers": headers,
            "catch_response": catch_response,
            "allow_redirects": allow_redirects,
        }
        if json is not None:
            kwargs["json"] = json
        self.calls.append({"method": method, "url": url, **kwargs})
        resp = self.handler(method, url, kwargs)
        if isinstance(resp, BaseException):
            raise resp
        yield resp


def _sample_org(idx: int = 0, role: str = "standard") -> dict[str, Any]:
    return {
        "organization_id": f"00000000-0000-4000-8000-{idx:012d}",
        "workspace_id": f"10000000-0000-4000-8000-{idx:012d}",
        "project_id": f"20000000-0000-4000-8000-{idx:012d}",
        "project_name": f"scale-proj-{idx}",
        "user_email": f"org-{idx}@scale.futureagi.invalid",
        "access_token": f"access-demo-{idx}",
        "refresh_token": f"refresh-demo-{idx}",
        "api_key": f"ak-demo-{idx}",
        "secret_key": f"sk-demo-{idx}",
        "gateway_api_key": f"gw-demo-{idx}",
        "harness_source_id": f"30000000-0000-4000-8000-{idx:012d}",
        "agent_definition_id": f"40000000-0000-4000-8000-{idx:012d}",
        "scenario_dataset_id": f"50000000-0000-4000-8000-{idx:012d}",
        "scenario_id": f"60000000-0000-4000-8000-{idx:012d}",
        "run_test_id": f"70000000-0000-4000-8000-{idx:012d}",
        "debug_test_execution_id": f"80000000-0000-4000-8000-{idx:012d}",
        "rl_env_name": "scale_rl_env@scale_v1",
        "rl_task_handle": "scale-train-1",
        "role": role,
    }


class TestZeroDjangoImports(unittest.TestCase):
    FORBIDDEN_TOP_MODULES = frozenset(
        {
            "django",
            "futureagi",
            "rest_framework",
            "simulate",
            "tracer",
            "model_hub",
            "accounts",
            "agentcc",
            "ee",
            "tfc",
        }
    )

    def test_locustfiles_have_zero_django_or_product_imports(self) -> None:
        locust_dir = REPO_ROOT / "load" / "locustfiles"
        py_files = sorted(
            p for p in locust_dir.glob("*.py") if not p.name.startswith("test_")
        )
        self.assertGreaterEqual(len(py_files), 9)
        for path in py_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertNotIn(
                            top,
                            self.FORBIDDEN_TOP_MODULES,
                            f"{path.name} imports forbidden module {alias.name!r}",
                        )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".", 1)[0]
                    self.assertNotIn(
                        top,
                        self.FORBIDDEN_TOP_MODULES,
                        f"{path.name} imports from forbidden module {node.module!r}",
                    )

    def test_smoke_does_not_import_j1_sandbox_queuing(self) -> None:
        smoke_path = REPO_ROOT / "load" / "locustfiles" / "smoke.py"
        tree = ast.parse(
            smoke_path.read_text(encoding="utf-8"), filename=str(smoke_path)
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn("j1_sandbox_queuing", alias.name)
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn("j1_sandbox_queuing", node.module or "")
                for alias in node.names:
                    self.assertNotEqual(alias.name, "j1_sandbox_queuing")

    def test_scale_user_base_sets_fasthttp_timeouts(self) -> None:
        self.assertEqual(common.ScaleUserBase.connection_timeout, 10.0)
        self.assertEqual(common.ScaleUserBase.network_timeout, 60.0)


class TestTargetSafetyGuard(unittest.TestCase):
    def test_allows_local_private_and_compose_hosts(self) -> None:
        allowed = [
            "http://localhost:8000",
            "http://127.0.0.1:8100",
            "http://[::1]:8000",
            "http://10.0.0.5:8080",
            "http://172.16.0.12:8080",
            "http://192.168.1.42:8080",
            "http://backend:8000",
            "http://agentcc-gateway:8080",
            "http://fi-collector:4318",
            "https://mock-daytona:8443",
            "https://platform.e2e.invalid",
            "http://app.scale.local:3000",
            "http://svc.cluster.internal:8080",
        ]
        for url in allowed:
            self.assertTrue(common.validate_target_url(url), url)

    def test_blocks_public_dev_prod_metadata_and_bad_schemes(self) -> None:
        cred_url = "http://" + "u" + ":" + "pw" + "@localhost:8000"
        blocked = [
            "https://app.futureagi.com",
            "https://dev.futureagi.com",
            "https://api.futureagi.com",
            "https://staging.futureagi.com",
            "https://api.openai.com/v1",
            "http://1.1.1.1",
            "http://8.8.8.8:80",
            "http://169.254.169.254/latest/meta-data",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://foo.google.internal:8000",
            "http://metadata/latest/meta-data",
            "http://instance-data/latest/meta-data",
            "http://[fd00:ec2::254]/latest/meta-data",
            "http://[fd00:ec2::254%25eth0]/latest/meta-data",
            "http://[fd00:ec2::254%eth0]/latest/meta-data",
            "http://[fd12:3456::1%25eth0]/",
            "http://[fe80::1]:8000",
            "http://[::ffff:169.254.169.254]/latest/meta-data",
            "http://2852039166/latest/meta-data",
            "http://0xa9fea9fe/latest/meta-data",
            "http://025177524776/latest/meta-data",
            "http://localhost:abc/",
            "http://0.0.0.0:8000",
            "http://dev:8000",
            "http://prod:8000",
            "http://staging:8000",
            "http://example.com",
            "ftp://localhost:21",
            cred_url,
            "",
        ]
        for url in blocked:
            with self.assertRaises(common.UnsafeTargetError, msg=url):
                common.validate_target_url(url)


class TestPhaseSchedules(unittest.TestCase):
    def test_exact_per_journey_user_counts_and_orgs(self) -> None:
        expected = {
            "j1": (25, (5, 15, 30), 30, 50),
            "j2": (20, (5, 10, 20), 20, 30),
            "j3": (25, (5, 15, 25), 25, 40),
            "j4": (11, (20, 30, 40), 40, 60),
            "j5": (50, (25, 75, 150), 150, 250),
            "j6": (30, (20, 50, 100), 100, 150),
            "j7": (25, (5, 15, 30), 30, 50),
            "smoke": (10, (25,), 25, 0),
        }
        for journey, (orgs, ramp, hold, burst) in expected.items():
            spec = common.JOURNEY_SPECS[journey]
            self.assertEqual(spec.orgs, orgs, journey)
            self.assertEqual(spec.ramp_steps, ramp, journey)
            self.assertEqual(spec.hold_users, hold, journey)
            self.assertEqual(spec.burst_users, burst, journey)

    def test_phase_transitions_and_j4_quiet_window(self) -> None:
        sched = common.PhaseSchedule(common.JOURNEY_SPECS["j4"])
        self.assertEqual(sched.phase_at(0), "warmup")
        self.assertEqual(sched.phase_at(59.9), "warmup")
        self.assertFalse(sched.in_quiet_window(30))
        self.assertEqual(sched.phase_at(60), "ramp")
        self.assertTrue(sched.in_quiet_window(60))
        self.assertEqual(sched.users_at(65)[0], 20)
        self.assertFalse(sched.in_quiet_window(120))
        self.assertEqual(sched.users_at(125)[0], 30)
        self.assertEqual(sched.users_at(185)[0], 40)
        self.assertEqual(sched.phase_at(240), "hold")
        self.assertEqual(sched.users_at(300)[0], 40)
        self.assertEqual(sched.phase_at(360), "burst")
        self.assertEqual(sched.users_at(370)[0], 60)
        self.assertIsNone(sched.phase_at(390))
        self.assertIsNone(sched.users_at(390))

    def test_smoke_schedule_has_no_burst_and_3min_duration(self) -> None:
        sched = common.PhaseSchedule(common.JOURNEY_SPECS["smoke"])
        self.assertEqual(sched.total_seconds, 180)
        self.assertEqual(sched.phase_at(0), "warmup")
        self.assertEqual(sched.phase_at(30), "ramp")
        self.assertEqual(sched.phase_at(60), "hold")
        self.assertIsNone(sched.phase_at(180))

    def test_env_overrides_schedule_durations(self) -> None:
        env = {
            "SCALE_WARMUP_SECONDS": "1",
            "SCALE_RAMP_STEP_SECONDS": "2",
            "SCALE_HOLD_SECONDS": "5",
            "SCALE_BURST_SECONDS": "3",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            sched = common.PhaseSchedule.from_env("j1")
        self.assertEqual(sched.warmup_seconds, 1)
        self.assertEqual(sched.ramp_total_seconds, 6)
        self.assertEqual(sched.hold_seconds, 5)
        self.assertEqual(sched.burst_seconds, 3)


class TestClassificationAndMetrics(unittest.TestCase):
    def test_classify_failure_all_five_buckets(self) -> None:
        self.assertIsNone(common.classify_failure(200, b"{}"))
        self.assertIsNone(common.classify_failure(202, b"{}"))
        self.assertEqual(
            common.classify_failure(
                429, json.dumps({"error": {"code": "mock_injected_429"}})
            ),
            "injected",
        )
        self.assertEqual(
            common.classify_failure(
                500, json.dumps({"error": {"code": "mock_injected_500"}})
            ),
            "injected",
        )
        self.assertEqual(common.classify_failure(429, b"{}"), "unexpected_429")
        self.assertEqual(common.classify_failure(502, b"{}"), "unexpected_5xx")
        self.assertEqual(
            common.classify_failure(503, b"{}", {"X-Backend-State": "starting"}),
            "intentional_backpressure",
        )
        self.assertEqual(
            common.classify_failure(429, b"{}", intentional_backpressure=True),
            "intentional_backpressure",
        )
        self.assertEqual(common.classify_failure(400, b"{}"), "other")
        self.assertEqual(common.classify_failure(302, b""), "other")
        self.assertEqual(common.classify_failure(301, b""), "other")
        self.assertEqual(
            common.classify_failure(None, b"", exception=TimeoutError("boom")),
            "other",
        )

    def test_gateway_and_relay_overhead_math(self) -> None:
        self.assertEqual(
            common.compute_gateway_overhead_ms(
                1420.5, {"X-Agentcc-Provider-Latency-Ms": "1350.0"}
            ),
            70.5,
        )
        self.assertEqual(
            common.compute_gateway_overhead_ms(
                100.0, {"x-agentcc-provider-latency-ms": "150.0"}
            ),
            0.0,
        )
        self.assertIsNone(common.compute_gateway_overhead_ms(100.0, {}))
        self.assertEqual(
            common.compute_relay_overhead_ms(260.0, {"x-mock-delay-ms": "200"}),
            60.0,
        )
        self.assertIsNone(
            common.compute_relay_overhead_ms(260.0, {"X-Mock-Delay-Ms": "nan"})
        )

    def test_collector_excludes_warmup_ramp_and_keeps_intentional_failures_out_of_load_json(
        self,
    ) -> None:
        now = [0.0]
        sched = common.PhaseSchedule(
            common.JOURNEY_SPECS["j6"],
            warmup_seconds=10,
            ramp_step_seconds=10,
            hold_seconds=20,
            burst_seconds=10,
        )
        collector = common.MetricsCollector("j6", schedule=sched, clock=lambda: now[0])
        collector.start()

        # Warmup and ramp must be excluded from load.json.
        now[0] = 5.0
        collector.record_request(
            name="warmup_req", request_class="read", elapsed_ms=10.0
        )
        now[0] = 25.0
        collector.record_request(name="ramp_req", request_class="read", elapsed_ms=15.0)

        # Hold phase.
        now[0] = 45.0
        for i in range(25):
            collector.record_request(
                name="j6_otlp_span_ingest",
                request_class="span_ingest",
                elapsed_ms=20.0 + i,
            )
            collector.record_series("gateway_overhead_ms", 30.0 + i)

        # Burst phase.
        now[0] = 65.0
        for i in range(20):
            collector.record_request(
                name="j6_otlp_span_ingest",
                request_class="span_ingest",
                elapsed_ms=40.0 + i,
            )
            collector.record_series("gateway_overhead_ms", 50.0 + i)

        collector.record_intentional_failure(3)

        with tempfile.TemporaryDirectory() as tmp:
            load_path = pathlib.Path(tmp) / "load.json"
            handoff_path = pathlib.Path(tmp) / "load-handoff.json"
            collector.write_outputs(load_path, handoff_path)

            load_doc = json.loads(load_path.read_text(encoding="utf-8"))
            handoff_doc = json.loads(handoff_path.read_text(encoding="utf-8"))

        scale_inputs.validate_load(load_doc)
        self.assertNotIn("intentional_failures", load_doc)
        self.assertEqual(handoff_doc["intentional_failures"], 3)
        hold_names = [r["name"] for r in load_doc["phases"]["hold"]["requests"]]
        self.assertEqual(hold_names, ["j6_otlp_span_ingest"])
        self.assertEqual(load_doc["series"]["gateway_overhead_ms"]["hold"]["count"], 25)
        self.assertEqual(
            load_doc["series"]["gateway_overhead_ms"]["burst"]["count"], 20
        )


class TestJourneyUsersAgainstFakeHttp(unittest.TestCase):
    def _configure_hold(
        self, runtime: common.JourneyRuntime, orgs: list[dict[str, Any]]
    ) -> None:
        sched = common.PhaseSchedule(
            common.JOURNEY_SPECS[runtime.journey],
            warmup_seconds=0,
            ramp_step_seconds=0,
            hold_seconds=300,
            burst_seconds=30 if runtime.journey != "smoke" else 0,
        )
        runtime.schedule = sched
        runtime.collector = common.MetricsCollector(
            runtime.journey,
            include_burst=sched.burst_seconds > 0,
            schedule=sched,
        )
        runtime.configure(target_url="http://backend", orgs=orgs)

    def test_j1_create_poll_and_cancel(self) -> None:
        j1_sandbox_queuing.reset_j1_state()
        self._configure_hold(j1_sandbox_queuing.runtime, [_sample_org(0)])

        def handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
            if method == "POST" and url == "/simulate/api/harness-jobs/":
                self.assertIn("Idempotency-Key", kwargs["headers"])
                self.assertEqual(kwargs["json"]["source"]["kind"], "archive")
                return _FakeResponse(
                    202,
                    {"job": {"job_id": "job-1"}, "status": {"state": "queued"}},
                )
            if method == "GET" and url == "/simulate/api/harness-jobs/job-1/":
                return _FakeResponse(
                    200,
                    {"job": {"job_id": "job-1"}, "status": {"state": "running"}},
                )
            if method == "POST" and url == "/simulate/api/harness-jobs/job-1/cancel/":
                self.assertEqual(kwargs["json"], {"reason": "user_canceled"})
                return _FakeResponse(
                    200,
                    {"job": {"job_id": "job-1"}, "status": {"state": "canceled"}},
                )
            raise AssertionError(f"unexpected call {method} {url}")

        user = j1_sandbox_queuing.SandboxQueuingUser()
        user.client = _FakeClient(handler)
        user.host = "http://backend"
        user.on_start()
        with mock.patch.dict(
            os.environ,
            {"SCALE_J1_MAX_POLLS": "2", "SCALE_J1_POLL_INTERVAL_SECONDS": "0"},
        ):
            user.launch_poll_and_cleanup()
        urls = [(c["method"], c["url"]) for c in user.client.calls]
        self.assertTrue(all(c["allow_redirects"] is False for c in user.client.calls))
        self.assertEqual(
            urls,
            [
                ("POST", "/simulate/api/harness-jobs/"),
                ("GET", "/simulate/api/harness-jobs/job-1/"),
                ("GET", "/simulate/api/harness-jobs/job-1/"),
                ("POST", "/simulate/api/harness-jobs/job-1/cancel/"),
            ],
        )
        # Non-canceled job timed out without completing -> failure recorded + stop check fails.
        j1_sandbox_queuing.runtime.run_stop_checks()
        doc = j1_sandbox_queuing.runtime.collector.to_load_dict()
        scale_inputs.validate_load(doc)
        rows = {r["name"]: r for r in doc["phases"]["hold"]["requests"]}
        self.assertEqual(rows["j1_sandbox_completion_timeout"]["failures"]["other"], 1)
        self.assertEqual(rows["j1_completed_job_required"]["failures"]["other"], 1)

    def test_j2_epoch_fanout(self) -> None:
        self._configure_hold(j2_epoch_fanout.runtime, [_sample_org(0)])
        counter = [0]

        def handler(method: str, url: str, _kwargs: dict[str, Any]) -> _FakeResponse:
            if method == "POST" and url.endswith("/execute/"):
                counter[0] += 1
                return _FakeResponse(200, {"execution_id": f"exec-{counter[0]}"})
            if method == "GET" and url.endswith("/status/"):
                return _FakeResponse(200, {"status": "completed"})
            return _FakeResponse(200, {"ok": True})

        user = j2_epoch_fanout.EpochFanoutUser()
        user.client = _FakeClient(handler)
        user.host = "http://backend:8000"
        user.on_start()
        with mock.patch.dict(
            os.environ,
            {"SCALE_J2_EPOCHS": "2", "SCALE_J2_POLL_INTERVAL_SECONDS": "0"},
        ):
            user.execute_two_epochs()
        self.assertEqual(counter[0], 2)
        scale_inputs.validate_load(j2_epoch_fanout.runtime.collector.to_load_dict())

    def test_j3_scenario_generation_routes(self) -> None:
        self._configure_hold(j3_scenario_generation.runtime, [_sample_org(0)])

        def handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
            if method == "POST" and url == "/simulate/scenarios/create/":
                return _FakeResponse(
                    202, {"scenario": {"id": "scn-new"}, "status": "processing"}
                )
            if method == "POST" and url.endswith("/add-rows/"):
                self.assertEqual(kwargs["json"]["num_rows"], 10)
                return _FakeResponse(202, {"status": "processing"})
            if method == "POST" and url.endswith("/add-columns/"):
                self.assertEqual(kwargs["json"]["columns"][0]["data_type"], "text")
                return _FakeResponse(202, {"status": "processing"})
            return _FakeResponse(200, {"status": "Completed"})

        user = j3_scenario_generation.ScenarioGenerationUser()
        user.client = _FakeClient(handler)
        user.host = "http://backend:8000"
        user.on_start()
        with mock.patch.dict(os.environ, {"SCALE_J3_POLL_INTERVAL_SECONDS": "0"}):
            user.create_scenario()
            user.add_rows()
            user.add_columns()
        scale_inputs.validate_load(
            j3_scenario_generation.runtime.collector.to_load_dict()
        )

    def test_j4_noisy_neighbor_split_and_fairness(self) -> None:
        orgs = [_sample_org(0, role="heavy")] + [
            _sample_org(i, role="normal") for i in range(1, 11)
        ]
        pool = common.OrgPool(orgs, "j4")
        normal_roles = [pool.assign_for_slot(s)[2] for s in range(20)]
        heavy_roles = [pool.assign_for_slot(s)[2] for s in range(20, 40)]
        self.assertTrue(all(r == "normal" for r in normal_roles))
        self.assertTrue(all(r == "heavy" for r in heavy_roles))

        now = [0.0]
        sched = common.PhaseSchedule(
            common.JOURNEY_SPECS["j4"],
            warmup_seconds=10,
            ramp_step_seconds=10,
            hold_seconds=20,
            burst_seconds=10,
        )
        j4_debug_and_error_feed.runtime.schedule = sched
        j4_debug_and_error_feed.runtime.collector = common.MetricsCollector(
            "j4", schedule=sched, clock=lambda: now[0]
        )
        j4_debug_and_error_feed.runtime.configure(
            target_url="http://backend:8000", orgs=orgs
        )

        user = j4_debug_and_error_feed.NoisyNeighborErrorFeedUser()
        user.client = _FakeClient(lambda *_a: _FakeResponse(200, {"results": []}))
        user.host = "http://backend:8000"
        user.on_start()  # slot 0 -> normal org
        self.assertEqual(user.org_role, "normal")

        # Quiet window (ramp step 1: elapsed in [10, 20)).
        now[0] = 12.0
        for _ in range(5):
            user.poll_error_feed_issues()
        # Hold phase (elapsed in [40, 60)).
        now[0] = 45.0
        for _ in range(5):
            user.poll_error_feed_issues()

        doc = j4_debug_and_error_feed.runtime.collector.to_load_dict()
        scale_inputs.validate_load(doc)
        self.assertIn("fairness", doc)
        self.assertGreaterEqual(doc["fairness"]["quiet_p95_ms"], 0.0)
        self.assertGreaterEqual(doc["fairness"]["normal_p95_ms"], 0.0)

    def test_j5_bearer_auth_and_read_routes(self) -> None:
        self._configure_hold(j5_auth_list_polling.runtime, [_sample_org(0)])

        def handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
            self.assertEqual(method, "GET")
            self.assertTrue(kwargs["headers"]["Authorization"].startswith("Bearer "))
            return _FakeResponse(200, {"results": []})

        user = j5_auth_list_polling.AuthListPollingUser()
        user.client = _FakeClient(handler)
        user.host = "http://backend:8000"
        user.on_start()
        user.poll_harness_environments()
        user.poll_active_runs()
        user.poll_workspace_list()
        user.poll_run_tests_summary()
        doc = j5_auth_list_polling.runtime.collector.to_load_dict()
        scale_inputs.validate_load(doc)
        self.assertEqual(len(doc["phases"]["hold"]["requests"]), 4)
        self.assertTrue(
            all(r["class"] == "read" for r in doc["phases"]["hold"]["requests"])
        )

    def test_j6_gateway_overhead_injected_fault_and_span_ingest(self) -> None:
        self._configure_hold(j6_gateway_and_tracer.runtime, [_sample_org(0)])
        call_num = [0]

        def handler(method: str, url: str, _kwargs: dict[str, Any]) -> _FakeResponse:
            self.assertEqual(method, "POST")
            if url.endswith("/v1/chat/completions"):
                call_num[0] += 1
                if call_num[0] == 1:
                    return _FakeResponse(
                        429,
                        {"error": {"code": "mock_injected_429", "message": "injected"}},
                    )
                return _FakeResponse(
                    200,
                    {"id": "cmpl-1"},
                    {"x-agentcc-provider-latency-ms": "1.0"},
                )
            return _FakeResponse(200, {"partialSuccess": {}})

        user = j6_gateway_and_tracer.GatewayAndTracerUser()
        user.client = _FakeClient(handler)
        user.host = "http://backend:8000"
        user.on_start()
        user.chat_completion()
        user.chat_completion()
        user.ingest_spans()

        doc = j6_gateway_and_tracer.runtime.collector.to_load_dict()
        scale_inputs.validate_load(doc)
        rows = {r["name"]: r for r in doc["phases"]["hold"]["requests"]}
        self.assertEqual(rows["j6_gateway_chat_completions"]["failures"]["injected"], 1)
        self.assertEqual(
            rows["j6_gateway_chat_completions"]["failures"]["unexpected_429"], 0
        )
        self.assertEqual(rows["j6_otlp_span_ingest"]["class"], "span_ingest")
        self.assertEqual(doc["series"]["gateway_overhead_ms"]["hold"]["count"], 1)

    def test_j7_ors_full_lifecycle_starting_retry_and_relay_overhead(self) -> None:
        self._configure_hold(j7_rl_trainer_sessions.runtime, [_sample_org(0)])
        create_attempts = [0]

        def handler(method: str, url: str, kwargs: dict[str, Any]) -> _FakeResponse:
            self.assertEqual(method, "POST")
            self.assertIn("X-API-Key", kwargs["headers"])
            if url.endswith("/create_session"):
                return _FakeResponse(
                    200, "event: task_id\ndata: sess-99\n\nevent: end\ndata: \n\n"
                )
            if url.endswith("/tasks"):
                self.assertEqual(kwargs["json"], {"split": "train"})
                return _FakeResponse(200, {"tasks": ["scale-train-1"]})
            if url.endswith("/create"):
                create_attempts[0] += 1
                if create_attempts[0] == 1:
                    return _FakeResponse(
                        503, {"status": "starting"}, {"X-Backend-State": "starting"}
                    )
                return _FakeResponse(200, {"sid": "sess-99"})
            if url.endswith(("/prompt", "/call")):
                return _FakeResponse(200, {"ok": True}, {"X-Mock-Delay-Ms": "1.0"})
            if url.endswith(("/delete", "/delete_session")):
                return _FakeResponse(200, {"sid": "sess-99"})
            raise AssertionError(f"unexpected {method} {url}")

        user = j7_rl_trainer_sessions.RlTrainerSessionUser()
        user.client = _FakeClient(handler)
        user.host = "http://backend:8000"
        user.on_start()
        with mock.patch.dict(
            os.environ,
            {"SCALE_J7_BOOT_POLL_SECONDS": "0", "SCALE_J7_EPISODE_STEPS": "5"},
        ):
            user.run_ors_episode()

        doc = j7_rl_trainer_sessions.runtime.collector.to_load_dict()
        scale_inputs.validate_load(doc)
        rows = {r["name"]: r for r in doc["phases"]["hold"]["requests"]}
        self.assertEqual(
            rows["j7_rl_create"]["failures"]["intentional_backpressure"], 1
        )
        self.assertEqual(rows["j7_rl_create"]["failures"]["unexpected_5xx"], 0)
        self.assertEqual(rows["j7_rl_prompt"]["count"], 5)
        self.assertEqual(rows["j7_rl_call"]["count"], 5)
        self.assertEqual(rows["j7_rl_delete"]["count"], 1)
        self.assertEqual(rows["j7_rl_delete_session"]["count"], 1)
        self.assertEqual(doc["series"]["relay_overhead_ms"]["hold"]["count"], 10)

    def test_j7_cleans_up_session_even_when_prompt_fails_mid_episode(self) -> None:
        self._configure_hold(j7_rl_trainer_sessions.runtime, [_sample_org(0)])

        def handler(method: str, url: str, _kwargs: dict[str, Any]) -> _FakeResponse:
            if url.endswith("/create_session"):
                return _FakeResponse(200, "event: task_id\ndata: sess-err\n\n")
            if url.endswith("/tasks"):
                return _FakeResponse(200, {"tasks": ["scale-train-1"]})
            if url.endswith("/create"):
                return _FakeResponse(200, {"sid": "sess-err"})
            if url.endswith("/prompt"):
                raise ConnectionError("relay dropped")
            if url.endswith(("/delete", "/delete_session")):
                return _FakeResponse(200, {"sid": "sess-err"})
            raise AssertionError(f"unexpected {method} {url}")

        user = j7_rl_trainer_sessions.RlTrainerSessionUser()
        user.client = _FakeClient(handler)
        user.host = "http://backend:8000"
        user.on_start()
        with mock.patch.dict(os.environ, {"SCALE_J7_EPISODE_STEPS": "1"}):
            user.run_ors_episode()
        urls = [c["url"] for c in user.client.calls]
        self.assertIn("/simulate/api/rl/v1/delete", urls)
        self.assertIn("/simulate/api/rl/v1/delete_session", urls)

    def test_j7_still_deletes_session_when_delete_raises_base_exception(self) -> None:
        self._configure_hold(j7_rl_trainer_sessions.runtime, [_sample_org(0)])

        class _SimulatedGreenletExit(BaseException):
            pass

        def handler(method: str, url: str, _kwargs: dict[str, Any]) -> _FakeResponse:
            if url.endswith("/create_session"):
                return _FakeResponse(200, "event: task_id\ndata: sess-gx\n\n")
            if url.endswith("/tasks"):
                return _FakeResponse(200, {"tasks": ["scale-train-1"]})
            if url.endswith("/create"):
                return _FakeResponse(200, {"sid": "sess-gx"})
            if url.endswith("/prompt"):
                return _FakeResponse(200, {"ok": True})
            if url.endswith("/call"):
                return _FakeResponse(200, {"ok": True})
            if url.endswith("/delete"):
                raise _SimulatedGreenletExit("locust stop")
            if url.endswith("/delete_session"):
                return _FakeResponse(200, {"sid": "sess-gx"})
            raise AssertionError(f"unexpected {method} {url}")

        user = j7_rl_trainer_sessions.RlTrainerSessionUser()
        user.client = _FakeClient(handler)
        user.host = "http://backend:8000"
        user.on_start()
        with (
            mock.patch.dict(os.environ, {"SCALE_J7_EPISODE_STEPS": "1"}),
            self.assertRaises(_SimulatedGreenletExit),
        ):
            user.run_ors_episode()
        urls = [c["url"] for c in user.client.calls]
        self.assertIn("/simulate/api/rl/v1/delete", urls)
        self.assertIn("/simulate/api/rl/v1/delete_session", urls)

    def test_j4_heavy_org_skips_quiet_window_and_triggers_trace_and_debug_analysis(
        self,
    ) -> None:
        orgs = [_sample_org(0, role="heavy")] + [
            _sample_org(i, role="normal") for i in range(1, 11)
        ]
        now = [0.0]
        sched = common.PhaseSchedule(
            common.JOURNEY_SPECS["j4"],
            warmup_seconds=10,
            ramp_step_seconds=10,
            hold_seconds=20,
            burst_seconds=10,
        )
        j4_debug_and_error_feed.runtime.schedule = sched
        j4_debug_and_error_feed.runtime.collector = common.MetricsCollector(
            "j4", schedule=sched, clock=lambda: now[0]
        )
        j4_debug_and_error_feed.runtime.configure(
            target_url="http://backend:8000", orgs=orgs
        )
        # Advance pool to slot 20 so the user is assigned the heavy org.
        for _ in range(20):
            j4_debug_and_error_feed.runtime.org_pool.acquire_slot()

        heavy_user = j4_debug_and_error_feed.NoisyNeighborErrorFeedUser()
        heavy_user.client = _FakeClient(lambda *_a: _FakeResponse(202, {"ok": True}))
        heavy_user.host = "http://backend:8000"
        heavy_user.on_start()
        self.assertEqual(heavy_user.org_role, "heavy")

        # Quiet window: heavy user must emit zero HTTP calls.
        now[0] = 12.0
        with mock.patch("time.sleep", return_value=None):
            heavy_user.ingest_error_feed_trace()
            heavy_user.trigger_and_poll_debug_analysis()
            heavy_user.poll_error_feed_issues()
        self.assertEqual(heavy_user.client.calls, [])

        # Hold window: heavy user sends OTLP trace + debug-analysis POST & GET without adding fairness samples.
        now[0] = 45.0
        heavy_user.ingest_error_feed_trace()
        heavy_user.trigger_and_poll_debug_analysis()
        called = [(c["method"], c["url"]) for c in heavy_user.client.calls]
        self.assertIn(("POST", "http://fi-collector:4318/v1/traces"), called)
        self.assertTrue(
            any(m == "POST" and "/debug-analysis/?force=true" in u for m, u in called)
        )
        self.assertTrue(
            any(m == "GET" and u.endswith("/debug-analysis/") for m, u in called)
        )
        doc = j4_debug_and_error_feed.runtime.collector.to_load_dict()
        self.assertNotIn("fairness", doc)

    def test_runtime_configure_blocks_unsafe_target(self) -> None:
        rt = common.JourneyRuntime("j5")
        with self.assertRaises(common.UnsafeTargetError):
            rt.configure(target_url="https://dev.futureagi.com", orgs=[_sample_org(0)])

    def test_smoke_launches_exactly_one_sandbox_across_users(self) -> None:
        smoke.reset_smoke_state()
        self._configure_hold(smoke.runtime, [_sample_org(0), _sample_org(1)])
        launches = [0]

        def handler(method: str, url: str, _kwargs: dict[str, Any]) -> _FakeResponse:
            if method == "POST" and url == "/simulate/api/harness-jobs/":
                launches[0] += 1
                return _FakeResponse(
                    202,
                    {"job": {"job_id": "smoke-job"}, "status": {"state": "completed"}},
                )
            if method == "GET" and url == "/simulate/api/harness-jobs/smoke-job/":
                return _FakeResponse(
                    200,
                    {"job": {"job_id": "smoke-job"}, "status": {"state": "completed"}},
                )
            return _FakeResponse(200, {"results": []})

        client = _FakeClient(handler)
        for _ in range(3):
            u = smoke.SmokeUser()
            u.client = client
            u.host = "http://backend"
            u.on_start()
            with mock.patch.dict(
                os.environ, {"SCALE_SMOKE_POLL_INTERVAL_SECONDS": "0"}
            ):
                u.poll_harness_environments()
        self.assertEqual(launches[0], 1)
        self.assertTrue(smoke.smoke_sandbox_completed())
        smoke.runtime.run_stop_checks()
        doc = smoke.runtime.collector.to_load_dict()
        scale_inputs.validate_load(doc)
        names = {r["name"] for r in doc["phases"]["hold"]["requests"]}
        self.assertNotIn("smoke_completed_job_required", names)

    def test_rule_reading_ports_and_boot_poll_windows(self) -> None:
        import re

        entrypoint = (REPO_ROOT / "futureagi" / "entrypoint.sh").read_text(
            encoding="utf-8"
        )
        port_match = re.search(r"--port\s+(\d+)", entrypoint)
        self.assertIsNotNone(port_match)
        backend_port = int(port_match.group(1))
        expected_backend = (
            "http://backend" if backend_port == 80 else f"http://backend:{backend_port}"
        )
        self.assertEqual(common.DEFAULT_BACKEND_URL, expected_backend)

        boot_max_seconds = 30.0
        scale_env_path = REPO_ROOT / "e2e" / "stack" / "scale.env"
        if scale_env_path.is_file():
            for line in scale_env_path.read_text(encoding="utf-8").splitlines():
                if line.startswith("MOCK_DAYTONA_BOOT_MAX_MS="):
                    boot_max_seconds = float(line.split("=", 1)[1].strip()) / 1000.0
        self.assertGreater(
            j1_sandbox_queuing.DEFAULT_J1_MAX_POLLS
            * j1_sandbox_queuing.DEFAULT_J1_POLL_INTERVAL_SECONDS,
            boot_max_seconds,
        )
        self.assertGreater(
            smoke.DEFAULT_SMOKE_SANDBOX_POLLS
            * smoke.DEFAULT_SMOKE_POLL_INTERVAL_SECONDS,
            boot_max_seconds,
        )
        self.assertGreater(
            j7_rl_trainer_sessions.DEFAULT_J7_BOOT_RETRIES
            * j7_rl_trainer_sessions.DEFAULT_J7_BOOT_POLL_SECONDS,
            boot_max_seconds,
        )

    def test_missing_job_id_and_j7_boot_timeout_record_failures(self) -> None:
        j1_sandbox_queuing.reset_j1_state()
        self._configure_hold(j1_sandbox_queuing.runtime, [_sample_org(0)])
        user = j1_sandbox_queuing.SandboxQueuingUser()
        user.client = _FakeClient(
            lambda *_a: _FakeResponse(202, {"job": {}, "status": {"state": "queued"}})
        )
        user.host = "http://backend"
        user.on_start()
        user.launch_poll_and_cleanup()
        rows = {
            r["name"]: r
            for r in j1_sandbox_queuing.runtime.collector.to_load_dict()["phases"][
                "hold"
            ]["requests"]
        }
        self.assertEqual(rows["j1_harness_job_id_missing"]["failures"]["other"], 1)

        j7_rl_trainer_sessions.reset_j7_state()
        self._configure_hold(j7_rl_trainer_sessions.runtime, [_sample_org(0)])

        def starting_handler(
            method: str, url: str, _kwargs: dict[str, Any]
        ) -> _FakeResponse:
            if url.endswith("/create_session"):
                return _FakeResponse(200, "event: task_id\ndata: sess-boot\n\n")
            if url.endswith("/tasks"):
                return _FakeResponse(200, {"tasks": ["scale-task-01"]})
            if url.endswith("/create"):
                return _FakeResponse(
                    503, {"status": "starting"}, {"X-Backend-State": "starting"}
                )
            return _FakeResponse(200, {"ok": True})

        j7_user = j7_rl_trainer_sessions.RlTrainerSessionUser()
        j7_user.client = _FakeClient(starting_handler)
        j7_user.host = "http://backend"
        j7_user.on_start()
        with mock.patch.dict(
            os.environ,
            {"SCALE_J7_BOOT_RETRIES": "2", "SCALE_J7_BOOT_POLL_SECONDS": "0"},
        ):
            j7_user.run_ors_episode()
        j7_rl_trainer_sessions.runtime.run_stop_checks()
        j7_rows = {
            r["name"]: r
            for r in j7_rl_trainer_sessions.runtime.collector.to_load_dict()["phases"][
                "hold"
            ]["requests"]
        }
        self.assertEqual(j7_rows["j7_rl_create_boot_timeout"]["failures"]["other"], 1)
        self.assertEqual(j7_rows["j7_ready_episode_required"]["failures"]["other"], 1)

    def test_j7_waits_past_30s_boot_window_and_records_timeout_across_phase_end(
        self,
    ) -> None:
        # Part 1: default boot retries (45 >= 30s mock-daytona max) survives 32 starting
        # responses and reaches prompt/call instead of giving up at 12.
        j7_rl_trainer_sessions.reset_j7_state()
        self._configure_hold(j7_rl_trainer_sessions.runtime, [_sample_org(0)])
        attempts = [0]

        def slow_boot_handler(
            _method: str, url: str, _kwargs: dict[str, Any]
        ) -> _FakeResponse:
            if url.endswith("/create_session"):
                return _FakeResponse(200, "event: task_id\ndata: sess-slow\n\n")
            if url.endswith("/tasks"):
                return _FakeResponse(200, {"tasks": ["scale-task-01"]})
            if url.endswith("/create"):
                attempts[0] += 1
                if attempts[0] <= 32:
                    return _FakeResponse(
                        503, {"status": "starting"}, {"X-Backend-State": "starting"}
                    )
                return _FakeResponse(200, {"sid": "sess-slow"})
            if url.endswith(("/prompt", "/call")):
                return _FakeResponse(200, {"ok": True}, {"X-Mock-Delay-Ms": "2.0"})
            return _FakeResponse(200, {"ok": True})

        user = j7_rl_trainer_sessions.RlTrainerSessionUser()
        user.client = _FakeClient(slow_boot_handler)
        user.host = "http://backend"
        user.on_start()
        with mock.patch.dict(
            os.environ,
            {"SCALE_J7_BOOT_POLL_SECONDS": "0", "SCALE_J7_EPISODE_STEPS": "2"},
            clear=False,
        ):
            os.environ.pop("SCALE_J7_BOOT_RETRIES", None)
            user.run_ors_episode()

        self.assertEqual(attempts[0], 33)
        self.assertEqual(j7_rl_trainer_sessions.ready_j7_episodes(), 1)
        doc = j7_rl_trainer_sessions.runtime.collector.to_load_dict()
        scale_inputs.validate_load(doc)
        rows = {r["name"]: r for r in doc["phases"]["hold"]["requests"]}
        self.assertEqual(
            rows["j7_rl_create"]["failures"]["intentional_backpressure"], 32
        )
        self.assertEqual(rows["j7_rl_create"]["failures"]["other"], 0)
        self.assertNotIn("j7_rl_create_boot_timeout", rows)
        self.assertEqual(rows["j7_rl_prompt"]["count"], 2)
        self.assertEqual(rows["j7_rl_call"]["count"], 2)

        # Part 2: if boot starts during hold and times out after total_seconds (phase=None),
        # j7_rl_create_boot_timeout must still be recorded in hold rather than dropped.
        j7_rl_trainer_sessions.reset_j7_state()
        now = [5.0]
        sched = common.PhaseSchedule(
            common.JOURNEY_SPECS["j7"],
            warmup_seconds=0,
            ramp_step_seconds=0,
            hold_seconds=10,
            burst_seconds=0,
        )
        j7_rl_trainer_sessions.runtime.schedule = sched
        j7_rl_trainer_sessions.runtime.collector = common.MetricsCollector(
            "j7", include_burst=False, schedule=sched, clock=lambda: now[0]
        )
        j7_rl_trainer_sessions.runtime.configure(
            target_url="http://backend", orgs=[_sample_org(0)]
        )

        def phase_ending_starting_handler(
            _method: str, url: str, _kwargs: dict[str, Any]
        ) -> _FakeResponse:
            if url.endswith("/create_session"):
                return _FakeResponse(200, "event: task_id\ndata: sess-late\n\n")
            if url.endswith("/tasks"):
                return _FakeResponse(200, {"tasks": ["scale-task-01"]})
            if url.endswith("/create"):
                now[0] = 25.0  # past hold end (phase becomes None)
                return _FakeResponse(
                    503, {"status": "starting"}, {"X-Backend-State": "starting"}
                )
            return _FakeResponse(200, {"ok": True})

        late_user = j7_rl_trainer_sessions.RlTrainerSessionUser()
        late_user.client = _FakeClient(phase_ending_starting_handler)
        late_user.host = "http://backend"
        late_user.on_start()
        with mock.patch.dict(
            os.environ,
            {"SCALE_J7_BOOT_RETRIES": "2", "SCALE_J7_BOOT_POLL_SECONDS": "0"},
        ):
            late_user.run_ors_episode()

        late_rows = {
            r["name"]: r
            for r in j7_rl_trainer_sessions.runtime.collector.to_load_dict()["phases"][
                "hold"
            ]["requests"]
        }
        self.assertEqual(late_rows["j7_rl_create_boot_timeout"]["failures"]["other"], 1)

        # Part 3: non-starting 500 (immediate or after a 503 starting response) records
        # unexpected_5xx on j7_rl_create and must NOT be double-counted as a boot timeout.
        for seq_name, create_responses in (
            ("immediate_500", [_FakeResponse(500, {"error": "boom"})]),
            (
                "starting_then_500",
                [
                    _FakeResponse(
                        503, {"status": "starting"}, {"X-Backend-State": "starting"}
                    ),
                    _FakeResponse(500, {"error": "boom"}),
                ],
            ),
        ):
            j7_rl_trainer_sessions.reset_j7_state()
            self._configure_hold(j7_rl_trainer_sessions.runtime, [_sample_org(0)])
            idx_box = [0]

            def err_handler(
                _method: str,
                url: str,
                _kwargs: dict[str, Any],
                _resps: list[_FakeResponse] = create_responses,
                _idx: list[int] = idx_box,
            ) -> _FakeResponse:
                if url.endswith("/create_session"):
                    return _FakeResponse(200, "event: task_id\ndata: sess-500\n\n")
                if url.endswith("/tasks"):
                    return _FakeResponse(200, {"tasks": ["scale-task-01"]})
                if url.endswith("/create"):
                    resp = _resps[min(_idx[0], len(_resps) - 1)]
                    _idx[0] += 1
                    return resp
                return _FakeResponse(200, {"ok": True})

            err_user = j7_rl_trainer_sessions.RlTrainerSessionUser()
            err_user.client = _FakeClient(err_handler)
            err_user.host = "http://backend"
            err_user.on_start()
            with mock.patch.dict(
                os.environ,
                {"SCALE_J7_BOOT_RETRIES": "5", "SCALE_J7_BOOT_POLL_SECONDS": "0"},
            ):
                err_user.run_ors_episode()

            err_rows = {
                r["name"]: r
                for r in j7_rl_trainer_sessions.runtime.collector.to_load_dict()[
                    "phases"
                ]["hold"]["requests"]
            }
            self.assertEqual(
                err_rows["j7_rl_create"]["failures"]["unexpected_5xx"], 1, seq_name
            )
            self.assertNotIn("j7_rl_create_boot_timeout", err_rows, seq_name)

    def test_per_request_guard_and_scale_marker_checks_block_unverified_targets(
        self,
    ) -> None:
        rt = common.JourneyRuntime("j5")
        self._configure_hold(rt, [_sample_org(0)])

        class _User(common.ScaleUserBase):
            runtime = rt

        # Per-request host and base_url guard refuses public targets before client call.
        client = _FakeClient(lambda *_a: _FakeResponse(200, {"ok": True}))
        user = _User()
        user.client = client
        user.host = "https://app.futureagi.com"
        with self.assertRaises(common.UnsafeTargetError):
            user.request_and_record("GET", "/x", name="bad_host", request_class="read")
        user.host = "http://backend"
        with self.assertRaises(common.UnsafeTargetError):
            user.request_and_record(
                "GET",
                "/x",
                base_url="https://api.openai.com",
                name="bad_base",
                request_class="read",
            )
        self.assertEqual(client.calls, [])

        # Marker check blocks private/localhost server that does not answer scale_stack=true.
        class _FakeUrlResp:
            def __init__(self, status: int, body: bytes) -> None:
                self.status = status
                self._body = body

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_a: object) -> None:
                return None

        rt.require_marker = True
        rt.marker_opener = lambda _req, timeout=5.0: _FakeUrlResp(404, b"{}")
        with self.assertRaises(common.UnsafeTargetError):
            user.request_and_record(
                "GET", "/ok", name="no_marker", request_class="read"
            )
        self.assertEqual(client.calls, [])

        # Valid backend marker lets backend request through.
        rt.marker_opener = lambda _req, timeout=5.0: _FakeUrlResp(
            200, b'{"scale_stack": true}'
        )
        status, _, _, _ = user.request_and_record(
            "GET", "/ok", name="with_marker", request_class="read"
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(client.calls), 1)

        # J6 gateway marker check blocks unverified gateway tunnel before sending completion.
        j6_rt = j6_gateway_and_tracer.runtime
        self._configure_hold(j6_rt, [_sample_org(0)])
        j6_rt.require_marker = True
        j6_rt._marker_verified_for = None
        j6_rt._gateway_marker_verified_for.clear()
        j6_rt.marker_opener = lambda req, timeout=5.0: (
            _FakeUrlResp(200, b'{"scale_stack": true}')
            if req.full_url.endswith(common.SCALE_MARKER_PATH)
            else _FakeUrlResp(404, b'{"error": "not found"}')
        )
        j6_client = _FakeClient(lambda *_a: _FakeResponse(200, {"id": "cmpl"}))
        j6_user = j6_gateway_and_tracer.GatewayAndTracerUser()
        j6_user.client = j6_client
        j6_user.host = "http://backend"
        j6_user.on_start()
        try:
            with (
                mock.patch.dict(
                    os.environ, {"SCALE_GATEWAY_URL": "http://localhost:9999"}
                ),
                self.assertRaises(common.UnsafeTargetError),
            ):
                j6_user.chat_completion()
            self.assertEqual(j6_client.calls, [])
        finally:
            j6_rt.require_marker = False
            j6_rt._marker_verified_for = None
            j6_rt._gateway_marker_verified_for.clear()

    def test_validate_target_url_rejects_query_and_fragment(self) -> None:
        for bad in (
            "http://backend?foo=bar",
            "http://backend#frag",
            "http://127.0.0.1:8000/api?x=1",
        ):
            with self.assertRaises(common.UnsafeTargetError):
                common.validate_target_url(bad)

    def test_failed_smoke_stop_check_cannot_be_diluted_by_high_hold_volume(
        self,
    ) -> None:
        import tempfile

        smoke.reset_smoke_state()
        rt = smoke.runtime
        sched = common.PhaseSchedule(
            common.JOURNEY_SPECS["smoke"],
            warmup_seconds=0,
            ramp_step_seconds=0,
            hold_seconds=120,
            burst_seconds=0,
        )
        rt.schedule = sched
        rt.collector = common.MetricsCollector(
            "smoke", include_burst=False, schedule=sched
        )
        rt.collector.start()
        for _ in range(1500):
            rt.collector.record_request(
                name="smoke_harness_environments_list",
                request_class="read",
                elapsed_ms=25.0,
                failure_kind=None,
                phase="hold",
            )

        # Simulate Locust test_stop hook: must set non-zero exit code, still save load.json
        # with all measured rows + the failure row, and record failed_stop_checks in handoff.
        with tempfile.TemporaryDirectory() as tmp:
            load_out = pathlib.Path(tmp) / "load.json"
            handoff_out = pathlib.Path(tmp) / "load-handoff.json"
            fake_env = type("Env", (), {"process_exit_code": 0})()
            start_listeners = getattr(
                common.events.test_start,
                "_listeners",
                getattr(common.events.test_start, "_handlers", []),
            )
            listeners = getattr(
                common.events.test_stop,
                "_listeners",
                getattr(common.events.test_stop, "_handlers", []),
            )
            before_start = len(start_listeners)
            before_count = len(listeners)
            prev_installed = rt._hooks_installed
            rt._hooks_installed = False
            try:
                with mock.patch.dict(
                    os.environ,
                    {
                        "SCALE_LOAD_OUT": str(load_out),
                        "SCALE_HANDOFF_OUT": str(handoff_out),
                    },
                ):
                    rt.install_locust_hooks()
                    added = listeners[before_count:]
                    try:
                        self.assertEqual(len(added), 1)
                        added[0](fake_env)
                    finally:
                        del start_listeners[before_start:]
                        del listeners[before_count:]
            finally:
                rt._hooks_installed = prev_installed
            self.assertEqual(fake_env.process_exit_code, 1)
            self.assertTrue(
                load_out.is_file(),
                "mandatory stop-check failure must still save load.json with measured data",
            )
            saved_load = json.loads(load_out.read_text(encoding="utf-8"))
            scale_inputs.validate_load(saved_load)
            saved_rows = {
                r["name"]: r for r in saved_load["phases"]["hold"]["requests"]
            }
            self.assertEqual(
                saved_rows["smoke_harness_environments_list"]["count"], 1500
            )
            self.assertEqual(
                saved_rows["smoke_completed_job_required"]["failures"]["other"], 1
            )
            saved_handoff = json.loads(handoff_out.read_text(encoding="utf-8"))
            self.assertEqual(
                saved_handoff["failed_stop_checks"], ["smoke_completed_job_required"]
            )

        # Even if writing handoff/load raises OSError, process_exit_code must already be 1.
        with tempfile.TemporaryDirectory() as tmp:
            load_out = pathlib.Path(tmp) / "load.json"
            bad_handoff = pathlib.Path(tmp) / "missing-dir" / "load-handoff.json"
            fake_env = type("Env", (), {"process_exit_code": 0})()
            start_listeners = getattr(
                common.events.test_start,
                "_listeners",
                getattr(common.events.test_start, "_handlers", []),
            )
            listeners = getattr(
                common.events.test_stop,
                "_listeners",
                getattr(common.events.test_stop, "_handlers", []),
            )
            before_start = len(start_listeners)
            before_count = len(listeners)
            prev_installed = rt._hooks_installed
            rt._hooks_installed = False
            try:
                with (
                    mock.patch.dict(
                        os.environ,
                        {
                            "SCALE_LOAD_OUT": str(load_out),
                            "SCALE_HANDOFF_OUT": str(bad_handoff),
                        },
                    ),
                    mock.patch.object(
                        rt.collector,
                        "write_outputs",
                        side_effect=OSError("disk full on handoff"),
                    ),
                ):
                    rt.install_locust_hooks()
                    added = listeners[before_count:]
                    try:
                        with self.assertRaises(OSError):
                            added[0](fake_env)
                    finally:
                        del start_listeners[before_start:]
                        del listeners[before_count:]
            finally:
                rt._hooks_installed = prev_installed
            self.assertEqual(fake_env.process_exit_code, 1)

    def test_output_write_failure_prints_structured_error_on_healthy_run(self) -> None:
        smoke.reset_smoke_state()
        rt = smoke.runtime
        self._configure_hold(rt, [_sample_org(0)])
        rt.collector.record_request(
            name="smoke_completed_job",
            request_class="write",
            elapsed_ms=10.0,
        )
        smoke._note_smoke_completed()
        with tempfile.TemporaryDirectory() as tmp:
            load_out = pathlib.Path(tmp) / "load.json"
            handoff_out = pathlib.Path(tmp) / "load-handoff.json"
            fake_env = type("Env", (), {"process_exit_code": 0})()
            start_listeners = getattr(
                common.events.test_start,
                "_listeners",
                getattr(common.events.test_start, "_handlers", []),
            )
            listeners = getattr(
                common.events.test_stop,
                "_listeners",
                getattr(common.events.test_stop, "_handlers", []),
            )
            before_start = len(start_listeners)
            before_count = len(listeners)
            prev_installed = rt._hooks_installed
            rt._hooks_installed = False
            stderr_buf = io.StringIO()
            try:
                with (
                    mock.patch.dict(
                        os.environ,
                        {
                            "SCALE_LOAD_OUT": str(load_out),
                            "SCALE_HANDOFF_OUT": str(handoff_out),
                        },
                    ),
                    mock.patch.object(
                        rt.collector,
                        "write_outputs",
                        side_effect=PermissionError(
                            13, "Permission denied", str(load_out)
                        ),
                    ),
                    mock.patch("sys.stderr", stderr_buf),
                ):
                    rt.install_locust_hooks()
                    added = listeners[before_count:]
                    try:
                        with self.assertRaises(PermissionError):
                            added[0](fake_env)
                    finally:
                        del start_listeners[before_start:]
                        del listeners[before_count:]
            finally:
                rt._hooks_installed = prev_installed
            self.assertIn(
                "scale_locust output write failed (smoke): PermissionError:",
                stderr_buf.getvalue(),
            )
            self.assertIn("Permission denied", stderr_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
