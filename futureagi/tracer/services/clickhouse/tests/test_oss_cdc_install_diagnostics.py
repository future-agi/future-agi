"""Regression tests for OME-2633 part 1: oss_cdc_install error diagnostics."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from tracer.services.clickhouse import oss_cdc_bootstrap as core
from tracer.services.clickhouse import oss_cdc_install as install
from tracer.services.clickhouse import oss_native_bootstrap as native


def test_main_prints_native_bootstrap_error_message_and_schema_hint(capsys):
    err = native.NativeBootstrapError(
        "spans: incompatible native table contract (spans: missing/unexpected columns [environment, release])"
    )
    with (
        patch.object(install.Config, "from_env", return_value=MagicMock()),
        patch.object(install, "run", side_effect=err),
    ):
        rc = install.main(["--phase", "native", "--apply"])

    assert rc == 1
    stderr = capsys.readouterr().err
    assert "NativeBootstrapError: spans: incompatible native table contract" in stderr
    assert "missing/unexpected columns [environment, release]" in stderr
    assert "schema compatibility" in stderr


def test_main_prints_core_bootstrap_error_message(capsys):
    err = core.BootstrapError(
        "spans: missing/unexpected columns [environment, release]"
    )
    with (
        patch.object(install.Config, "from_env", return_value=MagicMock()),
        patch.object(install, "run", side_effect=err),
    ):
        rc = install.main(["--phase", "cdc", "--apply"])

    assert rc == 1
    stderr = capsys.readouterr().err
    assert (
        "BootstrapError: spans: missing/unexpected columns [environment, release]"
        in stderr
    )


def test_main_still_redacts_arbitrary_driver_exceptions(capsys):
    err = RuntimeError("FATAL password=super-secret-value")
    with (
        patch.object(install.Config, "from_env", return_value=MagicMock()),
        patch.object(install, "run", side_effect=err),
    ):
        rc = install.main(["--phase", "native", "--apply"])

    assert rc == 1
    stderr = capsys.readouterr().err
    assert "RuntimeError" in stderr
    assert "super-secret-value" not in stderr


def test_enrich_native_contract_error_appends_column_mismatch_detail():
    base_err = native.NativeBootstrapError("spans: incompatible native table contract")
    rows_calls = [
        [("spans", "MergeTree", "", "", "", "", "CREATE TABLE default.spans ...")],
        [
            ("spans", "environment", "String", "", ""),
            ("spans", "release", "String", "", ""),
        ],
    ]
    with (
        patch.object(
            native,
            "native_definitions",
            return_value={"spans": "CREATE TABLE spans ..."},
        ),
        patch.object(native, "_rows", side_effect=rows_calls),
        patch.object(
            core,
            "_check_table",
            side_effect=core.BootstrapError(
                "spans: missing/unexpected columns [environment, release]"
            ),
        ),
    ):
        enriched = install._enrich_native_contract_error(
            MagicMock(), "default", base_err
        )

    assert isinstance(enriched, native.NativeBootstrapError)
    assert "spans: incompatible native table contract" in str(enriched)
    assert "spans: missing/unexpected columns [environment, release]" in str(enriched)
