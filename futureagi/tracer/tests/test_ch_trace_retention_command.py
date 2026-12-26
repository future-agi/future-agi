"""manage.py ch_trace_retention: a dry run unless --apply."""

from __future__ import annotations

from io import StringIO
from unittest import mock

import pytest
from django.core.management import CommandError, call_command

from tracer.services.clickhouse.v2 import retention
from tracer.tests.test_ch_trace_retention_plan import FakeCH


@pytest.fixture
def fixed_store(settings):
    settings.TRACE_RETENTION_DAYS = 30
    settings.TRACE_RETENTION_GRACE_DAYS = 0
    settings.TRACE_RETENTION_CH_CLUSTER = ""
    ch = FakeCH(
        partitions={
            "spans": [("20200101", 10), ("20200102", 10)],
            "traces": [("202001", 10)],
        }
    )
    with (
        mock.patch.object(retention, "v2_client", return_value=ch),
        mock.patch.object(retention, "enforcement_mode", return_value="fixed"),
        mock.patch.object(
            retention, "stage_pending_pg_traces", return_value=0
        ) as pg_stage,
        mock.patch.object(
            retention, "drain_pending_pg_traces", return_value=0
        ) as pg_drain,
    ):
        ch.pg_stage = pg_stage
        ch.pg_drain = pg_drain
        yield ch


def _call(*args):
    out = StringIO()
    call_command("ch_trace_retention", *args, stdout=out)
    return out.getvalue()


def test_default_is_a_check_that_issues_no_alter(fixed_store):
    output = _call()
    assert "spans 20200101 drop" in output
    assert "check only: nothing changed" in output
    assert fixed_store.alters == []
    fixed_store.pg_stage.assert_not_called()
    fixed_store.pg_drain.assert_not_called()


def test_check_flag_issues_no_alter(fixed_store):
    output = _call("--check")
    assert fixed_store.alters == []
    assert "  org=* window=30d cutoff=" in output
    fixed_store.pg_stage.assert_not_called()
    fixed_store.pg_drain.assert_not_called()


def test_org_filter_is_passed_and_validated(fixed_store):
    org = "6f1c2a4e-1b2c-4d5e-8f90-123456789abc"
    with mock.patch.object(retention, "run", wraps=retention.run) as run:
        output = _call("--org", org)
    assert run.call_args.kwargs["org"] == org
    # A fixed window drops whole partitions, so one org plans nothing.
    assert " drop " not in output
    with pytest.raises(CommandError):
        _call("--org", "not-a-uuid")


def test_apply_runs_each_action(fixed_store):
    fixed_store.pg_stage.return_value = 1
    fixed_store.pg_drain.side_effect = [1, 2, 2]
    output = _call("--apply")
    assert "applied: 3 of 3" in output
    assert "pg_traces_deleted: 5" in output
    assert fixed_store.pg_stage.call_count == 2
    assert fixed_store.pg_drain.call_count == 3
    assert sorted(params["pid"] for _, params, _ in fixed_store.alters) == [
        "202001",
        "20200101",
        "20200102",
    ]


def test_partition_and_table_limit_the_run(fixed_store):
    _call("--apply", "--table", "spans", "--partition", "20200102")
    assert [params["pid"] for _, params, _ in fixed_store.alters] == ["20200102"]


def test_check_and_apply_are_exclusive(fixed_store):
    with pytest.raises(CommandError):
        _call("--check", "--apply")


@pytest.mark.parametrize("partition", ["2020", "20200101'", "all"])
def test_a_bad_partition_is_refused(fixed_store, partition):
    with pytest.raises(CommandError):
        _call("--partition", partition)
    assert fixed_store.calls == []


def test_an_unknown_table_is_refused(fixed_store):
    with pytest.raises(CommandError):
        _call("--table", "users")


def test_a_refused_action_fails_the_command(fixed_store):
    fixed_store.pending = [(1, 0)]
    with pytest.raises(CommandError, match="pending mutation"):
        _call("--apply")
    assert fixed_store.alters == []


def test_off_mode_plans_nothing(settings):
    settings.TRACE_RETENTION_DAYS = 0
    ch = FakeCH(partitions={"spans": [("20200101", 10)]})
    with (
        mock.patch.object(retention, "v2_client", return_value=ch),
        mock.patch.object(retention, "has_ee", return_value=False),
    ):
        output = _call("--apply")
    assert "mode: off" in output and ch.alters == []


def test_default_client_targets_the_v2_database(settings):
    settings.TRACE_RETENTION_DAYS = 0
    settings.CLICKHOUSE = {**settings.CLICKHOUSE, "CH_DATABASE": "legacydb"}
    settings.CLICKHOUSE_V2 = {**settings.CLICKHOUSE_V2, "CH25_DATABASE": "v2db"}
    ch = FakeCH()
    with (
        mock.patch("clickhouse_driver.Client", return_value=ch) as client_cls,
        mock.patch.object(retention, "has_ee", return_value=False),
    ):
        _call("--check")
    assert client_cls.call_args.kwargs["database"] == "v2db"
    assert ch.disconnected
