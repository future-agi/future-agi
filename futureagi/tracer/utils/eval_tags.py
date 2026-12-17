"""Readers for ``ProjectVersion.eval_tags``.

Entries are stored as the client sent them, so ``type`` and ``value`` may be
``None`` and an entry may not be a mapping at all. No Django imports here, so
the tests for it need no database.
"""

OBSERVATION_SPAN_TYPE = "OBSERVATION_SPAN_TYPE"


def span_type_eval_tags(eval_tags, *, require_type=True):
    """Return the eval tags that can be matched against an observation span.

    A tag is kept only when its ``type`` is ``OBSERVATION_SPAN_TYPE``, its
    ``value`` is a non-empty string (callers lowercase it) and it has a
    ``custom_eval_config_id``. Anything else can never match a span, so it is
    dropped instead of raising in the caller. ``require_type=False`` skips
    the ``type`` check, for the manual re-run that has never required it.
    """
    usable = []
    for eval_tag in eval_tags or []:
        if not isinstance(eval_tag, dict):
            continue
        if require_type and eval_tag.get("type") != OBSERVATION_SPAN_TYPE:
            continue
        value = eval_tag.get("value")
        if not isinstance(value, str) or not value:
            continue
        if not eval_tag.get("custom_eval_config_id"):
            continue
        usable.append(eval_tag)
    return usable
