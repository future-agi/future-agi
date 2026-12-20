"""Framing for recorded or external content placed in front of a model.

Traces, tool results, eval explanations, attachments, and fetched pages carry
data authored outside the model's system instructions. Recorded or external text
goes inside a delimited block — optionally keyed with a per-turn random nonce
such as ``⟦ext-<random>⟧ ... ⟦/ext-<random>⟧`` — and text inside the block
cannot reproduce the block's markers.

As a second layer, ``neutralize()`` replaces literal markers, known bracket
lookalikes, NFKC compatibility bracket forms, HTML character references, and
backslash or percent escapes that decode to those brackets with ASCII brackets,
while leaving ordinary text unchanged.
"""

from __future__ import annotations

import html
import json
import re
import secrets
import unicodedata
from typing import Any

DATA_OPEN = "⟦"
DATA_CLOSE = "⟧"
EXT_BLOCK_PREFIX = "ext"

# Double/white bracket lookalikes map to ASCII double brackets; single
# compatibility/quill/lenticular square brackets map to single ASCII brackets.
_DOUBLE_OPEN_CODEPOINTS = (
    0x27E6,  # ⟦ MATHEMATICAL LEFT WHITE SQUARE BRACKET
    0x301A,  # 〚 LEFT WHITE SQUARE BRACKET
    0x27EC,  # ⟬ MATHEMATICAL LEFT WHITE TORTOISE SHELL BRACKET
    0x2983,  # ⦃ LEFT WHITE CURLY BRACKET
    0x3016,  # 〖 LEFT WHITE LENTICULAR BRACKET
    0x3018,  # 〘 LEFT WHITE TORTOISE SHELL BRACKET
    0x2E28,  # ⸨ LEFT DOUBLE PARENTHESIS
    0x2985,  # ⦅ LEFT WHITE PARENTHESIS
    0xFF5F,  # ｟ FULLWIDTH LEFT WHITE PARENTHESIS
    0x27EA,  # ⟪ MATHEMATICAL LEFT DOUBLE ANGLE BRACKET
)
_DOUBLE_CLOSE_CODEPOINTS = (
    0x27E7,  # ⟧ MATHEMATICAL RIGHT WHITE SQUARE BRACKET
    0x301B,  # 〛 RIGHT WHITE SQUARE BRACKET
    0x27ED,  # ⟭ MATHEMATICAL RIGHT WHITE TORTOISE SHELL BRACKET
    0x2984,  # ⦄ RIGHT WHITE CURLY BRACKET
    0x3017,  # 〗 RIGHT WHITE LENTICULAR BRACKET
    0x3019,  # 〙 RIGHT WHITE TORTOISE SHELL BRACKET
    0x2E29,  # ⸩ RIGHT DOUBLE PARENTHESIS
    0x2986,  # ⦆ RIGHT WHITE PARENTHESIS
    0xFF60,  # ｠ FULLWIDTH RIGHT WHITE PARENTHESIS
    0x27EB,  # ⟫ MATHEMATICAL RIGHT DOUBLE ANGLE BRACKET
)
_SINGLE_OPEN_CODEPOINTS = (
    0xFF3B,  # ［ FULLWIDTH LEFT SQUARE BRACKET
    0x2045,  # ⁅ LEFT SQUARE BRACKET WITH QUILL
    0x3010,  # 【 LEFT BLACK LENTICULAR BRACKET
)
_SINGLE_CLOSE_CODEPOINTS = (
    0xFF3D,  # ］ FULLWIDTH RIGHT SQUARE BRACKET
    0x2046,  # ⁆ RIGHT SQUARE BRACKET WITH QUILL
    0x3011,  # 】 RIGHT BLACK LENTICULAR BRACKET
)

_BRACKET_CHAR_MAP: dict[str, str] = {}
for _codepoints, _replacement in (
    (_DOUBLE_OPEN_CODEPOINTS, "[["),
    (_DOUBLE_CLOSE_CODEPOINTS, "]]"),
    (_SINGLE_OPEN_CODEPOINTS, "["),
    (_SINGLE_CLOSE_CODEPOINTS, "]"),
):
    for _cp in _codepoints:
        _BRACKET_CHAR_MAP[chr(_cp)] = _replacement

# Include every Unicode compatibility character (such as U+FE17/U+FE18 vertical
# presentation forms) whose NFKC normalization resolves to a bracket entry.
for _cp in range(0x80, 0x110000):
    _ch = chr(_cp)
    if _ch in _BRACKET_CHAR_MAP:
        continue
    _norm = unicodedata.normalize("NFKC", _ch)
    if len(_norm) == 1 and not _norm.isascii() and _norm in _BRACKET_CHAR_MAP:
        _BRACKET_CHAR_MAP[_ch] = _BRACKET_CHAR_MAP[_norm]

_SUBSTITUTES = {DATA_OPEN: "[[", DATA_CLOSE: "]]"}
_DIRECT_BRACKET_RE = re.compile(
    "[" + "".join(re.escape(ch) for ch in _BRACKET_CHAR_MAP) + "]"
)
_PERCENT_FORMS = "|".join(
    "".join(f"%{byte:02x}" for byte in ch.encode("utf-8")) for ch in _BRACKET_CHAR_MAP
)
_ENCODED_BRACKET_RE = re.compile(
    rf"(?P<pct>(?i:{_PERCENT_FORMS}))"
    r"|\\[uUxX]\{(?P<brace>[0-9a-fA-F]{1,8})\}"
    r"|\\u(?P<u4>[0-9a-fA-F]{4})"
    r"|\\U(?P<u8>[0-9a-fA-F]{8})"
    r"|%[uU](?P<pu>[0-9a-fA-F]{4})"
    r"|&(?P<entity>#[xX][0-9a-fA-F]{1,8};?|#[0-9]{1,10};?|[a-zA-Z][a-zA-Z0-9]{1,31};)"
)
_NONCE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _substitute_for_char(ch: str) -> str | None:
    """Return the ASCII bracket substitute for ``ch`` (with NFKC fallback)."""
    direct = _BRACKET_CHAR_MAP.get(ch)
    if direct is not None:
        return direct
    if not ch or ch.isascii():
        return None
    normalized = unicodedata.normalize("NFKC", ch)
    if len(normalized) == 1 and not normalized.isascii():
        return _BRACKET_CHAR_MAP.get(normalized)
    return None


def _substitute_for_codepoint(code_point: int) -> str | None:
    if code_point < 0 or code_point > 0x10FFFF or 0xD800 <= code_point <= 0xDFFF:
        return None
    return _substitute_for_char(chr(code_point))


def _replace_encoded_bracket(match: re.Match[str]) -> str:
    pct = match.group("pct")
    if pct is not None:
        decoded_pct = bytes.fromhex(pct.replace("%", "")).decode("utf-8")
        sub = _substitute_for_char(decoded_pct)
        return sub if sub is not None else match.group(0)

    entity = match.group("entity")
    if entity is not None:
        raw_token = match.group(0)
        decoded_entity = html.unescape(raw_token)
        if decoded_entity != raw_token and len(decoded_entity) == 1:
            sub = _substitute_for_char(decoded_entity)
            if sub is not None:
                return sub
        return raw_token

    hex_digits = (
        match.group("brace")
        or match.group("u4")
        or match.group("u8")
        or match.group("pu")
    )
    if hex_digits is not None:
        sub = _substitute_for_codepoint(int(hex_digits, 16))
        if sub is not None:
            return sub
    return match.group(0)


def neutralize(text: Any) -> str:
    """Recorded text as a string that cannot open or close a data block."""
    if text is None:
        return ""
    # A str subclass keeps its content: ``str()`` of a ``(str, Enum)`` member is
    # "Cls.MEMBER", while ``json.dumps`` writes its value, which is what the
    # model saw before this framing existed.
    s = str.__str__(text) if isinstance(text, str) else str(text)
    has_escape_prefix = "&" in s or "\\" in s or "%" in s
    if s.isascii() and not has_escape_prefix:
        return s
    if has_escape_prefix:
        s = _ENCODED_BRACKET_RE.sub(_replace_encoded_bracket, s)
    if not s.isascii():
        s = _DIRECT_BRACKET_RE.sub(lambda m: _BRACKET_CHAR_MAP[m.group(0)], s)
        if not s.isascii():
            # Fallback for any future compatibility codepoint added to Unicode.
            out: list[str] = []
            changed = False
            for ch in s:
                sub = _substitute_for_char(ch)
                if sub is not None:
                    out.append(sub)
                    changed = True
                else:
                    out.append(ch)
            if changed:
                s = "".join(out)
    return s


def neutralize_tree(value: Any) -> Any:
    """``neutralize`` applied to every string, dict key and leaf of a JSON-like value.

    Needed before ``json.dumps``: with the default ``ensure_ascii`` a marker
    inside a value is written as ``\\u27e6``, which a model reads back as the
    marker itself, so substituting after serialisation would miss it.
    """
    if isinstance(value, str):
        return neutralize(value)
    if isinstance(value, dict):
        return {
            neutralize(k) if isinstance(k, str) else k: neutralize_tree(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [neutralize_tree(v) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    # Anything else is what ``json.dumps(default=str)`` would have written as
    # its ``str`` form, so write that form, neutralised.
    return neutralize(value)


def generate_marker_nonce(nbytes: int = 8) -> str:
    """Generate a per-turn random hex nonce for an external-content block."""
    if nbytes < 4:
        raise ValueError("Marker nonce requires at least 4 random bytes.")
    return secrets.token_hex(nbytes)


def nonce_label(label: str = EXT_BLOCK_PREFIX, nonce: str | None = None) -> str:
    """Build a nonce-suffixed block label such as ``ext-<random>``."""
    token = generate_marker_nonce() if nonce is None else nonce
    if not token or not _NONCE_TOKEN_RE.match(token):
        raise ValueError("Marker nonce must be a non-empty alphanumeric token.")
    clean_label = neutralize(label).strip() or EXT_BLOCK_PREFIX
    return f"{clean_label}-{token}"


def block_open(label: str, *, nonce: str | None = None) -> str:
    resolved = nonce_label(label, nonce) if nonce is not None else label
    return f"{DATA_OPEN}{resolved}{DATA_CLOSE}"


def block_close(label: str, *, nonce: str | None = None) -> str:
    resolved = nonce_label(label, nonce) if nonce is not None else label
    return f"{DATA_OPEN}/{resolved}{DATA_CLOSE}"


def data_block(label: str, body: str, *, nonce: str | None = None) -> str:
    """Wrap already-neutralised ``body`` between this label's markers."""
    opened = block_open(label, nonce=nonce)
    closed = block_close(label, nonce=nonce)
    return f"{opened}\n{body}\n{closed}"


def outside_content_block(
    text: Any,
    *,
    label: str = EXT_BLOCK_PREFIX,
    nonce: str | None = None,
) -> str:
    """Neutralize ``text`` and wrap it in a per-turn random nonce fence."""
    active_nonce = generate_marker_nonce() if nonce is None else nonce
    return data_block(label, neutralize(text), nonce=active_nonce)


def field(text: Any) -> str:
    """One recorded field, neutralised and enclosed in ⟦ ⟧."""
    return f"{DATA_OPEN}{neutralize(text)}{DATA_CLOSE}"


def close_open_field(text: str) -> str:
    """Close a field a length cut left open.

    Recorded text cannot contain either marker, so any surplus of openers is
    ours and is closed here; the block's closing marker then still ends it.
    """
    surplus = text.count(DATA_OPEN) - text.count(DATA_CLOSE)
    return text + DATA_CLOSE * surplus if surplus > 0 else text


def json_data_block(
    label: str,
    value: Any,
    *,
    nonce: str | None = None,
) -> str:
    """A JSON value serialised inside a data block, every string neutralised.

    ``default`` covers values ``json`` cannot encode (UUIDs, datetimes), whose
    ``str`` form is recorded data like any other.
    """
    body = json.dumps(neutralize_tree(value), default=lambda o: neutralize(str(o)))
    return data_block(label, body, nonce=nonce)
