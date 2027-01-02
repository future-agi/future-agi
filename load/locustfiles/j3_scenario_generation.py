"""Journey 3: Scenario generation, add-rows, add-columns, and status polling."""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any

try:
    from load.locustfiles import common
except ImportError:  # pragma: no cover - when invoked directly via locust -f
    import common  # type: ignore[no-redef]

JOURNEY = "j3"
TERMINAL_SCENARIO_STATES = frozenset({"Completed", "Failed", "Error", "Cancelled"})

runtime = common.JourneyRuntime(JOURNEY)
runtime.install_locust_hooks()


class Journey3Shape(common.ScaleLoadTestShape):
    journey = JOURNEY


def extract_scenario_id(body: bytes) -> str | None:
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if isinstance(data, dict):
        scenario = data.get("scenario")
        if isinstance(scenario, dict) and scenario.get("id"):
            return str(scenario["id"])
        if data.get("id"):
            return str(data["id"])
    return None


def extract_scenario_status(body: bytes) -> str | None:
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if isinstance(data, dict):
        if isinstance(data.get("status"), str):
            return data["status"]
        nested = data.get("result")
        if isinstance(nested, dict) and isinstance(nested.get("status"), str):
            return nested["status"]
    return None


def build_create_scenario_payload(org: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": f"scale-scn-{uuid.uuid4().hex[:12]}",
        "description": "Synthetic scale scenario generation",
        "kind": "dataset",
        "dataset_id": str(org["scenario_dataset_id"]),
        "no_of_rows": 10,
        "source_type": "agent_definition",
    }
    if org.get("agent_definition_id"):
        payload["agent_definition_id"] = str(org["agent_definition_id"])
    return payload


class ScenarioGenerationUser(common.ScaleUserBase):
    runtime = runtime
    wait_time = common.between(1.0, 2.5)

    def _poll_scenario(self, scenario_id: str, headers: dict[str, str]) -> None:
        max_polls = int(os.getenv("SCALE_J3_MAX_POLLS", "4"))
        poll_interval = float(os.getenv("SCALE_J3_POLL_INTERVAL_SECONDS", "1.5"))
        for _ in range(max_polls):
            p_status, p_body, _, _ = self.request_and_record(
                "GET",
                f"/simulate/scenarios/{scenario_id}/",
                name="j3_scenario_poll",
                request_class="read",
                headers=headers,
            )
            if (
                p_status == 200
                and extract_scenario_status(p_body) in TERMINAL_SCENARIO_STATES
            ):
                break
            if poll_interval > 0:
                time.sleep(poll_interval)

    @common.task(2)
    def create_scenario(self) -> None:
        if not self.org.get("scenario_dataset_id"):
            return
        headers = common.api_key_headers(self.org)
        status, body, _, _ = self.request_and_record(
            "POST",
            "/simulate/scenarios/create/",
            name="j3_scenario_create",
            request_class="write",
            headers=headers,
            json_body=build_create_scenario_payload(self.org),
        )
        if status in (200, 201, 202):
            scenario_id = extract_scenario_id(body)
            if scenario_id:
                self._poll_scenario(scenario_id, headers)

    @common.task(2)
    def add_rows(self) -> None:
        scenario_id = str(self.org.get("scenario_id") or "")
        if not scenario_id:
            return
        headers = common.api_key_headers(self.org)
        status, _, _, _ = self.request_and_record(
            "POST",
            f"/simulate/scenarios/{scenario_id}/add-rows/",
            name="j3_scenario_add_rows",
            request_class="write",
            headers=headers,
            json_body={
                "num_rows": 10,
                "description": "Synthetic scale row batch",
            },
        )
        if status in (200, 201, 202):
            self._poll_scenario(scenario_id, headers)

    @common.task(1)
    def add_columns(self) -> None:
        scenario_id = str(self.org.get("scenario_id") or "")
        if not scenario_id:
            return
        headers = common.api_key_headers(self.org)
        col_name = f"sc_{uuid.uuid4().hex[:10]}"
        status, _, _, _ = self.request_and_record(
            "POST",
            f"/simulate/scenarios/{scenario_id}/add-columns/",
            name="j3_scenario_add_columns",
            request_class="write",
            headers=headers,
            json_body={
                "columns": [
                    {
                        "name": col_name,
                        "data_type": "text",
                        "description": "Synthetic scale generated column",
                    }
                ]
            },
        )
        if status in (200, 201, 202):
            self._poll_scenario(scenario_id, headers)
