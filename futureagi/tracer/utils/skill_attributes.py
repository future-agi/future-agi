"""Stored skill attributes shared by normalization, redaction and conversion."""

import json

MARKER_PREFIX = "fi.external.skill_read."
READ_NAME = MARKER_PREFIX + "name"
LANGFUSE_SKILLS = "fi.external.langfuse.skills"
LANGFUSE_SKILLS_STATUS = "fi.external.langfuse.skills_status"
NATIVE_AVAILABILITY = "langfuse.observation.skills_available"
# Written by the server's normalizer only, never accepted as sent.
RESERVED_KEYS = frozenset({LANGFUSE_SKILLS, LANGFUSE_SKILLS_STATUS})


def drop_skill_read_markers(attributes: dict) -> None:
    """Delete, in place, every skill-read marker the span was sent with.

    Only ingestion's adapters set a marker, after this runs, so batch ingestion,
    the single-span writer and REST bulk create all call it first. COPY removes
    NULs in jsonb keys, so a key that becomes a marker once they are removed is
    deleted too. The retained Langfuse skill metadata keys are reserved the
    same way.
    """
    for key in list(attributes):
        if not isinstance(key, str):
            continue
        plain = key.replace("\x00", "")
        if plain.startswith(MARKER_PREFIX) or plain in RESERVED_KEYS:
            del attributes[key]


def drop_skill_read_markers_from_text(text: str) -> str | None:
    """The cleaned JSON text of *text*, or None when nothing was dropped.

    *text* is the JSON text of an attributes object. Text that is not JSON, or
    does not decode to an object, is left to the caller as it is.
    """
    try:
        decoded = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(decoded, dict):
        return None
    before = len(decoded)
    drop_skill_read_markers(decoded)
    if len(decoded) == before:
        return None
    encoded = json.dumps(decoded, ensure_ascii=False)
    try:
        encoded.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(decoded)
    return encoded
