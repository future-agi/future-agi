"""Unit tests for the OME-1919 AC3 EE pip-audit CI security gate."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_ee_pip_audit  # noqa: E402


def test_planted_fixable_high_cve_fails_gate(tmp_path):
    audit_json = tmp_path / "audit.json"
    audit_json.write_text(
        json.dumps(
            {
                "dependencies": [
                    {
                        "name": "jinja2",
                        "version": "3.1.2",
                        "vulns": [
                            {
                                "id": "GHSA-h5c8-rqwp-cp95",
                                "aliases": ["CVE-2024-34064"],
                                "fix_versions": ["3.1.4"],
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    exceptions = check_ee_pip_audit.load_exceptions(None)
    blocking, allowlisted, unfixed = check_ee_pip_audit.evaluate_audit_report(
        json.loads(audit_json.read_text(encoding="utf-8")),
        exceptions=exceptions,
        severity_lookup={"GHSA-h5c8-rqwp-cp95": "HIGH"},
    )
    assert len(blocking) == 1
    assert blocking[0]["package"] == "jinja2"
    assert allowlisted == []
    assert unfixed == []


def test_unfixed_chromadb_advisory_warns_without_blocking():
    report = {
        "dependencies": [
            {
                "name": "chromadb",
                "version": "1.5.5",
                "vulns": [
                    {
                        "id": "PYSEC-2026-311",
                        "aliases": ["CVE-2026-45829"],
                        "fix_versions": [],
                    }
                ],
            }
        ]
    }
    blocking, allowlisted, unfixed = check_ee_pip_audit.evaluate_audit_report(
        report,
        exceptions={},
        severity_lookup={"PYSEC-2026-311": "CRITICAL"},
    )
    assert blocking == []
    assert allowlisted == []
    assert len(unfixed) == 1


def test_python_jose_is_always_banned_and_cannot_be_allowlisted(tmp_path):
    bad_exc = tmp_path / "exc.json"
    bad_exc.write_text(
        json.dumps(
            {
                "exceptions": [
                    {
                        "package": "python-jose",
                        "version": "3.5.0",
                        "id": "PYSEC-2024-232",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Banned package"):
        check_ee_pip_audit.load_exceptions(bad_exc)

    req = tmp_path / "ee-requirements.txt"
    req.write_text("python-jose==3.5.0\n", encoding="utf-8")
    hits = check_ee_pip_audit.check_banned_packages([req])
    assert len(hits) == 1


def test_committed_exceptions_file_is_valid_and_contains_no_banned_packages():
    exc_path = Path(__file__).resolve().parents[1] / "ee" / "pip-audit-exceptions.json"
    exceptions = check_ee_pip_audit.load_exceptions(exc_path)
    assert len(exceptions) > 0
    assert all(pkg != "python-jose" for pkg, _, _ in exceptions)
