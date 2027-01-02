"""Fields captured by immutable evaluation pins, never live template fallbacks."""

import hashlib
import json

DEFINITION_FIELDS = (
    "criteria",
    "prompt_messages",
    "config_snapshot",
    "model",
    "output_type_normalized",
    "choice_scores",
    "pass_threshold",
)


def canonical_definition_json(version):
    """Canonical JSON of exactly DEFINITION_FIELDS (one shared canonicaliser).

    Sorted keys, no whitespace, UTF-8. `version` is a row or a mapping.
    """
    getter = (
        (lambda field: version[field])
        if isinstance(version, dict)
        else (lambda field: getattr(version, field))
    )
    return json.dumps(
        {field: getter(field) for field in DEFINITION_FIELDS},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def definition_sha256(version):
    """Run-computed hash a native run pins instead of copying the definition."""
    return hashlib.sha256(canonical_definition_json(version)).hexdigest()


def version_label(pin):
    number = pin.get("version_number")
    if type(number) is int and number > 0:
        return f"v{number}"
    version_id = pin["evaluator_version_id"]
    # A built-in evaluator has no version number: its definition's short id
    # tells two definitions apart (services/recorded_evaluators.py).
    return f"definition {version_id[:8]}" if "definition_source" in pin else version_id
