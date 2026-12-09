"""The base64 padding table the Go collector and Django must read alike."""

import base64
import binascii
import json
from pathlib import Path

import pytest

FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "fi-collector/pkg/mediaoffload/testdata/base64_padding_parity.json"
)


def _decoded_length(payload):
    try:
        return len(base64.b64decode(payload, validate=True))
    except (binascii.Error, ValueError):
        return -1


@pytest.mark.parametrize(
    "payload,expected", sorted(json.loads(FIXTURE.read_text())["cases"].items())
)
def test_python_reads_padding_as_the_shared_table_says(payload, expected):
    assert _decoded_length(payload) == expected
