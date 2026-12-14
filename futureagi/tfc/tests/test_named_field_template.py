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
        ("{n:0100d}", {"n": 1}, "0" * 99 + "1"),
        ("{text:.0002}", {"text": "abc"}, "ab"),
        ("{cell}", {"cell": _Cell({"k": "v"}, '{"k": "v"}')}, '{"k": "v"}'),
        ("no fields at all", {}, "no fields at all"),
    ],
)
def test_plain_fields_render_as_before(template, context, expected):
    assert render_named_fields(template, context) == expected
    assert render_named_fields(template, context) == template.format(**context)


class _UnreadMapping(dict):
    def __getitem__(self, key):
        pytest.fail("No value lookup is expected")


@pytest.mark.parametrize("field", ["row.keys", "row[0]", "row[city][_name]"])
def test_all_field_paths_are_checked_before_context_lookup(field):
    with pytest.raises(TemplateFieldNotAllowed):
        render_named_fields("{title}: {" + field + "}", _UnreadMapping(title="x"))


@pytest.mark.parametrize(
    "template",
    ["{missing}", "{row[missing]}", "{title}: {missing}", "{title}: {row[missing]}"],
)
def test_a_missing_name_raises_key_error_before_lookup(template):
    context = _UnreadMapping(title="present", row=_UnreadMapping())
    with pytest.raises(KeyError) as error:
        render_named_fields(template, context)
    assert error.value.args == ("missing",)


@pytest.mark.parametrize(
    "template",
    [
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
        "{text:>1000}",
        "{text:>0001000}",
        "{text:.0001000}",
        "{text:.99999}",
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
