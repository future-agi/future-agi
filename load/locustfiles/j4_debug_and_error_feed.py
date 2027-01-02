"""Journey 4: Debug Failures + Error Feed noisy-neighbor isolation and fairness."""

from __future__ import annotations

import os
import time

try:
    from load.locustfiles import common
except ImportError:  # pragma: no cover - when invoked directly via locust -f
    import common  # type: ignore[no-redef]

JOURNEY = "j4"

runtime = common.JourneyRuntime(JOURNEY)
runtime.install_locust_hooks()


class Journey4Shape(common.ScaleLoadTestShape):
    journey = JOURNEY


def collector_base_url() -> str:
    return common.validate_target_url(
        os.getenv("SCALE_COLLECTOR_URL", "http://fi-collector:4318")
    )


class NoisyNeighborErrorFeedUser(common.ScaleUserBase):
    runtime = runtime
    wait_time = common.between(0.4, 1.2)

    def _fairness_kind(self) -> str | None:
        if self.org_role != "normal":
            return None
        if self.runtime.collector.in_quiet_window():
            return "quiet"
        if self.runtime.collector.current_phase() == "hold":
            return "normal"
        return None

    def _skip_for_quiet_window(self) -> bool:
        # Heavy org stays silent during ramp step 1 so normal orgs record a clean quiet baseline.
        if self.org_role == "heavy" and self.runtime.collector.in_quiet_window():
            time.sleep(0.5)
            return True
        return False

    @common.task(3)
    def ingest_error_feed_trace(self) -> None:
        if self._skip_for_quiet_window():
            return
        project_name = str(self.org.get("project_name") or "scale-observe")
        headers = common.api_key_headers(self.org)
        payload = common.build_otlp_trace_payload(
            project_name=project_name,
            span_name="scale.error_feed.root",
        )
        self.request_and_record(
            "POST",
            "/v1/traces",
            base_url=collector_base_url(),
            name=f"j4_trace_ingest_{self.org_role}",
            request_class="span_ingest",
            headers=headers,
            json_body=payload,
            fairness_kind=self._fairness_kind(),
        )

    @common.task(2)
    def trigger_and_poll_debug_analysis(self) -> None:
        if self._skip_for_quiet_window():
            return
        exec_id = str(self.org.get("debug_test_execution_id") or "")
        if not exec_id:
            return
        headers = common.api_key_headers(self.org)
        self.request_and_record(
            "POST",
            f"/simulate/test-executions/{exec_id}/debug-analysis/?force=true",
            name=f"j4_debug_analysis_trigger_{self.org_role}",
            request_class="write",
            headers=headers,
            json_body={},
            fairness_kind=self._fairness_kind(),
        )
        self.request_and_record(
            "GET",
            f"/simulate/test-executions/{exec_id}/debug-analysis/",
            name=f"j4_debug_analysis_poll_{self.org_role}",
            request_class="read",
            headers=headers,
        )

    @common.task(2)
    def poll_error_feed_issues(self) -> None:
        if self._skip_for_quiet_window():
            return
        project_id = str(self.org.get("project_id") or "")
        query = f"?project_id={project_id}" if project_id else ""
        headers = common.api_key_headers(self.org)
        self.request_and_record(
            "GET",
            f"/tracer/feed/issues/{query}",
            name=f"j4_error_feed_list_{self.org_role}",
            request_class="read",
            headers=headers,
            fairness_kind=self._fairness_kind(),
        )
