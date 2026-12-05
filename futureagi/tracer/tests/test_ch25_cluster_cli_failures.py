"""DB-free operator error/validation regressions; transport doubles never connect."""

import hashlib
import json
import logging
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from clickhouse_connect.driver.exceptions import OperationalError
from django.core.management.base import CommandError

from tracer.management.commands.ch25_cluster_health import Command as Health
from tracer.management.commands.ch25_cluster_migrate import Command as Migrate
from tracer.management.commands.ch25_cluster_schema import Command as Schema
from tracer.services.clickhouse.v2 import cluster_health as health
from tracer.services.clickhouse.v2 import cluster_migrate as migrate
from tracer.services.clickhouse.v2 import cluster_runtime as runtime
from tracer.services.clickhouse.v2.cluster_schema import ClusterTopology, native_plan

SENTINEL = "simulated driver diagnostic (must not be logged)"


@pytest.fixture(autouse=True)
def config(monkeypatch):
    for key, value in {
        "CH_CLUSTER_ENABLED": "true",
        "CH_CLUSTER_NAME": "operator_cluster",
        "CH_CLUSTER_KEEPER_PREFIX": "/operator_acceptance",
        "CH_CLUSTER_SHARDS": "3",
        "CH_CLUSTER_REPLICAS": "2",
        "CH_CLUSTER_INSERT_QUORUM": "2",
        "NO_STARTUP_DB_MUTATIONS": "true",
        "STARTUP_DB_MUTATION_MODE": "disabled",
        "SERVICE_TYPE": "backend",
        "CH_MIGRATION_SOURCE_PASSWORD": SENTINEL,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("CH_CLUSTER_DICTIONARY_COLLECTION", raising=False)
    cfg = {
        "host": "127.0.0.1",
        "http_port": 1,
        "database": "operator_target",
        "user": "offline",
        "password": SENTINEL,
    }
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_v2_config", lambda: cfg)
    monkeypatch.setattr(
        "tracer.management.commands.ch25_cluster_schema.get_v2_config", lambda: cfg
    )


def options(command, args=()):
    return vars(command.create_parser("manage.py", "test").parse_args(args))


@pytest.mark.parametrize("stage", ["construct", "collect", "inventory"])
@pytest.mark.parametrize("json_output", [False, True])
def test_health_transport_failure_is_sanitized_critical(
    monkeypatch, caplog, stage, json_output
):
    out = StringIO()
    cmd = Health(stdout=out)
    client = Mock()

    def fail(*args, **kwargs):
        logging.getLogger("clickhouse_connect.driver.httpclient").warning(
            SENTINEL, exc_info=True
        )
        raise OperationalError(SENTINEL)

    monkeypatch.setattr(
        "clickhouse_connect.get_client",
        fail if stage == "construct" else lambda **kw: client,
    )
    if stage == "inventory":
        client.query.side_effect = fail
    else:
        monkeypatch.setattr(health, "check_health", fail)
    with pytest.raises(CommandError) as error:
        cmd.handle(**options(cmd, ["--json"] if json_output else []))
    assert error.value.returncode == 2
    assert SENTINEL not in out.getvalue() + str(error.value) + caplog.text
    assert "127.0.0.1:1" in out.getvalue()
    assert "not_checked" in out.getvalue()
    if json_output:
        report = json.loads(out.getvalue())
        assert report["status"] == "critical"
        assert all(
            value == ("critical" if name == "node_unreachable" else "not_checked")
            for name, value in report["conditions"].items()
        )
    if stage != "construct":
        client.close.assert_called_once()
    else:
        client.close.assert_not_called()


@pytest.mark.parametrize(
    "name", ["prod-eu", "prod.eu", "1cluster", "a" * 129, "safe_name\n", " safe_name "]
)
def test_planner_rejects_names_runtime_cannot_address(name):
    with pytest.raises(ValueError, match="cluster|CH_CLUSTER_NAME"):
        ClusterTopology("operator_target", name, "/operator_acceptance")
    with pytest.raises(ValueError):
        runtime.cluster_name({"CH_CLUSTER_NAME": name})
    client = Mock()
    with pytest.raises(ValueError):
        health.collect(
            client, SimpleNamespace(cluster=name, database="operator_target")
        )
    client.query.assert_not_called()


@pytest.mark.parametrize("name", ["safe_name", "_safe", "A", "a" * 128])
def test_valid_names_stay_valid(name):
    assert ClusterTopology("operator_target", name, "/root/../other").cluster == name
    assert runtime.cluster_name({"CH_CLUSTER_NAME": name}) == name


def test_immutable_baseline_plan_bytes_unchanged(tmp_path):
    # New forward-only files append to the printed plan. Enforce the original
    # byte-level hash of the 001 prefix, not an obsolete entire-plan hash.
    out = StringIO()
    Schema(stdout=out).handle(apply=False)
    prefix, separator, _ = out.getvalue().partition("-- 028_")
    assert separator
    assert (
        hashlib.sha256(prefix.encode()).hexdigest()
        == "3dfab583c5ab0c296122da96010aa3aa2288019828e5dfa5ecfacc2eed9ce265"
    )


@pytest.mark.parametrize("value", ["", "bad'quote", "bad;sql", "a" * 129])
def test_dictionary_collection_error_is_clean_and_emits_no_sql(monkeypatch, value):
    monkeypatch.setenv("CH_CLUSTER_DICTIONARY_COLLECTION", value)
    out = StringIO()
    with pytest.raises(CommandError, match="dictionary named collection"):
        Schema(stdout=out).handle(apply=False)
    assert out.getvalue() == ""


SOURCE = [
    "--source-host",
    "127.0.0.1",
    "--source-port",
    "1",
    "--source-database",
    "operator_source",
]


@pytest.mark.parametrize(
    "extra, expected",
    [
        (["--source-database", "bad;db"], "source database"),
        (["--window-hours", "0"], "window_hours"),
        (["--window-hours", "745"], "window_hours"),
        (["--batch-rows", "0"], "batch_rows"),
        (["--since", "invalid"], "since"),
        (["--until", "invalid"], "until"),
        (["--watermark", "invalid"], "watermark"),
        (["--table", "not_a_copyable_table"], "copyable"),
    ],
)
def test_migration_pure_arguments_validated_before_connect(
    monkeypatch, extra, expected
):
    connect = Mock(side_effect=AssertionError("must validate before connecting"))
    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    cmd = Migrate()
    with pytest.raises(CommandError, match=expected):
        cmd.handle(**options(cmd, [*SOURCE, *extra]))
    connect.assert_not_called()


@pytest.mark.parametrize("mode", ["--plan", "--reconcile", "--rollback-plan"])
@pytest.mark.parametrize("unavailable", ["source", "target"])
def test_migration_transport_error_names_endpoint_and_unknown_safety(
    monkeypatch, caplog, mode, unavailable
):
    source = Mock()
    calls = []

    def connect(**kwargs):
        calls.append(kwargs)
        if unavailable == "target" and len(calls) == 1:
            return source
        logging.getLogger("clickhouse_connect.driver.httpclient").warning(
            SENTINEL, exc_info=True
        )
        raise OperationalError(SENTINEL)

    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    cmd = Migrate()
    with pytest.raises(CommandError) as error:
        cmd.handle(**options(cmd, [*SOURCE, mode]))
    assert error.value.returncode == 1
    message = str(error.value)
    assert unavailable in message and "127.0.0.1:1" in message
    assert "NOT checked" in message
    assert SENTINEL not in message + caplog.text
    if unavailable == "target":
        source.close.assert_called_once()


@pytest.mark.parametrize(
    "command, args", [(Schema, ["--apply"]), (Migrate, [*SOURCE, "--backfill"])]
)
def test_command_internal_write_authorization_retained(monkeypatch, command, args):
    connect = Mock(side_effect=AssertionError("unauthorized connection"))
    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    cmd = command()
    with pytest.raises(CommandError, match="authorized"):
        cmd.handle(**options(cmd, args))
    connect.assert_not_called()


INVALID_TIMESTAMPS = [
    pytest.param("0001-01-01T00:00:00+01:00", id="utc-underflow"),
    pytest.param("9999-12-31T23:59:59-01:00", id="utc-overflow"),
    pytest.param("2016-12-31T23:59:60Z", id="leap-second"),
    pytest.param("", id="empty"),
    pytest.param("   ", id="whitespace"),
    pytest.param("2026-10-01T00:00:00z", id="lowercase-z"),
    pytest.param("2026-10-01T00:00:00+24:00", id="offset-24h"),
    pytest.param("-0001-01-01T00:00:00Z", id="negative-year"),
    pytest.param("10000-01-01T00:00:00Z", id="five-digit-year"),
]


def assert_timestamp_range_message(message, option):
    for text in (f"--{option}", "ISO-8601", "0001", "9999", "UTC", "timezone offset"):
        assert text in message
    assert SENTINEL not in message


@pytest.mark.parametrize("value", INVALID_TIMESTAMPS)
@pytest.mark.parametrize("option", ["since", "until", "watermark"])
def test_timestamp_validator_rejects_invalid_or_unrepresentable_utc(value, option):
    with pytest.raises(migrate.MigrationError) as error:
        migrate.validate_timestamp(value, option)
    assert_timestamp_range_message(str(error.value), option)


@pytest.mark.parametrize("value", INVALID_TIMESTAMPS)
@pytest.mark.parametrize("option", ["since", "until", "watermark"])
def test_timestamp_command_rejects_before_client_construction(
    monkeypatch, value, option
):
    connect = Mock(
        side_effect=AssertionError("must validate before constructing clients")
    )
    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    cmd = Migrate()
    with pytest.raises(CommandError) as error:
        # Equals form also lets argparse parse a negative year as a value.
        cmd.handle(**options(cmd, [*SOURCE, f"--{option}={value}"]))
    assert error.value.returncode == 1
    assert_timestamp_range_message(str(error.value), option)
    connect.assert_not_called()


@pytest.mark.parametrize("error_type", [OverflowError, ValueError, OSError])
@pytest.mark.parametrize("stage", ["fromisoformat", "astimezone", "strftime"])
@pytest.mark.parametrize("option", ["since", "until", "watermark"])
def test_timestamp_conversion_errors_are_clean_before_connect(
    monkeypatch, error_type, stage, option
):
    # Conversion/formatting failures vary across platforms. Keep the pure
    # validator and command boundary closed even for OS-level range errors.
    parser = Mock()
    parsed = parser.fromisoformat.return_value
    conversion = {
        "fromisoformat": parser.fromisoformat,
        "astimezone": parsed.astimezone,
        "strftime": parsed.astimezone.return_value.strftime,
    }[stage]
    conversion.side_effect = error_type(SENTINEL)
    monkeypatch.setattr(migrate, "datetime", parser)
    connect = Mock(side_effect=AssertionError("must not construct a client"))
    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    value = "2026-10-01T00:00:00Z"
    with pytest.raises(migrate.MigrationError) as error:
        migrate.validate_timestamp(value, option)
    assert_timestamp_range_message(str(error.value), option)
    cmd = Migrate()
    with pytest.raises(CommandError) as error:
        cmd.handle(**options(cmd, [*SOURCE, f"--{option}={value}"]))
    assert error.value.returncode == 1
    assert_timestamp_range_message(str(error.value), option)
    connect.assert_not_called()


@pytest.mark.parametrize(
    "value, expected",
    [
        ("0001-01-01T00:00:00Z", "0001-01-01 00:00:00"),
        ("9999-12-31T23:59:59Z", "9999-12-31 23:59:59"),
        ("0001-01-01T01:00:00+01:00", "0001-01-01 00:00:00"),
        ("9999-12-31T22:59:59-01:00", "9999-12-31 23:59:59"),
        ("2026-10-01T00:00:00", "2026-10-01 00:00:00"),
        ("2026-10-01T01:00:00+01:00", "2026-10-01 00:00:00"),
        (None, None),
    ],
)
@pytest.mark.parametrize("option", ["since", "until", "watermark"])
def test_timestamp_valid_boundaries_and_naive_utc_are_preserved(
    monkeypatch, value, expected, option
):
    assert migrate.validate_timestamp(value, option) == expected
    # Valid inputs proceed to the existing sanitized transport refusal, not a
    # timestamp refusal. The fake transport never opens a socket.
    connect = Mock(side_effect=OperationalError(SENTINEL))
    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    cmd = Migrate()
    args = SOURCE if value is None else [*SOURCE, f"--{option}={value}"]
    with pytest.raises(CommandError, match="source 127.0.0.1:1 unavailable"):
        cmd.handle(**options(cmd, args))
    connect.assert_called_once()


@pytest.mark.parametrize(
    "since, until",
    [
        ("2026-10-02T00:00:00Z", "2026-10-01T00:00:00Z"),
        ("2026-10-01T00:00:00Z", "2026-10-01T00:00:00Z"),
    ],
)
def test_timestamp_reversed_and_equal_bounds_rejected_before_connect(
    monkeypatch, since, until
):
    with pytest.raises(migrate.MigrationError, match="--since.*--until"):
        migrate.validate_plan_arguments(
            steps=native_plan(
                ClusterTopology(
                    "operator_target", "operator_cluster", "/operator_acceptance"
                )
            ),
            source_database="operator_source",
            target_database="operator_target",
            since=since,
            until=until,
        )
    connect = Mock(side_effect=AssertionError("must validate bounds before connecting"))
    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    cmd = Migrate()
    with pytest.raises(CommandError, match="--since.*--until"):
        cmd.handle(**options(cmd, [*SOURCE, f"--since={since}", f"--until={until}"]))
    connect.assert_not_called()


INVALID_WINDOWS = [
    pytest.param("2026-10-02T00:00:00Z", "2026-10-01T00:00:00Z", id="reversed"),
    pytest.param("2026-10-01T00:00:00Z", "2026-10-01T00:00:00Z", id="equal"),
    pytest.param(
        "2026-09-30T23:45:00Z", "2026-10-01T00:00:00+01:00", id="offset-reversed"
    ),
    pytest.param(
        "2026-10-01T00:00:00+01:00", "2026-09-30T23:00:00Z", id="offset-equal"
    ),
    pytest.param(
        "2026-10-01T00:00:00", "2026-10-01T00:30:00+01:00", id="naive-aware-reversed"
    ),
    pytest.param(
        "9999-12-31T23:59:59Z", "0001-01-01T00:00:00Z", id="year-boundaries-reversed"
    ),
    pytest.param(
        "2026-10-01T00:00:00.1Z", "2026-10-01T00:00:00.9Z", id="same-normalized-second"
    ),
]
MODES = ["default", "plan", "reconcile", "rollback-plan", "cutover-check", "backfill"]


def window_arguments(mode, tmp_path):
    args = [] if mode == "default" else [f"--{mode}"]
    if mode in {"backfill", "cutover-check"}:
        args += ["--checkpoint", str(tmp_path / "must-not-exist")]
    if mode == "cutover-check":
        args += ["--watermark=2026-10-01T00:00:00Z"]
    return args


@pytest.mark.parametrize("since, until", INVALID_WINDOWS)
@pytest.mark.parametrize("mode", MODES)
def test_window_validation_all_modes_before_clients(
    monkeypatch, tmp_path, since, until, mode
):
    if mode == "backfill":
        monkeypatch.setenv("STARTUP_DB_MUTATION_MODE", "operator")
        monkeypatch.setenv("SERVICE_TYPE", "bootstrap")
    connect = Mock(side_effect=AssertionError("must not construct migration clients"))
    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    cmd = Migrate()
    with pytest.raises(CommandError, match="--since.*--until") as error:
        cmd.handle(
            **options(
                cmd,
                [
                    *SOURCE,
                    *window_arguments(mode, tmp_path),
                    f"--since={since}",
                    f"--until={until}",
                ],
            )
        )
    assert error.value.returncode == 1
    connect.assert_not_called()
    assert not (tmp_path / "must-not-exist").exists()


@pytest.mark.parametrize("since, until", INVALID_WINDOWS)
def test_build_plan_refuses_invalid_window_before_any_query(since, until):
    source, target = Mock(), Mock()
    with pytest.raises(migrate.MigrationError, match="--since.*--until"):
        migrate.build_plan(
            source,
            target,
            steps=native_plan(
                ClusterTopology(
                    "operator_target", "operator_cluster", "/operator_acceptance"
                )
            ),
            source_database="operator_source",
            target_database="operator_target",
            since=since,
            until=until,
        )
    source.query.assert_not_called()
    target.query.assert_not_called()


@pytest.mark.parametrize(
    "since, until, expected_since, expected_until",
    [
        (
            "2026-10-01T00:00:00+01:00",
            "2026-09-30T23:30:00Z",
            "2026-09-30 23:00:00",
            "2026-09-30 23:30:00",
        ),
        (
            "2026-09-30T23:00:00",
            "2026-10-01T00:30:00+01:00",
            "2026-09-30 23:00:00",
            "2026-09-30 23:30:00",
        ),
        (
            "2026-10-01T00:00:00+01:00",
            "2026-09-30T23:30:00",
            "2026-09-30 23:00:00",
            "2026-09-30 23:30:00",
        ),
        (
            "0001-01-01T01:00:00+01:00",
            "0001-01-01T00:00:01Z",
            "0001-01-01 00:00:00",
            "0001-01-01 00:00:01",
        ),
        (
            "9999-12-31T23:59:58Z",
            "9999-12-31T22:59:59-01:00",
            "9999-12-31 23:59:58",
            "9999-12-31 23:59:59",
        ),
    ],
)
def test_valid_windows_compare_normalized_utc_and_preserve_predicates(
    monkeypatch, since, until, expected_since, expected_until
):
    _, _, actual_since, actual_until = migrate.validate_plan_arguments(
        steps=native_plan(
            ClusterTopology(
                "operator_target", "operator_cluster", "/operator_acceptance"
            )
        ),
        source_database="operator_source",
        target_database="operator_target",
        since=since,
        until=until,
    )
    assert (actual_since, actual_until) == (expected_since, expected_until)
    spec = migrate.TableSpec(
        "spans", ("id", "start_time"), "id", "all", None, None, "start_time", False
    )
    plan = migrate.MigrationPlan(
        "operator_source",
        "operator_target",
        24,
        10000,
        since=actual_since,
        until=actual_until,
    )
    clauses, params = migrate._filters(spec, plan)
    assert clauses == [
        "`start_time` >= toDateTime64(%(since)s, 6, 'UTC')",
        "`start_time` < toDateTime64(%(until)s, 6, 'UTC')",
    ]
    assert params == {"since": expected_since, "until": expected_until}
    connect = Mock(side_effect=OperationalError(SENTINEL))
    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    cmd = Migrate()
    with pytest.raises(CommandError, match="source 127.0.0.1:1 unavailable"):
        cmd.handle(**options(cmd, [*SOURCE, f"--since={since}", f"--until={until}"]))
    connect.assert_called_once()


@pytest.mark.parametrize("value", [None, "", "   "])
def test_cutover_distinguishes_missing_from_invalid_watermark(
    monkeypatch, tmp_path, value
):
    connect = Mock(side_effect=AssertionError("must not construct clients"))
    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    cmd = Migrate()
    args = [*SOURCE, "--cutover-check", "--checkpoint", str(tmp_path / "absent")]
    if value is not None:
        args += [f"--watermark={value}"]
    with pytest.raises(CommandError) as error:
        cmd.handle(**options(cmd, args))
    if value is None:
        assert str(error.value) == "--cutover-check requires --watermark"
    else:
        assert_timestamp_range_message(str(error.value), "watermark")
    connect.assert_not_called()
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize(
    "flags",
    [
        ["--since=2026-10-02", "--until=2026-10-01"],
        ["--since="],
        ["--until="],
        ["--watermark="],
    ],
)
def test_invalid_timestamps_do_not_authorize_backfill(monkeypatch, tmp_path, flags):
    connect = Mock(side_effect=AssertionError("unauthorized client construction"))
    monkeypatch.setattr("clickhouse_connect.get_client", connect)
    cmd = Migrate()
    with pytest.raises(CommandError, match="authorized operator"):
        cmd.handle(
            **options(
                cmd,
                [
                    *SOURCE,
                    "--backfill",
                    "--checkpoint",
                    str(tmp_path / "absent"),
                    *flags,
                ],
            )
        )
    connect.assert_not_called()
    assert not (tmp_path / "absent").exists()
