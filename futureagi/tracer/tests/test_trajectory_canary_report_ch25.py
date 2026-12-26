"""``trajectory_canary_report`` and its hourly schedule.

Live ClickHouse 25.3 (private database with 040 and the Go contract
fixtures, re-timed into the report window), every statement sent with
``readonly=2`` and recorded:

- a planted reference to a missing item is reported (and one in a span
  younger than the readers' fresh-miss window is not);
- the contract fixtures alone report zero: every reference resolves and
  every sampled side hydrates with a matching checksum;
- every statement is a SELECT.

Without ClickHouse: the collector /healthz counters read from a real HTTP
server (rates, deltas between scrapes, memory, dead-letter), an unhealthy or
missing pod alerts, an hour with nothing deduplicated is not clean,
unavailable sections alert, the scheduled report does no I/O while
unconfigured, the schedule is registered, and alerts are routed with their
responses.

Postgres (EE usage log): the billing section's figures from real rows, every
usage-log statement bounded by an organisation or primary-key predicate, and
a scan that does not reach the window's start alerting.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from tracer.services.clickhouse.v2 import trajectory_canary as canary
from tracer.tests.trajectory_ops_support import owned_schema_database

CONTRACT_DIR = Path(__file__).parent / "fixtures" / "trajectory_contract"
SELECT_ONLY = re.compile(r"^\s*SELECT\b", re.I)
MISSING_HASH = "deadbeef" * 4


class Recorder:
    def __init__(self, native):
        self.native = native
        self.statements: list[str] = []

    def __call__(self, sql, params=None):
        self.statements.append(sql)
        return list(self.native.execute(sql, params or {}, settings={"readonly": 2}))


def _jsonl(name: str) -> list[dict]:
    with (CONTRACT_DIR / name).open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _ts(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")


def _retimed(rows: list[dict], at: datetime) -> list[dict]:
    out = []
    for row in rows:
        row = dict(row)
        row["start_time"] = row["end_time"] = row["created_at"] = _ts(at)
        out.append(row)
    return out


def _insert(http, table: str, rows: list[dict]) -> None:
    http.raw_insert(
        table,
        # ensure_ascii=False: the hydrator checks the exact stored bytes.
        insert_block="\n".join(
            json.dumps(r, ensure_ascii=False) for r in rows
        ).encode(),
        fmt="JSONEachRow",
    )


def _load_contract(http, at: datetime) -> tuple[str, list[dict]]:
    spans = _retimed(_jsonl("spans.jsonl"), at)
    _insert(http, "trajectory_items", _jsonl("items.jsonl"))
    _insert(http, "spans", spans)
    project = spans[0]["project_id"]
    return project, [s for s in spans if s.get("payload_encoding") == "items_v1"]


def _planted(template: dict, at: datetime, missing_hash: str = MISSING_HASH) -> dict:
    row = dict(template)
    row["id"] = uuid.uuid4().hex[:16]
    hashes = list(row["input_item_hashes"])
    hashes[-1] = missing_hash
    row["input_item_hashes"] = hashes
    row["start_time"] = row["end_time"] = row["created_at"] = _ts(at)
    return row


def _clean_healthz(_address, _port):
    return {
        "status": "ok",
        "trajectory": {
            "stats": {
                "mode": "canary",
                "gate": "open",
                "extracted_spans": 1000,
                "inline_fallback_spans": {"gate_closed": 0, "items_failed": 0},
                "seen": {"redis_ops": 500, "redis_errors": 0},
            },
            "process_start_unix": 1,
            "go_memory_total_bytes": 100,
            "go_memory_limit_bytes": 1000,
            "dead_letter_bytes": 0,
        },
    }


def _redis_info():
    return {
        "used_memory": 10 << 20,
        "maxmemory": 384 << 20,
        "maxmemory_policy": "volatile-lru",
    }


def _build(execute, project):
    return canary.build_report(
        execute=execute,
        projects=[project],
        healthz_targets=[("127.0.0.1", 9464)],
        fetch=_clean_healthz,
        include_billing=False,
        redis_info=_redis_info,
    )[0]


def _flush_logs(native):
    # The report reads system.query_log, which ClickHouse creates on its first
    # flush.
    native.execute("SYSTEM FLUSH LOGS")


@pytest.mark.integration
def test_planted_unresolved_ref_is_reported():
    with owned_schema_database("test_traj_canary_", with_040=True) as (
        _db,
        http,
        native,
    ):
        now = datetime.now(UTC)
        project, extracted = _load_contract(http, now - timedelta(minutes=30))
        template = extracted[0]
        _insert(
            http,
            "spans",
            [
                _planted(template, now - timedelta(minutes=30)),
                # Inside the fresh-miss window (replica lag to a reader), with
                # a different missing key: not counted.
                _planted(template, now - timedelta(minutes=2), "feedface" * 4),
            ],
        )
        _flush_logs(native)
        report = _build(Recorder(native), project)
        refs = report.sections["projects"][project]["unresolved_refs"]
        assert refs["unresolved"] == 1, refs
        codes = [a.code for a in report.alerts]
        assert "unresolved_refs" in codes
        assert "checksum_mismatch" not in codes  # the miss is a missing item
        assert not report.clean


@pytest.mark.integration
def test_clean_db_reports_zero():
    with owned_schema_database("test_traj_canary_", with_040=True) as (
        _db,
        http,
        native,
    ):
        project, extracted = _load_contract(
            http, datetime.now(UTC) - timedelta(minutes=30)
        )
        _flush_logs(native)
        report = _build(Recorder(native), project)
        row = report.sections["projects"][project]
        assert row["unresolved_refs"]["unresolved"] == 0
        assert row["unresolved_refs"]["references"] > 0
        sample = row["hydration_sample"]
        assert sample["spans"] == len(extracted)
        assert sample["sides_unavailable"] == 0
        assert sample["spans_checksum_or_envelope_failed"] == 0
        assert sample["sides_hydrated"] > 0
        assert row["encoding_counts"]["items_v1"] == len(extracted)
        assert report.clean, report.as_dict()["alerts"]


@pytest.mark.integration
def test_command_is_select_only():
    with owned_schema_database("test_traj_canary_", with_040=True) as (
        _db,
        http,
        native,
    ):
        now = datetime.now(UTC)
        project, extracted = _load_contract(http, now - timedelta(minutes=30))
        _insert(http, "spans", [_planted(extracted[0], now - timedelta(minutes=30))])
        _flush_logs(native)
        execute = Recorder(native)
        report = _build(execute, project)
        offending = [s for s in execute.statements if not SELECT_ONLY.match(s)]
        assert execute.statements and not offending, offending
        unavailable = [
            name
            for name, value in report.sections.items()
            if isinstance(value, dict) and value.get("status") == "unavailable"
        ]
        assert not unavailable, unavailable


# --------------------------------------------------------------------------- #
# Collectors, sections, schedule, routing
# --------------------------------------------------------------------------- #


class _Healthz(BaseHTTPRequestHandler):
    body: dict = {}
    status = 200

    def do_GET(self):  # noqa: N802
        payload = json.dumps(type(self).body).encode()
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def healthz_server():
    server = HTTPServer(("127.0.0.1", 0), _Healthz)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _section(
    extracted, inline, ops, errors, *, start=100, memory=100, limit=1000, dead=0
):
    return {
        "status": "ok",
        "trajectory": {
            "stats": {
                "mode": "canary",
                "gate": "open",
                "extracted_spans": extracted,
                "inline_fallback_spans": {"gate_closed": inline, "items_failed": 0},
                "items_insert_failures": 0,
                "seen": {"redis_ops": ops, "redis_errors": errors},
            },
            "process_start_unix": start,
            "go_memory_total_bytes": memory,
            "go_memory_limit_bytes": limit,
            "dead_letter_bytes": dead,
        },
    }


def test_report_reads_collector_healthz_counters(healthz_server):
    port = healthz_server.server_address[1]
    targets = [("127.0.0.1", port)]
    _Healthz.status = 503  # /healthz keeps its body while writes fail
    _Healthz.body = _section(1000, 20, 1000, 20, memory=900, dead=42)
    first, state = canary.collectors(targets, None)
    (pod,) = first["pods"]
    assert pod["basis"] == "lifetime"
    assert pod["inline_fallback_rate"] == 0.02
    assert pod["seen_redis_error_rate"] == 0.02
    assert pod["memory_fraction"] == 0.9
    assert pod["dead_letter_bytes"] == 42

    # The next scrape of the same process: rates over the interval only.
    _Healthz.status = 200
    _Healthz.body = _section(2000, 20, 2000, 20)
    second, _ = canary.collectors(targets, state)
    (pod,) = second["pods"]
    assert pod["basis"] == "since_last_report"
    assert pod["extracted_spans"] == 1000
    assert pod["inline_fallback_rate"] == 0.0
    assert pod["seen_redis_error_rate"] == 0.0

    # A restarted pod (new process start) falls back to its lifetime.
    _Healthz.body = _section(10, 0, 10, 0, start=200)
    third, _ = canary.collectors(targets, state)
    assert third["pods"][0]["basis"] == "lifetime"

    # Alerts from the collector section.
    _Healthz.body = _section(1000, 20, 1000, 20, memory=900, dead=42)
    execute = MagicMock(side_effect=_empty_ch)
    report, _ = canary.build_report(
        execute=execute, projects=[], healthz_targets=targets, include_billing=False
    )
    codes = {a.code for a in report.alerts}
    assert {
        "inline_fallback_rate",
        "seen_redis_error_rate",
        "collector_memory",
        "dead_letter_not_empty",
    } <= codes


def _empty_ch(sql, params=None):
    if "now64" in sql:
        return [(int(datetime.now(UTC).timestamp() * 1_000_000),)]
    if "quantileIf" in sql:
        return [(0, 0, float("nan"))]
    return []


def test_collector_without_trajectory_section_alerts(healthz_server):
    _Healthz.status = 200
    _Healthz.body = {"status": "ok"}
    report, _ = canary.build_report(
        execute=MagicMock(side_effect=_empty_ch),
        projects=[],
        healthz_targets=[("127.0.0.1", healthz_server.server_address[1])],
        include_billing=False,
    )
    assert "collector_not_wired" in {a.code for a in report.alerts}


def test_unavailable_sections_alert_and_are_never_zero():
    def broken(sql, params=None):
        if "system.parts" in sql:
            raise RuntimeError("no grant")
        return _empty_ch(sql, params)

    report, _ = canary.build_report(execute=broken, projects=[], include_billing=False)
    unavailable = {
        a.detail.get("section")
        for a in report.alerts
        if a.code == "section_unavailable"
    }
    assert {"items_storage", "collectors"} <= unavailable
    assert report.sections["items_storage"]["status"] == "unavailable"
    assert not report.clean


def test_scheduled_report_is_noop_without_projects():
    def no_io(*args, **kwargs):
        raise AssertionError("the unconfigured report must not open a connection")

    with (
        override_settings(FI_TRAJECTORY_CANARY_PROJECTS=""),
        patch.object(canary, "open_readonly_executor", no_io),
        patch("tracer.services.trajectory_seen_contract.open_seen_redis", no_io),
        patch.object(canary, "fetch_healthz", no_io),
    ):
        assert canary.run_scheduled() == {"status": "disabled"}

    from tracer.tasks.trajectory_canary import trajectory_canary_report

    with (
        override_settings(FI_TRAJECTORY_CANARY_PROJECTS=""),
        patch.object(canary, "open_readonly_executor", no_io),
    ):
        assert trajectory_canary_report._original_func() == {"status": "disabled"}


def test_canary_schedule_is_registered_hourly():
    import tracer.tasks  # noqa: F401  registers the drop-in activities
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
    from tfc.temporal.schedules import ALL_SCHEDULES, TRACER_SCHEDULES

    (schedule,) = [
        s for s in ALL_SCHEDULES if s.schedule_id == "trajectory-canary-report"
    ]
    assert schedule in TRACER_SCHEDULES
    assert schedule.activity_name == "tracer.trajectory_canary_report"
    assert schedule.interval_seconds == 3600
    assert schedule.queue == "tasks_s"
    assert _ACTIVITY_REGISTRY["tracer.trajectory_canary_report"]["queue"] == "tasks_s"


def test_parse_projects_and_targets():
    pid = str(uuid.uuid4())
    assert canary.parse_projects(f" {pid.upper()} ,, {pid}") == [pid]
    with pytest.raises(ValueError):
        canary.parse_projects("not-a-uuid")
    assert canary.parse_targets("fi-collector-admin:9464, [::1]:9500") == [
        ("fi-collector-admin", 9464),
        ("::1", 9500),
    ]
    with pytest.raises(ValueError):
        canary.parse_targets("fi-collector-admin")


def test_alerts_are_routed_with_the_stop_button():
    report = canary.CanaryReport(window_s=3600, projects=["p"])
    assert canary.route_alerts(report) is False  # clean: nothing posted
    report.alerts.append(canary.Alert("unresolved_refs", {"count": 2}))
    text = canary.alert_text(report)
    assert "unresolved_refs (count=2)" in text
    assert canary.ALERT_RESPONSE in text
    with patch("slack_sdk.webhook.WebhookClient") as client:
        assert canary.route_alerts(report, webhook="https://hooks.example.invalid/x")
    client.return_value.send.assert_called_once()
    with patch("analytics.utils.mixpanel_slack_notfy") as notify:
        assert canary.route_alerts(report)
    notify.assert_called_once()


def test_redis_memory_and_canary_only_billing_alerts():
    """Redis over 85% of maxmemory alerts. Dedup billing for an organisation
    outside the canary alerts only while every collector is in canary mode
    (with dedup on everywhere it is expected)."""
    bill = {
        "status": "ok",
        "events_storing_more_than_raw": 0,
        "dedup_billing_outside_canary": ["org-x"],
        "outside_scan": {"window_covered": True, "oldest_scanned": None},
        "tracing_events_with_dedup_properties": 0,
    }

    def healthz(mode):
        def fetch(_address, _port):
            body = _clean_healthz(_address, _port)
            body["trajectory"]["stats"]["mode"] = mode
            return body

        return fetch

    def report_for(mode, info):
        with patch.object(canary, "billing", lambda projects, since: bill):
            return canary.build_report(
                execute=MagicMock(side_effect=_empty_ch),
                projects=[],
                healthz_targets=[("127.0.0.1", 9464)],
                fetch=healthz(mode),
                redis_info=lambda: info,
            )[0]

    full = {"used_memory": 90, "maxmemory": 100, "maxmemory_policy": "volatile-lru"}
    report = report_for("canary", full)
    codes = {a.code for a in report.alerts}
    assert {"seen_redis_memory", "dedup_billing_outside_canary"} <= codes
    assert report.sections["seen_redis_memory"]["maxmemory_policy"] == "volatile-lru"
    report = report_for("on", {"used_memory": 90, "maxmemory": 0})
    codes = {a.code for a in report.alerts}
    assert "dedup_billing_outside_canary" not in codes
    # No maxmemory: no fraction to compare, so no memory alert here (the
    # collector's own budget refusals show up as seen_store_over_budget).
    assert "seen_redis_memory" not in codes
    assert report.sections["seen_redis_memory"]["fraction"] is None


def test_seen_store_budget_skips_alert(healthz_server):
    _Healthz.status = 200
    body = _section(1000, 0, 1000, 0)
    body["trajectory"]["stats"]["seen"]["budget_skips"] = 7
    _Healthz.body = body
    report, _ = canary.build_report(
        execute=MagicMock(side_effect=_empty_ch),
        projects=[],
        healthz_targets=[("127.0.0.1", healthz_server.server_address[1])],
        include_billing=False,
        redis_info=_redis_info,
    )
    (alert,) = [a for a in report.alerts if a.code == "seen_store_over_budget"]
    assert alert.detail["skips"] == 7


def _report_with(fetch, *, projects=(), min_pods=0, targets=(("127.0.0.1", 9464),)):
    return canary.build_report(
        execute=MagicMock(side_effect=_empty_ch),
        projects=list(projects),
        healthz_targets=list(targets),
        fetch=fetch,
        include_billing=False,
        redis_info=_redis_info,
        min_pods=min_pods,
    )[0]


def test_unhealthy_pod_alerts(healthz_server):
    """/healthz answers 503 with status "unhealthy" while most insert batches
    fail; the pod is still read (the headless Service publishes not-ready
    pods) and its verdict alerts."""
    _Healthz.status = 503
    body = _section(1000, 0, 1000, 0)
    body["status"] = "unhealthy"
    _Healthz.body = body
    report = _report_with(
        canary.fetch_healthz, targets=[("127.0.0.1", healthz_server.server_address[1])]
    )
    (alert,) = [a for a in report.alerts if a.code == "collector_unhealthy"]
    assert alert.detail["health"] == "unhealthy"
    assert canary.alert_response("collector_unhealthy") == canary.ALERT_RESPONSE
    assert not report.clean


def test_fewer_pods_than_expected_alerts():
    report = _report_with(_clean_healthz, min_pods=2)
    (alert,) = [a for a in report.alerts if a.code == "collector_pods_missing"]
    assert alert.detail == {"resolved": 1, "expected": 2}
    assert report.sections["collectors"]["resolved"] == 1
    assert "collector_pods_missing" not in {
        a.code for a in _report_with(_clean_healthz, min_pods=1).alerts
    }
    assert _report_with(_clean_healthz).clean  # 0: not checked


def test_an_hour_without_dedup_is_not_clean():
    """A gate that is not open, no extracted span on any pod, or a canary
    project without items_v1 spans: nothing was checked, so the hour is not
    clean, and the response is not --close."""

    def closed(_address, _port):
        body = _clean_healthz(_address, _port)
        body["trajectory"]["stats"].update(
            gate="closed", gate_reason="gate_key_missing", extracted_spans=0
        )
        return body

    project = str(uuid.uuid4())
    report = _report_with(closed, projects=[project])
    codes = {a.code for a in report.alerts}
    assert {
        "collector_gate_not_open",
        "no_extracted_spans",
        "no_items_v1_spans",
    } <= codes
    (gate,) = [a for a in report.alerts if a.code == "collector_gate_not_open"]
    assert gate.detail["reason"] == "gate_key_missing"
    (items,) = [a for a in report.alerts if a.code == "no_items_v1_spans"]
    assert items.detail == {"project": project, "inline": 0}
    assert not report.clean
    out = report.as_dict()
    assert out["responses"] == [canary.NO_EVIDENCE_RESPONSE]
    assert out["response"] == canary.NO_EVIDENCE_RESPONSE
    assert all(a["response"] == canary.NO_EVIDENCE_RESPONSE for a in out["alerts"])
    assert canary.ALERT_RESPONSE not in canary.alert_text(report)

    # One idle pod next to a busy one is normal.
    def idle_or_busy(address, port):
        body = _clean_healthz(address, port)
        if port == 1:
            body["trajectory"]["stats"]["extracted_spans"] = 0
        return body

    with patch.object(
        canary, "resolve_targets", lambda targets: [("10.0.0.1", 1), ("10.0.0.2", 2)]
    ):
        report = _report_with(idle_or_busy)
    assert "no_extracted_spans" not in {a.code for a in report.alerts}


def test_fault_and_no_evidence_responses_are_both_given():
    report = canary.CanaryReport(window_s=3600, projects=["p"])
    report.alerts += [
        canary.Alert("no_items_v1_spans", {"project": "p"}),
        canary.Alert("unresolved_refs", {"count": 1}),
        canary.Alert("dead_letter_not_empty", {"bytes": 3}),
    ]
    out = report.as_dict()
    assert out["response"] == canary.ALERT_RESPONSE  # a fault comes first
    assert len(out["responses"]) == 3
    text = canary.alert_text(report)
    assert f"Response (unresolved_refs): {canary.ALERT_RESPONSE}" in text
    assert f"Response (no_items_v1_spans): {canary.NO_EVIDENCE_RESPONSE}" in text
    assert "replay the dead-letter file" in text


def test_items_insert_failures_are_a_difference_between_scrapes(healthz_server):
    targets = [("127.0.0.1", healthz_server.server_address[1])]
    _Healthz.status = 200
    body = _section(1000, 0, 1000, 0)
    body["trajectory"]["stats"]["items_insert_failures"] = 5
    _Healthz.body = body
    first, state = canary.collectors(targets, None)
    assert first["pods"][0]["items_insert_failures"] == 5
    body["trajectory"]["stats"]["items_insert_failures"] = 7
    second, _ = canary.collectors(targets, state)
    assert second["pods"][0]["items_insert_failures"] == 2


def _usage_row(org, event_type, at, properties):
    from decimal import Decimal

    from ee.usage.models.usage import UsageEventLog

    return UsageEventLog.objects.create(
        event_id=uuid.uuid4(),
        organization=org,
        event_type=event_type,
        dimension="storage",
        amount_raw=Decimal("1"),
        amount_display=Decimal("0"),
        period=at.strftime("%Y-%m"),
        timestamp=at,
        properties=properties,
    )


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_billing_section_reads_real_rows_through_indexed_predicates(observe_project):
    """billing() on real usage-log rows: the canary organisations' dedup sums,
    an event storing more than it received, dedup billing for another
    organisation, and events-billed counts. Every statement on the usage log
    is bounded by an organisation filter or a primary-key range (the table
    has no index that starts with the timestamp)."""
    from accounts.models.organization import Organization
    from ee.usage.models.usage import UsageEventLog

    now = datetime.now(UTC)
    since = now - timedelta(hours=1)
    canary_org = observe_project.organization
    other = Organization.objects.create(name="Outside the canary")
    dedup = {"billing_basis": "stored"}
    _usage_row(
        canary_org,
        "observe_add",
        now - timedelta(hours=3),
        {**dedup, "raw_bytes": 9, "stored_bytes": 9},
    )
    _usage_row(canary_org, "tracing_event", now - timedelta(days=2), {})
    _usage_row(
        canary_org,
        "observe_add",
        now - timedelta(minutes=30),
        {**dedup, "raw_bytes": 1000, "stored_bytes": 400},
    )
    _usage_row(
        canary_org,
        "observe_add",
        now - timedelta(minutes=20),
        {**dedup, "raw_bytes": 1000, "stored_bytes": 1200},
    )
    _usage_row(
        canary_org, "observe_add", now - timedelta(minutes=20), {"raw_bytes": 50}
    )
    _usage_row(canary_org, "tracing_event", now - timedelta(minutes=10), {})
    _usage_row(
        canary_org, "tracing_event", now - timedelta(minutes=10), {"stored_bytes": 1}
    )
    _usage_row(
        other,
        "observe_add",
        now - timedelta(minutes=5),
        {**dedup, "raw_bytes": 10, "stored_bytes": 5},
    )

    with CaptureQueriesContext(connection) as queries:
        bill = canary.billing([str(observe_project.id)], since=since)
    assert bill["status"] == "ok", bill
    assert bill["organisations"] == 1
    assert bill["dedup_events"] == 2
    assert (bill["raw_bytes"], bill["stored_bytes"]) == (2000, 1600)
    assert bill["events_storing_more_than_raw"] == 1
    assert bill["dedup_billing_outside_canary"] == [str(other.id)]
    assert bill["outside_scan"]["window_covered"] is True
    assert bill["tracing_events_last_window"] == 2
    assert bill["tracing_events_with_dedup_properties"] == 1
    assert bill["tracing_events_hourly_mean_7d"] == round(1 / (7 * 24), 2)

    table = UsageEventLog._meta.db_table
    usage_sql = [q["sql"] for q in queries.captured_queries if f'"{table}"' in q["sql"]]
    assert usage_sql
    unbounded = [
        sql
        for sql in usage_sql
        if '"organization_id" IN' not in sql
        and '."id" >' not in sql
        # MAX of the primary key reads one end of its index.
        and not (sql.startswith(f'SELECT MAX("{table}"."id")') and " WHERE " not in sql)
    ]
    assert not unbounded, unbounded

    # The newest row alone does not reach back to the window's start.
    partial = canary.billing([str(observe_project.id)], since=since, scan_rows=1)
    assert partial["outside_scan"]["window_covered"] is False
    assert partial["outside_scan"]["oldest_scanned"]


def test_billing_scan_short_of_the_window_alerts():
    bill = {
        "status": "ok",
        "events_storing_more_than_raw": 0,
        "dedup_billing_outside_canary": [],
        "outside_scan": {
            "window_covered": False,
            "oldest_scanned": "2026-11-28T10:00:00+00:00",
        },
        "tracing_events_with_dedup_properties": 0,
    }
    with patch.object(canary, "billing", lambda projects, since: bill):
        report = canary.build_report(
            execute=MagicMock(side_effect=_empty_ch),
            projects=[],
            healthz_targets=[("127.0.0.1", 9464)],
            fetch=_clean_healthz,
            redis_info=_redis_info,
        )[0]
    (alert,) = report.alerts
    assert alert.code == "billing_scan_partial"
    assert canary.alert_response(alert.code) == canary.NO_EVIDENCE_RESPONSE
