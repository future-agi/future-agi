#!/usr/bin/env python3
"""Unit tests for scripts/check_django_eol.py."""

from __future__ import annotations

import datetime as dt
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().parent / "check_django_eol.py"
_SPEC = importlib.util.spec_from_file_location("check_django_eol", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
gate = importlib.util.module_from_spec(_SPEC)
sys.modules["check_django_eol"] = gate
_SPEC.loader.exec_module(gate)


def _write_fake_repo(root: Path, version: str, overrides: dict[str, str] | None = None) -> None:
    overrides = overrides or {}
    files = {
        "Dockerfile": f'RUN pip install "django=={overrides.get("Dockerfile", version)}"\n',
        "futureagi/Dockerfile": f'RUN pip install "django=={overrides.get("futureagi/Dockerfile", version)}"\n',
        "futureagi/pyproject.toml": f'dependencies = [\n  "django=={overrides.get("futureagi/pyproject.toml", version)}",\n]\n',
        "futureagi/requirements.txt": f"django=={overrides.get('futureagi/requirements.txt', version)}\n",
        "futureagi/requirements-test.txt": f"django=={overrides.get('futureagi/requirements-test.txt', version)}\n",
        "futureagi/ee/requirements.txt": f"django=={overrides.get('futureagi/ee/requirements.txt', version)}\n",
        "futureagi/uv.lock": (
            '[[package]]\nname = "django"\n'
            f'version = "{overrides.get("futureagi/uv.lock", version)}"\n'
        ),
    }
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


class CheckDjangoEolTests(unittest.TestCase):
    def test_repo_passes_today(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        res = gate.evaluate_django_support(repo_root, today=dt.date(2026, 12, 11))
        self.assertTrue(res["ok"], msg=res["errors"])
        self.assertEqual(res["pinned_version"], "5.2.20")
        self.assertEqual(res["eol_date"], "2028-04-01")
        self.assertEqual(res["warnings"], [])

    def test_eol_series_5_1_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fake_repo(root, "5.1.15")
            res = gate.evaluate_django_support(root, today=dt.date(2026, 12, 11))
            self.assertFalse(res["ok"])
            self.assertTrue(any("reached end-of-support" in e for e in res["errors"]))

    def test_lts_5_2_fails_on_eol_date(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fake_repo(root, "5.2.20")
            res = gate.evaluate_django_support(root, today=dt.date(2028, 4, 1))
            self.assertFalse(res["ok"])
            self.assertTrue(any("reached end-of-support" in e for e in res["errors"]))

    def test_lts_5_2_warns_within_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fake_repo(root, "5.2.20")
            res = gate.evaluate_django_support(root, today=dt.date(2028, 2, 1), warn_days=90)
            self.assertTrue(res["ok"], msg=res["errors"])
            self.assertEqual(len(res["warnings"]), 1)

    def test_manifest_mismatch_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fake_repo(root, "5.2.20", overrides={"Dockerfile": "5.1.15"})
            res = gate.evaluate_django_support(root, today=dt.date(2026, 12, 11))
            self.assertFalse(res["ok"])
            self.assertTrue(any("mismatch" in e for e in res["errors"]))

    def test_unknown_series_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fake_repo(root, "4.1.13")
            res = gate.evaluate_django_support(root, today=dt.date(2026, 12, 11))
            self.assertFalse(res["ok"])
            self.assertTrue(any("not in the known supported release schedule" in e for e in res["errors"]))

    def test_cli_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_fake_repo(root, "5.2.20")
            self.assertEqual(gate.main(["--repo-root", str(root), "--today", "2026-12-11"]), 0)
            self.assertEqual(gate.main(["--repo-root", str(root), "--today", "2028-04-01"]), 1)


if __name__ == "__main__":
    unittest.main()
