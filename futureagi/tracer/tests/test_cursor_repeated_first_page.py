"""A cursor beside a page number: what an agent may repeat and what nobody may."""

import json

import pytest
from django.http import QueryDict

from tracer.serializers.observation_span import SpanObserveListQuerySerializer
from tracer.serializers.trace import (
    TraceObserveListQuerySerializer,
    TraceVoiceCallListQuerySerializer,
    UsersQuerySerializer,
)
from tracer.serializers.trace_session import TraceSessionListQuerySerializer

pytestmark = pytest.mark.unit

LISTS = [
    pytest.param(TraceObserveListQuerySerializer, "page_number", 0, id="traces"),
    pytest.param(SpanObserveListQuerySerializer, "page_number", 0, id="spans"),
    pytest.param(TraceSessionListQuerySerializer, "page_number", 0, id="sessions"),
    pytest.param(TraceVoiceCallListQuerySerializer, "page", 1, id="voice calls"),
    pytest.param(UsersQuerySerializer, "current_page_index", 0, id="users"),
]
AGENT = {"for_agent": True}
PROJECT = "1372e742-a10b-4d98-9ca4-31ef4d67115f"


def _plain(**values):
    return {"project_id": PROJECT, **values}


def _query(**values):
    """The arguments of a GET, as ``urlencode(doseq=True)`` sends them."""
    query = QueryDict(f"project_id={PROJECT}", mutable=True)
    for key, value in values.items():
        for item in value if isinstance(value, list) else [value]:
            query.appendlist(key, str(item))
    return query


def _body(**values):
    """The JSON body of a read POST, as ``validated_request`` hands it over."""
    query = QueryDict(f"project_id={PROJECT}", mutable=True)
    for key, value in json.loads(json.dumps(values)).items():
        query[key] = value
    return query


def _errors(serializer_class, data, context):
    serializer = serializer_class(data=data, context=context)
    return {} if serializer.is_valid() else serializer.errors


@pytest.mark.parametrize("make", [_plain, _query, _body])
@pytest.mark.parametrize("serializer_class,field,first", LISTS)
def test_an_agent_may_repeat_the_first_page_beside_a_cursor(
    serializer_class, field, first, make
):
    repeated = serializer_class(
        data=make(cursor="signed", **{field: first}), context=AGENT
    )
    alone = serializer_class(data=make(cursor="signed"), context=AGENT)
    assert repeated.is_valid(), repeated.errors
    assert alone.is_valid(), alone.errors
    # The number changes nothing: it is the page a request without it has.
    assert {field: first, **alone.validated_data} == repeated.validated_data


@pytest.mark.parametrize("make", [_plain, _query, _body])
@pytest.mark.parametrize("serializer_class,field,first", LISTS)
def test_a_real_page_beside_a_cursor_is_refused(serializer_class, field, first, make):
    for context in (AGENT, {}):
        data = make(cursor="signed", **{field: first + 1})
        assert "cursor" in _errors(serializer_class, data, context)


@pytest.mark.parametrize("context", [{}, {"for_agent": False}, {"for_agent": None}])
@pytest.mark.parametrize("serializer_class,field,first", LISTS)
def test_the_web_app_and_the_sdks_keep_the_strict_check(
    serializer_class, field, first, context
):
    data = _query(cursor="signed", **{field: first})
    assert "cursor" in _errors(serializer_class, data, context)


@pytest.mark.parametrize("context", [AGENT, {}])
@pytest.mark.parametrize("serializer_class,field,first", LISTS)
def test_a_page_that_is_no_number_is_an_error_and_no_crash(
    serializer_class, field, first, context
):
    bad = [None, [], [first], [first, 5], {}, {"a": 1}, "", "first", 1.5, -1, True]
    for value in bad:
        for make in (_plain, _body):
            data = make(cursor="signed", **{field: value})
            errors = _errors(serializer_class, data, context)
            assert set(errors) in ({field}, {"cursor"}), (make, value, errors)
    # In a URL a list is the parameter repeated; DRF reads only the last one.
    for value in ([5, first], [first, 5], ["x", first], "", "None", "[0]"):
        data = _query(cursor="signed", **{field: value})
        errors = _errors(serializer_class, data, context)
        assert set(errors) in ({field}, {"cursor"}), (value, errors)


@pytest.mark.parametrize("serializer_class,field,first", LISTS)
def test_starting_with_a_cursor_on_a_later_page_is_still_refused(
    serializer_class, field, first
):
    data = _query(cursor_mode="true", **{field: first + 1})
    assert "cursor_mode" in _errors(serializer_class, data, AGENT)
