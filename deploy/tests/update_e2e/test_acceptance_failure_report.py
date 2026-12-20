"""Regression tests verifying acceptance failure reports emit only closed codes and error classes."""

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

ACCEPTANCE_PATH = Path(__file__).resolve().parent / "acceptance.py"


def _load_acceptance():
    spec = importlib.util.spec_from_file_location(
        "update_e2e_acceptance", ACCEPTANCE_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_resolve_source_failure_report_omits_exception_text(
    tmp_path, monkeypatch, capsys
):
    acceptance = _load_acceptance()
    secret_marker = "PRIVATE_UPSTREAM_VALUE_987654321"
    monkeypatch.setattr(acceptance, "home_path", lambda p: Path(p))

    with patch.object(
        acceptance.NativeAcceptance,
        "upgrade_source",
        side_effect=RuntimeError(f"remote detail {secret_marker}"),
    ):
        rc = acceptance.resolve_source(tmp_path)

    assert rc == 1
    report = json.loads((tmp_path / "failure.json").read_text(encoding="utf-8"))
    assert report == {
        "code": "upgrade_source_unresolved",
        "error_type": "RuntimeError",
        "status": "failed",
    }
    assert "reason" not in report
    assert secret_marker not in (tmp_path / "failure.json").read_text(encoding="utf-8")

    captured = capsys.readouterr()
    assert "upgrade_source_unresolved" in captured.err
    assert secret_marker not in captured.err


def test_main_acceptance_failure_report_omits_exception_text(
    tmp_path, monkeypatch, capsys
):
    acceptance = _load_acceptance()
    secret_marker = "PRIVATE_ACCEPTANCE_SECRET_123456"
    out_dir = tmp_path / "out"

    monkeypatch.setattr(acceptance, "native_ci", lambda: True)
    monkeypatch.setattr(acceptance, "home_path", lambda p: Path(p))
    with patch.object(
        acceptance.NativeAcceptance,
        "command",
        side_effect=ValueError(f"sensitive output {secret_marker}"),
    ):
        rc = acceptance.main(["--mode", "a-b-c", "--out", str(out_dir)])

    assert rc == 1
    report = json.loads((out_dir / "failure.json").read_text(encoding="utf-8"))
    assert report == {
        "code": "acceptance_failed",
        "error_type": "ValueError",
        "status": "failed",
    }
    assert "reason" not in report
    assert secret_marker not in (out_dir / "failure.json").read_text(encoding="utf-8")

    captured = capsys.readouterr()
    assert "acceptance_failed" in captured.err
    assert secret_marker not in captured.err
