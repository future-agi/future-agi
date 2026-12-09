"""Stored skill attributes shared by normalization, redaction and conversion."""

MARKER_PREFIX = "fi.external.skill_read."
READ_NAME = MARKER_PREFIX + "name"
LANGFUSE_SKILLS = "fi.external.langfuse.skills"
NATIVE_AVAILABILITY = "langfuse.observation.skills_available"


def drop_skill_read_markers(attributes: dict) -> None:
    """Delete, in place, every skill-read marker the span was sent with.

    Only ingestion's adapters set a marker, after this runs, so batch ingestion,
    the single-span writer and REST bulk create all call it first. COPY removes
    NULs in jsonb keys, so a key that becomes a marker once they are removed is
    deleted too.
    """
    for key in list(attributes):
        if key.replace("\x00", "").startswith(MARKER_PREFIX):
            del attributes[key]
