"""Measure one full-limit file usage GET without enforcing a latency target."""

import os
from collections import defaultdict
from contextlib import suppress
from time import perf_counter
from uuid import uuid4

import pytest

from model_hub.services.skills_hub import runtime_api
from model_hub.tests.skills_hub import test_runtime_files_scale as scale
from tracer.tests.test_skill_filters import insert_rows
from tracer.utils.skill_files_read import DROPPED_COUNT_KEY, MAX_ENTRIES

pytestmark = [pytest.mark.django_db, pytest.mark.integration]
file_usage = scale.file_usage
live_service = scale.live_service
project = scale.project
publish_versions = scale.publish_versions
runtime_ch = scale.runtime_ch


@pytest.fixture
def full_limit_usage(publish_versions, project, live_service, file_usage):
    # Match the scale test's physical batches, including repeated logical loads.
    [version] = publish_versions(1, MAX_ENTRIES)
    traces = [str(uuid4()) for _ in range(64)]

    def batch(i):
        row = scale.file_load(
            project,
            version,
            range(MAX_ENTRIES),
            trace=traces[i % len(traces)],
            id=f"{i + 1:08x}",
        )
        row["span_attributes"][DROPPED_COUNT_KEY] = 1
        return row

    insert_rows(live_service, (batch(i) for i in range(8192)))
    return file_usage


def _report(record_property, measurements):
    values = {name: round(value, 3) for name, value in measurements.items()}
    for name, value in values.items():
        record_property(name, value)

    # Also surface the numbers without relying on xUnit consumers retaining
    # testcase properties or on the worker's captured stdout being displayed.
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        line = " ".join(f"{name}={value}" for name, value in values.items())
        with suppress(OSError), open(summary, "a", encoding="utf-8") as output:
            output.write(f"File usage (8192 x 32): `{line}`\n")


@pytest.mark.exclusive
def test_file_usage_full_limit_budget_probe(
    full_limit_usage, monkeypatch, record_property
):
    measurements: defaultdict[str, float] = defaultdict(float)
    service = runtime_api.V2AnalyticsQueryService  # Installed by live_service.
    execute = service.execute_ch_query
    file_groups = runtime_api.file_groups
    metrics = runtime_api.RuntimeFacts.metrics

    class ProbeDeadline(runtime_api.ReadDeadline):
        @classmethod
        def start(cls, total_ms, **kwargs):
            # Keep the real clock, but allow the entire CI test watchdog window.
            return super().start(max(total_ms, 600_000), **kwargs)

    def timed_query(self, sql, params, **kwargs):
        # Include every discovery and replay page, including result decoding.
        started = perf_counter()
        result = execute(self, sql, params, **kwargs)
        elapsed = (perf_counter() - started) * 1000
        measurements["ch_fetch_ms"] += elapsed
        measurements["ch_calls"] += 1
        measurements["ch_rows"] += result.row_count
        if "skill_page_size" in params:
            measurements["ch_discovery_ms"] += elapsed
        elif "skill_replay_keys" in params:
            measurements["ch_replay_ms"] += elapsed
        else:
            measurements["ch_other_ms"] += elapsed
        return result

    def timed_groups(facts, groups):
        measurements["before_groups_ms"] = facts.session.deadline.elapsed_ms()
        started = perf_counter()
        result = file_groups(facts, groups)
        measurements["file_groups_ms"] = (perf_counter() - started) * 1000
        return result

    def track_metrics(self, loads):
        # The final admission check is earlier than the end of the HTTP read.
        measurements["last_metrics_check_ms"] = self.session.deadline.elapsed_ms()
        measurements["metrics_calls"] += 1
        return metrics(self, loads)

    monkeypatch.setattr(runtime_api, "ReadDeadline", ProbeDeadline)
    monkeypatch.setattr(service, "execute_ch_query", timed_query)
    monkeypatch.setattr(runtime_api, "file_groups", timed_groups)
    monkeypatch.setattr(runtime_api.RuntimeFacts, "metrics", track_metrics)

    started = perf_counter()
    response = full_limit_usage()
    measurements["full_read_ms"] = (perf_counter() - started) * 1000
    measurements["non_ch_ms"] = (
        measurements["full_read_ms"] - measurements["ch_fetch_ms"]
    )
    _report(record_property, measurements)

    # A short-circuited read is not a measurement of the full workload.
    result = scale.page(response)
    assert result["summary"]["files_read"]["dropped_reads"] == 8192
    assert len(result["rows"]) == MAX_ENTRIES
