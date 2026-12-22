"""What a gateway or knowledge-base change says it was, from its marker.

A change recorded with "Mark a change", or sent from CI as a marker, keeps
up to ten text values in its ``metadata``. Two lanes have no collector of
their own, so their marker is the only record of what changed there:

- a gateway change names its routing ``rule`` ("Runs over 8k tokens →
  larger model") and the share of runs it routes (``routed_share``);
- a knowledge-base change names its document (``doc``) and how often
  replies found it before and after the change (``found_before``,
  ``found_after``).

``detail`` turns those values into the change's ``diff``, which the page
shows in the change's row: ``{rule, routed_share}`` or ``{doc, found_before,
found_after}``. A share is sent as text, "46%", "46" or "0.46", and kept as a
fraction from 0 to 1; anything else is left out. Every other kind of change,
and a marker that says none of these, has no detail.
"""

import math

GATEWAY = "gateway"
KB = "kb"
# A rule or a document name longer than this is cut, as one line shows it.
MAX_TEXT = 300


def _text(value) -> str | None:
    if not isinstance(value, str):
        return None
    words = " ".join(value.split())
    return words[:MAX_TEXT] or None


def share(value) -> float | None:
    """A share sent as text, as a fraction from 0 to 1: "46%" and "46" are
    percents, "0.46" and "1" already fractions. None for anything else."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    percent = raw.endswith("%")
    try:
        number = float(raw.rstrip("%").strip())
    except ValueError:
        return None
    if not math.isfinite(number) or number < 0:
        return None
    if percent or number > 1:
        number /= 100
    return round(number, 4) if number <= 1 else None


def detail(kind: str, metadata) -> dict | None:
    """A gateway or knowledge-base marker's ``diff``, or None."""
    if not isinstance(metadata, dict):
        return None
    if kind == GATEWAY:
        found = {
            "rule": _text(metadata.get("rule")),
            "routed_share": share(metadata.get("routed_share")),
        }
    elif kind == KB:
        found = {
            "doc": _text(metadata.get("doc")),
            "found_before": share(metadata.get("found_before")),
            "found_after": share(metadata.get("found_after")),
        }
    else:
        return None
    return found if any(value is not None for value in found.values()) else None
