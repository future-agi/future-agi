"""Journey 5: Auth-token backed HarnessList, active runs, and workspace polling."""

from __future__ import annotations

try:
    from load.locustfiles import common
except ImportError:  # pragma: no cover - when invoked directly via locust -f
    import common  # type: ignore[no-redef]

JOURNEY = "j5"

runtime = common.JourneyRuntime(JOURNEY)
runtime.install_locust_hooks()


class Journey5Shape(common.ScaleLoadTestShape):
    journey = JOURNEY


class AuthListPollingUser(common.ScaleUserBase):
    runtime = runtime
    wait_time = common.constant_pacing(5.0)

    def _headers(self) -> dict[str, str]:
        return common.bearer_headers(self.org)

    @common.task(4)
    def poll_harness_environments(self) -> None:
        if not self.org.get("access_token"):
            return
        self.request_and_record(
            "GET",
            "/simulate/api/harness-environments/",
            name="j5_harness_environments_list",
            request_class="read",
            headers=self._headers(),
        )

    @common.task(3)
    def poll_active_runs(self) -> None:
        if not self.org.get("access_token"):
            return
        self.request_and_record(
            "GET",
            "/simulate/run-tests/active/",
            name="j5_active_runs_poll",
            request_class="read",
            headers=self._headers(),
        )

    @common.task(2)
    def poll_workspace_list(self) -> None:
        if not self.org.get("access_token"):
            return
        self.request_and_record(
            "GET",
            "/accounts/workspace/list/",
            name="j5_workspace_list",
            request_class="read",
            headers=self._headers(),
        )

    @common.task(2)
    def poll_run_tests_summary(self) -> None:
        if not self.org.get("access_token"):
            return
        self.request_and_record(
            "GET",
            "/simulate/api/run-tests/?limit=10&page=1&summary=true",
            name="j5_run_tests_list",
            request_class="read",
            headers=self._headers(),
        )
