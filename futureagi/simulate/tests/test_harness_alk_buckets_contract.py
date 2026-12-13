"""Contract test pinning Platform REASON_ATTRIBUTION to ALK's alk_failure_buckets.v1.json (C2, D8)."""

from __future__ import annotations

import json
from pathlib import Path

from simulate.services.harness_failure_attribution import (
    COPY,
    PUBLIC_CODE_FOR_REASON,
    REASON_ATTRIBUTION,
)

_FIXTURE_PATH = Path(__file__).parent / "fixtures" / "alk_failure_buckets.v1.json"


def test_reason_attribution_matches_alk_buckets_fixture():
    fixture = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))
    actual = {code: str(bucket) for code, bucket in REASON_ATTRIBUTION.items()}
    assert actual == fixture
    assert list(fixture.keys()) == sorted(fixture.keys())


def test_every_reason_code_has_public_code_and_copy():
    assert set(PUBLIC_CODE_FOR_REASON.keys()) == set(REASON_ATTRIBUTION.keys())
    for reason_code, public_code in PUBLIC_CODE_FOR_REASON.items():
        assert public_code in COPY, f"{reason_code} -> {public_code} missing from COPY"
