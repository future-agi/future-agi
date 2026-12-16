"""Sampling probabilities have one numeric representation on both ingest paths."""

import math

import pytest

from tracer.services.clickhouse.v2.adapter import split_attributes
from tracer.utils.otel import process_attributes

pytestmark = pytest.mark.unit

RATIO_KEY = "fi.sampling.ratio"
VALID_RATIOS = [
    pytest.param(0.25, id="fraction"),
    pytest.param(math.nextafter(0.0, 1.0), id="small-positive"),
    pytest.param(1.0, id="float-one"),
    pytest.param(1, id="integer-one"),
]
INVALID_RATIOS = [
    pytest.param(True, id="true-not-one"),
    pytest.param(False, id="false-not-zero"),
    pytest.param("0.25", id="numeric-string"),
    pytest.param("", id="empty-string"),
    pytest.param(0, id="integer-zero"),
    pytest.param(0.0, id="float-zero"),
    pytest.param(-0.0, id="negative-zero"),
    pytest.param(-1, id="integer-negative"),
    pytest.param(-0.25, id="float-negative"),
    pytest.param(2, id="integer-above-one"),
    pytest.param(math.nextafter(1.0, 2.0), id="just-above-one"),
    pytest.param(10**400, id="oversized-integer"),
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="positive-infinity"),
    pytest.param(float("-inf"), id="negative-infinity"),
    pytest.param(None, id="null"),
    pytest.param([0.25], id="list"),
    pytest.param({"value": 0.25}, id="object"),
]


@pytest.mark.parametrize("ratio", VALID_RATIOS)
def test_sampling_ratio_v2_is_stored_only_in_attrs_number(ratio):
    strings, numbers, booleans, extra = split_attributes({RATIO_KEY: ratio})

    assert numbers == {RATIO_KEY: float(ratio)}
    assert type(numbers[RATIO_KEY]) is float
    assert strings == booleans == extra == {}


@pytest.mark.parametrize("ratio", INVALID_RATIOS)
def test_sampling_ratio_v2_invalid_is_absent_from_every_tier(ratio):
    tiers = split_attributes({RATIO_KEY: ratio})

    assert tiers == ({}, {}, {}, {}), (
        "invalid ratio must not be demoted to another tier"
    )


@pytest.mark.parametrize("ratio", VALID_RATIOS)
def test_sampling_ratio_legacy_process_attributes_preserves_numeric_value(ratio):
    attrs = {RATIO_KEY: ratio}

    processed = process_attributes(attrs)

    assert processed[RATIO_KEY] == ratio
    assert type(processed[RATIO_KEY]) in (int, float)
    assert split_attributes(processed) == ({}, {RATIO_KEY: float(ratio)}, {}, {})


@pytest.mark.parametrize("ratio", INVALID_RATIOS)
def test_sampling_ratio_legacy_process_attributes_ignores_invalid_value(ratio):
    attrs = {RATIO_KEY: ratio, "ordinary.number": -2}

    processed = process_attributes(attrs)

    assert RATIO_KEY not in processed
    assert processed == {"ordinary.number": -2}
    # process_attributes already promises a copy, not caller-owned mutation.
    assert RATIO_KEY in attrs
    assert attrs[RATIO_KEY] is ratio


def test_sampling_ratio_absent_does_not_synthesize_attribute():
    assert process_attributes({}) == {}
    assert split_attributes({}) == ({}, {}, {}, {})
    assert split_attributes(None) == ({}, {}, {}, {})


def test_sampling_ratio_validation_does_not_change_unrelated_attributes():
    attrs = {
        "ordinary.negative": -2,
        "ordinary.zero": 0,
        "ordinary.large": 2,
        "ordinary.bool": True,
        "ordinary.string": "0.25",
        "ordinary.object": {"value": 0.25},
    }

    assert process_attributes(attrs) == attrs
    assert split_attributes(attrs) == (
        {"ordinary.string": "0.25"},
        {"ordinary.negative": -2.0, "ordinary.zero": 0.0, "ordinary.large": 2.0},
        {"ordinary.bool": 1},
        {"ordinary.object": {"value": 0.25}},
    )
