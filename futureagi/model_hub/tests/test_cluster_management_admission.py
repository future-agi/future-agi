"""Closed cluster-command admission; other management commands retain policy."""

import pytest

from model_hub.apps import guarded_management_command


@pytest.mark.parametrize(
    "argv",
    [
        ["help", "--commands"],
        ["ch25_cluster_schema"],
        ["ch25_cluster_health", "--json"],
        ["ch25_cluster_migrate", "--plan"],
        ["ch25_cluster_migrate", "--reconcile"],
        ["ch25_cluster_migrate", "--rollback-plan"],
        ["ch25_cluster_migrate", "--cutover-check"],
        [
            "ch25_cluster_health",
            "--threshold",
            "skew_warn_pct=12",
            "--threshold",
            "skew_critical_pct=30",
        ],
    ],
)
def test_readonly_cluster_modes_are_admitted(argv):
    assert guarded_management_command(["manage.py", *argv]) is None


@pytest.mark.parametrize(
    "command, args",
    [
        ("ch25_cluster_schema", ["--apply"]),
        ("ch25_cluster_schema", ["--app"]),
        ("ch25_cluster_schema", ["--unknown"]),
        ("ch25_cluster_migrate", ["--plan", "--backfill"]),
        ("ch25_cluster_migrate", ["--plan", "--back"]),
        ("ch25_cluster_migrate", ["--plan", "--plan"]),
        ("ch25_cluster_migrate", ["--plan", "--", "--backfill"]),
        ("ch25_cluster_migrate", ["--rollback-plan", "--cutover"]),
        ("ch25_cluster_health", ["--json", "--unknown"]),
        ("ch25_cluster_health", ["--threshold", "--apply"]),
        ("help", ["shell"]),
        ("shell", ["--help"]),
        ("ch25_cutover", ["--plan"]),
    ],
)
def test_write_unknown_and_other_commands_are_not_readonly(command, args):
    assert guarded_management_command(["manage.py", command, *args]) == command


@pytest.mark.parametrize("flag", ["--since", "--until", "--watermark"])
@pytest.mark.parametrize("equals", [False, True])
@pytest.mark.parametrize(
    "mode",
    [None, "--plan", "--reconcile", "--rollback-plan", "--cutover-check", "--backfill"],
)
def test_explicit_empty_timestamp_values_keep_mode_classification(flag, equals, mode):
    from model_hub.apps import _cluster_command_mode

    args = [flag + "="] if equals else [flag, ""]
    if mode:
        args += [mode]
    argv = ["manage.py", "ch25_cluster_migrate", *args]
    assert _cluster_command_mode(argv) == ("write" if mode == "--backfill" else "read")
    assert guarded_management_command(argv) == (
        "ch25_cluster_migrate" if mode == "--backfill" else None
    )


@pytest.mark.parametrize("flag", ["--since", "--until", "--watermark"])
@pytest.mark.parametrize(
    "extra",
    [
        [],
        ["--backfill"],
        ["--plan"],
        ["--"],
        ["--future-write"],
        ["--backfill=true"],
    ],
)
def test_missing_or_flag_shaped_timestamp_values_remain_unknown(flag, extra):
    from model_hub.apps import _cluster_command_mode

    argv = ["manage.py", "ch25_cluster_migrate", flag, *extra]
    assert _cluster_command_mode(argv) is None
    assert guarded_management_command(argv) == "ch25_cluster_migrate"


@pytest.mark.parametrize(
    "command", ["ch25_cluster_schema", "ch25_cluster_health", "ch25_cluster_migrate"]
)
def test_only_migration_timestamp_values_gain_empty_value_admission(command):
    from model_hub.apps import _CLUSTER_COMMAND_OPTIONS, _cluster_command_mode

    _, values, _ = _CLUSTER_COMMAND_OPTIONS[command]
    for flag in values | {"--verbosity", "-v", "--since", "--until", "--watermark"}:
        if command == "ch25_cluster_migrate" and flag in {
            "--since",
            "--until",
            "--watermark",
        }:
            continue
        for args in ([flag + "="], [flag, ""]):
            assert _cluster_command_mode(["manage.py", command, *args]) is None


@pytest.mark.parametrize("flag", ["--since", "--until", "--watermark"])
@pytest.mark.parametrize(
    "extra",
    [
        ["--back"],
        ["--apply"],
        ["--plan", "--backfill"],
        ["--plan", "--plan"],
        ["--help"],
        ["--", "--backfill"],
        ["--settings=tfc.settings.settings"],
        ["--future-write"],
        ["--backfill=true"],
    ],
)
def test_empty_timestamp_does_not_mask_unknown_or_mixed_options(flag, extra):
    from model_hub.apps import _cluster_command_mode

    assert (
        _cluster_command_mode(["manage.py", "ch25_cluster_migrate", flag + "=", *extra])
        is None
    )
    assert (
        _cluster_command_mode(
            ["manage.py", "ch25_cluster_migrate", flag + "=", flag + "="]
        )
        is None
    )
