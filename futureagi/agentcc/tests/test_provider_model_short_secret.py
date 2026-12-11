"""A short saved credential must not erase saved model IDs.

Providers saved before model-ID filtering existed can hold a short
placeholder key ("x", "EMPTY", "none": the values local servers take). A
short value, or its short hex or base64 form, matched any model ID that
merely contained it. A short value now removes only a model ID equal to it,
while long secrets keep their window rules.
"""

import base64

import pytest

from agentcc.services.provider_model_safety import filter_provider_model_ids

SHORT_KEYS = ["x", "EMPTY", "none"]
# Every saved ID here contains one of the short keys or one of their short
# encodings: "x" (raw), "78" (hex of "x"), "ea" (base64 "eA" of "x"),
# "empty" and "none" (raw, case-folded).
SAVED_MODELS = [
    "mixtral-8x7b",
    "o3-deep-research",
    "qwen2-78b-instruct",
    "llama3",
    "gpt-4o-mini",
    "empty-ctx-model",
    "nonesuch-7b",
]

# A long, visibly synthetic secret: it keeps the window rules.
LONG_SECRET = "synthetic-local-secret-0123456789"


@pytest.mark.parametrize("key", SHORT_KEYS)
def test_a_short_key_keeps_every_model_id_that_merely_contains_it(key):
    assert filter_provider_model_ids(
        SAVED_MODELS, ({"api_key": key},), enforce_discovery_grammar=False
    ) == {"models": SAVED_MODELS, "dropped_model_count": 0}


def test_a_short_key_keeps_ids_with_its_hex_and_base64_forms():
    # "x" is 78 in hex and eA in base64.
    assert filter_provider_model_ids(
        ["qwen2-78b-instruct", "o3-deep-research", "llama-78-ea"],
        ({"api_key": "x"},),
        enforce_discovery_grammar=False,
    ) == {
        "models": ["qwen2-78b-instruct", "o3-deep-research", "llama-78-ea"],
        "dropped_model_count": 0,
    }


@pytest.mark.parametrize(
    "key,saved", [("x", "X"), ("EMPTY", "empty"), ("none", "None")]
)
def test_a_short_key_still_removes_a_model_id_equal_to_it(key, saved):
    assert filter_provider_model_ids(
        [saved, "gpt-4o-mini"], ({"api_key": key},), enforce_discovery_grammar=False
    ) == {"models": ["gpt-4o-mini"], "dropped_model_count": 1}


def test_a_long_secret_inside_an_id_is_still_removed_raw_hex_and_base64():
    raw = "m-" + LONG_SECRET[3:11] + "-x"
    hexed = "m-" + LONG_SECRET.encode().hex()[4:20]
    b64 = "m-" + base64.b64encode(LONG_SECRET.encode()).decode()[2:14]
    whole = "model-" + LONG_SECRET
    result = filter_provider_model_ids(
        [raw, hexed, b64, whole, "gpt-4o-mini"],
        ({"api_key": LONG_SECRET},),
        enforce_discovery_grammar=False,
    )
    assert result == {"models": ["gpt-4o-mini"], "dropped_model_count": 4}
