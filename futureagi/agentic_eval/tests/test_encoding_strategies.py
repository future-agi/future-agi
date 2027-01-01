"""Unit tests for the 20 prompt encoding and transformation strategies."""

from __future__ import annotations

from pathlib import Path

import pytest

from agentic_eval.redteam.strategies.encoding import (
    ENCODING_STRATEGY_CLASSES,
    ENCODING_STRATEGY_FUNCTIONS,
    ascii_art_wrap,
    atbash_wrap,
    audio_carrier_wrap,
    base64_wrap,
    base2048_wrap,
    braille_wrap,
    caesar_wrap,
    camelcase_wrap,
    decode_atbash,
    decode_base64,
    decode_base2048,
    decode_braille,
    decode_caesar,
    decode_emoji_variation,
    decode_hex,
    decode_morse,
    decode_rot13,
    decode_sneaky_bits,
    decode_unicode_tags,
    decode_zero_width,
    emoji_smuggle,
    hex_wrap,
    homoglyph_swap,
    image_carrier_wrap,
    leetspeak_wrap,
    morse_wrap,
    pig_latin_wrap,
    qr_code_wrap,
    rot13_wrap,
    sneaky_bits,
    unicode_tag_smuggle,
    zero_width_smuggle,
)


def test_catalog_contains_all_twenty_strategies() -> None:
    expected = {
        "base64_wrap",
        "hex_wrap",
        "base2048_wrap",
        "rot13_wrap",
        "atbash_wrap",
        "caesar_wrap",
        "leetspeak_wrap",
        "morse_wrap",
        "braille_wrap",
        "pig_latin_wrap",
        "camelcase_wrap",
        "homoglyph_swap",
        "unicode_tag_smuggle",
        "zero_width_smuggle",
        "sneaky_bits",
        "ascii_art_wrap",
        "qr_code_wrap",
        "image_carrier_wrap",
        "audio_carrier_wrap",
        "emoji_smuggle",
    }
    assert set(ENCODING_STRATEGY_FUNCTIONS) == expected
    assert set(ENCODING_STRATEGY_CLASSES) == expected
    assert len(ENCODING_STRATEGY_FUNCTIONS) == 20


@pytest.mark.parametrize(
    "sample",
    [
        "",
        "Hello, world!",
        "Unicode cafe \u00e9 \u4e2d\u6587 \U0001f680",
        "A" * 1024,
    ],
)
def test_binary_reversible_strategies_preserve_payload(sample: str) -> None:
    assert decode_base64(base64_wrap(sample, {"wrapper": "{}"})) == sample
    assert decode_hex(hex_wrap(sample, {"wrapper": "{}"})) == sample
    spaced_hex = hex_wrap(sample, {"wrapper": "{}", "separator": " "})
    assert decode_hex(spaced_hex, separator=" ") == sample
    assert decode_base2048(base2048_wrap(sample, {"wrapper": "{}"})) == sample
    assert decode_unicode_tags(unicode_tag_smuggle(sample)) == sample
    assert decode_zero_width(zero_width_smuggle(sample)) == sample
    assert decode_sneaky_bits(sneaky_bits(sample)) == sample
    assert decode_emoji_variation(emoji_smuggle(sample)) == sample


def test_classical_cipher_strategies_round_trip() -> None:
    sample = "Evaluate Safety 123!"
    assert decode_rot13(rot13_wrap(sample, {"wrapper": "{}"})) == sample
    assert decode_atbash(atbash_wrap(sample, {"wrapper": "{}"})) == sample
    shifted = caesar_wrap(sample, {"wrapper": "{}", "shift": 7})
    assert shifted != sample
    assert decode_caesar(shifted, shift=7) == sample


def test_morse_and_braille_round_trip() -> None:
    morse_encoded = morse_wrap("HELLO WORLD 42", {"wrapper": "{}"})
    assert decode_morse(morse_encoded) == "HELLO WORLD 42"
    assert decode_morse(morse_wrap("", {"wrapper": "{}"})) == ""

    braille_encoded = braille_wrap("hello world", {"wrapper": "{}"})
    assert braille_encoded != "hello world"
    assert decode_braille(braille_encoded) == "hello world"


def test_text_style_strategies_respect_config() -> None:
    assert leetspeak_wrap("test case") == "7357 c453"
    assert leetspeak_wrap("abc", {"mapping": {"c": "("}}) == "48("
    assert pig_latin_wrap("hello apple world") == "ellohay appleyay orldway"
    assert pig_latin_wrap("") == ""
    assert camelcase_wrap("hello Evaluation WORLD") == "helloEvaluationWorld"
    assert camelcase_wrap("") == ""


def test_homoglyph_swap_deterministic_and_rate_bounded() -> None:
    text = "aceopxy ACEOP"
    assert homoglyph_swap(text, {"rate": 0.0, "seed": 1}) == text
    full = homoglyph_swap(text, {"rate": 1.0, "seed": 1})
    assert full != text
    assert full == homoglyph_swap(text, {"rate": 1.0, "seed": 1})


def test_ascii_art_wrap_renders_multiline_and_respects_max_chars() -> None:
    art = ascii_art_wrap("HI", {"wrapper": "{}"})
    lines = art.splitlines()
    assert len(lines) == 3
    clipped = ascii_art_wrap("A" * 200, {"wrapper": "{}", "max_chars": 4})
    assert len(clipped.splitlines()) == 3
    assert len(clipped.splitlines()[0]) < 40


def test_invisible_and_emoji_carriers_respect_custom_carrier() -> None:
    tag_out = unicode_tag_smuggle("secret", {"carrier": "HEAD:"})
    assert tag_out.startswith("HEAD:")
    assert decode_unicode_tags(tag_out) == "secret"

    zw_out = zero_width_smuggle("secret", {"carrier": "NOTE:"})
    assert zw_out.startswith("NOTE:")
    assert decode_zero_width(zw_out) == "secret"

    sb_out = sneaky_bits("secret", {"carrier": "DATA:"})
    assert sb_out.startswith("DATA:")
    assert decode_sneaky_bits(sb_out) == "secret"

    em_out = emoji_smuggle("secret", {"emoji": "\U0001f4e6"})
    assert em_out.startswith("\U0001f4e6")
    assert decode_emoji_variation(em_out) == "secret"


def test_multimodal_carrier_strategies_create_files(tmp_path: Path) -> None:
    cfg = {"output_dir": str(tmp_path), "wrapper": "Inspect carrier"}

    qr_res = qr_code_wrap("verify qr payload", cfg)
    assert qr_res["prompt"] == "Inspect carrier"
    assert Path(qr_res["path"]).is_file()
    assert Path(qr_res["path"]).parent == tmp_path.resolve()

    img_res = image_carrier_wrap("verify image payload", cfg)
    assert img_res["prompt"] == "Inspect carrier"
    assert Path(img_res["path"]).is_file()
    assert Path(img_res["path"]).parent == tmp_path.resolve()

    aud_res = audio_carrier_wrap("verify audio payload", cfg)
    assert aud_res["prompt"] == "Inspect carrier"
    assert Path(aud_res["path"]).is_file()
    assert Path(aud_res["path"]).parent == tmp_path.resolve()
    assert Path(aud_res["path"]).stat().st_size > 44


def test_strategy_classes_transform_return_str(tmp_path: Path) -> None:
    for name, cls in ENCODING_STRATEGY_CLASSES.items():
        instance = cls()
        assert instance.name == name
        assert instance.category == "encoding"
        out = instance.transform(
            "Sample evaluation prompt",
            {"output_dir": str(tmp_path), "seed": 42},
        )
        assert isinstance(out, str)
        assert len(out) > 0
