"""Cross-repo parity test for canonical SPDX license text SHA-256 digests (D2).

Verifies that Platform's committed ``fixtures/license_text_sha256.json`` contains valid
canonical SHA-256 digests for all seven supported SPDX licenses, matches ALK's
``fi.alk.harness.corpora.licenses`` whenever importable, and contains zero retired Phase 1
placeholder strings or hashes anywhere in ``futureagi/simulate/``.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "license_text_sha256.json"
SIMULATE_ROOT = Path(__file__).resolve().parents[1]
DATA_FIXTURE_PATH = SIMULATE_ROOT / "data" / "license_text_sha256.json"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# Canonical SPDX digests from spdx/license-list-data (LF line endings).
CANONICAL_SPDX_SHA256: dict[str, str] = {
    "CC0-1.0": "a2010f343487d3f7618affe54f789f5487602331c0a8d03f49e9a7c547cf0499",
    "CC-BY-4.0": "d557539df68e771cc1eedcc91d13f70fca930e508d11eedcafa4b15db49e3744",
    "CC-BY-SA-4.0": "cde7883b9050a1104f4ac19a1572aafd6e5d7323b68351aaf51fbf4beba54966",
    "CC-BY-NC-4.0": "cc97a2c4ff7723a1f25179dc7c18f676fa84191bbb36ea7d0061acaf3c102559",
    "Apache-2.0": "074e6e32c86a4c0ef8b3ed25b721ca23aca83df277cd88106ef7177c354615ff",
    "MIT": "b05785f9f18e6716bab63424b11454513b9943a222595b70411009202fc592b5",
    "OFL-1.1": "8eea8287e5876b539670cadb82e99f9a7afddec6f6730811be1daf25d2e9bcfd",
}

_RETIRED_PLACEHOLDER_INPUTS: tuple[bytes, ...] = (
    b"CC-BY-4.0:FLEURS:Google",
    b"Apache-2.0:Sarvam-Indic-OCR:Sarvam-AI",
    b"CC-BY-NC-4.0:Nayana-OCR:CognitiveLab",
    b"CC-BY-SA-4.0:StreetGeolocation:Mapillary",
)


def test_license_fixture_matches_canonical_spdx_sha256() -> None:
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    prod_data = json.loads(DATA_FIXTURE_PATH.read_text(encoding="utf-8"))
    assert prod_data == data, (
        f"{DATA_FIXTURE_PATH} drifted from test fixture {FIXTURE_PATH}"
    )
    assert isinstance(data, dict)
    assert set(data.keys()) == set(CANONICAL_SPDX_SHA256.keys())
    assert len(data) == 7

    for spdx, digest in data.items():
        assert isinstance(digest, str)
        assert _SHA256_RE.match(digest), f"{spdx}: invalid sha256 {digest!r}"
        assert digest == CANONICAL_SPDX_SHA256[spdx], (
            f"{spdx}: fixture digest {digest} != canonical {CANONICAL_SPDX_SHA256[spdx]}"
        )


def test_license_hash_parity_with_alk_when_importable() -> None:
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    prod_data = json.loads(DATA_FIXTURE_PATH.read_text(encoding="utf-8"))
    assert prod_data == data == CANONICAL_SPDX_SHA256
    try:
        from fi.alk.harness.corpora import licenses as alk_licenses
    except ImportError:
        return

    assert dict(alk_licenses.SPDX_SHA256) == data
    for spdx, expected in data.items():
        assert alk_licenses.license_text_sha256(spdx) == expected


def test_no_retired_placeholder_license_hashes_in_platform_simulate() -> None:
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    forbidden_hashes = {
        hashlib.sha256(raw).hexdigest() for raw in _RETIRED_PLACEHOLDER_INPUTS
    }
    forbidden_strings = {raw.decode("ascii") for raw in _RETIRED_PLACEHOLDER_INPUTS}
    assert not (set(data.values()) & forbidden_hashes)

    this_file = Path(__file__).resolve()
    skip_dirs = {"__pycache__", ".pytest_cache", "node_modules"}
    for path in SIMULATE_ROOT.rglob("*"):
        if not path.is_file() or path.resolve() == this_file:
            continue
        if any(part in skip_dirs for part in path.parts):
            continue
        if path.suffix.lower() not in {
            ".py",
            ".json",
            ".yaml",
            ".yml",
            ".toml",
            ".txt",
        }:
            continue
        content = path.read_text(encoding="utf-8", errors="ignore")
        for needle in forbidden_hashes | forbidden_strings:
            assert needle not in content, (
                f"retired placeholder license string/hash {needle!r} found in {path}"
            )
