"""Regression tests ensuring malformed requests and 404s do not leak internals."""

from django.http import Http404
from rest_framework.exceptions import ParseError

from accounts.authentication import custom_exception_handler


def test_http404_django_model_name_is_sanitized():
    exc = Http404("No AgentccGuardrailFeedback matches the given query.")
    resp = custom_exception_handler(exc, context={})
    assert resp is not None
    assert resp.status_code == 404
    body_text = str(resp.data)
    assert "AgentccGuardrailFeedback" not in body_text
    assert "matches the given query" not in body_text


def test_parse_error_python_parser_internals_are_sanitized():
    exc = ParseError(
        "JSON parse error - Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"
    )
    resp = custom_exception_handler(exc, context={})
    assert resp is not None
    assert resp.status_code == 400
    body_text = str(resp.data)
    assert "Expecting property name" not in body_text
    assert "line 1 column 2" not in body_text
    assert "Malformed JSON request body." in body_text
