"""Eval mappings on ``metadata.<key>`` render the number the sender wrote.

Ingest derives typed ``metadata.<key>`` attributes from the ``metadata`` JSON
string. Numbers are stored in ``attrs_number`` (Float64) and merged back into
``span_attributes`` as floats, so ``{"retry_count": 3}`` reads as
``metadata.retry_count = 3.0``. ``_resolve_attr`` hits that literal key before
the JSON-parent walk, and the mapping renders with ``json.dumps``, which gave
``"3.0"``. These tests pin that a derived number resolves to the JSON value,
while explicit ``metadata.*`` attributes and other keys are unchanged.

The attribute dicts are shaped like ``merge_span_attributes`` output: the
``metadata`` string from ``attrs_string`` plus the derived floats from
``attrs_number``. No database is needed.
"""

import json

import pytest

from tracer.utils.eval import _MISSING, _resolve_attr

pytestmark = pytest.mark.unit


def _render(value):
    """Same rendering ``_process_mapping`` applies to a resolved value."""
    return value if isinstance(value, str) else json.dumps(value)


def _merged(metadata, **typed):
    attrs = {"metadata": json.dumps(metadata)}
    attrs.update(typed)
    return attrs


class TestDerivedMetadataNumbers:
    def test_a_derived_float_resolves_to_the_json_integer(self):
        attrs = _merged({"retry_count": 3}, **{"metadata.retry_count": 3.0})

        value = _resolve_attr(attrs, "metadata.retry_count")

        assert value == 3
        assert type(value) is int
        assert _render(value) == "3"

    def test_a_large_id_resolves_to_the_json_integer(self):
        attrs = _merged({"order_id": 918273645}, **{"metadata.order_id": 918273645.0})

        value = _resolve_attr(attrs, "metadata.order_id")

        assert value == 918273645
        assert type(value) is int
        assert _render(value) == "918273645"

    def test_an_id_at_the_derivation_limit_resolves_to_the_json_integer(self):
        big = 2**53
        attrs = _merged({"trace_seq": big}, **{"metadata.trace_seq": float(big)})

        value = _resolve_attr(attrs, "metadata.trace_seq")

        assert type(value) is int
        assert _render(value) == str(big)

    def test_a_derived_float_keeps_its_value(self):
        attrs = _merged({"score": 0.75}, **{"metadata.score": 0.75})

        assert _render(_resolve_attr(attrs, "metadata.score")) == "0.75"

    def test_a_key_with_dots_reads_the_top_level_json_key(self):
        attrs = _merged({"retry.count": 2}, **{"metadata.retry.count": 2.0})

        assert _render(_resolve_attr(attrs, "metadata.retry.count")) == "2"

    def test_a_derived_bool_still_renders_as_json(self):
        attrs = _merged({"is_test": True}, **{"metadata.is_test": True})

        assert _render(_resolve_attr(attrs, "metadata.is_test")) == "true"

    def test_a_metadata_dict_parent_is_used_too(self):
        attrs = {"metadata": {"retry_count": 4}, "metadata.retry_count": 4.0}

        assert _render(_resolve_attr(attrs, "metadata.retry_count")) == "4"

    def test_a_json_only_key_still_resolves_through_the_parent_walk(self):
        attrs = _merged({"retry_count": 3})

        assert _render(_resolve_attr(attrs, "metadata.retry_count")) == "3"


class TestExplicitMetadataAttributes:
    def test_an_explicit_attribute_without_a_json_counterpart_keeps_its_value(self):
        attrs = _merged({"retry_count": 3}, **{"metadata.foo": 7.5})

        assert _resolve_attr(attrs, "metadata.foo") == 7.5

    def test_an_explicit_attribute_without_a_metadata_parent_keeps_its_value(self):
        attrs = {"metadata.foo": 12.0}

        value = _resolve_attr(attrs, "metadata.foo")

        assert value == 12.0
        assert type(value) is float

    def test_an_explicit_string_attribute_wins_over_the_json_value(self):
        attrs = _merged({"foo": 1}, **{"metadata.foo": "explicit"})

        assert _resolve_attr(attrs, "metadata.foo") == "explicit"

    def test_an_explicit_number_that_differs_from_the_json_value_wins(self):
        attrs = _merged({"foo": 1}, **{"metadata.foo": 2.0})

        assert _resolve_attr(attrs, "metadata.foo") == 2.0

    def test_an_int_literal_beside_a_json_float_keeps_the_int(self):
        attrs = {"metadata": {"foo": 3.0}, "metadata.foo": 3}

        value = _resolve_attr(attrs, "metadata.foo")

        assert type(value) is int
        assert _render(value) == "3"

    def test_a_json_bool_does_not_replace_a_number_literal(self):
        attrs = _merged({"foo": True}, **{"metadata.foo": 1.0})

        value = _resolve_attr(attrs, "metadata.foo")

        assert type(value) is float

    def test_a_json_string_value_does_not_replace_a_number_literal(self):
        attrs = _merged({"foo": "3"}, **{"metadata.foo": 3.0})

        assert _resolve_attr(attrs, "metadata.foo") == 3.0

    def test_an_unparseable_metadata_string_keeps_the_literal(self):
        attrs = {"metadata": "{not json", "metadata.foo": 5.0}

        assert _resolve_attr(attrs, "metadata.foo") == 5.0

    def test_a_non_object_metadata_string_keeps_the_literal(self):
        attrs = {"metadata": "[1, 2]", "metadata.foo": 5.0}

        assert _resolve_attr(attrs, "metadata.foo") == 5.0


class TestOtherKeysUnchanged:
    def test_a_non_metadata_float_is_returned_as_is(self):
        attrs = _merged({"retry_count": 3}, **{"llm.token_count.prompt": 9.0})

        value = _resolve_attr(attrs, "llm.token_count.prompt")

        assert value == 9.0
        assert type(value) is float

    def test_a_prefix_lookalike_key_is_returned_as_is(self):
        attrs = {"metadata_x": json.dumps({"n": 1}), "metadata_x.n": 1.0}

        value = _resolve_attr(attrs, "metadata_x.n")

        assert type(value) is float

    def test_the_metadata_string_itself_is_unchanged(self):
        attrs = _merged({"retry_count": 3}, **{"metadata.retry_count": 3.0})

        assert _resolve_attr(attrs, "metadata") == attrs["metadata"]

    def test_a_missing_key_is_a_miss(self):
        attrs = _merged({"retry_count": 3}, **{"metadata.retry_count": 3.0})

        assert _resolve_attr(attrs, "metadata.absent") is _MISSING
