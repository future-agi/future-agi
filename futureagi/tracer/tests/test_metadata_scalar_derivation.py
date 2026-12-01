"""Typed metadata derivation in split_attributes, in lockstep with fi-collector.

The cases are shared with fi-collector/pkg/adapter/metadata_test.go, so the
Python backfill and the Go collector derive the same ``metadata.<key>``
attributes from the same ``metadata`` JSON string.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tracer.services.clickhouse.v2.adapter import split_attributes

CASES_PATH = (
    Path(__file__).resolve().parents[3]
    / "fi-collector/pkg/adapter/testdata/metadata_derivation.json"
)
CASES = json.loads(CASES_PATH.read_text())["cases"]


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_shared_metadata_derivation_cases(case):
    attributes = case["attributes"]
    s, n, b, extra = split_attributes(attributes)
    without = {k: v for k, v in attributes.items() if k != "metadata"}
    bs, bn, bb, bextra = split_attributes(without)

    # Derivation only adds keys: every explicit attribute is untouched.
    assert {k: n[k] for k in bn} == bn
    assert {k: b[k] for k in bb} == bb
    assert {k: s[k] for k in bs} == bs
    assert {k: extra[k] for k in bextra} == bextra

    derived_number = {k: v for k, v in n.items() if k not in bn and k != "metadata"}
    derived_bool = {k: v for k, v in b.items() if k not in bb}
    assert derived_number == {k: float(v) for k, v in case["number"].items()}
    assert derived_bool == case["bool"]
    assert set(s) - set(bs) <= {"metadata"}


def test_metadata_json_string_is_kept_as_stored():
    raw = '{"retry_count": 3, "vip": true}'
    s, n, b, _ = split_attributes({"metadata": raw})
    assert s["metadata"] == raw
    assert n == {"metadata.retry_count": 3.0}
    assert b == {"metadata.vip": 1}


def test_oversized_metadata_derives_nothing():
    raw = '{"a": 1}' + " " * (64 * 1024)
    _, n, _, _ = split_attributes({"metadata": raw})
    assert "metadata.a" not in n


def test_size_cap_counts_utf8_bytes_not_characters():
    over = "é" * (32 * 1024)  # 32 Ki characters, 64 KiB of UTF-8
    _, n, _, _ = split_attributes({"metadata": '{"a": 1, "s": "' + over + '"}'})
    assert "metadata.a" not in n
    under = "é" * (16 * 1024)
    _, n, _, _ = split_attributes({"metadata": '{"a": 1, "s": "' + under + '"}'})
    assert n["metadata.a"] == 1.0


def test_bool_is_not_counted_as_a_number():
    _, n, b, _ = split_attributes({"metadata": '{"flag": true, "count": 1}'})
    assert n == {"metadata.count": 1.0}
    assert b == {"metadata.flag": 1}
