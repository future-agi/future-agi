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

# A nonzero decimal digit with three digits to its right denotes at least 1000.
_THOUSANDS_DIGIT = re.compile(r"\d(?=\d{3})")


class TemplateFieldNotAllowed(ValueError):
    """A template field is not a plain variable name."""

    def __init__(self):
        super().__init__(
            "Template fields must be plain variable names, such as {question} "
            "or {column[key]}."
        )


class _NamedFieldFormatter(string.Formatter):
    def validate_paths(self, template, context):
        paths = []
        for _, field, spec, conversion in self.parse(template):
            if field is None:
                continue
            spec = spec or ""
            first, rest = formatter_field_name_split(field)
            if not isinstance(first, str) or not first or first.startswith("_"):
                raise TemplateFieldNotAllowed()
            path = [first]
            for is_attribute, key in rest:
                if (
                    is_attribute
                    or not isinstance(key, str)
                    or not key
                    or key.startswith("_")
                ):
                    raise TemplateFieldNotAllowed()
                path.append(key)
            if conversion is not None or "{" in spec or "}" in spec:
                raise TemplateFieldNotAllowed()
            if any(int(m[0]) for m in _THOUSANDS_DIGIT.finditer(spec)):
                raise TemplateFieldNotAllowed()
            paths.append(path)

        # Inspect parent dictionaries only. Formatting reads the leaves once
        # every requested path is known to exist.
        for path in paths:
            parent = context
            for key in path[:-1]:
                if key not in parent:
                    raise KeyError(key)
                parent = dict.get(parent, key)
                if not isinstance(parent, dict):
                    raise TemplateFieldNotAllowed()
            if path[-1] not in parent:
                raise KeyError(path[-1])

    def get_field(self, field_name, args, kwargs):
        first, rest = formatter_field_name_split(field_name)
        if first not in kwargs:
            raise KeyError(first)
        value = kwargs[first]
        for _, key in rest:
            if not isinstance(value, dict):
                raise TemplateFieldNotAllowed()
            if key not in value:
                raise KeyError(key)
            value = value[key]
        return value, first

    def convert_field(self, value, conversion):
        if conversion is not None:
            raise TemplateFieldNotAllowed()
        return value


_FORMATTER = _NamedFieldFormatter()


def validate_named_fields(template: str, context: dict) -> None:
    """Check field paths without retrieving their values for formatting."""
    _FORMATTER.validate_paths(template, context)


def render_named_fields(template: str, context: dict) -> str:
    """Render ``template`` from ``context`` by field name.

    A missing name raises ``KeyError`` as ``str.format`` does; a field that is
    not a plain name raises ``TemplateFieldNotAllowed``.
    """
    validate_named_fields(template, context)
    return _FORMATTER.vformat(template, (), context)
