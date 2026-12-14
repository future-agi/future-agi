"""Shared helpers for reading and editing prompt configuration dicts.

A prompt's template format can live in several shapes depending on where the
config is stored:

- ``RunPrompter.run_prompt_config`` stores the format at the top level
  (``{"template_format": ...}``), but legacy rows wrapped the values in a
  nested ``configuration`` dict.
- ``prompt_config`` entries and dataset-column configs carry ``messages``
  plus either ``run_prompt_config`` (current) or ``configuration`` (legacy).

Readers must prefer the current key and fall back to the legacy one, and the
``"jinja"`` alias must behave exactly like ``"jinja2"`` while the stored
spelling is preserved.
"""

TEMPLATE_FORMAT_JINJA2 = "jinja2"

# Aliases accepted at render/extract time; stored configs keep whichever
# spelling the user saved.
TEMPLATE_FORMAT_ALIASES = {"jinja": TEMPLATE_FORMAT_JINJA2}


def resolve_template_format(*sources):
    """Return the first non-empty ``template_format`` across candidate dicts.

    ``sources`` are dicts ordered by precedence (current key first). Non-dict
    sources and missing/empty values are skipped.
    """
    for source in sources:
        if isinstance(source, dict):
            value = source.get("template_format")
            if value:
                return value
    return None


def resolve_prompt_template_format(config):
    """Resolve ``template_format`` from any prompt-config shape.

    Checks, in order: the dict itself (``RunPrompter.run_prompt_config`` rows),
    the ``run_prompt_config`` key (current prompt_config entries / column
    configs) and the legacy ``configuration`` key.
    """
    if not isinstance(config, dict):
        return None
    return resolve_template_format(
        config,
        config.get("run_prompt_config"),
        config.get("configuration"),
    )


def canonical_template_format(template_format):
    """Map format aliases to their canonical spelling.

    ``"jinja"`` and ``"jinja2"`` select the same engine; every render/extract
    decision goes through here so the alias only has to be known in one place.
    """
    if isinstance(template_format, str):
        return TEMPLATE_FORMAT_ALIASES.get(template_format, template_format)
    return template_format


def merge_partial_config(stored, partial):
    """Merge a partial ``run_prompt_config`` edit into the stored config.

    ``partial`` omitted (``None``) keeps the stored config untouched; an empty
    dict is an explicit clear of every field; otherwise fields absent from the
    patch survive and patch values (including ``null``, which the frontend
    sends for "use provider default") override the stored ones.
    """
    if partial is None:
        return stored
    if not partial:
        return {}
    base = stored if isinstance(stored, dict) else {}
    return {**base, **partial}
