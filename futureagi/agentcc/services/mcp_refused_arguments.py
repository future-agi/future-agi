"""A refused MCP tool call's arguments: withheld, at most a keyed digest kept.

A tool call the gateway refused before calling the tool (denied by an ACL,
a policy, a guardrail, the run guard, a rate limit, a budget or any other
gateway check, and never dispatched) keeps no arguments, in every content
mode, ``full`` included. Its row stores a marker instead:

- ``{"withheld": "refused"}`` whenever the effective content mode is not
  ``full`` (``none``, ``metadata``, or ``full`` tightened by retention), and
  in ``full`` whenever no digest key is configured, which is every install
  today.
- ``{"withheld": "refused", "hmac_sha256": "<64 lowercase hex>"}`` in
  effective mode ``full`` when a digest key is configured: a keyed digest of
  the canonical JSON of the arguments, so two refusals of the same arguments
  can be told apart without keeping either. The subkey is
  ``HMAC-SHA256(key, "mcp-refused-arguments-v1")`` and the digest is
  ``hex(HMAC-SHA256(subkey, canonical JSON as UTF-8))``. A bare SHA-256 of
  arguments is never stored or shown; a marker carrying one (stored by
  commit 19fbe7fe) becomes ``{"withheld": "refused"}``.

A call held for a person's approval (it names an ``approval_id``) is not
refused here: the approval console shows that person the call's stored
arguments.

The gateway sends the marker itself (agentcc-gateway
internal/mcp/refused_arguments.go). The backend does not trust that: a refused
record that carries raw arguments has them replaced by the marker on ingest,
and a stored refused row is shown as the marker whatever it holds.

Canonical JSON (``canonical_arguments_json``), byte for byte the gateway's
CanonicalArgumentsJSON; the shared golden vectors are
api_contracts/gateway/mcp-refused-arguments-hash-cases.json:

- Object members sorted by key (code point order), no insignificant
  whitespace (``,`` and ``:`` with nothing around them).
- Strings as UTF-8, escaping only ``\\"``, ``\\\\``, ``\\b \\f \\n \\r \\t``
  and every other code point below U+0020 as ``\\u00xx`` (lowercase hex);
  nothing else (json.dumps with ensure_ascii=False). A lone surrogate is
  U+FFFD.
- ``true``, ``false``, ``null``. An integer as Python writes it. A float as
  Python's repr, except that zero is ``0.0`` and a value from 1e16 is
  written out as an integer (``1e16`` as ``10000000000000000``), which is
  how the gateway spells a number whose value Python reads back exactly.
"""

import hmac
import json
import math
import re
from hashlib import sha256

WITHHELD_REFUSED = "refused"

_HEX64 = re.compile(r"[0-9a-f]{64}")
_SURROGATE = re.compile("[\ud800-\udfff]")


def is_refused(outcome, dispatched, approval_id):
    """A call refused before its tool was called, and not held for approval."""
    return outcome == "denied" and not dispatched and not approval_id


def _float(value):
    if not math.isfinite(value):
        raise ValueError("not a JSON number")
    if value == 0:
        return "0.0"
    text = repr(value)
    mantissa, has_exponent, exponent = text.partition("e")
    if not has_exponent or int(exponent) < 16:
        return text
    sign = "-" if mantissa.startswith("-") else ""
    digits = mantissa.lstrip("-").replace(".", "")
    return sign + digits + "0" * (int(exponent) + 1 - len(digits))


def _write(value, out):
    if value is None:
        out.append("null")
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    elif isinstance(value, int):
        out.append(str(value))
    elif isinstance(value, float):
        out.append(_float(value))
    elif isinstance(value, str):
        out.append(json.dumps(value, ensure_ascii=False))
    elif isinstance(value, (list, tuple)):
        out.append("[")
        for index, item in enumerate(value):
            if index:
                out.append(",")
            _write(item, out)
        out.append("]")
    elif isinstance(value, dict):
        out.append("{")
        for index, key in enumerate(sorted(value)):
            if not isinstance(key, str):
                raise TypeError("object keys must be strings")
            if index:
                out.append(",")
            out.append(json.dumps(key, ensure_ascii=False))
            out.append(":")
            _write(value[key], out)
        out.append("}")
    else:
        raise TypeError("not a JSON value")


def canonical_arguments_json(value):
    """The canonical JSON text of decoded arguments (see the module doc)."""
    out: list[str] = []
    _write(value, out)
    return _SURROGATE.sub("\ufffd", "".join(out))


def _digest_key():
    """The refused-arguments digest key, or None.

    No per-install secret reaches both the gateway and the backend yet, so
    none is wired: every refused call's marker has no digest. Tests patch this.
    """
    return None


_PURPOSE = b"mcp-refused-arguments-v1"


def arguments_hmac(value, key):
    """Lowercase hex keyed digest of the canonical JSON, or None if not JSON."""
    try:
        text = canonical_arguments_json(value)
    except (TypeError, ValueError, RecursionError):
        return None
    subkey = hmac.new(key, _PURPOSE, sha256).digest()
    return hmac.new(subkey, text.encode("utf-8"), sha256).hexdigest()


def _is_keyed_marker(value):
    return (
        isinstance(value, dict)
        and set(value) == {"withheld", "hmac_sha256"}
        and value["withheld"] == WITHHELD_REFUSED
        and isinstance(value["hmac_sha256"], str)
        and _HEX64.fullmatch(value["hmac_sha256"]) is not None
    )


def is_withheld_marker(value):
    """Whether value is exactly a withheld-arguments marker."""
    return _is_keyed_marker(value) or value == {"withheld": WITHHELD_REFUSED}


def withheld_marker(arguments, present=True, full=False):
    """The marker a refused call keeps instead of ``arguments``.

    ``full`` is the effective content mode being ``full``. Only then, and only
    with a digest key, does the marker carry a keyed digest: of raw arguments
    that are present and JSON, or of an already keyed marker. Anything else,
    including an older marker with a bare SHA-256, is the marker without one.
    """
    bare = {"withheld": WITHHELD_REFUSED}
    key = _digest_key() if full else None
    if key is None:
        return bare
    if _is_keyed_marker(arguments):
        return {"withheld": WITHHELD_REFUSED, "hmac_sha256": arguments["hmac_sha256"]}
    if not present or _looks_like_marker(arguments):
        return bare
    digest = arguments_hmac(arguments, key)
    if digest is None:
        return bare
    return {"withheld": WITHHELD_REFUSED, "hmac_sha256": digest}


def _looks_like_marker(value):
    return isinstance(value, dict) and value.get("withheld") == WITHHELD_REFUSED
