from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from simulate.services.hosted_harness import (
    HostedHarnessError,
    _validate_provider_runtime,
    effective_max_executions_per_run,
)


class EffectiveMaxExecutionsAndRefusalTests(SimpleTestCase):
    """Run-plan limit reflects provider TTL and slots; refusal copy stays provider-neutral."""

    @override_settings(HARNESS_MAX_EXECUTIONS_PER_RUN=100)
    def test_effective_max_executions_caps_by_provider_ttl_and_slots(self):
        policy = SimpleNamespace(max_ttl_seconds=3600)
        payload = {"runtime": {"parallelism": 2}}
        with (
            patch(
                "simulate.services.hosted_sandbox.sandbox_runtime_policy",
                return_value=policy,
            ),
            patch(
                "simulate.services.hosted_harness.launch_snapshot_digest",
                return_value="sha256:abc",
            ),
            patch(
                "simulate.services.hosted_harness.admitted_slots",
                return_value=2,
            ),
        ):
            self.assertEqual(effective_max_executions_per_run(payload), 20)

    @override_settings(HARNESS_MAX_EXECUTIONS_PER_RUN=100)
    def test_effective_max_executions_returns_configured_when_ttl_unbounded(self):
        policy = SimpleNamespace(max_ttl_seconds=None)
        with patch(
            "simulate.services.hosted_sandbox.sandbox_runtime_policy",
            return_value=policy,
        ):
            self.assertEqual(effective_max_executions_per_run({}), 100)

    def test_validate_provider_runtime_refusal_omits_vendor_name(self):
        policy = SimpleNamespace(max_ttl_seconds=3600)
        with (
            patch(
                "simulate.services.hosted_sandbox.sandbox_runtime_policy",
                return_value=policy,
            ),
            self.assertRaises(HostedHarnessError) as ctx,
        ):
            _validate_provider_runtime(300, 7200, slots=2)

        err = ctx.exception
        self.assertEqual(err.code, "run_too_large")
        self.assertEqual(err.status_code, 400)
        self.assertIn("20 executions", err.message)
        self.assertNotIn("E2B", err.message)
        self.assertIn("sandbox runtime limit", err.message)

    @override_settings(HARNESS_MAX_EXECUTIONS_PER_RUN=100, HARNESS_MAX_WORLD_SLOTS=4)
    def test_effective_max_executions_uses_shared_benchmark_slots(self):
        policy = SimpleNamespace(max_ttl_seconds=3600)
        benchmark_env = SimpleNamespace(payload={})
        captured_payloads: list[dict] = []

        def fake_admitted(payload, _digest):
            captured_payloads.append(dict(payload))
            return int((payload.get("runtime") or {}).get("parallelism") or 1)

        with (
            patch(
                "simulate.services.hosted_sandbox.sandbox_runtime_policy",
                return_value=policy,
            ),
            patch(
                "simulate.services.public_benchmarks.benchmark_release_metadata",
                return_value={"benchmark": "locked"},
            ),
            patch(
                "simulate.services.hosted_harness.launch_snapshot_digest",
                return_value="sha256:bench",
            ),
            patch(
                "simulate.services.hosted_harness.admitted_slots",
                side_effect=fake_admitted,
            ),
        ):
            self.assertEqual(
                effective_max_executions_per_run(
                    {"runtime": {}}, environment=benchmark_env
                ),
                40,
            )

        self.assertEqual(captured_payloads[0]["runtime"]["parallelism"], 4)

    @override_settings(HARNESS_MAX_EXECUTIONS_PER_RUN=100)
    def test_run_plan_uses_selected_times_trials_for_scenario_count_cap(self):
        import inspect

        from simulate.views.harness_environment import HarnessEnvironmentViewSet

        policy = SimpleNamespace(max_ttl_seconds=3600)
        job = SimpleNamespace(
            payload={"scenario_count": 2, "runtime": {"parallelism": 4}},
            organization_id="org-1",
            workspace_id="ws-1",
        )
        request = SimpleNamespace(
            validated_query_data={"trials": 11},
            user=SimpleNamespace(id="u-1"),
        )
        view = HarnessEnvironmentViewSet()
        captured_payloads: list[dict] = []

        def fake_admitted(payload, _digest):
            captured_payloads.append(dict(payload))
            count = int(payload.get("scenario_count") or 1)
            parallelism = int((payload.get("runtime") or {}).get("parallelism") or 1)
            return min(count, parallelism)

        run_plan_fn = inspect.unwrap(HarnessEnvironmentViewSet.run_plan)
        with (
            patch.object(view, "_job", return_value=job),
            patch(
                "simulate.views.harness_environment.refuse_coding_agent_split",
                return_value=None,
            ),
            patch(
                "simulate.views.harness_environment._held_back_from",
                return_value=frozenset(),
            ),
            patch(
                "simulate.services.hosted_harness.exclude_from_suite",
                return_value=["s1", "s2"],
            ),
            patch(
                "simulate.services.harness_versioning.run_warnings.preview_run",
                return_value={"scenario_keys": ["s1", "s2"]},
            ),
            patch(
                "simulate.services.hosted_sandbox.sandbox_runtime_policy",
                return_value=policy,
            ),
            patch(
                "simulate.services.public_benchmarks.benchmark_release_metadata",
                return_value=None,
            ),
            patch(
                "simulate.services.hosted_harness.launch_snapshot_digest",
                return_value="sha256:run-plan",
            ),
            patch(
                "simulate.services.hosted_harness.admitted_slots",
                side_effect=fake_admitted,
            ),
        ):
            response = run_plan_fn(view, request, pk="env-1")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["calls"], 22)
        self.assertEqual(response.data["max_executions"], 40)
        self.assertEqual(captured_payloads[0]["scenario_count"], 22)
