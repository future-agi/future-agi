"""Linear-time redaction of PEM, PGP, PuTTY, and base64-wrapped private keys.

Handles full blocks, blocks joined across shared dashes, unmatched BEGIN and
END half-blocks left by head/tail slicing, escaped header dashes, and
base64-encoded PEM/PGP/PuTTY payloads without false-matching public keys or
certificates.
"""

from __future__ import annotations

import base64
import binascii
import re
from bisect import bisect_left

REDACTED_PRIVATE_KEY = "[REDACTED PRIVATE KEY]"

_PEM_DASHES = r"(?:\\{0,2}-){5}"
_PEM_LABEL = r"[^-\r\n\\]{0,64}"
_PEM_BEGIN = re.compile(
    rf"(?=({_PEM_DASHES}BEGIN {_PEM_LABEL}PRIVATE KEY(?: BLOCK)?({_PEM_DASHES})))"
)
_PEM_END = re.compile(
    rf"(?=({_PEM_DASHES}END {_PEM_LABEL}PRIVATE KEY(?: BLOCK)?({_PEM_DASHES})))"
)

_SECTION_BOUNDARY = re.compile(
    r"(?:^|\n)(?:===== (?:build|run|bundle|contract|scenario): [^\n]+ ====="
    r"|\[truncated after \d+ of \d+ bytes\]"
    r"|\[earlier output truncated\]"
    r"|\[later output truncated\])"
)
_TRUNCATION_MARKER = re.compile(
    r"^\[(?:truncated after \d+ of \d+ bytes|earlier output truncated"
    r"|later output truncated)\]$"
)
_SECTION_HEADER_LINE = re.compile(
    r"^===== (?:build|run|bundle|contract|scenario): [^\n]+ =====$"
)

_ARMOR_HEADER = re.compile(
    r"^(?:Proc-Type|DEK-Info|Version|Comment|Charset|Hash|MessageID"
    r"|Originator-ID|Recipient-ID|Key-Info|MIC-Info|Content-Domain"
    r"|Content-Type):[ \t]+\S",
    re.IGNORECASE,
)
_PGP_CHECKSUM = re.compile(r"^=[A-Za-z0-9+/]{4}$")
_STRICT_BASE64 = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_BASE64_ANY_LINE = re.compile(r"^[A-Za-z0-9+/_-]+={0,2}$")
_PLAIN_LOWER_WORD = re.compile(r"^[a-z_-]+$")
_PLAIN_TITLE_WORD = re.compile(r"^[A-Z][a-z]+$")
_PLAIN_UPPER_WORD = re.compile(r"^[A-Z]+$")
_ESCAPED_NL = re.compile(r"\\r\\n|\\n")
_NEWLINE = re.compile("\n")
# Characters that may close a quoted literal holding a key header, e.g.
# ``"-----BEGIN ...-----\\n"`` or ``'-----BEGIN ...-----',`` in source files.
_LITERAL_CLOSERS = frozenset("\"',;)+ \t\r")

_PUTTY_START = re.compile(
    r"PuTTY-User-Key-File-\d+:(?:(?!\\r\\n|\\n)[^\r\n\"'])*|Private-Lines:[ \t]*\d+"
)
_PUTTY_PRIVATE_MAC = re.compile(r"Private-MAC:[ \t]*[0-9A-Fa-f]{16,}")
_PUTTY_META_LINE = re.compile(
    r"^(?:PuTTY-User-Key-File-\d+|Encryption|Comment|Public-Lines|Private-Lines"
    r"|Key-Derivation|Argon2-(?:Memory|Passes|Parallelism|Salt)|Private-Hash"
    r"|Private-MAC):[ \t]*",
    re.IGNORECASE,
)

# All triggers are pure ASCII alphanumerics so they match standard and URL-safe
# base64 across all three byte-alignment offsets.
_BASE64_TRIGGER = re.compile(
    r"LS0tLS1CRUdJ"
    r"|UFJJVkFURSBL|BSSVZBVEUgS0VZ|QUklWQVRFIEtF"
    r"|UHVUVFktVXNlci1LZXktRmls|B1VFRZLVVzZXItS2V5LUZpbGUt|QdVRUWS1Vc2VyLUtleS1GaWxl"
    r"|UHJpdmF0ZS1MaW5l|ByaXZhdGUtTGluZXM6|Qcml2YXRlLUxpbmVz"
)
_DECODED_PRIVATE_KEY = re.compile(
    rb"(?:\\{0,2}-){5}(?:BEGIN|END) [^-\r\n\\]{0,64}PRIVATE KEY(?: BLOCK)?"
    rb"(?:-|\\{1,2}-){0,5}"
    rb"|PuTTY-User-Key-File-\d+:"
    rb"|Private-Lines:[ \t]*\d+"
)
_BASE64_DATA_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/_-"
)
_MAX_BASE64_DECODE_WINDOW = 512
_MAX_BASE64_FALSE_CHECKS_PER_RUN = 128


class _Newlines:
    """Sorted newline offsets, so per-header line lookups never rescan a line."""

    __slots__ = ("_offsets",)

    def __init__(self, text: str) -> None:
        self._offsets = [m.start() for m in _NEWLINE.finditer(text)]

    def find(self, start: int, end: int) -> int:
        """Like ``text.find("\\n", start, end)``."""
        idx = bisect_left(self._offsets, start)
        if idx < len(self._offsets) and self._offsets[idx] < end:
            return self._offsets[idx]
        return -1

    def rfind(self, start: int, end: int) -> int:
        """Like ``text.rfind("\\n", start, end)``."""
        idx = bisect_left(self._offsets, end) - 1
        if idx >= 0 and self._offsets[idx] >= start:
            return self._offsets[idx]
        return -1


def _only_literal_closers(text: str, start: int, end: int) -> bool:
    """True when ``text[start:end]`` holds only literal closers and blanks."""
    return all(text[idx] in _LITERAL_CLOSERS for idx in range(start, end))


def _unwrap_literal(token: str) -> str:
    """Strip quote/comma wrapping and one trailing literal ``\\n``/``\\r\\n``.

    Source files often hold a key as concatenated string literals, one
    ``"<base64>\\n"`` per line.
    """
    unquoted = token.strip("\"',;")
    if unquoted.endswith("\\r\\n"):
        return unquoted[:-4].strip("\"',;")
    if unquoted.endswith("\\n"):
        return unquoted[:-2].strip("\"',;")
    return unquoted


def _is_boundary_line(stripped: str) -> bool:
    return bool(
        _SECTION_HEADER_LINE.match(stripped) or _TRUNCATION_MARKER.match(stripped)
    )


def _is_base64_key_chunk(token: str, *, near_boundary: bool = False) -> bool:
    if not token or not _STRICT_BASE64.match(token):
        return False
    if _PLAIN_LOWER_WORD.match(token) or _PLAIN_TITLE_WORD.match(token):
        return len(token) >= 32
    if near_boundary:
        return True
    if len(token) < 4:
        return False
    if _PLAIN_UPPER_WORD.match(token):
        return len(token) >= 16 or (len(token) >= 8 and len(token) % 4 == 0)
    if len(token) >= 16:
        return True
    has_non_alpha = any(ch in "+/=" or ch.isdigit() for ch in token)
    has_upper = any(ch.isupper() for ch in token)
    has_lower = any(ch.islower() for ch in token)
    return has_non_alpha or (has_upper and has_lower)


def _is_key_body_line(line: str, *, near_boundary: bool = False) -> bool:
    stripped = line.strip(" \t\r")
    if not stripped or _is_boundary_line(stripped):
        return False
    if _PEM_BEGIN.search(stripped) or _PEM_END.search(stripped):
        return False
    if _PGP_CHECKSUM.match(stripped):
        return True
    unquoted = _unwrap_literal(stripped)
    if unquoted and not any(ch.isspace() for ch in unquoted):
        return _is_base64_key_chunk(unquoted, near_boundary=near_boundary)
    # Log-prefixed key body line (e.g. timestamp or worker prefix + base64 chunk).
    last_token = _unwrap_literal(stripped.rsplit(None, 1)[-1])
    if _PGP_CHECKSUM.match(last_token):
        return True
    if len(last_token) < 24 or not _STRICT_BASE64.match(last_token):
        return False
    classes = (
        any(ch.isupper() for ch in last_token)
        + any(ch.islower() for ch in last_token)
        + any(ch.isdigit() for ch in last_token)
        + any(ch in "+/=" for ch in last_token)
    )
    return classes >= 2


def _line_body_end(line_start: int, line: str) -> int:
    trimmed = line.rstrip("\r \t")
    without_quotes = trimmed.rstrip("\"',;")
    if without_quotes and len(without_quotes) < len(trimmed):
        return line_start + len(without_quotes)
    return line_start + len(trimmed)


def _line_body_start(line_start: int, line: str) -> int:
    leading = len(line) - len(line.lstrip(" \t"))
    rest = line[leading:]
    if rest.startswith(('"""', "'''")):
        return line_start + leading + 3
    if rest and rest[0] in "\"'":
        return line_start + leading + 1
    return line_start + leading


def _is_armor_header_line(line: str) -> bool:
    stripped = line.strip(" \t\r")
    if not stripped:
        return False
    if _ARMOR_HEADER.match(stripped):
        return True
    # Also match log-prefixed armor headers (e.g. "2026-12-11Z Version: GnuPG").
    idx = stripped.find(":")
    if idx > 0:
        prefix_word = stripped[:idx].rsplit(None, 1)[-1]
        if _ARMOR_HEADER.match(prefix_word + stripped[idx:]):
            return True
    return False


def _extend_escaped_begin(
    text: str, start: int, limit: int, newlines: _Newlines
) -> int:
    """Extend an unmatched BEGIN over literal ``\\n``/``\\r\\n``-separated lines."""
    nl_pos = newlines.find(start, limit)
    line_limit = limit if nl_pos == -1 else nl_pos
    pos = start
    end_pos = start
    in_headers = True
    while pos < line_limit:
        esc = _ESCAPED_NL.match(text, pos)
        if not esc:
            break
        seg_start = esc.end()
        next_esc = _ESCAPED_NL.search(text, seg_start, line_limit)
        seg_end = next_esc.start() if next_esc else line_limit
        raw_seg = text[seg_start:seg_end]
        # End before closing quote or JSON delimiter if present inside segment.
        delim_idx = len(raw_seg)
        for ch in ('"', "'", "}", "]"):
            found = raw_seg.find(ch)
            if found != -1 and found < delim_idx:
                delim_idx = found
        seg = raw_seg[:delim_idx]
        hit_delim = delim_idx < len(raw_seg)
        if hit_delim and seg.endswith("\\"):
            seg = seg[:-1]
        seg_stripped = seg.strip(" \t")
        if in_headers and _ARMOR_HEADER.match(seg_stripped):
            end_pos = seg_start + len(seg.rstrip(" \t"))
            pos = seg_end
            if hit_delim:
                break
            continue
        if in_headers and seg_stripped == "":
            in_headers = False
            pos = seg_end
            if hit_delim:
                break
            continue
        in_headers = False
        near_end = hit_delim or next_esc is None
        if _is_key_body_line(seg, near_boundary=near_end):
            end_pos = seg_start + len(seg.rstrip(" \t"))
            pos = seg_end
            if hit_delim:
                break
            continue
        break
    return end_pos


def _extend_escaped_end(text: str, e_start: int, floor: int) -> int:
    """Extend an unmatched END backward over literal ``\\n``/``\\r\\n`` lines."""
    line_start = text.rfind("\n", floor, e_start)
    line_floor = floor if line_start == -1 else line_start + 1
    segment_text = text[line_floor:e_start]
    escs = list(_ESCAPED_NL.finditer(segment_text))
    if not escs or escs[-1].end() != len(segment_text):
        return e_start
    span_start = e_start
    saw_body = False
    idx = len(escs) - 1
    while idx >= 0:
        seg_end = escs[idx].start()
        prev_end = escs[idx - 1].end() if idx > 0 else 0
        raw_seg = segment_text[prev_end:seg_end]
        trim_idx = -1
        for ch in ('"', "'", "{", "["):
            found = raw_seg.rfind(ch)
            if found > trim_idx:
                trim_idx = found
        seg = raw_seg[trim_idx + 1 :]
        seg_abs_start = line_floor + prev_end + trim_idx + 1
        hit_delim = trim_idx != -1
        seg_stripped = seg.strip(" \t")
        if not saw_body and _PGP_CHECKSUM.match(seg_stripped):
            span_start = seg_abs_start + (len(seg) - len(seg.lstrip(" \t")))
            idx -= 1
            if hit_delim:
                break
            continue
        if _is_key_body_line(seg, near_boundary=(idx == 0 and not hit_delim)):
            saw_body = True
            span_start = seg_abs_start + (len(seg) - len(seg.lstrip(" \t")))
            idx -= 1
            if hit_delim:
                break
            continue
        if saw_body and seg_stripped == "":
            probe = idx - 1
            header_start: int | None = None
            while probe >= 0:
                p_end = escs[probe].start()
                p_prev = escs[probe - 1].end() if probe > 0 else 0
                p_raw = segment_text[p_prev:p_end]
                p_trim = -1
                for ch in ('"', "'", "{", "["):
                    found = p_raw.rfind(ch)
                    if found > p_trim:
                        p_trim = found
                p_seg = p_raw[p_trim + 1 :]
                if _ARMOR_HEADER.match(p_seg.strip(" \t")):
                    header_start = (
                        line_floor
                        + p_prev
                        + p_trim
                        + 1
                        + (len(p_seg) - len(p_seg.lstrip(" \t")))
                    )
                    probe -= 1
                    if p_trim != -1:
                        break
                    continue
                break
            if header_start is not None:
                span_start = header_start
            break
        if saw_body and _ARMOR_HEADER.match(seg_stripped):
            span_start = seg_abs_start + (len(seg) - len(seg.lstrip(" \t")))
            idx -= 1
            if hit_delim:
                break
            continue
        break
    return span_start


def _extend_unmatched_begin(
    text: str, b_end: int, *, limit: int, newlines: _Newlines
) -> int:
    """Extend an unmatched BEGIN header across its contiguous key body.

    Runs in time proportional to what it consumes: the line end comes from the
    newline index, so many headers on one long line stay linear overall.
    """
    nl_pos = newlines.find(b_end, limit)
    line_end = limit if nl_pos == -1 else nl_pos

    if _ESCAPED_NL.match(text, b_end):
        end_pos = _extend_escaped_begin(text, b_end, limit, newlines)
        # A quoted literal such as ``"-----BEGIN ...-----\\n"`` that closes the
        # physical line continues as more literals on the following lines.
        rest = end_pos
        while True:
            esc = _ESCAPED_NL.match(text, rest, line_end)
            if not esc:
                break
            rest = esc.end()
        if not _only_literal_closers(text, rest, line_end):
            return end_pos
    else:
        end_pos = b_end
        # Handle inline space-separated key body tokens on the same line.
        cursor = b_end
        while cursor < line_end:
            while cursor < line_end and text[cursor] in " \t\r":
                cursor += 1
            if cursor >= line_end:
                break
            tok_end = cursor
            while tok_end < line_end and not text[tok_end].isspace():
                tok_end += 1
            token = text[cursor:tok_end]
            unquoted = token.strip("\"',;")
            if _is_base64_key_chunk(unquoted) or _PGP_CHECKSUM.match(unquoted):
                end_pos = cursor + len(token.rstrip("\"',;"))
                cursor = tok_end
                continue
            # A header closing a quoted literal (``'-----BEGIN ...-----',``)
            # keeps its body on the following lines.
            if not _only_literal_closers(text, cursor, line_end):
                return end_pos
            break

    if nl_pos == -1 or nl_pos >= limit:
        return end_pos

    pos = nl_pos + 1
    # Phase A: optional PEM/PGP armor headers + optional blank separator line.
    while pos < limit:
        next_nl = text.find("\n", pos, limit)
        cur_end = limit if next_nl == -1 else next_nl
        line = text[pos:cur_end]
        next_pos = limit if next_nl == -1 else next_nl + 1
        if _is_armor_header_line(line):
            end_pos = _line_body_end(pos, line)
            pos = next_pos
            continue
        if line.strip(" \t\r") == "":
            probe = next_pos
            blanks = 1
            while probe < limit and blanks < 2:
                p_nl = text.find("\n", probe, limit)
                p_end = limit if p_nl == -1 else p_nl
                if text[probe:p_end].strip(" \t\r") == "":
                    probe = limit if p_nl == -1 else p_nl + 1
                    blanks += 1
                else:
                    break
            if probe < limit:
                p_nl = text.find("\n", probe, limit)
                p_end = limit if p_nl == -1 else p_nl
                if _is_key_body_line(text[probe:p_end], near_boundary=(p_nl == -1)):
                    pos = probe
                    continue
        break

    # Phase B: contiguous base64 body lines.
    while pos < limit:
        next_nl = text.find("\n", pos, limit)
        cur_end = limit if next_nl == -1 else next_nl
        line = text[pos:cur_end]
        next_pos = limit if next_nl == -1 else next_nl + 1
        near_edge = next_pos >= limit
        if not near_edge:
            peek_nl = text.find("\n", next_pos, limit)
            peek_end = limit if peek_nl == -1 else peek_nl
            peek_line = text[next_pos:peek_end].strip(" \t\r")
            if _TRUNCATION_MARKER.match(peek_line):
                near_edge = True
        if _is_key_body_line(line, near_boundary=near_edge):
            end_pos = _line_body_end(pos, line)
            pos = next_pos
            continue
        break

    return end_pos


def _extend_unmatched_end(text: str, e_start: int, *, floor: int) -> int:
    """Extend an unmatched END header backward across preceding key body lines."""
    escaped_start = _extend_escaped_end(text, e_start, floor)
    if escaped_start < e_start:
        return escaped_start

    line_nl = text.rfind("\n", floor, e_start)
    line_start = floor if line_nl == -1 else line_nl + 1
    before_on_line = text[line_start:e_start]
    span_start = e_start

    # Handle inline space-separated key body tokens right before END on same line.
    if before_on_line.strip(" \t"):
        cursor = e_start
        while cursor > line_start:
            while cursor > line_start and text[cursor - 1] in " \t":
                cursor -= 1
            if cursor <= line_start:
                break
            tok_start = cursor
            while tok_start > line_start and not text[tok_start - 1].isspace():
                tok_start -= 1
            token = text[tok_start:cursor]
            unquoted = token.strip("\"',;")
            if _is_base64_key_chunk(unquoted) or _PGP_CHECKSUM.match(unquoted):
                lead_trim = len(token) - len(token.lstrip("\"',;"))
                span_start = tok_start + lead_trim
                cursor = tok_start
                continue
            break
        if span_start < e_start:
            return span_start

    if line_start <= floor:
        return span_start

    cur_end = line_start - 1
    saw_body = False
    while cur_end >= floor:
        prev_nl = text.rfind("\n", floor, cur_end)
        prev_start = floor if prev_nl == -1 else prev_nl + 1
        line = text[prev_start:cur_end]
        stripped = line.strip(" \t\r")
        if _is_boundary_line(stripped):
            break
        if not saw_body and _PGP_CHECKSUM.match(stripped):
            span_start = _line_body_start(prev_start, line)
            cur_end = prev_nl
            continue
        if _is_key_body_line(line, near_boundary=(prev_start == floor)):
            saw_body = True
            span_start = _line_body_start(prev_start, line)
            cur_end = prev_nl
            continue
        if saw_body and stripped == "":
            probe_end = prev_nl
            header_start: int | None = None
            while probe_end >= floor:
                h_nl = text.rfind("\n", floor, probe_end)
                h_start = floor if h_nl == -1 else h_nl + 1
                h_line = text[h_start:probe_end]
                if _is_armor_header_line(h_line):
                    header_start = _line_body_start(h_start, h_line)
                    probe_end = h_nl
                    continue
                break
            if header_start is not None:
                span_start = header_start
            break
        if saw_body and _is_armor_header_line(line):
            span_start = _line_body_start(prev_start, line)
            cur_end = prev_nl
            continue
        break

    return span_start


def _boundary_offsets(text: str) -> tuple[list[int], list[int]]:
    """Return sorted (starts, line_ends) for diagnostics section/truncation markers."""
    starts: list[int] = []
    ends: list[int] = []
    for match in _SECTION_BOUNDARY.finditer(text):
        pos = match.start()
        if pos < len(text) and text[pos] == "\n":
            pos += 1
        starts.append(pos)
        nl = text.find("\n", match.end())
        ends.append(len(text) if nl == -1 else nl + 1)
    return starts, ends


def _next_boundary(boundary_starts: list[int], pos: int, default: int) -> int:
    idx = bisect_left(boundary_starts, pos)
    return boundary_starts[idx] if idx < len(boundary_starts) else default


def _prev_boundary_end(boundary_ends: list[int], pos: int) -> int:
    idx = bisect_left(boundary_ends, pos + 1)
    return boundary_ends[idx - 1] if idx > 0 else 0


def _pem_and_pgp_spans(
    text: str,
    boundary_starts: list[int],
    boundary_ends: list[int],
    newlines: _Newlines,
) -> list[tuple[int, int]]:
    begins = [(m.start(1), m.end(1)) for m in _PEM_BEGIN.finditer(text)]
    ends = [(m.start(1), m.end(1), m.start(2)) for m in _PEM_END.finditer(text)]
    if not begins and not ends:
        return []

    end_starts = [e_start for e_start, _, _ in ends]
    used_ends: set[int] = set()
    spans: list[tuple[int, int]] = []
    covered = 0
    last_end_dash_start = -1

    for b_start, b_end in begins:
        if b_start < covered:
            # A second BEGIN sharing the previous END's closing dashes starts a
            # new block rather than being skipped as an inner header.
            if last_end_dash_start < 0 or b_start < last_end_dash_start:
                continue

        limit = _next_boundary(boundary_starts, b_end, len(text))
        end_idx = bisect_left(end_starts, b_end)
        if end_idx < len(ends) and ends[end_idx][0] < limit:
            _, e_end, e_dash_start = ends[end_idx]
            spans.append((b_start, e_end))
            used_ends.add(end_idx)
            covered = max(covered, e_end)
            last_end_dash_start = e_dash_start
        else:
            half_end = _extend_unmatched_begin(
                text, b_end, limit=limit, newlines=newlines
            )
            spans.append((b_start, half_end))
            covered = max(covered, half_end)
            last_end_dash_start = -1

    merged_begin_spans = _merge_spans(spans)
    begin_span_ends = [end for _, end in merged_begin_spans]

    end_covered = 0
    for idx, (e_start, e_end, _) in enumerate(ends):
        if idx in used_ends:
            continue
        probe = bisect_left(begin_span_ends, e_end)
        if probe < len(merged_begin_spans) and merged_begin_spans[probe][0] <= e_start:
            continue
        prev_begin_end = merged_begin_spans[probe - 1][1] if probe > 0 else 0
        floor = max(
            prev_begin_end,
            end_covered,
            _prev_boundary_end(boundary_ends, e_start),
        )
        half_start = _extend_unmatched_end(text, e_start, floor=floor)
        spans.append((half_start, e_end))
        end_covered = max(end_covered, e_end)

    return spans


def _is_putty_meta_line(line: str) -> bool:
    stripped = line.strip(" \t\r")
    if not stripped:
        return False
    if _PUTTY_META_LINE.match(stripped):
        return True
    idx = stripped.find(":")
    if idx > 0:
        prefix_word = stripped[:idx].rsplit(None, 1)[-1]
        if _PUTTY_META_LINE.match(prefix_word + stripped[idx:]):
            return True
    return False


def _extend_putty_escaped(
    text: str, start: int, limit: int, newlines: _Newlines
) -> int:
    nl_pos = newlines.find(start, limit)
    line_limit = limit if nl_pos == -1 else nl_pos
    pos = start
    end_pos = start
    while pos < line_limit:
        esc = _ESCAPED_NL.match(text, pos)
        if not esc:
            break
        seg_start = esc.end()
        next_esc = _ESCAPED_NL.search(text, seg_start, line_limit)
        seg_end = next_esc.start() if next_esc else line_limit
        raw_seg = text[seg_start:seg_end]
        delim_idx = len(raw_seg)
        for ch in ('"', "'", "}", "]"):
            found = raw_seg.find(ch)
            if found != -1 and found < delim_idx:
                delim_idx = found
        seg = raw_seg[:delim_idx]
        hit_delim = delim_idx < len(raw_seg)
        if hit_delim and seg.endswith("\\"):
            seg = seg[:-1]
        mac = _PUTTY_PRIVATE_MAC.search(seg)
        if mac is not None:
            end_pos = seg_start + mac.end()
            break
        if _PUTTY_META_LINE.match(seg.strip(" \t")) or _is_key_body_line(
            seg, near_boundary=(hit_delim or next_esc is None)
        ):
            end_pos = seg_start + len(seg.rstrip(" \t"))
            pos = seg_end
            if hit_delim:
                break
            continue
        break
    return end_pos


def _putty_spans(
    text: str,
    boundary_starts: list[int],
    boundary_ends: list[int],
    newlines: _Newlines,
) -> list[tuple[int, int]]:
    starts = [(m.start(), m.end()) for m in _PUTTY_START.finditer(text)]
    macs = [(m.start(), m.end()) for m in _PUTTY_PRIVATE_MAC.finditer(text)]
    if not starts and not macs:
        return []

    spans: list[tuple[int, int]] = []
    covered = 0

    for s_start, s_end in starts:
        if s_start < covered:
            continue
        limit = _next_boundary(boundary_starts, s_end, len(text))
        if _ESCAPED_NL.match(text, s_end):
            end_pos = _extend_putty_escaped(text, s_end, limit, newlines)
            spans.append((s_start, max(s_end, end_pos)))
            covered = max(covered, s_end, end_pos)
            continue

        nl_pos = newlines.find(s_end, limit)
        end_pos = s_end
        if nl_pos != -1 and nl_pos < limit:
            pos = nl_pos + 1
            while pos < limit:
                next_nl = text.find("\n", pos, limit)
                cur_end = limit if next_nl == -1 else next_nl
                line = text[pos:cur_end]
                next_pos = limit if next_nl == -1 else next_nl + 1
                mac = _PUTTY_PRIVATE_MAC.search(line)
                if mac is not None:
                    end_pos = pos + mac.end()
                    break
                if _is_putty_meta_line(line):
                    end_pos = _line_body_end(pos, line)
                    pos = next_pos
                    continue
                near_edge = next_pos >= limit
                if not near_edge:
                    peek_nl = text.find("\n", next_pos, limit)
                    peek_end = limit if peek_nl == -1 else peek_nl
                    if _TRUNCATION_MARKER.match(text[next_pos:peek_end].strip(" \t\r")):
                        near_edge = True
                if _is_key_body_line(line, near_boundary=near_edge):
                    end_pos = _line_body_end(pos, line)
                    pos = next_pos
                    continue
                break
        spans.append((s_start, end_pos))
        covered = max(covered, end_pos)

    merged_starts = _merge_spans(spans)
    start_ends = [end for _, end in merged_starts]
    mac_covered = 0

    for m_start, m_end in macs:
        probe = bisect_left(start_ends, m_end)
        if probe < len(merged_starts) and merged_starts[probe][0] <= m_start:
            continue
        prev_end = merged_starts[probe - 1][1] if probe > 0 else 0
        floor = max(
            prev_end,
            mac_covered,
            _prev_boundary_end(boundary_ends, m_start),
        )
        half_start = _extend_unmatched_end(text, m_start, floor=floor)
        spans.append((half_start, m_end))
        mac_covered = max(mac_covered, m_end)

    return spans


def _is_wrapped_base64_line(
    stripped: str,
    *,
    allow_padding: bool,
    near_boundary: bool = False,
) -> bool:
    if not stripped or not _BASE64_ANY_LINE.match(stripped):
        return False
    if not allow_padding and "=" in stripped:
        return False
    if _PLAIN_LOWER_WORD.match(stripped) or _PLAIN_TITLE_WORD.match(stripped):
        return False
    if near_boundary and allow_padding:
        return True
    if _PLAIN_UPPER_WORD.match(stripped):
        return len(stripped) >= 16 or (len(stripped) >= 8 and len(stripped) % 4 == 0)
    if allow_padding and stripped.endswith("="):
        return True
    if len(stripped) >= 16:
        return True
    if not allow_padding or len(stripped) < 4:
        return False
    has_non_alpha = any(ch in "+/_-=" or ch.isdigit() for ch in stripped)
    has_upper = any(ch.isupper() for ch in stripped)
    has_lower = any(ch.islower() for ch in stripped)
    return has_non_alpha or (has_upper and has_lower)


def _expand_base64_run(
    text: str,
    hit_start: int,
    hit_end: int,
    *,
    floor: int,
    limit: int,
    newlines: _Newlines,
) -> tuple[int, int]:
    """Expand a base64 trigger hit across its token and wrapped base64 lines."""
    run_start = hit_start
    while run_start > floor and text[run_start - 1] in _BASE64_DATA_CHARS:
        run_start -= 1
    run_end = hit_end
    while run_end < limit and text[run_end] in _BASE64_DATA_CHARS:
        run_end += 1
    pad = 0
    while run_end < limit and pad < 2 and text[run_end] == "=":
        run_end += 1
        pad += 1

    # Extend backward across literal \n/\r\n-wrapped base64 chunks on one line.
    while run_start > floor:
        esc_len = 0
        if run_start >= floor + 4 and text[run_start - 4 : run_start] == "\\r\\n":
            esc_len = 4
        elif run_start >= floor + 2 and text[run_start - 2 : run_start] == "\\n":
            esc_len = 2
        if not esc_len:
            break
        seg_end = run_start - esc_len
        seg_start = seg_end
        while seg_start > floor and text[seg_start - 1] in _BASE64_DATA_CHARS:
            seg_start -= 1
        seg = text[seg_start:seg_end]
        if _is_wrapped_base64_line(seg, allow_padding=False):
            run_start = seg_start
            continue
        break

    # Extend forward across literal \n/\r\n-wrapped base64 chunks on one line.
    while run_end < limit:
        esc = _ESCAPED_NL.match(text, run_end, limit)
        if not esc:
            break
        seg_start = esc.end()
        seg_end = seg_start
        while seg_end < limit and text[seg_end] in _BASE64_DATA_CHARS:
            seg_end += 1
        seg_pad = 0
        while seg_end < limit and seg_pad < 2 and text[seg_end] == "=":
            seg_end += 1
            seg_pad += 1
        seg = text[seg_start:seg_end]
        if _is_wrapped_base64_line(seg, allow_padding=True):
            run_end = seg_end
            if seg.endswith("=") or len(seg) < 16:
                break
            continue
        break

    # Extend backward across multiline wrapped base64 lines if applicable.
    # Only blanks may sit between the run and its line start; the scan stops at
    # the first other character, so hits sharing one long line stay linear.
    while run_start > floor:
        line_nl = run_start
        while line_nl > floor and text[line_nl - 1] in " \t":
            line_nl -= 1
        if line_nl <= floor or text[line_nl - 1] != "\n":
            break
        line_nl -= 1
        prev_nl = newlines.rfind(floor, line_nl)
        prev_start = floor if prev_nl == -1 else prev_nl + 1
        prev_line = text[prev_start:line_nl]
        prev_stripped = prev_line.strip(" \t\r")
        if _is_wrapped_base64_line(prev_stripped, allow_padding=False):
            run_start = prev_start + (len(prev_line) - len(prev_line.lstrip(" \t")))
            continue
        break

    # Extend forward across multiline wrapped base64 lines if applicable.
    while run_end < limit:
        next_nl = run_end
        while next_nl < limit and text[next_nl] in " \t\r":
            next_nl += 1
        if next_nl >= limit or text[next_nl] != "\n":
            break
        cand_start = next_nl + 1
        cand_nl = text.find("\n", cand_start, limit)
        cand_end = limit if cand_nl == -1 else cand_nl
        cand_line = text[cand_start:cand_end]
        cand_stripped = cand_line.strip(" \t\r")
        next_pos = limit if cand_nl == -1 else cand_nl + 1
        near_edge = next_pos >= limit
        if not near_edge:
            peek_nl = text.find("\n", next_pos, limit)
            peek_end = limit if peek_nl == -1 else peek_nl
            if _TRUNCATION_MARKER.match(text[next_pos:peek_end].strip(" \t\r")):
                near_edge = True
        if _is_wrapped_base64_line(
            cand_stripped,
            allow_padding=True,
            near_boundary=near_edge,
        ):
            run_end = cand_start + len(cand_line.rstrip(" \t\r"))
            if cand_stripped.endswith("=") or len(cand_stripped) < 16:
                break
            continue
        break

    return run_start, run_end


def _window_decodes_private_key(
    text: str, run_start: int, run_end: int, hit_start: int, hit_end: int
) -> bool:
    win_start = max(run_start, hit_start - _MAX_BASE64_DECODE_WINDOW // 2)
    win_end = min(run_end, hit_end + _MAX_BASE64_DECODE_WINDOW // 2)
    raw_window = _ESCAPED_NL.sub("", text[win_start:win_end])
    cleaned = "".join(ch for ch in raw_window if not ch.isspace())
    normalized = cleaned.replace("-", "+").replace("_", "/")
    if len(normalized) < 16:
        return False
    for offset in range(4):
        chunk = normalized[offset:]
        usable = len(chunk) - (len(chunk) % 4)
        if usable < 12:
            continue
        try:
            decoded = base64.b64decode(chunk[:usable], validate=False)
        except (binascii.Error, ValueError):
            continue
        if _DECODED_PRIVATE_KEY.search(decoded):
            return True
    return False


def _base64_wrapped_spans(
    text: str,
    boundary_starts: list[int],
    boundary_ends: list[int],
    newlines: _Newlines,
) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    redacted_until = 0
    cached_run: tuple[int, int] = (-1, -1)
    false_checks = 0

    for match in _BASE64_TRIGGER.finditer(text):
        hit_start, hit_end = match.start(), match.end()
        if hit_start < redacted_until:
            continue
        if cached_run[0] <= hit_start < cached_run[1]:
            if false_checks >= _MAX_BASE64_FALSE_CHECKS_PER_RUN:
                continue
            run_start, run_end = cached_run
        else:
            floor = max(redacted_until, _prev_boundary_end(boundary_ends, hit_start))
            limit = _next_boundary(boundary_starts, hit_end, len(text))
            run_start, run_end = _expand_base64_run(
                text,
                hit_start,
                hit_end,
                floor=floor,
                limit=limit,
                newlines=newlines,
            )
            cached_run = (run_start, run_end)
            false_checks = 0

        if _window_decodes_private_key(text, run_start, run_end, hit_start, hit_end):
            spans.append((run_start, run_end))
            redacted_until = run_end
            cached_run = (-1, -1)
            false_checks = 0
        else:
            false_checks += 1

    return spans


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged: list[tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            if end > prev_end:
                merged[-1] = (prev_start, end)
        else:
            merged.append((start, end))
    return merged


def redact_private_keys(text: str) -> str:
    """Replace private-key blocks and half-blocks in ``text`` in linear time."""
    if not text:
        return text
    boundary_starts, boundary_ends = _boundary_offsets(text)
    newlines = _Newlines(text)
    spans = _pem_and_pgp_spans(text, boundary_starts, boundary_ends, newlines)
    spans.extend(_putty_spans(text, boundary_starts, boundary_ends, newlines))
    spans.extend(_base64_wrapped_spans(text, boundary_starts, boundary_ends, newlines))
    if not spans:
        return text
    merged = _merge_spans(spans)
    parts: list[str] = []
    cursor = 0
    for start, end in merged:
        parts.append(text[cursor:start])
        parts.append(REDACTED_PRIVATE_KEY)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)
