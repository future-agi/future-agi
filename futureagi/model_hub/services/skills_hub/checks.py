"""Portable skill checks. No database access, file execution or network requests."""

from __future__ import annotations

import json
import math
import posixpath
import re
import unicodedata
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterator
from heapq import merge
from typing import cast
from urllib.parse import unquote, urlsplit

import yaml

from model_hub.services.skills_hub.limits import (
    MAX_DESCRIPTION,
    MAX_FILE_BYTES,
    MAX_FILES,
    MAX_FRONTMATTER_BYTES,
    MAX_NAME,
    MAX_PATH,
    MAX_PATH_SEGMENTS,
    MAX_VERSION_BYTES,
    NAME_RE,
    STORED_MAX_FILE_BYTES,
    STORED_MAX_FILES,
    STORED_MAX_VERSION_BYTES,
    format_bytes,
)
from model_hub.services.skills_hub.types import FileInput

_PORTABLE_KEYS = {
    "name",
    "description",
    "license",
    "compatibility",
    "metadata",
    "allowed-tools",
}
_HOST_KEYS = {
    "disable-model-invocation",
    "user-invocable",
    "context",
    "agent",
    "hooks",
    "paths",
    "shell",
    "when_to_use",
    "model",
    "argument-hint",
}
_TRIGGER = re.compile(r"use (this|it)? ?(when|for|to)|when (the )?user|whenever", re.I)
_EXECUTABLE_EXTENSIONS = {".sh", ".py", ".js", ".ts", ".rb", ".ps1"}
_SECRET_PATTERNS = (
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b")),
    ("provider API key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{16,}\b")),
    ("Google API key", re.compile(r"\bAIza[A-Za-z0-9_-]{35}\b")),
    ("Stripe key", re.compile(r"\b[rs]k_live_[A-Za-z0-9]{16,}\b")),
    # A JWT starts only where a token-like run starts. With \b, every "-eyJ" inside
    # one long run was a new start that scanned to the end of the run (quadratic).
    (
        "JWT",
        re.compile(
            r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"
        ),
    ),
)
# Private key blocks are found by _private_key_matches. A lazy BEGIN...END pattern
# scanned to the end of the text for every BEGIN header without an END (quadratic).
# The lookaheads list every header, including one that starts in the dashes of the
# header before it, which a plain finditer would skip.
_PRIVATE_KEY_BEGIN = re.compile(r"(?=(-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----))")
_PRIVATE_KEY_END = re.compile(r"(?=(-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----))")
_ASSIGNMENT = re.compile(
    r"\b(?:api[_-]?key|secret|password|token)\s*[:=]\s*['\"]?", re.I
)
_GENERIC_SECRET = re.compile(
    _ASSIGNMENT.pattern + r"(?P<value>[A-Za-z0-9/+_\-]{16,})", re.I
)
_MARKDOWN_LINK = re.compile(r"!?\[[^\[\]\n]*\]\(\s*(?:<([^>\n]+)>|([^\s)]+))")
_REFERENCE_LINK = re.compile(r"^\s{0,3}\[[^\]\n]+\]:\s*(?:<([^>\n]+)>|(\S+))", re.M)
_CODE_PATH = re.compile(r"(?<!`)`((?:scripts|references|assets)/[^`\n]+)`(?!`)")

# The three rules below match what `fagi skills sync` and the SDK installer refuse
# for Claude Code (futureagi-cli internal/skillsync/content.go and futureagi-sdk
# fi/context/adapters/codex.py). Keep them the same, so that a version that can be
# published can also be installed.
#
# An inline !`command`. The spaces allowed before the backtick are written out
# because the installers read exactly this set.
_SHELL_SUBST = re.compile(r"![ \t\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]*`")
# Claude Code runs a ```! block wherever it stands in SKILL.md.
_SHELL_FENCE_MARK = "```!"
# A line that opens a code fence with "!" in its info string, after any indent,
# quote or list marker. Match it on one line at a time.
_FENCE_PREFIX = re.compile(r"(?:[ \t>]|[-+*][ \t]|[0-9]{1,9}[.)][ \t])*")
_MARKDOWN_EXTENSIONS = {".md", ".markdown"}
_INSTALL_CODES = {"shell_substitution", "skill_md_nested", "frontmatter_duplicate_key"}


def estimate_tokens(text: str) -> int:
    """Estimate tokens from Unicode characters, not encoded bytes."""
    return (len(text) + 3) // 4


def _private_key_matches(text: str) -> list[tuple[int, int, str]]:
    """Each BEGIN header with the first END header after it, in one pass over each."""
    ends = [(match.start(1), match.end(1)) for match in _PRIVATE_KEY_END.finditer(text)]
    end_starts = [start for start, _ in ends]
    matches: list[tuple[int, int, str]] = []
    covered = 0
    for begin in _PRIVATE_KEY_BEGIN.finditer(text):
        if begin.start(1) < covered:
            continue
        index = bisect_left(end_starts, begin.end(1))
        if index == len(ends):
            break
        covered = ends[index][1]
        matches.append((begin.start(1), covered, "private key"))
    return matches


class _UnknownCredentialBoundary(ValueError):
    pass


# Search needs the value itself (including punctuation), not the high-entropy
# run that triggered detection. Accept simple, unambiguous scalar spellings.
_PLAIN_ASSIGNMENT = re.compile(r"(?P<scalar>[\w./+!%:@=~-]+)[ \t]*(?=\r?\n|\Z)")
_QUOTED_ASSIGNMENT = {
    "'": re.compile(r"(?P<scalar>[^'\\\r\n]*)'(?=[\s,}\]]|\Z)"),
    '"': re.compile(r'(?P<scalar>[^"\\\r\n]*)"(?=[\s,}\]]|\Z)'),
}
_FOLLOWING_LINE = re.compile(r"(?:\r?\n[ \t]*)+")


def _assignment_end(text: str, match: re.Match) -> int:
    start = match.end()  # The assignment delimiter includes an optional opening quote.
    quoted = _QUOTED_ASSIGNMENT.get(text[start - 1])
    scalar = (quoted or _PLAIN_ASSIGNMENT).match(text, start)
    if scalar is None:
        raise _UnknownCredentialBoundary
    if not quoted:
        # Only accept a standalone plain assignment. Embedded expressions and
        # indented continuations don't give us a reliable scalar boundary.
        prefix = text[text.rfind("\n", 0, match.start()) + 1 : match.start()]
        if prefix.strip():
            raise _UnknownCredentialBoundary
        following = _FOLLOWING_LINE.match(text, scalar.end())
        if following and following.end() < len(text):
            next_indent = following.end() - (text.rfind("\n", 0, following.end()) + 1)
            if next_indent > len(prefix):
                raise _UnknownCredentialBoundary
    return scalar.end("scalar")


def _secret_matches(
    text: str, *, for_search: bool = False
) -> list[tuple[int, int, str]]:
    matches = [
        (match.start(), match.end(), kind)
        for kind, pattern in _SECRET_PATTERNS
        for match in pattern.finditer(text)
    ]
    matches.extend(_private_key_matches(text))
    for match in _GENERIC_SECRET.finditer(text):
        value = match.group("value")
        counts = Counter(value)
        entropy = -sum(
            (count / len(value)) * math.log2(count / len(value))
            for count in counts.values()
        )
        if entropy >= 3.5:
            matches.append((*match.span("value"), "credential"))
    if for_search and matches:
        # Detection may identify just a prefix, either by entropy or provider
        # format. Keep that prefix AND the full assignment for independent copies.
        detected = {start for start, _, _ in matches}
        for assignment in _ASSIGNMENT.finditer(text):
            if assignment.end() in detected:
                matches.append(
                    (assignment.end(), _assignment_end(text, assignment), "credential")
                )
        return matches
    # A provider key assigned to api_key is one finding, not two.
    merged: list[tuple[int, int, str]] = []
    for start, end, kind in sorted(matches, key=lambda item: (item[0], -item[1])):
        if merged and start < merged[-1][1]:
            old_start, old_end, old_kind = merged[-1]
            merged[-1] = (old_start, max(old_end, end), old_kind)
        else:
            merged.append((start, end, kind))
    return merged


def _redact(text: str, secrets: set[str] | None = None) -> str:
    for start, end, _ in reversed(_secret_matches(text)):
        text = text[:start] + f"[redacted, {end - start} chars]" + text[end:]
    # YAML removes the assignment syntax from a scalar. Retain findings from
    # the source so generic credentials cannot leak through parsed metadata.
    for secret in sorted(secrets or (), key=len, reverse=True):
        text = text.replace(secret, f"[redacted, {len(secret)} chars]")
    return text


def _item(code: str, severity: str, message: str, **location: object) -> dict:
    return {"code": code, "severity": severity, "message": message, **location}


def path_is_valid(path: str) -> bool:
    """Validate without normalizing away evidence of traversal or duplicate paths."""
    if not isinstance(path, str) or not path or len(path) > MAX_PATH:
        return False
    if path.startswith("/") or "\\" in path or re.match(r"^[A-Za-z]:", path):
        return False
    if any(unicodedata.category(char) in {"Cc", "Cs"} for char in path):
        return False
    parts = path.split("/")
    return len(parts) <= MAX_PATH_SEGMENTS and all(
        part not in {"", ".", ".."} and not part.endswith((" ", ".")) for part in parts
    )


def path_directory_collisions(paths: list[str]) -> set[str]:
    """Find files with a file ancestor, including case-insensitive collisions."""
    folded = {path.casefold() for path in paths}
    return {
        path
        for path in paths
        if any(
            "/".join(path.casefold().split("/")[:index]) in folded
            for index in range(1, len(path.split("/")))
        )
    }


def text_is_valid(text: str) -> bool:
    """Only UTF-8 text with printable characters and ordinary whitespace is allowed."""
    return isinstance(text, str) and not any(
        unicodedata.category(char) == "Cs"
        or (unicodedata.category(char) == "Cc" and char not in "\t\n\r")
        for char in text
    )


def _json_frontmatter(value: object, ancestors: set[int], budget: list[int]) -> object:
    """Bound YAML alias expansion and refuse objects a JSON response cannot represent."""
    budget[0] -= 1
    if budget[0] < 0 or len(ancestors) > 64:
        raise ValueError("Frontmatter is too deeply nested.")
    if isinstance(value, str):
        if "\x00" in value or any(unicodedata.category(char) == "Cs" for char in value):
            raise ValueError("Frontmatter text must contain valid Unicode without NUL.")
        return value
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, (dict, list)) and id(value) not in ancestors:
        parents = ancestors | {id(value)}
        if isinstance(value, list):
            return [_json_frontmatter(item, parents, budget) for item in value]
        if not all(
            key is None
            or isinstance(key, (str, bool, int))
            or (isinstance(key, float) and math.isfinite(key))
            for key in value
        ):
            raise ValueError("Frontmatter keys must be JSON-compatible scalars.")
        return {
            _json_frontmatter(key, parents, budget): _json_frontmatter(
                item, parents, budget
            )
            for key, item in value.items()
        }
    raise ValueError("Frontmatter must contain finite JSON-compatible values.")


def _check_yaml_tree(node: yaml.Node, ancestors: set[int], budget: list[int]) -> None:
    """Bound aliases before safe_load can expand YAML merge keys exponentially."""
    budget[0] -= 1
    if budget[0] < 0 or len(ancestors) > 64 or id(node) in ancestors:
        raise ValueError("Frontmatter aliases or nesting exceed the limit.")
    parents = ancestors | {id(node)}
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            _check_yaml_tree(key, parents, budget)
            _check_yaml_tree(value, parents, budget)
    elif isinstance(node, yaml.SequenceNode):
        for child in node.value:
            _check_yaml_tree(child, parents, budget)


def parse_frontmatter(skill_md: str) -> tuple[dict | None, str, list[dict]]:
    """Read a size-bounded YAML mapping delimited by root-level --- lines."""
    lines = skill_md.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        return (
            None,
            skill_md,
            [
                _item(
                    "frontmatter_missing",
                    "error",
                    "Start SKILL.md with YAML frontmatter.",
                    path="SKILL.md",
                    line=1,
                )
            ],
        )
    end = next(
        (
            index
            for index in range(1, len(lines))
            if lines[index].rstrip("\r\n") == "---"
        ),
        None,
    )
    if end is None:
        return (
            None,
            skill_md,
            [
                _item(
                    "frontmatter_invalid",
                    "error",
                    "Close the YAML frontmatter with a --- line.",
                    path="SKILL.md",
                    line=1,
                )
            ],
        )
    block, body = "".join(lines[1:end]), "".join(lines[end + 1 :])
    try:
        if len(block.encode("utf-8")) > MAX_FRONTMATTER_BYTES:
            raise ValueError("Frontmatter exceeds the size limit.")
        node = yaml.compose(block, Loader=yaml.SafeLoader)
        if node is not None:
            _check_yaml_tree(node, set(), [MAX_FRONTMATTER_BYTES])
        parsed = yaml.safe_load(block)
        if not isinstance(parsed, dict) or not all(
            isinstance(key, str) for key in parsed
        ):
            raise ValueError("Frontmatter must be a mapping with text keys.")
        parsed = cast(dict, _json_frontmatter(parsed, set(), [MAX_FRONTMATTER_BYTES]))
    except (yaml.YAMLError, UnicodeError, ValueError, RecursionError):
        # Parser diagnostics can contain source text, including credentials.
        return (
            None,
            body,
            [
                _item(
                    "frontmatter_invalid",
                    "error",
                    "Use a valid YAML mapping of at most 16 KiB with text keys and simple values.",
                    path="SKILL.md",
                    line=1,
                )
            ],
        )
    return parsed, body, []


def _frontmatter_checks(frontmatter: dict, expected_name: str | None) -> list[dict]:
    items: list[dict] = []

    def add(code: str, severity: str, message: str) -> None:
        items.append(_item(code, severity, message, path="SKILL.md"))

    name = frontmatter.get("name")
    if not name:
        add("name_missing", "error", "Add a name to the frontmatter.")
    elif (
        not isinstance(name, str)
        or len(name) > MAX_NAME
        or not re.fullmatch(NAME_RE, name)
    ):
        add(
            "name_invalid",
            "error",
            "Use 1–64 lowercase letters or digits, separated by single hyphens, for the name.",
        )
    elif expected_name is not None and name != expected_name:
        add(
            "name_mismatch",
            "error",
            "The frontmatter name must match this skill's name.",
        )
    description = frontmatter.get("description")
    if not isinstance(description, str) or not description.strip():
        add("description_missing", "error", "Add a description to the frontmatter.")
    else:
        if len(description) > MAX_DESCRIPTION:
            add(
                "description_too_long",
                "error",
                "Keep the description to 1,024 characters or fewer.",
            )
        if len(description) < 40:
            add(
                "description_short",
                "warning",
                "Use at least 40 characters to explain what this skill does.",
            )
        if not _TRIGGER.search(description):
            add(
                "description_trigger_hint",
                "info",
                "Explain when an agent should use this skill in the description.",
            )
    compatibility = frontmatter.get("compatibility")
    if compatibility is not None and len(str(compatibility)) > 500:
        add(
            "compatibility_too_long",
            "error",
            "Keep compatibility notes to 500 characters or fewer.",
        )
    if "metadata" in frontmatter:
        metadata = frontmatter["metadata"]
        if not isinstance(metadata, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in metadata.items()
        ):
            add(
                "metadata_invalid",
                "error",
                "Metadata must map text keys to text values.",
            )
    for key in sorted(frontmatter):
        if key in _HOST_KEYS:
            add(
                "host_extension",
                "info",
                "This frontmatter option is specific to Claude Code; other hosts may ignore it.",
            )
        elif key not in _PORTABLE_KEYS:
            add(
                "frontmatter_unknown_key",
                "warning",
                "This frontmatter option is not part of the portable skill format.",
            )
    if "allowed-tools" in frontmatter:
        add(
            "allowed_tools_note",
            "info",
            "`allowed-tools` pre-approves tools in some agents; it doesn't sandbox the skill.",
        )
    return items


def _opens_shell_fence(line: str) -> bool:
    start = cast(re.Match, _FENCE_PREFIX.match(line)).end()
    fence = line[start : start + 1]
    if fence not in ("`", "~"):
        return False
    info = line[start:].lstrip(fence)
    if len(line) - start - len(info) < 3 or "!" not in info:
        return False
    # The info string of a backtick fence has no backtick before its "!":
    # "```x``` then!" is an inline code span, not a fence.
    return fence == "~" or "`" not in info[: info.index("!")]


def _shell_command_line(content: str) -> int | None:
    """The first line with a command Claude Code would run on loading the text."""
    offsets = [content.find(_SHELL_FENCE_MARK)]
    inline = _SHELL_SUBST.search(content)
    if inline:
        offsets.append(inline.start())
    start = 0
    for line in content.splitlines(keepends=True):
        if _opens_shell_fence(line.splitlines()[0]):
            offsets.append(start)
            break
        start += len(line)
    found = [offset for offset in offsets if offset >= 0]
    return content.count("\n", 0, min(found)) + 1 if found else None


def _shell_command_checks(path: str, content: str) -> list[dict]:
    if posixpath.splitext(path)[1].lower() not in _MARKDOWN_EXTENSIONS:
        return []
    line = _shell_command_line(content)
    if line is None:
        return []
    if posixpath.basename(path) == "SKILL.md":
        return [
            _item(
                "shell_substitution",
                "error",
                "Remove the !`command` or ```! block. Claude Code would run it when the skill loads, so skill sync refuses to install it.",
                path=path,
                line=line,
            )
        ]
    # Only SKILL.md is run on loading, and sync installs the other files.
    return [
        _item(
            "shell_substitution",
            "warning",
            "This !`command` or ```! block is not run from this file, but would be if it were moved into SKILL.md.",
            path=path,
            line=line,
        )
    ]


def _duplicate_frontmatter_checks(skill_md: str) -> list[dict]:
    """Repeated top-level keys. YAML keeps the last value and hides the others."""
    lines = skill_md.splitlines(keepends=True)
    end = next(
        index for index in range(1, len(lines)) if lines[index].rstrip("\r\n") == "---"
    )
    node = yaml.compose("".join(lines[1:end]), Loader=yaml.SafeLoader)
    seen: set[str] = set()
    items: list[dict] = []
    for key, _ in cast(yaml.MappingNode, node).value:
        if key.value in seen:
            items.append(
                _item(
                    "frontmatter_duplicate_key",
                    "error",
                    "Keep each frontmatter option once. This one repeats an option above it.",
                    path="SKILL.md",
                    line=key.start_mark.line + 2,  # The --- line, and lines from 1.
                )
            )
        seen.add(key.value)
    return items


def _link_checks(path: str, content: str, paths: set[str]) -> list[dict]:
    items: list[dict] = []
    matches = (
        [
            (match.start(), match.group(1) or match.group(2))
            for pattern in (_MARKDOWN_LINK, _REFERENCE_LINK)
            for match in pattern.finditer(content)
        ]
        if posixpath.splitext(path)[1].lower() in _MARKDOWN_EXTENSIONS
        else []
    )
    matches.extend(
        (match.start(), match.group(1)) for match in _CODE_PATH.finditer(content)
    )
    seen: set[tuple[int, str]] = set()
    for offset, target in matches:
        try:
            url = urlsplit(target)
        except ValueError:
            continue
        if url.scheme or url.netloc or not url.path or target.startswith("/"):
            continue
        resolved = posixpath.normpath(
            posixpath.join(posixpath.dirname(path), unquote(url.path))
        )
        line = content.count("\n", 0, offset) + 1
        if resolved not in paths and (line, resolved) not in seen:
            items.append(
                _item(
                    "link_broken",
                    "warning",
                    "This relative file reference is not in the skill.",
                    path=path,
                    line=line,
                )
            )
            seen.add((line, resolved))
    return items


def _frontmatter_secrets(
    value: object, *, key: str | None = None, for_search: bool = False
) -> Iterator[tuple[str, str]]:
    """Rescan decoded scalars with their mapping key, not YAML source syntax.

    Escapes, quoted keys, block scalars and aliases can hide assignments from the
    raw-text scan. Keep the same provider patterns/entropy threshold and collect
    values globally so copies elsewhere in the diagnostic DTO are redacted too.
    """
    if isinstance(value, str):
        if for_search and key and _credential_key(key):
            # Decoding supplied an exact scalar boundary, even for folded YAML.
            if value:
                yield value, "credential"
            text = value
        else:
            text = f"{key}: {value}" if key is not None else value
        for start, end, kind in _secret_matches(text, for_search=for_search):
            yield text[start:end], kind
    elif isinstance(value, list):
        for item in value:
            yield from _frontmatter_secrets(item, key=key, for_search=for_search)
    elif isinstance(value, dict):
        for name, item in value.items():
            yield from _frontmatter_secrets(name, for_search=for_search)
            yield from _frontmatter_secrets(item, key=str(name), for_search=for_search)


_CREDENTIAL_FIELD = r"(?:api[_-]?key|secret|password|token)"
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_JSON_CREDENTIAL_KEY = re.compile(r"(?:^| )(?:api ?key|secret|password|token)$")


def _credential_key(key: str) -> bool:
    words = _CAMEL_BOUNDARY.sub(" ", key).casefold()
    return bool(_JSON_CREDENTIAL_KEY.search(re.sub(r"[\W_]+", " ", words).strip()))


_QUOTED_CREDENTIAL_KEY = re.compile(
    rf"['\"](?:[\w.-]+[_-])?{_CREDENTIAL_FIELD}['\"]\s*[:=]", re.I
)
_JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')


def _json_search_secrets(text: str) -> set[str] | None:
    """Collect complete decoded field values, including duplicate properties."""
    secrets: set[str] = set()

    def collect(pairs):
        for key, value in pairs:
            if _credential_key(key):
                if not isinstance(value, str):
                    raise ValueError("Unknown credential boundaries")
                if value:
                    secrets.add(value)
        # No need to materialize an object tree. A nested object in a credential
        # field remains a non-string and is rejected just like a list or number.
        return None

    try:
        json.loads(text, object_pairs_hook=collect)
    except (ValueError, RecursionError):
        return None
    return secrets


WITHHELD_CREDENTIAL = "credential"
WITHHELD_UNREADABLE = "unreadable"


def safe_search_text(
    files: list[FileInput], on_withheld=None
) -> Iterator[tuple[str, str, bool]]:
    """Yield safe path, contiguous searchable span and whether it is a whole file.

    Discover copies across the entire immutable release before emitting anything.
    Suppress a sensitive YAML header rather than guessing raw offsets from decoded
    values. An unparseable header or unclosed key block has no safe boundary.
    When the whole release is left out, on_withheld (if given) is called once
    with WITHHELD_CREDENTIAL or WITHHELD_UNREADABLE before nothing is yielded.
    """

    def withhold(reason):
        if on_withheld is not None:
            on_withheld(reason)

    secrets: set[str] = set()
    escaped_json = []
    bodies = []
    for file in files:
        path, text = file["path"], file["content"]
        for source in (path, text):
            try:
                matches = _secret_matches(source, for_search=True)
            except _UnknownCredentialBoundary:
                withhold(WITHHELD_CREDENTIAL)
                return  # Other files or paths might repeat this scalar.
            for start, end, kind in matches:
                secret = source[start:end]
                secrets.add(secret)
                if kind == "private key":
                    secrets.update(secret.splitlines())
            if _PRIVATE_KEY_BEGIN.search(source) and not _PRIVATE_KEY_END.search(
                source, source.rfind("-----BEGIN ")
            ):
                withhold(WITHHELD_CREDENTIAL)
                return
        if path == "SKILL.md":
            parsed, body, _ = parse_frontmatter(text)
            if parsed is None:
                withhold(WITHHELD_UNREADABLE)
                return
            decoded = set()
            try:
                for value, kind in _frontmatter_secrets(parsed, for_search=True):
                    decoded.add(value)
                    if kind == "private key":
                        decoded.update(value.splitlines())
            except _UnknownCredentialBoundary:
                withhold(WITHHELD_CREDENTIAL)
                return
            secrets.update(decoded)
            if decoded:
                text = body
        document = text.removeprefix(chr(0xFEFF)).strip()  # Optional BOM.
        if (
            path.lower().endswith(".json")
            # Objects and arrays can carry credential fields at any depth. No
            # JSON key or escaped string is possible without a double quote.
            or (document.startswith(("{", "[")) and '"' in document)
            or ("\\" in document and _JSON_STRING.fullmatch(document))
            or _QUOTED_CREDENTIAL_KEY.search(text)
        ):
            fields = _json_search_secrets(document)
            if fields is None:
                # Unknown boundaries also make repeated paths/text unsafe.
                withhold(
                    WITHHELD_CREDENTIAL
                    if _QUOTED_CREDENTIAL_KEY.search(text)
                    else WITHHELD_UNREADABLE
                )
                return
            secrets.update(fields)
            if "\\" in text:
                escaped_json.append(text)
        bodies.append((path, text, text == file["content"]))

    def over_budget():
        # Too many distinct values to redact safely: leave this release out
        # rather than failing the whole search.
        if len(secrets) > 128:
            withhold(WITHHELD_CREDENTIAL)
            return True
        return False

    secrets.discard("")
    if over_budget():
        return
    # A copy in another JSON string can use a different escape spelling. We
    # know the text parses; suppress the complete raw token content rather
    # than guessing offsets in its decoded text. Do this before emitting hits.
    decoded_secrets = tuple(secrets)
    if decoded_secrets:
        for document in escaped_json:
            for token in _JSON_STRING.finditer(document):
                raw = token[0][1:-1]
                if "\\" not in raw:
                    continue
                value = json.loads(token[0])
                if any(secret in value for secret in decoded_secrets):
                    secrets.add(raw)
                    if over_budget():
                        return

    def ranges(text, secret):
        start = text.find(secret)
        size = len(secret)
        while start >= 0:
            last = start
            while True:
                overlap = text.rfind(secret, last + 1, last + 2 * size - 1)
                if overlap < 0:
                    break
                last = overlap
            yield start, last + size
            start = text.find(secret, last + size)

    for path, text, whole in bodies:
        safe_path = "[redacted path]" if any(s in path for s in secrets) else path
        end = 0
        for start, stop in merge(*(ranges(text, s) for s in secrets)):
            if start > end:
                yield safe_path, text[end:start], False
            end = max(end, stop)
        if end < len(text):
            yield safe_path, text[end:], whole and end == 0


def _redacted_frontmatter(value: object, secrets: set[str]) -> object:
    if isinstance(value, str):
        return _redact(value, secrets)
    if isinstance(value, list):
        return [_redacted_frontmatter(item, secrets) for item in value]
    if isinstance(value, dict):
        return {
            _redact(str(key), secrets): _redacted_frontmatter(item, secrets)
            for key, item in value.items()
        }
    return value


def run_checks(
    files: list[FileInput],
    *,
    expected_name: str | None = None,
    stored: bool = False,
    strict_paths: set[str] | None = None,
) -> dict:
    """Check portable metadata, paths, text, budgets, references and credentials.

    ``stored`` checks content already stored (a saved draft or a published
    version) against the STORED_MAX_* bounds, so lowering a setting does not
    block reading, testing or compiling it; new content keeps the configured
    bounds. The rules on what skill sync can install are warnings there, for the
    same reason. On ``strict_paths``, suspected secrets and executable content are
    errors rather than advisory findings.
    """
    max_files, max_file_bytes, max_version_bytes = (
        (STORED_MAX_FILES, STORED_MAX_FILE_BYTES, STORED_MAX_VERSION_BYTES)
        if stored
        else (MAX_FILES, MAX_FILE_BYTES, MAX_VERSION_BYTES)
    )
    items: list[dict] = []
    texts: dict[str, str] = {}
    seen: set[str] = set()
    secrets: set[str] = set()
    total_bytes = total_tokens = 0
    if len(files) > max_files:
        items.append(
            _item(
                "too_many_files",
                "error",
                f"Keep each skill to {max_files} files or fewer.",
            )
        )
    collisions = path_directory_collisions([file["path"] for file in files])
    for file in files:
        path, content = file["path"], file["content"]
        if path in collisions:
            items.append(
                _item(
                    "path_invalid",
                    "error",
                    "A file path cannot also be a directory, even with different letter case.",
                    path=path,
                )
            )
        if not path_is_valid(path):
            items.append(
                _item(
                    "path_invalid",
                    "error",
                    "Use a relative POSIX path with no empty, dot, parent or trailing-space segments; allow at most 255 characters and eight segments.",
                    path=path,
                )
            )
        if path.endswith("/SKILL.md"):
            items.append(
                _item(
                    "skill_md_nested",
                    "error",
                    "Keep one SKILL.md, at the root of the skill. Skill sync refuses to install a skill inside a skill.",
                    path=path,
                )
            )
        folded = path.casefold()
        if folded in seen:
            items.append(
                _item(
                    "path_duplicate",
                    "error",
                    "Another file has the same path when letter case is ignored.",
                    path=path,
                )
            )
        seen.add(folded)
        if not text_is_valid(content):
            items.append(
                _item(
                    "file_not_text",
                    "error",
                    "Use UTF-8 text without NUL or other control characters except tabs and line breaks.",
                    path=path,
                )
            )
            continue
        size = len(content.encode("utf-8"))
        total_bytes += size
        total_tokens += estimate_tokens(content)
        if size > max_file_bytes:
            items.append(
                _item(
                    "file_too_large",
                    "error",
                    f"Keep each file to {format_bytes(max_file_bytes)} or fewer of UTF-8 text.",
                    path=path,
                )
            )
        texts.setdefault(path, content)
        if not content.strip():
            items.append(
                _item("file_empty", "warning", "This file is empty.", path=path)
            )
        for start, end, kind in _secret_matches(content):
            secrets.add(content[start:end])
            items.append(
                _item(
                    "secret_suspected",
                    "warning",
                    f"A possible {kind} was found. Remove it and use an environment variable instead.",
                    path=path,
                    line=content.count("\n", 0, start) + 1,
                    detail={"redacted": f"[redacted, {end - start} chars]"},
                )
            )
        if (
            path.startswith("scripts/")
            or posixpath.splitext(path)[1].lower() in _EXECUTABLE_EXTENSIONS
        ):
            items.append(
                _item(
                    "executable_content",
                    "info",
                    "Agents may run these. Review them before promoting.",
                    path=path,
                )
            )
    if total_bytes > max_version_bytes:
        items.append(
            _item(
                "bundle_too_large",
                "error",
                f"Keep the skill's total UTF-8 content to {format_bytes(max_version_bytes)} or fewer.",
            )
        )
    frontmatter = None
    if "SKILL.md" not in {file["path"] for file in files}:
        items.append(
            _item(
                "root_missing", "error", "Add a SKILL.md file at the root of the skill."
            )
        )
    elif "SKILL.md" in texts:
        frontmatter, _, parsed_items = parse_frontmatter(texts["SKILL.md"])
        items.extend(parsed_items)
        if frontmatter is not None:
            items.extend(_duplicate_frontmatter_checks(texts["SKILL.md"]))
            items.extend(_frontmatter_checks(frontmatter, expected_name))
            for secret, kind in _frontmatter_secrets(frontmatter):
                if secret not in secrets:
                    secrets.add(secret)
                    items.append(
                        _item(
                            "secret_suspected",
                            "warning",
                            f"A possible {kind} was found. Remove it and use an environment variable instead.",
                            path="SKILL.md",
                            detail={"redacted": f"[redacted, {len(secret)} chars]"},
                        )
                    )
        if len(texts["SKILL.md"].splitlines()) > 500:
            items.append(
                _item(
                    "skill_md_long",
                    "warning",
                    "SKILL.md is over 500 lines. Move supporting detail into other files.",
                    path="SKILL.md",
                )
            )
        if estimate_tokens(texts["SKILL.md"]) > 5000:
            items.append(
                _item(
                    "skill_md_tokens",
                    "warning",
                    "SKILL.md is over approximately 5,000 tokens. Move supporting detail into other files.",
                    path="SKILL.md",
                )
            )
    for path, content in texts.items():
        items.extend(_shell_command_checks(path, content))
        items.extend(_link_checks(path, content, set(texts)))
    if stored:
        # These rules are newer than some stored versions. Such a version stays
        # readable and testable; it can no longer be published.
        for item in items:
            if item["code"] in _INSTALL_CODES:
                item["severity"] = "warning"
    if strict_paths:
        # A generated change must not introduce secrets (including in a name)
        # or executable content. Match file identities before display redaction.
        flagged = {item["path"] for item in items if item["code"] == "secret_suspected"}
        for path in sorted(strict_paths):
            content = texts.get(path, "")
            if _secret_matches(path) or any(secret in path for secret in secrets):
                message = "Remove the credential from the file name."
            elif path not in flagged and any(secret in content for secret in secrets):
                message = "Remove the credential from the file content."
            else:
                continue
            items.append(_item("secret_suspected", "error", message, path=path))
        for item in items:
            if item.get("path") in strict_paths and item["code"] in {
                "secret_suspected",
                "executable_content",
            }:
                item["severity"] = "error"
    # Never echo credentials via diagnostics, including metadata and filenames.
    for item in items:
        if "path" in item:
            item["path"] = _redact(item["path"], secrets)
    metadata_tokens = sum(
        estimate_tokens(frontmatter[key])
        for key in ("name", "description")
        if frontmatter and isinstance(frontmatter.get(key), str)
    )
    return {
        "items": items,
        "summary": {
            key: sum(item["severity"] == severity for item in items)
            for key, severity in (
                ("errors", "error"),
                ("warnings", "warning"),
                ("infos", "info"),
            )
        },
        "tokens": {
            "metadata": metadata_tokens,
            "skill_md": estimate_tokens(texts.get("SKILL.md", "")),
            "total": total_tokens,
        },
        "frontmatter": _redacted_frontmatter(frontmatter, secrets),
    }
