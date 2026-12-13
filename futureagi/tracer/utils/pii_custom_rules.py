"""Per-project custom PII masking rules shared by Django and the Go collector.

A rule is ``{name, regex, replacement}``. Patterns use Go RE2 syntax because the
collector applies them with Go's ``regexp``. Validation accepts only the RE2
subset whose meaning is identical in Python, and translates the few constructs
spelled differently (``\\z``, ``$``, ``\\s``) so both sides mask the same text
(fi-collector/pkg/privacy/testdata/custom_pii_rules.json is the shared fixture).

Matching uses the google-re2 binding: the same RE2 engine and semantics as Go,
in linear time, applied to the original pattern. The subset validator stays only
for what RE2 itself does not reject: constructs Go and RE2 spell or interpret
differently from the documented subset (Unicode case folding, ``\\p``, POSIX
classes, ``\\Q``, ``{,n}``, leading-zero counts, empty matches) and the nested
repetition shapes the shared fixture lists. All of a project's rules share one
time budget per value; on timeout both Python and Go store UNSCANNABLE_VALUE.
Error messages identify a rule by position only; they never echo the pattern
or any matched value.
"""

import functools
import importlib
import json
import re
import string
import time
from typing import NoReturn

try:
    import re2
except ImportError:  # the binding is missing from this image
    re2 = None

sre_parse = importlib.import_module("re._parser")

MAX_CUSTOM_RULES = 20
MAX_PATTERN_LENGTH = 512
MAX_NAME_LENGTH = 64
MAX_REPLACEMENT_LENGTH = 64
MAX_REPEAT_COUNT = 1000  # Go's regexp limit.
# A bounded repetition of a group that itself repeats or alternates.
MAX_NESTED_REPEAT = 10
# Per-value budget for applying all of a project's rules (Go: customRuleBudget).
APPLY_TIMEOUT_SECONDS = 0.5
# Perl syntax, UTF-8, case-sensitive: Go's defaults.
_RE2_OPTIONS = re2.Options() if re2 is not None else None
# Without the binding custom rules cannot be matched with Go's semantics: they
# are refused at validation and skipped at scrub, and ingestion still imports.
RE2_AVAILABLE = re2 is not None
_RE2_ERRORS = (re.error, OverflowError, RecursionError) + (
    (re2.error,) if re2 is not None else ()
)
RE2_UNAVAILABLE_MESSAGE = "Custom PII rules are unavailable on this server."

_ALLOWED_RULE_KEYS = frozenset({"name", "regex", "replacement"})
_PUNCTUATION = frozenset(string.punctuation)
_GO_WHITESPACE = r"\t\n\f\r "
# No leading zeros: Go reads a{01} as literal text, Python as a repeat.
_REPEAT_RE = re.compile(r"\{(0|[1-9]\d{0,3})(?:(,)(0|[1-9]\d{0,3})?)?\}")
_NAMED_GROUP_RE = re.compile(r"\(\?P<([A-Za-z_][A-Za-z0-9_]{0,31})>")
# No (?i): Go folds case with Unicode rules (K, U+212A), Python ASCII-only.
_SCOPED_FLAGS_RE = re.compile(r"\(\?(s):")
_LEADING_FLAGS_RE = re.compile(r"\(\?([ms]{1,2})\)")
_HEX_RE = re.compile(r"[0-9A-Fa-f]{2}")
_INFINITE = float("inf")


class CustomRuleError(ValueError):
    """A custom rule is invalid. The message never contains the pattern."""


class _Frame:
    __slots__ = (
        "has_repeat",
        "has_unbounded",
        "has_alternation",
        "count_product",
        "nested_factor",
    )

    def __init__(self):
        self.has_repeat = False  # any quantifier, including ?
        self.has_unbounded = False
        self.has_alternation = False
        # Largest product of nested repeat counts (Go rejects products > 1000).
        self.count_product = 1
        # Largest product of bounded repeats wrapping repeats/alternations.
        self.nested_factor = 1


def _reject(position: int, reason: str) -> NoReturn:
    raise CustomRuleError(f"{reason} (at character {position + 1}).")


def to_python_pattern(pattern: str) -> str:
    """Translate an RE2 pattern into the Python pattern with identical matches.

    Raises CustomRuleError for syntax outside the shared subset and for
    repetition shapes that backtrack catastrophically in Python.
    """
    out: list[str] = []
    i, n = 0, len(pattern)
    multiline = False
    leading = _LEADING_FLAGS_RE.match(pattern)
    if leading:
        flags = leading.group(1)
        if len(set(flags)) != len(flags):
            _reject(0, "Repeated inline flag")
        multiline = "m" in flags
        out.append(leading.group(0))
        i = leading.end()

    frames = [_Frame()]
    group_names: set[str] = set()
    # What the next quantifier would repeat: None, "atom" or a closed group frame.
    last: str | _Frame | None = None

    while i < n:
        c = pattern[i]
        if c == "\\":
            if i + 1 >= n:
                _reject(i, "Pattern ends with a backslash")
            e = pattern[i + 1]
            i += 2
            if e in "dDwW" or e in "tnrfva":
                out.append("\\" + e)
                last = "atom"
            elif e == "s":
                out.append(f"[{_GO_WHITESPACE}]")
                last = "atom"
            elif e == "S":
                out.append(f"[^{_GO_WHITESPACE}]")
                last = "atom"
            elif e in "bBA":
                out.append("\\" + e)
                last = None
            elif e == "z":
                out.append(r"\Z")
                last = None
            elif e == "x":
                if not _HEX_RE.fullmatch(pattern, i, i + 2):
                    _reject(i - 2, r"Use \x with exactly two hex digits")
                out.append(pattern[i - 2 : i + 2])
                i += 2
                last = "atom"
            elif e in _PUNCTUATION:
                out.append("\\" + e)
                last = "atom"
            else:
                _reject(i - 2, "Unsupported escape sequence")
        elif c == "[":
            i = _translate_class(pattern, i, out)
            last = "atom"
        elif c == "(":
            if pattern.startswith("(?:", i):
                out.append("(?:")
                i += 3
            elif named := _NAMED_GROUP_RE.match(pattern, i):
                if named.group(1) in group_names:
                    _reject(i, "Duplicate group name")
                group_names.add(named.group(1))
                out.append(named.group(0))
                i = named.end()
            elif scoped := _SCOPED_FLAGS_RE.match(pattern, i):
                if len(set(scoped.group(1))) != len(scoped.group(1)):
                    _reject(i, "Repeated inline flag")
                out.append(scoped.group(0))
                i = scoped.end()
            elif pattern.startswith("(?", i):
                _reject(
                    i, "Unsupported group (lookaround, backreference, comment or flag)"
                )
            else:
                out.append("(")
                i += 1
            frames.append(_Frame())
            last = None
        elif c == ")":
            if len(frames) == 1:
                _reject(i, "Unbalanced parenthesis")
            closed = frames.pop()
            parent = frames[-1]
            parent.has_repeat |= closed.has_repeat
            parent.has_unbounded |= closed.has_unbounded
            parent.has_alternation |= closed.has_alternation
            parent.count_product = max(parent.count_product, closed.count_product)
            parent.nested_factor = max(parent.nested_factor, closed.nested_factor)
            out.append(")")
            i += 1
            last = closed
        elif c == "|":
            frames[-1].has_alternation = True
            out.append("|")
            i += 1
            last = None
        elif c in "*+?{":
            if c == "{":
                repeat = _REPEAT_RE.match(pattern, i)
                if not repeat:
                    _reject(i, r"Write a literal { as \{")
                low = int(repeat.group(1))
                high = (
                    low
                    if repeat.group(2) is None
                    else int(repeat.group(3))
                    if repeat.group(3)
                    else _INFINITE
                )
                if low > MAX_REPEAT_COUNT or (
                    high != _INFINITE and high > MAX_REPEAT_COUNT
                ):
                    _reject(i, f"Repeat counts are limited to {MAX_REPEAT_COUNT}")
                if high < low:
                    _reject(i, "Repeat range is reversed")
                token, i = repeat.group(0), repeat.end()
            else:
                low, high = {"*": (0, _INFINITE), "+": (1, _INFINITE), "?": (0, 1)}[c]
                token, i = c, i + 1
            if last is None:
                _reject(i - len(token), "Nothing to repeat")
            if i < n and pattern[i] == "?":
                token += "?"
                i += 1
            if i < n and pattern[i] in "*+?{":
                _reject(i, "Nested or possessive quantifier")
            group = last if isinstance(last, _Frame) else None
            if high == _INFINITE:
                count_val = max(low, 1)
                product = count_val * (group.count_product if group else 1)
            else:
                count_int = int(high)
                product = max(count_int, 1) * (group.count_product if group else 1)
            if product > MAX_REPEAT_COUNT:
                _reject(
                    i - len(token), f"Nested repeat counts exceed {MAX_REPEAT_COUNT}"
                )
            frames[-1].count_product = max(frames[-1].count_product, product)
            if group and high > 1 and (group.has_repeat or group.has_alternation):
                if high == _INFINITE or group.has_unbounded:
                    _reject(
                        i - len(token),
                        "Nested repetition can backtrack catastrophically",
                    )
                factor = int(high) * group.nested_factor
                if factor > MAX_NESTED_REPEAT:
                    _reject(
                        i - len(token),
                        "Nested repetition can backtrack catastrophically",
                    )
                frames[-1].nested_factor = max(frames[-1].nested_factor, factor)
            frames[-1].has_repeat = True
            if high == _INFINITE:
                frames[-1].has_unbounded = True
            out.append(token)
            last = None
        elif c == "^":
            out.append("^")
            i += 1
            last = None
        elif c == "$":
            # Go's $ is end of text (unless (?m)); Python's also matches before a final \n.
            out.append("$" if multiline else r"\Z")
            i += 1
            last = None
        else:
            out.append(c)
            i += 1
            last = "atom"

    if len(frames) != 1:
        _reject(n - 1, "Unbalanced parenthesis")
    return "".join(out)


def _translate_class(pattern: str, start: int, out: list[str]) -> int:
    """Translate a character class starting at ``start``; return the index after it."""
    i, n = start + 1, len(pattern)
    out.append("[")
    if i < n and pattern[i] == "^":
        out.append("^")
        i += 1
    first = i
    while i < n:
        c = pattern[i]
        if c == "]":
            if i == first:
                _reject(i, r"Write a literal ] in a class as \]")
            out.append("]")
            return i + 1
        if c == "[":
            _reject(i, r"Write a literal [ in a class as \[")
        if c == "\\":
            if i + 1 >= n:
                break
            e = pattern[i + 1]
            i += 2
            if (
                e in "dDwWs"
                and pattern.startswith("-", i)
                and not pattern.startswith("-]", i)
            ):
                # Go reads [\s-z] as a literal '-'; Python would build a range.
                _reject(i, r"Write a literal - after a class escape as \-")
            if e in "dDwW" or e in "tnrfva" or e in _PUNCTUATION:
                out.append("\\" + e)
            elif e == "s":
                out.append(_GO_WHITESPACE)
            elif e == "x" and _HEX_RE.fullmatch(pattern, i, i + 2):
                out.append(pattern[i - 2 : i + 2])
                i += 2
            else:
                _reject(i - 2, "Unsupported escape in a character class")
            continue
        if c in "-&~|" and pattern.startswith(c * 2, i):
            _reject(i, "Doubled class operator")
        out.append(c)
        i += 1
    _reject(start, "Unterminated character class")


def _validate_text(value, field: str, position: int, max_length: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CustomRuleError(f"Rule {position}: {field} is required.")
    if len(value) > max_length:
        raise CustomRuleError(
            f"Rule {position}: {field} must be at most {max_length} characters."
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise CustomRuleError(
            f"Rule {position}: {field} must not contain control characters."
        )
    return value


def validate_pattern(pattern) -> str:
    """Return the Python translation of a valid RE2 pattern or raise CustomRuleError."""
    if not RE2_AVAILABLE:
        raise CustomRuleError(RE2_UNAVAILABLE_MESSAGE)
    if not isinstance(pattern, str) or not pattern:
        raise CustomRuleError("Pattern is required.")
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise CustomRuleError(
            f"Pattern must be at most {MAX_PATTERN_LENGTH} characters."
        )
    translated = to_python_pattern(pattern)
    try:
        re.compile(translated, re.ASCII)
        min_width = sre_parse.parse(translated, re.ASCII).getwidth()[0]
        _re2_compile(pattern)
    except _RE2_ERRORS:
        raise CustomRuleError("Pattern is not a valid regular expression.") from None
    if min_width == 0:
        raise CustomRuleError("Pattern must not match empty text.")
    return translated


def validate_custom_rules(rules) -> list[dict]:
    """Validate the stored/submitted rule list and return it normalized."""
    if rules is None:
        return []
    if not isinstance(rules, list):
        raise CustomRuleError("Custom rules must be a list.")
    if rules and not RE2_AVAILABLE:
        raise CustomRuleError(RE2_UNAVAILABLE_MESSAGE)
    if len(rules) > MAX_CUSTOM_RULES:
        raise CustomRuleError(f"At most {MAX_CUSTOM_RULES} custom rules are allowed.")
    seen: set[str] = set()
    normalized = []
    for position, rule in enumerate(rules, start=1):
        if not isinstance(rule, dict) or set(rule) - _ALLOWED_RULE_KEYS:
            raise CustomRuleError(
                f"Rule {position} must have only name, regex and replacement."
            )
        name = _validate_text(
            rule.get("name"), "name", position, MAX_NAME_LENGTH
        ).strip()
        if name.lower() in seen:
            raise CustomRuleError(f"Rule {position}: names must be unique.")
        seen.add(name.lower())
        replacement = _validate_text(
            rule.get("replacement"), "replacement", position, MAX_REPLACEMENT_LENGTH
        )
        try:
            validate_pattern(rule.get("regex"))
        except CustomRuleError as exc:
            raise CustomRuleError(f"Rule {position}: {exc}") from None
        normalized.append(
            {"name": name, "regex": rule["regex"], "replacement": replacement}
        )
    return normalized


@functools.lru_cache(maxsize=512)
def _re2_compile(pattern: str):
    """Compile the original RE2 pattern; RE2 matches in time linear in the input."""
    return re2.compile(pattern, _RE2_OPTIONS)


def _compile_validated(rules) -> tuple:
    return tuple(
        (_re2_compile(rule["regex"]), rule["replacement"])
        for rule in validate_custom_rules(rules)
    )


@functools.lru_cache(maxsize=256)
def _compile_rules_json(rules_json: str) -> tuple:
    return _compile_validated(json.loads(rules_json))


def compile_custom_rules(rules) -> tuple:
    """Validate and compile rules, cached per rules JSON. Raises CustomRuleError."""
    try:
        rules_json = json.dumps(rules, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return _compile_validated(rules)  # not JSON: validation raises, uncached
    return _compile_rules_json(rules_json)


def apply_custom_rules(text: str, compiled_rules) -> str:
    """Apply rules in order with literal replacements.

    One deadline covers every rule for this value (not one per rule). If it
    passes before a rule starts, TimeoutError is raised; Go's applyCustomRules
    checks the same budget at the same points and returns the same marker.
    """
    deadline = time.monotonic() + APPLY_TIMEOUT_SECONDS
    for pattern, replacement in compiled_rules:
        if time.monotonic() > deadline:
            raise TimeoutError("custom PII rules exceeded the per-value budget")
        text = pattern.sub(lambda _match, r=replacement: r, text)
    return text
