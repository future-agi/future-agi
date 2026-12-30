"""The time boundary cases the dashboard's own tests read from a fixture."""

import json
from copy import deepcopy
from datetime import timedelta, timezone
from pathlib import Path

from tracer.serializers.dashboard import DashboardTimeRangeSerializer
from tracer.tests.test_derived_metric_dashboard_context import (
    produce,
    saved_observation,
)


def timestamp_oracle():
    """Independent Python/actual serializer+integration oracle, not JS arithmetic."""
    cases = []
    for point in (
        "2026-10-26T00:00:00.000001Z",
        "2026-10-26T00:00:00.999999Z",
        "2024-02-29T23:59:59.123456-07:00",
        "2026-01-01T00:00:00.000001+05:45",
        "1969-12-31T23:59:59.999999Z",
        "2026-11-01T01:30:00.000001-08:00",
        "2026-03-08T03:00:00.000001-07:00",
        "2026-10-26T00:00:00.0000019+00:00",
    ):
        for boundary in ("start", "end"):
            for delta in (-1, 0, 1):
                run, row, config = saved_observation()
                parsed_point = DashboardTimeRangeSerializer(
                    data={"custom_start": point, "custom_end": point}
                )
                assert parsed_point.is_valid(), parsed_point.errors
                observed = parsed_point.validated_data["custom_end"]
                run.window_start = observed - timedelta(days=1)
                run.window_end = observed
                # Offsets cross calendar days, and input offsets differ from the
                # canonical serializer's UTC output. Both must compare equally.
                edge = (
                    (observed + timedelta(microseconds=delta))
                    .astimezone(timezone(timedelta(hours=5, minutes=30)))
                    .isoformat()
                )
                start = (
                    edge
                    if boundary == "start"
                    else (observed - timedelta(days=1)).isoformat()
                )
                end = (
                    edge
                    if boundary == "end"
                    else (observed + timedelta(days=1)).isoformat()
                )
                serializer = DashboardTimeRangeSerializer(
                    data={"custom_start": start, "custom_end": end}
                )
                assert serializer.is_valid(), serializer.errors
                config = deepcopy(config)
                config["time_range"] = serializer.validated_data
                output, reader = produce(run, row, config)
                included = (
                    serializer.validated_data["custom_start"]
                    <= observed
                    <= serializer.validated_data["custom_end"]
                )
                assert bool(output["metrics"][0]["series"][0]["data"]) == included
                assert reader.call_count == int(included)
                cases.append(
                    {
                        "input_point": point,
                        "boundary": boundary,
                        "delta_us": delta,
                        "config": {"metrics": config["metrics"]},
                        "saved_run": output["metrics"][0]["derived_context"]["run"],
                        "range": {"start": start, "end": end},
                        "serialized_range": {
                            "start": serializer.data["custom_start"],
                            "end": serializer.data["custom_end"],
                        },
                        "included": included,
                    }
                )
    return cases


def test_timestamp_fixture_equals_actual_serializer_and_producer():
    fixture = Path(__file__).resolve().parents[3] / (
        "frontend/src/sections/dashboards/__tests__/fixtures/preciseBoundaryCases.json"
    )
    assert json.loads(fixture.read_text()) == timestamp_oracle()
