"""Regression checks for Python dependency exports and security floors (OME-1919)."""

from __future__ import annotations

import re
from pathlib import Path

from packaging.version import Version

FUTUREAGI_DIR = Path(__file__).resolve().parents[2]
REQUIREMENTS_TXT = FUTUREAGI_DIR / "requirements.txt"
EE_REQUIREMENTS_TXT = FUTUREAGI_DIR / "ee" / "requirements.txt"
UV_LOCK = FUTUREAGI_DIR / "uv.lock"

_PIN_RE = re.compile(r"^([A-Za-z0-9_.-]+)==([^\s;]+)")


def _parse_pins(path: Path) -> dict[str, Version]:
    pins: dict[str, Version] = {}
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _PIN_RE.match(stripped)
        if match:
            pins[match.group(1).lower().replace("_", "-")] = Version(match.group(2))
    return pins


def test_python_jose_absent_from_all_dependency_files():
    """python-jose (GHSA-3qf3-8w2g-rqmx, no fix) must never reappear in exports or lock."""
    for path in (REQUIREMENTS_TXT, EE_REQUIREMENTS_TXT, UV_LOCK):
        text = path.read_text()
        assert not re.search(
            r'(^|name = ")python-jose([^a-z0-9_-]|$)',
            text,
            flags=re.IGNORECASE | re.MULTILINE,
        ), f"Banned package python-jose found in {path.relative_to(FUTUREAGI_DIR)}"


def test_ee_requirements_meets_advisory_fix_floors():
    """EE extras export must stay on fixed mako, oauthlib and transformers."""
    ee_pins = _parse_pins(EE_REQUIREMENTS_TXT)
    assert ee_pins["mako"] >= Version("1.3.12"), f"mako={ee_pins['mako']} < 1.3.12"
    assert ee_pins["oauthlib"] >= Version("4.0.1"), (
        f"oauthlib={ee_pins['oauthlib']} < 4.0.1"
    )
    assert ee_pins["transformers"] >= Version("5.25.0"), (
        f"transformers={ee_pins['transformers']} < 5.25.0"
    )


def test_chromadb_stays_isolated_out_of_oss_base_requirements():
    """chromadb carries unfixed advisories and must remain absent from base OSS requirements."""
    oss_pins = _parse_pins(REQUIREMENTS_TXT)
    assert "chromadb" not in oss_pins
