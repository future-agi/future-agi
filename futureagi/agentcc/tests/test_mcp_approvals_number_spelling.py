"""Cross-language parity tests for MCP approval argument fingerprinting.

Verifies that Python's ``args_fingerprint`` matches the Go gateway's
``CanonicalApprovalArgs`` across every case in
``api_contracts/gateway/mcp-approval-number-cases.json`` (both directly from
``json.loads`` and after a PostgreSQL ``jsonb`` round-trip) as well as extra
large-exponent, negative-zero, nested, and non-finite edge cases.
"""

import json
import math
from pathlib import Path

import pytest
from django.db import connection

from agentcc.services.mcp_approval_summary import _literal, args_fingerprint

_CASES_PATH = (
    Path(__file__).resolve().parents[3]
    / "api_contracts"
    / "gateway"
    / "mcp-approval-number-cases.json"
)
_NUMBER_CASES = json.loads(_CASES_PATH.read_text(encoding="utf-8"))["cases"]


def _jsonb_roundtrip(raw_json: str) -> dict:
    """Mirror the webhook -> Django JSONField -> Postgres jsonb -> Python path."""
    parsed = json.loads(raw_json)
    try:
        payload = json.dumps(parsed, allow_nan=False)
    except ValueError:
        return parsed
    with connection.cursor() as cur:
        cur.execute("SELECT %s::jsonb", [payload])
        (stored,) = cur.fetchone()
    if isinstance(stored, str):
        return json.loads(stored)
    return stored


@pytest.mark.parametrize("case", _NUMBER_CASES, ids=lambda c: c["name"])
def test_args_fingerprint_matches_gateway_number_cases_direct(case):
    parsed = json.loads(case["arguments"])
    got = args_fingerprint(parsed)
    if case["approvable"]:
        assert got == case["args_hash"], (
            f"{case['name']}: got {got}, expected {case['args_hash']} "
            f"for canonical {case['canonical']}"
        )
    else:
        assert got != case["args_hash"], (
            f"{case['name']}: non-approvable case unexpectedly matched gateway hash"
        )


@pytest.mark.django_db
@pytest.mark.parametrize("case", _NUMBER_CASES, ids=lambda c: c["name"])
def test_args_fingerprint_matches_gateway_number_cases_via_postgres_jsonb(case):
    stored = _jsonb_roundtrip(case["arguments"])
    got = args_fingerprint(stored)
    if case["approvable"]:
        assert got == case["args_hash"], (
            f"{case['name']} (jsonb): got {got}, expected {case['args_hash']}"
        )
    else:
        assert got != case["args_hash"], (
            f"{case['name']} (jsonb): non-approvable case unexpectedly matched"
        )


@pytest.mark.parametrize(
    ("raw_json", "expected_canonical"),
    [
        ('{"n":0}', '{"n":0}'),
        ('{"n":-0}', '{"n":0}'),
        ('{"n":-0.0}', '{"n":0.0}'),
        ('{"n":1.0}', '{"n":1.0}'),
        ('{"n":1e-5}', '{"n":1e-05}'),
        ('{"n":1e16}', '{"n":10000000000000000}'),
        ('{"n":-1.5e16}', '{"n":-15000000000000000}'),
        ('{"n":1e21}', '{"n":1000000000000000000000}'),
        ('{"n":1e23}', '{"n":100000000000000000000000}'),
        (
            '{"a":[1e16,-0.0,{"b":-1.5e16,"c":1e-5,"d":1.0,"e":0,"f":1e21}],"flag":true}',
            '{"a":[10000000000000000,0.0,{"b":-15000000000000000,"c":1e-05,"d":1.0,"e":0,"f":1000000000000000000000}],"flag":true}',
        ),
    ],
)
def test_args_fingerprint_edge_cases_match_canonical_sha256(
    raw_json, expected_canonical
):
    from hashlib import sha256

    parsed = json.loads(raw_json)
    expected = sha256(expected_canonical.encode("utf-8")).hexdigest()
    assert args_fingerprint(parsed) == expected


def test_args_fingerprint_rejects_non_finite_and_preserves_booleans():
    assert args_fingerprint({"n": math.nan}) is None
    assert args_fingerprint({"n": math.inf}) is None
    assert args_fingerprint({"n": -math.inf}) is None
    assert _literal(1e16) == ("10000000000000000", "number")
    assert _literal(-1.5e16) == ("-15000000000000000", "number")
    assert _literal(-0.0) == ("0.0", "number")
    assert _literal(True) == ("true", "boolean")
