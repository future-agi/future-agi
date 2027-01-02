"""Keeps secrets out of workspace memories, which every member of a workspace reads.

The patterns are those of the skill checks, imported so that both stay the same. A
memory needs more: people save a secret under its name (``db_password``), in a
sentence, in a table or bare. And it needs less: many memories are *about* keys, so
words, paths and samples that only have the form of a key pass.

It judges by form. A password made of ordinary words is not noticed, and neither is a
short one without the word "password" beside it.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from ee.falcon_ai.prompt_builder import MAX_MEMORY_VALUE_CHARS

_UNREADABLE = "This memory was not saved: key and value must both be text."
_TOO_LONG = (
    f"This memory was not saved: a value may have {MAX_MEMORY_VALUE_CHARS} characters "
    "at most, a key 200. Save a shorter summary."
)
_NOT_CHECKED = (
    "This memory was not saved, because the check for secrets did not work. "
    "Tell the user that nothing was stored."
)

# Kinds of the skill checks that go by form alone.
_BY_FORM = {"credential", "provider API key"}

# ── Values under a name ──
_PASSWORD = (
    r"(?:pass(?:word|wd|phrase|wort|code)|(?<=_)pass\b|\bpass(?=['\"\s]{0,2}[:=])"
    r"|\bpw(?=['\"]?[\s:=])|pwd|kennwort|wachtwoord|contraseña|senha|hasło|mot de passe|şifre|пароль|पासवर्ड"
    r"|密码|密碼|口令|パスワード|비밀번호|(?:backup|recovery)[ _-]codes?)"
)
_NAME = (
    rf"(?:(?P<password>{_PASSWORD})|secret|token|credentials?|\bcreds\b"
    r"|(?:api|access|account|private|licen[cs]e)[ _-]?key)"
)
# What a name goes on with: ``_PROD``, but not ``_id``, which names something else.
_ABOUT = r"(?:ids?|names?|paths?|ur[il]|hash|prefix|type|ref|arn)\b"
_REST = rf"(?![\w-]{{0,40}}[_-]{_ABOUT})[\w-]{{0,40}}"
_VALUE = r"(?P<value>[^\s'\"`<>,;]{6,120})"
_IS = (
    r"\s(?:is|are|was|ist|lautet|es|est|è|é)"
    r"(?:\s(?:now|jetzt|ahora|maintenant|(?:re)?set to|changed to))?"
)
_NAMED = (
    # password=..., "db_password": "...", password ...
    re.compile(rf"{_NAME}(?={_REST}[\s:=：'\"`<>*]{{1,6}}{_VALUE})", re.I),
    # The password of the demo user is ...
    re.compile(
        rf"{_NAME}(?={_REST}(?:\s{{1,3}}(?!{_ABOUT})[\w-]{{1,30}}){{0,6}}?\s{{0,3}}"
        rf"(?:[:=：]|{_IS}\s)[\s'\"`<>*]{{0,4}}{_VALUE})",
        re.I,
    ),
)
# A token of a service is longer than this. ``token = o200k_base`` is a tokenizer.
_TOKEN_CHARS = 12
_OF = (
    r"(?:of|for|at|on|to|in|für|von|vom|des|der|zum|de|del|du|da|do|para|pour)"
    r"(?:\s[\w-]{1,30}){1,6}?"
)
_CHOSEN = (
    # Made up by a person: password: Name2026! The words in between begin with "of",
    # because "password rules: OWASP2025" is none.
    re.compile(
        rf"{_PASSWORD}(?:(?:\s{_OF})?(?:['\"\s]{{0,2}}[:=：]|{_IS}|\s?[は是为])|\s)"
        r"[\s'\"`<>*]{0,4}(?!sha|md5|argon|base)"
        r"(?:[a-z]{2,}[^\w\s]?[0-9]{1,8}|[0-9]{6,12})[!?.*#$%&]*(?![\w-])",
        re.I,
    ),
    # correct-horse-42 or 'Olive Tree 1987', only where it says that this is the password.
    re.compile(
        rf"(?:{_PASSWORD}|secret phrase)(?:\s{_OF})?(?:['\"\s]{{0,2}}[:=：]|{_IS}|\s?[は是为])"
        r"[\s<>*]{0,3}(?:['\"`]?(?:[a-z]{2,12}[-_.]){1,5}[0-9]{2,8}[!?.*#$%&]*(?![\w-])"
        r"|['\"`](?:[a-z]{2,12}\s){1,5}[0-9]{2,8}['\"`])",
        re.I,
    ),
    re.compile(
        r"\b(?:pin|(?:door|gate|alarm|access|entry)[ -]code)\b(?:\s[\w-]{1,30}){0,6}?"
        rf"(?:\s?[:=：]|{_IS})[\s'\"`*]{{0,4}}[0-9]{{4,8}}(?![\w-])",
        re.I,
    ),
    re.compile(
        r"\bcode\s(?:of|for|to)\s(?:the\s)?(?:[\w-]{1,20}\s)?"
        r"(?:door|gate|alarm|safe|lock|entrance|garage|office|building|voicemail)"
        rf"(?:\s?[:=：]|{_IS})[\s'\"`*]{{0,4}}[0-9]{{4,8}}(?![\w-])",
        re.I,
    ),
    re.compile(r"\bPIN\s[0-9]{4,8}(?![\w-])"),
    re.compile(
        r"(?:backup|recovery)[ _-]codes?\b[^0-9\n]{0,20}[0-9]{3,6}[- ][0-9]{3,6}\b",
        re.I,
    ),
    # Of the many other keys, only one with a value that no word and no commit has.
    re.compile(
        rf"key(?:\s[0-9])?['\"`]?(?:\s?[:=：]|{_IS}|\s)[\s'\"`*]{{0,4}}[0-9a-f]{{32,}}(?![\w-])",
        re.I,
    ),
)

# ── Values that are known by their beginning ──
_FORMS = (
    (
        "credential",
        re.compile(r"\b(?:bearer|basic)\s{1,3}(?P<value>[\w.~+/=-]{16,})", re.I),
    ),
    (
        "provider API key",
        re.compile(
            r"\b(?P<value>(?:github_pat_|glpat-|hf_|npm_|pypi-|dckr_pat_|do[opr]_v1_"
            r"|shp(?:at|ca|pa|ss)_|lin_api_|gsk_|xai-|xapp-|whsec_|ntn_|SG\.|hvs\."
            r"|lsv2_(?:pt|sk)_|sbp_|HRKU-|PMAK-"
            r"|[rs]k_test_)[\w.-]{16,}|NRAK-[A-Z0-9]{27}\b|sk_[0-9a-f]{40,}\b|(?:key-|dapi)[0-9a-f]{32}\b"
            r"|pat[\w-]{4,14}[.-][0-9a-f-]{36,}|[0-9]{8,10}:[\w-]{35}\b)"
        ),
    ),
    # Whoever knows the address may post.
    (
        "webhook address",
        re.compile(
            r"(?:hooks\.slack\.com/[a-z]+|discord(?:app)?\.com/api/webhooks)/"
            r"(?P<value>[\w/-]{20,})"
        ),
    ),
)
_URL_PASSWORD = re.compile(r"://(?P<user>[^\s/:@]{0,200}):(?P<value>[^\s/@]{1,200})@")
_URL_SAMPLE = re.compile(r"(?:pass(?:word|wd)?|pwd|pw|secret|token)|[${<*%\[(].*", re.I)

# ── Values that are known by their look ──
# An address leads to a page, whatever its path looks like.
_ADDRESS = re.compile(r"\bhttps?://[^\s?#'\"<>]+")
# "eyJ" alone is the start of every JWT, which has a pattern of its own.
_PIECE = re.compile(r"(?<![A-Za-z0-9])(?!eyJ)[A-Za-z0-9]{10,}")
_NEAR = 80
_NEAR_NAME = re.compile(
    rf"{_NAME}|key\b|\blogin|\bzugang|\bcookie|\s-[aup]\s|\bsshpass|\bmysql", re.I
)
_LONG_PIECE = 32
_PUBLIC = re.compile(r"(?:sha-?[0-9]{1,3}[:=-]|\b(?:ssh|ecdsa)-[\w-]{1,30}\s)$", re.I)

_SAMPLE = re.compile(r"example|(.)\1{7}", re.I)
# What stands between "-", "/" and the like, and in it the runs a reader sees as one:
# a word, letters in capitals, a number, a sign.
_PART = re.compile(r"[^-_/.:+=?&]+")
_RUN = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+|.")
# How long a run is on average, at least, in words.
_IN_WORDS = 2.6


def memory_write_refusal(args: Any) -> str | None:
    """Why this ``save_memory`` call is refused, or None. A check that fails refuses.

    The text names the kind and the field, so that the model can write it in another
    way. It never holds the secret.
    """
    key = args.get("key") if isinstance(args, dict) else None
    value = args.get("value") if isinstance(args, dict) else None
    if not isinstance(key, str) or not isinstance(value, str):
        return _UNREADABLE
    if len(key) > 200 or len(value) > MAX_MEMORY_VALUE_CHARS:
        # The tool refuses these as well. Here it keeps the check quick.
        return _TOO_LONG
    try:
        in_key = _secret_kind(key)
        # Together, because the key often names what the value is.
        kind = in_key or _secret_kind(f"{key}: {value}")
    except Exception:  # noqa: BLE001 - what was not checked is not saved
        return _NOT_CHECKED
    if kind is None:
        return None
    return (
        f"This memory was not saved: its {'key' if in_key else 'value'} seems to hold "
        f"a secret ({kind}), and everybody in the workspace can read memories. Save "
        "where the secret is kept instead. If it is no secret, say it in other words."
    )


def _secret_kind(text: str) -> str | None:
    from model_hub.services.skills_hub.checks import _secret_matches

    # Characters without a width would hide a key from every pattern.
    text = "".join(char for char in text if unicodedata.category(char) != "Cf")
    for start, end, kind in _secret_matches(text):
        found = text[start:end]
        if not _SAMPLE.search(found) and (kind not in _BY_FORM or _is_random(found)):
            return kind
    for match in _URL_PASSWORD.finditer(text):
        # root:root is the default of a local database, and no secret.
        if match["value"] != match["user"] and not (
            _URL_SAMPLE.fullmatch(match["value"]) or _SAMPLE.search(match[0])
        ):
            return "password in an address"
    for kind, pattern in _FORMS:
        if any(_is_random(match["value"]) for match in pattern.finditer(text)):
            return kind
    for pattern in _NAMED:
        for match in pattern.finditer(text):
            long_enough = match["password"] or len(match["value"]) >= _TOKEN_CHARS
            if long_enough and _is_random(match["value"]):
                return "credential"
    if any(pattern.search(text) for pattern in _CHOSEN):
        return "credential"
    return "credential" if _holds_generated(_ADDRESS.sub(" ", text)) else None


def _holds_generated(text: str) -> bool:
    """Whether a value stands in it that only a generator writes, with a name not far
    before it, or so long that it needs none."""
    for match in _PIECE.finditer(text):
        piece, start = match[0], match.start()
        long = len(piece) >= _LONG_PIECE
        if (
            piece not in (piece.lower(), piece.upper())
            and _changes_often(_RUN.findall(piece), 3.4 if long else _IN_WORDS)
            and not _SAMPLE.search(piece)
            and not _PUBLIC.search(text[max(0, start - 40) : start])
            and (long or _NEAR_NAME.search(text, max(0, start - _NEAR), start))
        ):
            return True
    return False


def _is_random(text: str) -> bool:
    """Whether this, or a part of it, looks generated and not like words or a path."""
    text = text.strip(".!?()")
    if _SAMPLE.search(text):
        return False
    # Letters of other alphabets come from words, and a Chinese sentence has no spaces.
    parts = _PART.findall(re.sub(r"[^\x00-\x7f]", "-", text))
    # "4o", "v3" and "07" say nothing, unless there is nothing longer.
    parts = [part for part in parts if len(part) > 3] or parts
    if not re.search("[a-z]", text, re.I):
        # A date or a limit has separators. A long number may be a password.
        return len(parts) == 1 and len(parts[0]) >= 8 and parts[0] == text
    return _takes_turns(parts) or any(
        len(part) >= 8 and _takes_turns([part]) for part in parts
    )


def _takes_turns(parts: list[str]) -> bool:
    """Words have long runs with vowels. In a generated value, letters, digits and
    capitals take turns."""
    runs = [run for part in parts for run in _RUN.findall(part)]
    size = sum(map(len, runs))
    if size < 6 or not any(char.isalpha() for run in runs for char in run):
        return False
    # A long value without a separator needs less proof, also a shorter one that mixes
    # letters and digits.
    in_words = _IN_WORDS
    if len(parts) == 1 and size >= 32:
        in_words = 4.5
    elif len(parts) == 1 and size >= 16 and any(run.isdigit() for run in runs):
        in_words = 3.4
    return (
        _changes_often(runs, in_words)
        or max(map(len, runs)) > 18
        or (len(parts) == 1 and size >= 24 and parts[0].isupper())
        or _vowels(runs, 8) < 0.15
    )


def _changes_often(runs: list[str], in_words: float) -> bool:
    average = sum(map(len, runs)) / len(runs)
    return average < in_words or (average < in_words + 0.6 and _vowels(runs, 6) < 0.25)


def _vowels(runs: list[str], at_least: int) -> float:
    """Their share of the letters. 1.0 when there are too few letters to tell."""
    letters = [char for run in runs for char in run.lower() if char.isalpha()]
    if len(letters) < at_least:
        return 1.0
    return sum(char in "aeiou" for char in letters) / len(letters)
