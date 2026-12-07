"""Render a brace-format template ("f-string" format) from named fields only.

A field is a plain name from the context, optionally followed by ``[key]``
lookups into dict values (``{column[key]}`` for a JSON cell). Attribute access,
positional fields, names or keys starting with ``_``, ``!`` conversions,
fields nested in a format spec and widths or precisions of 1000 or more are
refused when the template is rendered, so a saved template only ever reads the
data it is given.
"""

import re
import string

from _string import formatter_field_name_split

_LONG_NUMBER = re.compile(r"\d{4,}")


class TemplateFieldNotAllowed(ValueError):
    """A template field is not a plain variable name."""

    def __init__(self):
        super().__init__(
            "Template fields must be plain variable names, such as {question} "
            "or {column[key]}."
        )


class _NamedFieldFormatter(string.Formatter):
    def parse(self, format_string):
        for literal, field, spec, conversion in super().parse(format_string):
            if field is not None:
                if conversion is not None:
                    raise TemplateFieldNotAllowed()
                if spec and ("{" in spec or "}" in spec):
                    raise TemplateFieldNotAllowed()
                # A width or precision of 1000+ would let one render allocate
                # an arbitrarily large string.
                if spec and _LONG_NUMBER.search(spec):
                    raise TemplateFieldNotAllowed()
            yield literal, field, spec, conversion

    def get_field(self, field_name, args, kwargs):
        first, rest = formatter_field_name_split(field_name)
        if not isinstance(first, str) or not first or first.startswith("_"):
            raise TemplateFieldNotAllowed()
        value = kwargs[first]
        for is_attribute, key in rest:
            if (
                is_attribute
                or not isinstance(key, str)
                or not key
                or key.startswith("_")
                or not isinstance(value, dict)
            ):
                raise TemplateFieldNotAllowed()
            value = value[key]
        return value, first

    def convert_field(self, value, conversion):
        if conversion is not None:
            raise TemplateFieldNotAllowed()
        return value


_FORMATTER = _NamedFieldFormatter()


def render_named_fields(template: str, context: dict) -> str:
    """Render ``template`` from ``context`` by field name.

    A missing name raises ``KeyError`` as ``str.format`` does; a field that is
    not a plain name raises ``TemplateFieldNotAllowed``.
    """
    return _FORMATTER.vformat(template, (), context)
