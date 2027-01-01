from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import json
import logging
import re
import shlex
import zlib
from bisect import bisect_left
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from threading import Lock
from typing import Any

from django.utils import timezone
from minio.error import S3Error

from simulate.models import HostedHarnessAttempt
from simulate.services.hosted_sandbox.guest_files import read_file_head
from simulate.services.private_key_redaction import redact_private_keys
from tfc.logging import credential_scrub
from tfc.utils.private_storage import get_private_object, put_private_object
from tfc.utils.storage_client import get_storage_client

logger = logging.getLogger("simulate.hosted_harness_diagnostics")

_ENTRYPOINT_COMMAND_ID_FILE = "/run/futureagi/entrypoint-command-id"
_ENTRYPOINT_LOG_LIMIT_BYTES = 2 * 1024 * 1024
_PROCESS_LOG_LIMIT_BYTES = 4 * 1024 * 1024
_EPHEMERAL_LOG_LIMIT_BYTES = 512 * 1024
_MAX_COMPRESSED_DIAGNOSTICS_BYTES = 16 * 1024 * 1024
_MAX_DECOMPRESSED_DIAGNOSTICS_BYTES = 16 * 1024 * 1024
_DECOMPRESS_CHUNK_BYTES = 64 * 1024
_AUTHORED_FILE_LIMIT_BYTES = 16 * 1024
_AUTHORED_CONTRACT_LIMIT_BYTES = 64 * 1024
_AUTHORED_FILES_LIMIT_BYTES = 1024 * 1024
_MIN_SECRET_FRAGMENT_LENGTH = 8
_HELD_VALUE_TOTAL_LIMIT = 4096
_SCRUB_FAILED = credential_scrub.MARKER_FORMAT.format("scrub-failed")
_EARLIER_CUT_NOTE = "[earlier output truncated]\n"
_LATER_CUT_NOTE = "\n[later output truncated]"
# How much a capture cut before its redaction keeps beyond its limit, at least.
_CUT_MARGIN_CHARS = 64 * 1024
# Room for one character of a secret in an escaped spelling, "\xf0\x9f\x98\x80".
_ESCAPED_CHARACTER_CHARS = 16
# The characters an escape starts with, and room for the longest named entity.
_ESCAPE_START = re.compile(r"[%\\&+]")
_ESCAPE_WIDTH = 40
_REDACTION_CACHE_LIMIT = 128
_redaction_cache: dict[str, tuple[str, ...]] = {}
_redaction_cache_lock = Lock()
_BEARER_TOKEN = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+")
_QUERY_TOKEN = re.compile(
    r"(?i)([?&](?:(?:access_)?token|api_?key|secret|password|sig|signature)=)[^&\s]+"
)
_ANSI_ESCAPE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_CONTROL_CHARACTER_TRANSLATION = {
    code: None
    for code in range(128)
    if (code < 32 and code not in {9, 10, 13}) or code == 127
}
_SENSITIVE_ASSIGNMENT = re.compile(
    r"""(?ix)
    (
        ["']?
        (?:
            authorization
            | (?:api|access|secret|private)[_-]?key
            | (?:client|api|app|webhook|signing)?[_-]?secret
            | (?:access|refresh|id|session|auth)?[_-]?token
            | password
            | passwd
            | credential
        )
        ["']?
        \s*[:=]\s*
        ["']?
    )
    (?:(?<=")[^"\n]+|(?<=')[^'\n]+|[^"',}\s]+)
    """
)
# A value that is already the private key mask is kept whole, not cut to its first word.
_ENV_SECRET_ASSIGNMENT = re.compile(
    r"\b([A-Z0-9_]*(?:KEY|SECRET|TOKEN|PASSWORD|PASSWD|PASSPHRASE)S?\s*=\s*[\"']?)"
    r"(?!\[REDACTED PRIVATE KEY\](?:[\s\"',;&]|$))"
    r"(?:(?<=\")[^\"\n]+|(?<=')[^'\n]+|[^\s\"'=,;&][^\s\"',;&]*)"
)
_BASIC_AUTH = re.compile(
    r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?basic\s+)[A-Za-z0-9+/=._~-]+"
)
# Private key blocks are found by _redact_private_keys. A lazy BEGIN...END pattern
# scanned to the end of the text for every BEGIN header without an END (quadratic).
# The lookaheads list every header, including one that starts in the dashes of the
# header before it, which a plain finditer would skip. A BEGIN header with no END
# after it is redacted with the base64 and whitespace run that follows it.
_PRIVATE_KEY_BEGIN = re.compile(r"(?=(-----BEGIN [^-\n]*PRIVATE KEY-----))")
_PRIVATE_KEY_END = re.compile(r"(?=(-----END [^-\n]*PRIVATE KEY-----))")
_PRIVATE_KEY_BODY = re.compile(r"[A-Za-z0-9+/=\s]*")
# A JWT starts only where a token-like run starts. With \b, every "-eyJ" inside
# one long run was a new start that scanned to the end of the run (quadratic).
_JWT_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
)
_AWS_ACCESS_KEY = re.compile(r"\b(?:AKIA|ASIA|AIDA|AROA)[0-9A-Z]{16}\b")
_PROVIDER_API_KEY = re.compile(
    r"\b(?:fagi_ep_|sk-(?:proj-|live-|test-|ant-)?|(?:sk|pk|rk)_(?:live|test)_"
    r"|gh[pousr]_|github_pat_|glpat-|xox[baprs]-|xapp-|whsec_|hf_|AIza)"
    r"[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_-])"
)
_GENERIC_PK_KEY = re.compile(r"\bpk_[A-Za-z0-9_-]{20,}\b")
_URL_CREDENTIALS = re.compile(r"(?i)(\b[a-z][a-z0-9+.\-]{0,20}://[^/\s:@]+:)[^\s/]+(@)")
_SCOPE_SEGMENT = re.compile(r"^[a-z0-9_-]{1,32}$")
_AUTHORED_CUT = re.compile(r"\n(?=\[truncated after \d+ of \d+ bytes\]$)", re.MULTILINE)
_CUT_TOKEN_LIMIT_CHARS = 4096
# Runs in the sandbox, so a manifest's values (process env among them) never leave it.
_MANIFEST_NAMES_SCRIPT = (
    "import json,sys;"
    "m=json.load(open(sys.argv[1]));"
    "m=m if isinstance(m,dict) else {};"
    "n=lambda v:[k for k in (v if isinstance(v,dict) else "
    '[x.get("name") if isinstance(x,dict) else x for x in v] '
    "if isinstance(v,list) else []) if isinstance(k,str)];"
    'print("processes: "+json.dumps(n(m.get("processes"))));'
    'print("capabilities: "+json.dumps(n(m.get("capabilities"))))'
)


def _process_log_command(work: str = "/work") -> str:
    """List every process log, labelled build (carried in the authoring files) or run.

    ``diagnostics`` holds the run's own worker logs, retained there when its worlds are torn
    down. Sorting puts the build's logs first, so a tail-truncated capture keeps the run's.
    """
    return (
        f"for f in $(find {work}/authoring {work}/build {work}/diagnostics {work}/worlds "
        "-type f -name '*.log' 2>/dev/null | sort); do "
        f'case "$f" in {work}/authoring/*) label=build ;; *) label=run ;; esac; '
        'echo "===== $label: $f ====="; tail -400 "$f"; done'
    )


def _authored_files_command(work: str = "/work", python: str = "python") -> str:
    """List the bundle's process names, the contract and every scenario's files.

    Bundle manifests contribute their process and capability names only. Each file keeps its
    start up to a cap and is followed by a marker when cut. The small sections come first,
    so a head-truncated capture loses scenario files before anything else. Symlinks are
    skipped, so an authored link cannot pull another file into the capture.
    """
    authoring = f"{work}/authoring"
    file_cap = _AUTHORED_FILE_LIMIT_BYTES
    names = f"{shlex.quote(python)} -c '{_MANIFEST_NAMES_SCRIPT}'"
    return (
        'show() { s=$(wc -c < "$2" 2>/dev/null | tr -d " "); '
        'echo "===== $1: $2 ====="; head -c "$3" "$2"; echo; '
        'if [ "${s:-0}" -gt "$3" ]; then '
        'echo "[truncated after $3 of $s bytes]"; fi; }; '
        f"for f in {work}/bundle/manifest.json "
        f"{authoring}/environment-bundle/manifest.json; do "
        'if [ -f "$f" ] && [ ! -L "$f" ]; then echo "===== bundle: $f ====="; '
        f'{{ {names} "$f" 2>/dev/null || echo "names unavailable"; }} '
        f"| head -c {file_cap}; fi; done; "
        f"f={authoring}/contract.json; "
        'if [ -f "$f" ] && [ ! -L "$f" ]; then '
        f'show contract "$f" {_AUTHORED_CONTRACT_LIMIT_BYTES}; fi; '
        f"find {authoring}/scenarios -mindepth 2 -maxdepth 2 -type f "
        "\\( -name setup.py -o -name ready.py -o -name scenario.json \\) "
        "2>/dev/null | sort | while IFS= read -r f; do "
        f'show scenario "$f" {file_cap}; done'
    )


@dataclass(frozen=True)
class SandboxDiagnostics:
    entrypoint_log: str
    process_logs: str
    command_status: str | None
    exit_code: int | None
    authored_files: str = ""
    changed: bool = True


def redaction_values(
    values: Mapping[str, Any],
    *more: Mapping[str, Any],
    extra: Iterable[str] = (),
) -> tuple[str, ...]:
    from simulate.services.harness_credentials import decode_credential_file

    selected = [
        str(value) for source in (values, *more) for value in source.values() if value
    ]
    for value in tuple(selected):
        credential_file = decode_credential_file(value)
        if credential_file is not None:
            # Both launch-time and cache-miss diagnostics call this helper before
            # mount_credential_files replaces the envelope with a private path.
            text = credential_file[1].decode("utf-8", errors="replace")
            selected.extend((text, text.strip()))
    selected.extend(str(value) for value in extra if value)
    return tuple(dict.fromkeys(selected))


def cache_attempt_redaction_values(
    attempt_id: Any, values: Iterable[str]
) -> tuple[str, ...]:
    key = str(attempt_id)
    cached = tuple(values)
    with _redaction_cache_lock:
        _redaction_cache.pop(key, None)
        if len(_redaction_cache) >= _REDACTION_CACHE_LIMIT:
            _redaction_cache.pop(next(iter(_redaction_cache)))
        _redaction_cache[key] = cached
    return cached


def cached_attempt_redaction_values(attempt_id: Any) -> tuple[str, ...] | None:
    with _redaction_cache_lock:
        return _redaction_cache.get(str(attempt_id))


def forget_attempt_redaction_values(attempt_id: Any) -> None:
    with _redaction_cache_lock:
        _redaction_cache.pop(str(attempt_id), None)


def _json_string_values(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _json_string_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _json_string_values(item)


def _secret_fragments(values: Iterable[str]) -> list[str]:
    found: list[str] = []
    for value in values:
        text = str(value or "")
        found.append(text)
        try:
            document = json.loads(text)
        except (TypeError, ValueError):
            continue
        found.extend(_json_string_values(document))
    # A program often uses, and prints, a value without the line break after it.
    fragments = {
        spelling
        for item in found
        for spelling in (item, item.strip())
        if len(spelling) >= _MIN_SECRET_FRAGMENT_LENGTH
    }
    return sorted(fragments, key=len, reverse=True)


def _normalize_log_text(text: str) -> str:
    without_ansi = _ANSI_ESCAPE.sub("", str(text or ""))
    return without_ansi.translate(_CONTROL_CHARACTER_TRANSLATION)


def _redact_private_keys(text: str) -> str:
    """Replace each private key block, scanning left to right as re.sub does.

    A block runs from a BEGIN header through the first END header that starts at or
    after the header's end. With no such END it runs through the base64 and
    whitespace characters right after the header, which may be none. A header that
    starts inside an earlier block is skipped.
    """
    ends = [(match.start(1), match.end(1)) for match in _PRIVATE_KEY_END.finditer(text)]
    end_starts = [end_start for end_start, _ in ends]
    parts: list[str] = []
    covered = 0
    for begin in _PRIVATE_KEY_BEGIN.finditer(text):
        head, header_end = begin.span(1)
        if head < covered:
            continue
        parts.extend((text[covered:head], "[REDACTED PRIVATE KEY]"))
        index = bisect_left(end_starts, header_end)
        if index < len(ends):
            covered = ends[index][1]
        else:
            body = _PRIVATE_KEY_BODY.match(text, header_end)
            covered = body.end() if body else header_end
    parts.append(text[covered:])
    return "".join(parts)


def _encoded_windows(
    text: str, held: tuple[str, ...]
) -> dict[str, list[tuple[int, int]]] | None:
    """The parts of ``text`` that can hold a spelling of a held value with an
    escaped character in it, by value. None when an escape in it is too wide, or
    stands for no character, so that every part can.

    Such a spelling contains an escape that decodes to a character of the value,
    and what stands before and after it, raw or escaped, fits the value as well.
    Few places in a log do, so only those are searched character by character.
    """
    places: dict[str, list[tuple[str, int]]] = {}
    for value in held:
        for index, char in enumerate(value):
            places.setdefault(char, []).append((value, index))
    windows: dict[str, list[tuple[int, int]]] = {}
    ends: set[int] = set()
    for escape in _ESCAPE_START.finditer(text):
        start = escape.start()
        try:
            options = credential_scrub._escape_options(text, start, short=True)
        except ValueError:
            return None
        for decoded, end in options:
            if not decoded or end - start > _ESCAPE_WIDTH:
                return None
            ends.add(end)
            for value, index in places.get(decoded[0], ()):
                rest = index + len(decoded)
                before_fits = (
                    index == 0
                    or text[start - 1 : start] == value[index - 1]
                    or start in ends
                )
                after_fits = (
                    rest >= len(value)
                    or text[end : end + 1] == value[rest]
                    or _ESCAPE_START.match(text, end) is not None
                )
                if not (
                    before_fits and after_fits and value.startswith(decoded, index)
                ):
                    continue
                windows.setdefault(value, []).append(
                    (
                        max(0, start - _ESCAPE_WIDTH * index),
                        end + _ESCAPE_WIDTH * (len(value) - rest),
                    )
                )
    return windows


def _held_spans(text: str, held: tuple[str, ...]) -> list[list[int]]:
    """Every span of ``text`` that spells one of the held values.

    Each value is searched for on its own: one search has a fixed step limit, which
    a long log uses up when many values share it.
    """
    windows = _encoded_windows(text, held)
    spans: list[list[int]] = []
    for value in held:
        if windows is None:
            spans.extend(credential_scrub._known_spans(text, (value,)))
            continue
        position = text.find(value)
        while position >= 0:
            spans.append([position, position + len(value)])
            position = text.find(value, position + 1)
        joined: list[list[int]] = []
        for start, end in sorted(windows.get(value, ())):
            if joined and start <= joined[-1][1]:
                joined[-1][1] = max(end, joined[-1][1])
            else:
                joined.append([start, end])
        for start, end in joined:
            spans.extend(
                [start + first, start + last]
                for first, last in credential_scrub._known_spans(
                    text[start:end], (value,)
                )
            )
    return spans


def _mask_held_values(text: str, held: tuple[str, ...]) -> str:
    """Mask every held secret value across raw and encoded spellings."""
    if not held:
        return text
    if len(text) > credential_scrub.DECODED_BODY_LIMIT:
        raise ValueError("text budget")
    spans = _held_spans(text, held)
    if not spans:
        return text
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(end, merged[-1][1])
        else:
            merged.append([start, end])
    pieces: list[str] = []
    cursor = 0
    for start, end in merged:
        pieces.append(text[cursor:start])
        pieces.append("[REDACTED]")
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _redact(text: str, secret_fragments: Iterable[str]) -> str:
    redacted = _normalize_log_text(text)
    held = tuple(secret_fragments)
    if held:
        if len(held) > _HELD_VALUE_TOTAL_LIMIT:
            return _SCRUB_FAILED
        try:
            redacted = _mask_held_values(redacted, held)
        except Exception:  # noqa: BLE001 - unsafe diagnostics must never escape
            return _SCRUB_FAILED
        for secret in held:
            redacted = redacted.replace(secret, "[REDACTED]")
    redacted = redact_private_keys(redacted)
    redacted = _URL_CREDENTIALS.sub(r"\1[REDACTED]\2", redacted)
    redacted = _BASIC_AUTH.sub(r"\1[REDACTED]", redacted)
    redacted = _BEARER_TOKEN.sub(r"\1[REDACTED]", redacted)
    redacted = _QUERY_TOKEN.sub(r"\1[REDACTED]", redacted)
    redacted = _JWT_TOKEN.sub("[REDACTED]", redacted)
    redacted = _AWS_ACCESS_KEY.sub("[REDACTED]", redacted)
    redacted = _PROVIDER_API_KEY.sub("[REDACTED]", redacted)
    redacted = _GENERIC_PK_KEY.sub("[REDACTED]", redacted)
    redacted = _ENV_SECRET_ASSIGNMENT.sub(r"\1[REDACTED]", redacted)
    return _SENSITIVE_ASSIGNMENT.sub(r"\1[REDACTED]", redacted)


def redact_log_text(text: str, secret_fragments: Iterable[str] = ()) -> str:
    """Redact known secret values and credential patterns from log text."""
    fragments = _secret_fragments(secret_fragments) if secret_fragments else ()
    return _redact(text, fragments)


def _tail_utf8(text: str, limit: int) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= limit:
        return encoded.decode("utf-8")
    return _EARLIER_CUT_NOTE + encoded[-limit:].decode("utf-8", errors="replace")


def _drop_cut_tokens(text: str) -> str:
    """Drop the token each cut file ends on; it may start a secret no fragment matches.

    The drop is bounded, so a long single-line file keeps most of its start.
    """
    kept: list[str] = []
    start = 0
    for cut in _AUTHORED_CUT.finditer(text):
        end = cut.start()
        floor = max(start, end - _CUT_TOKEN_LIMIT_CHARS)
        while end > floor and not text[end - 1].isspace():
            end -= 1
        kept.append(text[start:end])
        start = cut.start()
    kept.append(text[start:])
    return "".join(kept)


def _head_utf8(text: str, limit: int) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= limit:
        return encoded.decode("utf-8")
    return encoded[:limit].decode("utf-8", errors="ignore") + _LATER_CUT_NOTE


def _redact_to_limit(
    text: str, fragments: list[str], limit: int, *, keep_start: bool = False
) -> str:
    """Redact the part of a capture that is kept: its last ``limit`` bytes, or its
    first ones with ``keep_start``.

    Held values are only searched for in a bounded text, so a longer capture is cut
    before it is redacted. A secret split by that cut matches nothing, so the cut
    leaves a margin longer than any held value, dropped after the redaction.
    """
    shorten = _head_utf8 if keep_start else _tail_utf8
    text = _normalize_log_text(text)
    longest = max(map(len, fragments), default=0)
    margin = max(_CUT_MARGIN_CHARS, _ESCAPED_CHARACTER_CHARS * longest)
    size = limit + margin
    if len(text) <= size:
        return shorten(_redact(text, fragments), limit)
    redacted = _redact(text[:size] if keep_start else text[-size:], fragments)
    if redacted == _SCRUB_FAILED:
        return redacted
    if keep_start:
        kept = shorten(redacted[:-margin], limit)
        return kept.removesuffix(_LATER_CUT_NOTE) + _LATER_CUT_NOTE
    kept = shorten(redacted[margin:], limit)
    return _EARLIER_CUT_NOTE + kept.removeprefix(_EARLIER_CUT_NOTE)


def _command_logs(sandbox: Any, session_id: str, command_id: str) -> str:
    logs = sandbox.process.get_session_command_logs(
        session_id,
        command_id,
        request_timeout=30,
    )
    return getattr(logs, "output", None) or "\n".join(
        part
        for part in (
            getattr(logs, "stdout", ""),
            getattr(logs, "stderr", ""),
        )
        if part
    )


def entrypoint_command_id(sandbox: Any, timeout: int) -> str:
    body = read_file_head(sandbox, _ENTRYPOINT_COMMAND_ID_FILE, 4096, timeout=timeout)
    return body.decode().strip()


def poll_sandbox_diagnostics(
    attempt: HostedHarnessAttempt,
    sandbox: Any,
    *,
    session_id: str,
    command_id: str | None = None,
    command: Any | None = None,
    final: bool = False,
    secret_values: Iterable[str] = (),
    include_authored_files: bool = True,
) -> SandboxDiagnostics:
    """Poll one sandbox and persist its latest secret-safe diagnostics snapshot.

    Collection and storage are deliberately best-effort: diagnostics must never change the
    harness verdict or prevent cleanup. A stable object key is overwritten on every poll, so one
    long run cannot create an unbounded number of S3 objects.
    """

    errors: list[str] = []
    if command_id is None:
        try:
            command_id = entrypoint_command_id(sandbox, 30)
        except Exception as exc:  # noqa: BLE001 - external diagnostics are fail-open
            errors.append(f"command_id:{type(exc).__name__}")

    if command is None and command_id:
        try:
            command = sandbox.process.get_session_command(
                session_id,
                command_id,
                request_timeout=30,
            )
        except Exception as exc:  # noqa: BLE001 - external diagnostics are fail-open
            errors.append(f"command_status:{type(exc).__name__}")

    command_status = getattr(command, "status", None)
    exit_code = getattr(command, "exit_code", None)
    entrypoint_log = ""
    if command_id:
        try:
            entrypoint_log = _command_logs(sandbox, session_id, command_id)
        except Exception as exc:  # noqa: BLE001 - a child log can still be captured
            errors.append(f"entrypoint:{type(exc).__name__}")

    process_logs = ""
    try:
        result = sandbox.process.exec(_process_log_command(), timeout=30)
        process_logs = getattr(result, "result", "") or ""
    except Exception as exc:  # noqa: BLE001 - entrypoint output can still be captured
        errors.append(f"processes:{type(exc).__name__}")

    authored_files = ""
    # A sandbox that just failed the process-log exec would most likely fail this one too;
    # skipping it keeps an outage from adding another 30 s wait before cleanup.
    # Simulation-only runs do not author files; their suite lives in the environment archive.
    if include_authored_files and not any(
        error.startswith("processes:") for error in errors
    ):
        try:
            result = sandbox.process.exec(_authored_files_command(), timeout=30)
            authored_files = str(getattr(result, "result", "") or "")
        except Exception as exc:  # noqa: BLE001 - the logs can still be captured
            errors.append(f"authored_files:{type(exc).__name__}")

    fragments = _secret_fragments(secret_values)
    entrypoint_log = _redact_to_limit(
        entrypoint_log, fragments, _ENTRYPOINT_LOG_LIMIT_BYTES
    )
    process_logs = _redact_to_limit(process_logs, fragments, _PROCESS_LOG_LIMIT_BYTES)
    authored_files = _redact_to_limit(
        _drop_cut_tokens(authored_files),
        fragments,
        _AUTHORED_FILES_LIMIT_BYTES,
        keep_start=True,
    )
    capture = SandboxDiagnostics(
        entrypoint_log=entrypoint_log,
        process_logs=process_logs,
        command_status=str(command_status) if command_status is not None else None,
        exit_code=exit_code,
        authored_files=authored_files,
    )
    from django.db import transaction

    content_payload = {
        "schema_version": "futureagi.harness-diagnostics.v1",
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "sandbox_id": str(attempt.provider_ref or ""),
        "snapshot_name": str(attempt.snapshot_name or ""),
        "final": final,
        "command_status": capture.command_status,
        "exit_code": capture.exit_code,
        "collection_errors": errors,
        "entrypoint_log": capture.entrypoint_log,
        "process_logs": capture.process_logs,
        "authored_files": capture.authored_files,
    }
    content_sha256 = hashlib.sha256(
        json.dumps(content_payload, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    prior_content_sha256 = (attempt.sandbox_runtime or {}).get(
        "diagnostics_content_sha256"
    )
    if (
        not final
        and bool(attempt.diagnostics_object_key)
        and not str(attempt.diagnostics_error or "").startswith("storage:")
        and prior_content_sha256 == content_sha256
    ):
        return SandboxDiagnostics(
            entrypoint_log=capture.entrypoint_log,
            process_logs=capture.process_logs,
            command_status=capture.command_status,
            exit_code=capture.exit_code,
            authored_files=capture.authored_files,
            changed=False,
        )

    captured_at = timezone.now()
    document = {
        **content_payload,
        "captured_at": captured_at.isoformat(),
    }
    body = gzip.compress(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8"),
        compresslevel=6,
        mtime=0,
    )
    digest = hashlib.sha256(body).hexdigest()
    object_key = (
        f"harness-diagnostics/{attempt.job.organization_id}/{attempt.job_id}/"
        f"{attempt.id}.json.gz"
    )

    try:
        put_private_object(
            object_key,
            io.BytesIO(body),
            len(body),
            content_type="application/gzip",
            client=get_storage_client(),
        )
    except Exception as exc:  # noqa: BLE001 - diagnostics cannot block the harness lifecycle
        attempt.diagnostics_error = f"storage:{type(exc).__name__}"
        attempt.save(update_fields=["diagnostics_error", "updated_at"])
        logger.exception("could not persist sandbox diagnostics attempt=%s", attempt.id)
        return SandboxDiagnostics(
            entrypoint_log=capture.entrypoint_log,
            process_logs=capture.process_logs,
            command_status=capture.command_status,
            exit_code=capture.exit_code,
            authored_files=capture.authored_files,
            changed=False,
        )

    diagnostics_error = ",".join(errors)[:500]
    with transaction.atomic():
        locked = HostedHarnessAttempt.no_workspace_objects.select_for_update().get(
            id=attempt.id
        )
        runtime = dict(locked.sandbox_runtime or {})
        runtime["diagnostics_content_sha256"] = content_sha256
        locked.diagnostics_object_key = object_key
        locked.diagnostics_sha256 = digest
        locked.diagnostics_size = len(body)
        locked.diagnostics_captured_at = captured_at
        locked.diagnostics_final = final
        locked.diagnostics_error = diagnostics_error
        locked.sandbox_runtime = runtime
        locked.save(
            update_fields=[
                "diagnostics_object_key",
                "diagnostics_sha256",
                "diagnostics_size",
                "diagnostics_captured_at",
                "diagnostics_final",
                "diagnostics_error",
                "sandbox_runtime",
                "updated_at",
            ]
        )

    attempt.diagnostics_object_key = locked.diagnostics_object_key
    attempt.diagnostics_sha256 = locked.diagnostics_sha256
    attempt.diagnostics_size = locked.diagnostics_size
    attempt.diagnostics_captured_at = locked.diagnostics_captured_at
    attempt.diagnostics_final = locked.diagnostics_final
    attempt.diagnostics_error = locked.diagnostics_error
    attempt.sandbox_runtime = locked.sandbox_runtime
    return capture


def _iso_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def _read_bounded(raw_stream: Any, *, max_bytes: int) -> bytes | None:
    """Read up to ``max_bytes`` from a stream; return ``None`` if the limit is exceeded."""
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = max_bytes - total + 1
        chunk = raw_stream.read(min(_DECOMPRESS_CHUNK_BYTES, remaining))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _safe_gzip_decompress(raw_stream: Any, *, max_bytes: int) -> bytes | None:
    """Incrementally gunzip a stream up to ``max_bytes`` to guard against zip bombs."""
    chunks: list[bytes] = []
    total = 0
    with gzip.GzipFile(fileobj=raw_stream, mode="rb") as reader:
        while True:
            chunk = reader.read(_DECOMPRESS_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
    return b"".join(chunks)


def load_sandbox_diagnostics(
    object_key: str,
    *,
    secret_values: Iterable[str] = (),
    withhold_unscrubbable: bool = False,
) -> dict[str, Any] | None:
    """Load one gzipped JSON diagnostics snapshot from object storage (fail-open).

    Guards against oversized blobs and zip-bomb DoS by capping both compressed and
    decompressed bodies at 16 MiB, and scrubs loaded payload fields at read time
    without mutating object storage.
    """
    key = str(object_key or "").strip()
    if not key:
        return None
    response = None
    try:
        response = get_private_object(key, client=get_storage_client())
        raw_bytes = _read_bounded(response, max_bytes=_MAX_COMPRESSED_DIAGNOSTICS_BYTES)
        if raw_bytes is None:
            logger.warning(
                "sandbox diagnostics exceeded compressed limit key=%s limit=%s",
                key,
                _MAX_COMPRESSED_DIAGNOSTICS_BYTES,
            )
            return None
        decompressed = _safe_gzip_decompress(
            io.BytesIO(raw_bytes), max_bytes=_MAX_DECOMPRESSED_DIAGNOSTICS_BYTES
        )
        if decompressed is None:
            logger.warning(
                "sandbox diagnostics exceeded decompressed limit key=%s limit=%s",
                key,
                _MAX_DECOMPRESSED_DIAGNOSTICS_BYTES,
            )
            return None
        parsed = json.loads(decompressed.decode("utf-8", errors="replace"))
        if not isinstance(parsed, dict):
            logger.warning("sandbox diagnostics payload is not an object key=%s", key)
            return None
        from simulate.services.hosted_harness_read_scrub import (
            ReadScrubContext,
            scrub_diagnostics_document,
        )

        return scrub_diagnostics_document(
            parsed,
            ReadScrubContext(
                secret_values=tuple(secret_values),
                held_values_unavailable=withhold_unscrubbable,
            ),
        )
    except S3Error as exc:
        if getattr(exc, "code", None) in {"NoSuchKey", "NoSuchBucket", "404"}:
            logger.info("sandbox diagnostics object missing key=%s", key)
        else:
            logger.warning(
                "sandbox diagnostics storage read failed key=%s code=%s",
                key,
                getattr(exc, "code", None),
            )
        return None
    except (KeyError, OSError, EOFError, zlib.error, ValueError) as exc:
        logger.warning(
            "sandbox diagnostics unreadable key=%s error=%s",
            key,
            type(exc).__name__,
        )
        return None
    except Exception as exc:  # noqa: BLE001 - diagnostics reads must fail open
        logger.warning(
            "sandbox diagnostics unexpected read error key=%s error=%s",
            key,
            type(exc).__name__,
        )
        return None
    finally:
        if response is not None:
            for method in ("close", "release_conn"):
                closer = getattr(response, method, None)
                if callable(closer):
                    with contextlib.suppress(Exception):
                        closer()


def persist_ephemeral_diagnostics(
    *,
    scope: str,
    organization_id: Any,
    resource_id: Any,
    sandbox_id: str,
    entrypoint_log: str,
    process_logs: str = "",
    exit_code: int | None = None,
    command_status: str | None = None,
    started_at: Any = None,
    finished_at: Any = None,
    cleaned_at: Any = None,
    secret_values: Iterable[str] = (),
) -> dict[str, Any] | None:
    """Redact, gzip, and persist diagnostics for an ephemeral sandbox (scan/connect/epoch).

    Fail-open: returns a compact metadata dictionary on success or ``None`` if storage fails.
    """
    clean_scope = str(scope or "").strip().lower()
    if not _SCOPE_SEGMENT.match(clean_scope):
        raise ValueError(f"Unsupported diagnostics scope: {scope!r}")
    fragments = _secret_fragments(secret_values)
    redacted_entrypoint = _redact_to_limit(
        entrypoint_log, fragments, _EPHEMERAL_LOG_LIMIT_BYTES
    )
    redacted_process = (
        _redact_to_limit(process_logs, fragments, _EPHEMERAL_LOG_LIMIT_BYTES)
        if process_logs
        else ""
    )
    captured_at = timezone.now()
    started_iso = _iso_timestamp(started_at)
    finished_iso = _iso_timestamp(finished_at)
    cleaned_iso = _iso_timestamp(cleaned_at)
    document = {
        "schema_version": "futureagi.harness-diagnostics.v1",
        "scope": clean_scope,
        "resource_id": str(resource_id),
        "sandbox_id": str(sandbox_id or ""),
        "captured_at": captured_at.isoformat(),
        "final": True,
        "command_status": str(command_status) if command_status is not None else None,
        "exit_code": exit_code,
        "started_at": started_iso,
        "finished_at": finished_iso,
        "cleaned_at": cleaned_iso,
        "collection_errors": [],
        "entrypoint_log": redacted_entrypoint,
        "process_logs": redacted_process,
        "authored_files": "",
    }
    body = gzip.compress(
        json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8"),
        compresslevel=6,
        mtime=0,
    )
    digest = hashlib.sha256(body).hexdigest()
    object_key = (
        f"harness-diagnostics/{organization_id}/{clean_scope}/{resource_id}.json.gz"
    )
    try:
        put_private_object(
            object_key,
            io.BytesIO(body),
            len(body),
            content_type="application/gzip",
            client=get_storage_client(),
        )
    except Exception as exc:  # noqa: BLE001 - diagnostics cannot fail ephemeral workflows
        logger.warning(
            "could not persist ephemeral diagnostics scope=%s resource=%s error=%s",
            clean_scope,
            resource_id,
            type(exc).__name__,
        )
        return None
    return {
        "object_key": object_key,
        "sha256": digest,
        "size": len(body),
        "captured_at": captured_at.isoformat(),
        "sandbox_id": str(sandbox_id or ""),
        "exit_code": exit_code,
        "command_status": str(command_status) if command_status is not None else None,
        "started_at": started_iso,
        "finished_at": finished_iso,
        "cleaned_at": cleaned_iso,
    }
