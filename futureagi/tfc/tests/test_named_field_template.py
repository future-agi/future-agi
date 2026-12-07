"""Brace-format templates render from named fields only."""

import pytest

from tfc.utils.named_field_template import (
    TemplateFieldNotAllowed,
    render_named_fields,
)


class _Cell(dict):
    """A dict subclass carrying a Python attribute, like a parsed JSON cell."""

    def __init__(self, data, raw):
        super().__init__(data)
        self._raw = raw

    def __str__(self):
        return self._raw


@pytest.mark.parametrize(
    "template, context, expected",
    [
        ("Answer: {question}", {"question": "What is 2+2?"}, "Answer: What is 2+2?"),
        ("{a} and {b}", {"a": "x", "b": "y"}, "x and y"),
        ("{row[city]}", {"row": {"city": "Paris"}}, "Paris"),
        ("{row[address][zip]}", {"row": {"address": {"zip": "75001"}}}, "75001"),
        ("literal {{braces}} kept", {}, "literal {braces} kept"),
        ("{n:>3}", {"n": "a"}, "  a"),
        ("{cell}", {"cell": _Cell({"k": "v"}, '{"k": "v"}')}, '{"k": "v"}'),
        ("no fields at all", {}, "no fields at all"),
    ],
)
def test_plain_fields_render_as_before(template, context, expected):
    assert render_named_fields(template, context) == expected
    assert render_named_fields(template, context) == template.format(**context)


def test_a_missing_name_raises_key_error():
    with pytest.raises(KeyError):
        render_named_fields("{missing}", {"present": "x"})


@pytest.mark.parametrize(
    "template",
    [
        "{cell.__class__}",
        "{cell.__init__.__globals__}",
        "{cell._raw}",
        "{cell.keys}",
        "{cell[__class__]}",
        "{cell[_raw]}",
        "{_private}",
        "{cell!r}",
        "{cell!s}",
        "{cell:{width}}",
        "{0}",
        "{}",
        "{cell[0]}",
        "{text[k]}",
    ],
)
def test_fields_that_are_not_plain_names_are_refused(template):
    context = {
        "cell": _Cell({"k": "v"}, '{"k": "v"}'),
        "text": "plain",
        "width": 5,
        "_private": "x",
    }

    with pytest.raises(TemplateFieldNotAllowed):
        render_named_fields(template, context)
