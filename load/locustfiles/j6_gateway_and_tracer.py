"""Journey 6: Gateway chat completions overhead + fi-collector span ingest."""

from __future__ import annotations

import os

try:
    from load.locustfiles import common
except ImportError:  # pragma: no cover - when invoked directly via locust -f
    import common  # type: ignore[no-redef]

JOURNEY = "j6"

runtime = common.JourneyRuntime(JOURNEY)
runtime.install_locust_hooks()


class Journey6Shape(common.ScaleLoadTestShape):
    journey = JOURNEY


def gateway_base_url() -> str:
    return common.validate_target_url(
        os.getenv("SCALE_GATEWAY_URL", "http://agentcc-gateway:8080")
    )


def collector_base_url() -> str:
    return common.validate_target_url(
        os.getenv("SCALE_COLLECTOR_URL", "http://fi-collector:4318")
    )


class GatewayAndTracerUser(common.ScaleUserBase):
    runtime = runtime
    wait_time = common.between(0.2, 0.8)

    @common.task(3)
    def chat_completion(self) -> None:
        # Raw end-to-end latency includes mock-llm delay, so this row uses class "other"
        # while per-request gateway overhead is recorded in series.gateway_overhead_ms.
        gw_url = gateway_base_url()
        hdrs = common.gateway_headers(self.org)
        self.runtime.ensure_gateway_verified(gw_url, headers=hdrs)
        self.request_and_record(
            "POST",
            "/v1/chat/completions",
            base_url=gw_url,
            name="j6_gateway_chat_completions",
            request_class="other",
            headers=hdrs,
            json_body={
                "model": "gpt-4o-mini",
                "messages": [
                    {"role": "user", "content": "scale gateway completion probe"}
                ],
                "max_tokens": 16,
            },
            series_kind="gateway_overhead_ms",
        )

    @common.task(2)
    def ingest_spans(self) -> None:
        if not self.org.get("api_key"):
            return
        project_name = str(self.org.get("project_name") or "scale-observe")
        self.request_and_record(
            "POST",
            "/v1/traces",
            base_url=collector_base_url(),
            name="j6_otlp_span_ingest",
            request_class="span_ingest",
            headers=common.api_key_headers(self.org),
            json_body=common.build_otlp_trace_payload(project_name=project_name),
        )
