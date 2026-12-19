"""Regression checks for Python dependency exports and security floors."""

from __future__ import annotations

import re
from pathlib import Path

from packaging.version import Version

FUTUREAGI_DIR = Path(__file__).resolve().parents[2]
REQUIREMENTS_TXT = FUTUREAGI_DIR / "requirements.txt"
REQUIREMENTS_TEST_TXT = FUTUREAGI_DIR / "requirements-test.txt"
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
    for path in (REQUIREMENTS_TXT, REQUIREMENTS_TEST_TXT, EE_REQUIREMENTS_TXT, UV_LOCK):
        text = path.read_text()
        assert not re.search(
            r'(^|name = ")python-jose([^a-z0-9_-]|$)',
            text,
            flags=re.IGNORECASE | re.MULTILINE,
        ), f"Banned package python-jose found in {path.relative_to(FUTUREAGI_DIR)}"


def test_oss_and_ee_requirements_meet_advisory_fix_floors():
    """OSS and EE exports must stay at or above all resolved security fix floors."""
    oss_pins = _parse_pins(REQUIREMENTS_TXT)
    test_pins = _parse_pins(REQUIREMENTS_TEST_TXT)
    ee_pins = _parse_pins(EE_REQUIREMENTS_TXT)

    shared_floors = {
        "cryptography": "50.0.0",
        "djangorestframework": "3.18.2",
        "filelock": "4.3.0",
        "idna": "3.15",
        "langchain-core": "1.2.22",
        "langchain-text-splitters": "1.0.0",
        "multidict": "6.9.0",
        "requests": "2.33.0",
        "setuptools": "84.1.0",
        "soupsieve": "4.0.0",
    }
    for pkg, min_ver in shared_floors.items():
        for label, pins in (
            ("requirements.txt", oss_pins),
            ("requirements-test.txt", test_pins),
            ("ee/requirements.txt", ee_pins),
        ):
            assert pkg in pins, f"{pkg} missing from {label}"
            assert pins[pkg] >= Version(min_ver), (
                f"{label} {pkg}={pins[pkg]} < {min_ver}"
            )

    ee_only_floors = {
        "authlib": "1.9.1",
        "fsspec": "2026.6.0",
        "langchain": "1.0.0",
        "pygments": "2.20.0",
        "transformers": "5.10.0",
        "wcmatch": "11.2",
    }
    for pkg, min_ver in ee_only_floors.items():
        assert pkg in ee_pins, f"{pkg} missing from ee/requirements.txt"
        assert ee_pins[pkg] >= Version(min_ver), (
            f"ee/requirements.txt {pkg}={ee_pins[pkg]} < {min_ver}"
        )

    assert ee_pins["mako"] >= Version("1.3.12"), f"mako={ee_pins['mako']} < 1.3.12"
    if "oauthlib" in ee_pins:
        assert ee_pins["oauthlib"] >= Version("4.0.1"), (
            f"oauthlib={ee_pins['oauthlib']} < 4.0.1"
        )


def test_chromadb_absent_from_all_dependency_files():
    """chromadb carries CRITICAL advisories with no fix and must not ship in any image."""
    for path in (REQUIREMENTS_TXT, REQUIREMENTS_TEST_TXT, EE_REQUIREMENTS_TXT):
        assert "chromadb" not in _parse_pins(path), (
            f"chromadb pinned in {path.relative_to(FUTUREAGI_DIR)}"
        )
    assert not re.search(r'^name = "chromadb"$', UV_LOCK.read_text(), re.MULTILINE), (
        "chromadb locked in uv.lock"
    )
