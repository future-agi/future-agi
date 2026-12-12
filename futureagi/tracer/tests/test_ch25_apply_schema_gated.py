"""Gated schema files are never applied by an ordinary schema run.

``040_trajectory_items.sql`` creates the trajectory store and alters ``spans``.
A plain run (no ``--files``) skips it; naming it without the explicit allow flag
is refused before anything connects or runs.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from unittest import mock

import pytest

from tracer.services.clickhouse.v2 import apply_schema

SCHEMA_DIR = Path(apply_schema.__file__).parent / "schema"
GATED = "040_trajectory_items.sql"


def _names(files):
    return [sf.path.name for sf in files]


def test_gated_set_is_an_explicit_name_list():
    assert apply_schema.GATED_SCHEMA_FILES == frozenset({GATED})
    assert (SCHEMA_DIR / GATED).is_file()


def test_plain_discovery_skips_gated_and_keeps_everything_else():
    every = sorted(
        p.name for p in SCHEMA_DIR.glob("*.sql") if not p.name.startswith("_")
    )
    plain = _names(apply_schema.discover_files(SCHEMA_DIR, None))
    assert GATED not in plain
    assert plain == [n for n in every if n != GATED]


def test_plain_discovery_with_allow_includes_gated():
    names = _names(apply_schema.discover_files(SCHEMA_DIR, None, allow_gated=True))
    assert GATED in names


def test_named_gated_file_without_allow_is_refused():
    with pytest.raises(apply_schema.GatedSchemaFileError):
        apply_schema.discover_files(SCHEMA_DIR, ["002_spans_v2.sql", GATED])


def test_named_gated_file_with_allow_is_returned():
    names = _names(apply_schema.discover_files(SCHEMA_DIR, [GATED], allow_gated=True))
    assert names == [GATED]


def test_gated_name_match_ignores_case():
    with pytest.raises(apply_schema.GatedSchemaFileError):
        apply_schema.discover_files(SCHEMA_DIR, [GATED.upper()])


def test_named_ungated_file_needs_no_flag():
    assert _names(apply_schema.discover_files(SCHEMA_DIR, ["002_spans_v2.sql"])) == [
        "002_spans_v2.sql"
    ]


@pytest.mark.parametrize("value", [None, "", "0", "false", "no", " ", "off"])
def test_env_values_that_keep_files_gated(value):
    environ = {} if value is None else {apply_schema.ALLOW_GATED_ENV: value}
    assert apply_schema.gated_files_allowed(False, environ, named=True) is False


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", " Yes "])
def test_env_values_that_allow_named_gated_files(value):
    environ = {apply_schema.ALLOW_GATED_ENV: value}
    assert apply_schema.gated_files_allowed(False, environ, named=True) is True


@pytest.mark.parametrize("value", ["1", "true", "yes"])
def test_env_never_allows_gated_files_on_a_plain_run(value):
    environ = {apply_schema.ALLOW_GATED_ENV: value}
    assert apply_schema.gated_files_allowed(False, environ) is False


def test_flag_allows_gated_files_whatever_the_env():
    assert apply_schema.gated_files_allowed(True, {}) is True


@pytest.mark.parametrize("env_value", [None, "", "0"])
def test_main_refuses_named_gated_file_before_connecting(monkeypatch, env_value):
    if env_value is None:
        monkeypatch.delenv(apply_schema.ALLOW_GATED_ENV, raising=False)
    else:
        monkeypatch.setenv(apply_schema.ALLOW_GATED_ENV, env_value)
    with mock.patch.object(
        apply_schema.clickhouse_connect,
        "get_client",
        side_effect=AssertionError("must not connect"),
    ) as get_client:
        rc = apply_schema.main(["--schema-dir", str(SCHEMA_DIR), "--files", GATED])
    assert rc == 1
    get_client.assert_not_called()


@pytest.mark.parametrize("env_value", [None, "1"])
def test_main_plain_run_never_applies_gated_file(monkeypatch, env_value):
    # Even with the environment variable set, a plain run (migration 0078, the
    # cutover schema phase) skips gated files.
    if env_value is None:
        monkeypatch.delenv(apply_schema.ALLOW_GATED_ENV, raising=False)
    else:
        monkeypatch.setenv(apply_schema.ALLOW_GATED_ENV, env_value)
    monkeypatch.setenv("ENV_TYPE", "test")
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    applied: list[str] = []
    with (
        mock.patch.object(apply_schema.clickhouse_connect, "get_client"),
        mock.patch.object(apply_schema, "ensure_versions_table"),
        mock.patch.object(apply_schema, "fetch_applied", return_value={}),
        mock.patch.object(
            apply_schema,
            "apply_file",
            side_effect=lambda client, sf, *a, **k: applied.append(sf.path.name) or 0,
        ),
    ):
        rc = apply_schema.main(["--schema-dir", str(SCHEMA_DIR)])
    assert rc == 0
    assert applied, "a plain run should still apply the ordinary files"
    assert GATED not in applied


def test_main_with_flag_applies_named_gated_file(monkeypatch):
    monkeypatch.delenv(apply_schema.ALLOW_GATED_ENV, raising=False)
    monkeypatch.setenv("ENV_TYPE", "test")
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    applied: list[str] = []
    with (
        mock.patch.object(apply_schema.clickhouse_connect, "get_client"),
        mock.patch.object(apply_schema, "ensure_versions_table"),
        mock.patch.object(apply_schema, "fetch_applied", return_value={}),
        mock.patch.object(
            apply_schema,
            "apply_file",
            side_effect=lambda client, sf, *a, **k: applied.append(sf.path.name) or 0,
        ),
    ):
        rc = apply_schema.main(
            [
                "--schema-dir",
                str(SCHEMA_DIR),
                "--files",
                GATED,
                apply_schema.ALLOW_GATED_FLAG,
            ]
        )
    assert rc == 0
    assert applied == [GATED]


def test_migration_0078_runs_a_plain_apply_that_skips_gated_files(monkeypatch):
    from tracer.services.clickhouse import v2

    migration = importlib.import_module("tracer.migrations.0078_ch25_apply_schema")
    monkeypatch.delenv("FI_SKIP_CH25_MIGRATION", raising=False)
    # 0078 calls os.environ.setdefault("CH_PASSWORD", ...); keep it scoped to this test.
    monkeypatch.setenv("CH_PASSWORD", "")
    monkeypatch.delenv(apply_schema.ALLOW_GATED_ENV, raising=False)
    monkeypatch.setattr(
        v2,
        "get_v2_config",
        lambda: {
            "host": "127.0.0.1",
            "http_port": 8123,
            "user": "default",
            "password": "",
            "database": "default",
        },
    )
    seen: list[list[str]] = []

    def fake_main(argv):
        seen.append(list(argv))
        return 0

    monkeypatch.setattr(apply_schema, "main", fake_main)
    migration.forwards(None, None)

    assert len(seen) == 1
    argv = seen[0]
    # No file list and no allow flag: the same plain discovery as above.
    assert "--files" not in argv
    assert apply_schema.ALLOW_GATED_FLAG not in argv
    schema_dir = Path(argv[argv.index("--schema-dir") + 1])
    assert GATED not in _names(apply_schema.discover_files(schema_dir, None))


def test_management_command_forwards_the_allow_flag(monkeypatch):
    from tracer.management.commands import ch25_apply_schema as command

    monkeypatch.setenv("ENV_TYPE", "test")
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    # The command calls os.environ.setdefault("CH_PASSWORD", ...); keep it scoped.
    monkeypatch.setenv("CH_PASSWORD", "")
    monkeypatch.setattr(
        command,
        "get_v2_config",
        lambda: {
            "host": "127.0.0.1",
            "http_port": 8123,
            "user": "default",
            "password": "",
            "database": "default",
        },
    )
    seen: list[list[str]] = []

    def fake_main(argv):
        seen.append(list(argv))
        return 0

    monkeypatch.setattr(apply_schema, "main", fake_main)
    base = {
        "status": False,
        "force": False,
        "files": [GATED],
        "replicated": False,
        "cluster": None,
        "zk_table_path_prefix": None,
    }
    command.Command().handle(**base, allow_trajectory_store_schema=False)
    command.Command().handle(**base, allow_trajectory_store_schema=True)
    assert apply_schema.ALLOW_GATED_FLAG not in seen[0]
    assert apply_schema.ALLOW_GATED_FLAG in seen[1]


def test_management_command_refuses_named_gated_file_without_flag(monkeypatch):
    from django.core.management.base import CommandError

    from tracer.management.commands import ch25_apply_schema as command

    monkeypatch.setenv("ENV_TYPE", "test")
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    monkeypatch.delenv(apply_schema.ALLOW_GATED_ENV, raising=False)
    monkeypatch.setenv("CH_PASSWORD", "")
    monkeypatch.setattr(
        command,
        "get_v2_config",
        lambda: {
            "host": "127.0.0.1",
            "http_port": 8123,
            "user": "default",
            "password": "",
            "database": "default",
        },
    )
    with mock.patch.object(
        apply_schema.clickhouse_connect,
        "get_client",
        side_effect=AssertionError("must not connect"),
    ) as get_client:
        with pytest.raises(CommandError):
            command.Command().handle(
                status=False,
                force=False,
                files=[GATED],
                replicated=False,
                cluster=None,
                zk_table_path_prefix=None,
            )
    get_client.assert_not_called()
