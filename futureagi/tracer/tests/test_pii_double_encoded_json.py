"""Multi-encoded JSON string handling in span PII scrubbing.

Verifies that single-span OTel ingest (``create_otel_span``) and bulk span
create (``bulk_create``) decode JSON string literals that contain JSON (twice,
three times, up to ``JSON_STRING_MAX_DEPTH``), scrub nested content keys and
values, re-encode matching the incoming layer count, and fail closed to
``UNSCANNABLE_VALUE`` on refused or overly deep inputs.
"""

import concurrent.futures
import json
import re
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from django.test import override_settings
from rest_framework import status

from model_hub.models.ai_model import AIModel
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.tests.id_tokens import TEST_ID_TOKEN_SECRET
from tracer.utils import pii_scrubber
from tracer.utils.pii_scrubber import (
    JSON_STRING_MAX_DEPTH,
    UNSCANNABLE_VALUE,
    scrub_pii_in_value,
    scrub_span_attributes,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

SINGLE_SPAN_INGEST = "/tracer/observation-span/create_otel_span/"
BULK_INGEST = "/tracer/observation-span/bulk_create/"
EMAIL = "jane.doe@example.com"
TOKEN = "<EMAIL_ADDRESS>"
_EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


class _InlinePool(concurrent.futures.Executor):
    """Runs submitted tasks inline on the test thread so writes share the
    test transaction."""

    def __init__(self, *_args, **_kwargs):
        pass

    def submit(self, fn, /, *args, **kwargs):
        future: concurrent.futures.Future = concurrent.futures.Future()
        future.set_result(fn(*args, **kwargs))
        return future


def _encode_json(value, layers: int) -> str:
    encoded = json.dumps(value)
    for _ in range(layers - 1):
        encoded = json.dumps(encoded)
    return encoded


@pytest.fixture(autouse=True)
def _engines(monkeypatch):
    """Stand-in Presidio engines recognizing emails through the real
    ``scrub_pii_in_string`` path."""
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False

    def find(*, text, **_kwargs):
        return [
            SimpleNamespace(
                entity_type="EMAIL_ADDRESS",
                start=match.start(),
                end=match.end(),
                score=1,
            )
            for match in _EMAIL_PATTERN.finditer(text)
        ]

    def anonymize(*, text, **_kwargs):
        return SimpleNamespace(text=_EMAIL_PATTERN.sub(TOKEN, text))

    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=find)
    anonymizer = mock.Mock()
    anonymizer.anonymize = mock.Mock(side_effect=anonymize)
    monkeypatch.setattr(pii_scrubber, "_analyzer", analyzer)
    monkeypatch.setattr(pii_scrubber, "_anonymizer", anonymizer)
    monkeypatch.setattr(pii_scrubber, "_get_operator_config", lambda: {})
    with override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET):
        yield analyzer
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False


def _observe_project(organization, workspace, *, redaction: bool) -> Project:
    return Project.objects.create(
        name=f"pii-double-json-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"pii_redaction_enabled": redaction},
    )


def _otel_span(project: Project, attributes: dict) -> dict:
    return {
        "trace_id": uuid.uuid4().hex,
        "span_id": uuid.uuid4().hex,
        "parent_id": None,
        "name": "root",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "attributes": {"fi.span.kind": "CHAIN", **attributes},
        "resource": {"attributes": {"service.name": "svc"}},
        "events": [],
        "status": "OK",
        "project_name": project.name,
        "project_type": "observe",
    }


def _bulk_span(project: Project, trace, span_id: str, attributes: dict) -> dict:
    return {
        "id": span_id,
        "project": str(project.id),
        "trace": str(trace.id),
        "name": "llm-call",
        "observation_type": "llm",
        "span_attributes": attributes,
        "eval_attributes": dict(attributes),
    }


@pytest.mark.parametrize("redaction", [True, False], ids=["redacting", "plain"])
@pytest.mark.parametrize(
    "layers", [2, 3, JSON_STRING_MAX_DEPTH], ids=["twice", "thrice", "at-limit"]
)
def test_single_span_http_scrubs_multi_encoded_json_nested_content_keys(
    auth_client, organization, workspace, redaction, layers
):
    """Single-span OTel ingest scrubs nested content keys inside JSON encoded
    two, three, and up to ``JSON_STRING_MAX_DEPTH`` times, while keeping
    sibling non-content keys intact."""
    project = _observe_project(organization, workspace, redaction=redaction)
    raw_obj = {"query": f"Contact {EMAIL}", "note": f"Contact {EMAIL}"}
    raw_list = [{"query": f"Contact {EMAIL}", "note": "keep"}]
    escaped_input = json.dumps('{"msg": "Contact jane.doe\\u0040example.com"}')
    payload = [
        _otel_span(
            project,
            {
                "app.payload": _encode_json(raw_obj, layers),
                "app.items": _encode_json(raw_list, layers),
                "input.value": escaped_input,
            },
        )
    ]

    with mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool):
        response = auth_client.post(SINGLE_SPAN_INGEST, payload, format="json")

    assert response.status_code == status.HTTP_201_CREATED, response.content
    stored = ObservationSpan.no_workspace_objects.get(pk=payload[0]["span_id"])
    expected_obj = (
        {"query": f"Contact {TOKEN}", "note": f"Contact {EMAIL}"}
        if redaction
        else raw_obj
    )
    expected_list = (
        [{"query": f"Contact {TOKEN}", "note": "keep"}] if redaction else raw_list
    )
    expected_input = (
        {"msg": f"Contact {TOKEN}"} if redaction else {"msg": f"Contact {EMAIL}"}
    )
    assert stored.span_attributes["app.payload"] == expected_obj
    assert stored.eval_attributes["app.payload"] == expected_obj
    assert stored.span_attributes["app.items"] == expected_list
    assert stored.eval_attributes["app.items"] == expected_list
    assert stored.span_attributes["input.value"] == expected_input


@pytest.mark.parametrize("redaction", [True, False], ids=["redacting", "plain"])
@pytest.mark.parametrize(
    "layers", [2, 3, JSON_STRING_MAX_DEPTH], ids=["twice", "thrice", "at-limit"]
)
def test_bulk_create_http_scrubs_and_reencodes_multi_encoded_json(
    auth_client, project, trace, redaction, layers
):
    """Bulk span create scrubs nested content keys and escaped JSON values
    through up to ``JSON_STRING_MAX_DEPTH`` encodings and re-encodes each
    attribute with the same number of JSON layers it arrived with."""
    project.metadata = {**(project.metadata or {}), "pii_redaction_enabled": redaction}
    project.save(update_fields=["metadata"])

    raw_obj = {"query": f"Write to {EMAIL}", "note": f"Write to {EMAIL}"}
    raw_list = [{"query": f"Write to {EMAIL}", "note": "ok"}]
    escaped_input = json.dumps('{"msg": "Write to jane.doe\\u0040example.com"}')
    sent_attrs = {
        "app.payload": _encode_json(raw_obj, layers),
        "app.items": _encode_json(raw_list, layers),
        "input.value": escaped_input,
    }
    span_id = f"bulk-multi-json-{layers}-{redaction}-{uuid.uuid4().hex[:6]}"
    span = _bulk_span(project, trace, span_id, sent_attrs)

    response = auth_client.post(
        BULK_INGEST, {"observation_spans": [span]}, format="json"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    stored = ObservationSpan.no_workspace_objects.get(id=span_id)
    if redaction:
        expected_obj = {"query": f"Write to {TOKEN}", "note": f"Write to {EMAIL}"}
        expected_list = [{"query": f"Write to {TOKEN}", "note": "ok"}]
        expected_attrs = {
            "app.payload": _encode_json(expected_obj, layers),
            "app.items": _encode_json(expected_list, layers),
            "input.value": _encode_json({"msg": f"Write to {TOKEN}"}, 2),
        }
    else:
        expected_attrs = sent_attrs
    assert stored.span_attributes == expected_attrs
    assert stored.eval_attributes == expected_attrs


@pytest.mark.parametrize(
    "shape,raw_value",
    [
        (
            "too-deep-encoding",
            _encode_json({"query": f"Contact {EMAIL}"}, JSON_STRING_MAX_DEPTH + 1),
        ),
        (
            "double-encoded-huge-int",
            json.dumps('{"n": ' + "7" * 5000 + f', "query": "Contact {EMAIL}"}}'),
        ),
        (
            "double-encoded-deep-array",
            json.dumps("[" * 5000 + f'{{"query": "Contact {EMAIL}"}}' + "]" * 5000),
        ),
    ],
    ids=["too-deep-encoding", "double-encoded-huge-int", "double-encoded-deep-array"],
)
def test_single_and_bulk_http_fail_closed_on_too_deep_or_refused_json(
    auth_client, organization, workspace, project, trace, shape, raw_value
):
    """Overly deep JSON string encoding or parser-refused JSON inside a JSON
    string literal fails closed to ``UNSCANNABLE_VALUE`` on both single-span
    OTel ingest and bulk span create."""
    observe = _observe_project(organization, workspace, redaction=True)
    single_payload = [
        _otel_span(observe, {"app.payload": raw_value, "input.value": raw_value})
    ]
    with mock.patch.object(concurrent.futures, "ThreadPoolExecutor", _InlinePool):
        single_resp = auth_client.post(
            SINGLE_SPAN_INGEST, single_payload, format="json"
        )
    assert single_resp.status_code == status.HTTP_201_CREATED, single_resp.content
    single_stored = ObservationSpan.no_workspace_objects.get(
        pk=single_payload[0]["span_id"]
    )
    assert single_stored.span_attributes["app.payload"] == UNSCANNABLE_VALUE
    assert single_stored.span_attributes["input.value"] == UNSCANNABLE_VALUE
    assert single_stored.eval_attributes["app.payload"] == UNSCANNABLE_VALUE
    assert EMAIL not in json.dumps(single_stored.span_attributes, default=str)
    assert EMAIL not in json.dumps(single_stored.eval_attributes, default=str)

    project.metadata = {**(project.metadata or {}), "pii_redaction_enabled": True}
    project.save(update_fields=["metadata"])
    bulk_id = f"bulk-fail-closed-{shape}-{uuid.uuid4().hex[:6]}"
    bulk_span = _bulk_span(
        project, trace, bulk_id, {"app.payload": raw_value, "input.value": raw_value}
    )
    bulk_resp = auth_client.post(
        BULK_INGEST, {"observation_spans": [bulk_span]}, format="json"
    )
    assert bulk_resp.status_code == status.HTTP_200_OK, bulk_resp.content
    bulk_stored = ObservationSpan.no_workspace_objects.get(id=bulk_id)
    assert bulk_stored.span_attributes["app.payload"] == UNSCANNABLE_VALUE
    assert bulk_stored.span_attributes["input.value"] == UNSCANNABLE_VALUE
    assert bulk_stored.eval_attributes["app.payload"] == UNSCANNABLE_VALUE
    assert EMAIL not in json.dumps(bulk_stored.span_attributes, default=str)
    assert EMAIL not in json.dumps(bulk_stored.eval_attributes, default=str)


def test_double_encoded_json_preserves_clean_text_and_handles_edge_cases():
    """Clean multi-encoded JSON returns the original string object unchanged,
    shadowed duplicate keys are dropped, non-JSON quoted text stays intact,
    nested column-source paths scrub, and best-effort mode matches existing
    unreadable-JSON behavior."""
    clean_twice = _encode_json({"query": "hello", "note": "world"}, 2)
    assert (
        scrub_span_attributes({"app.payload": clean_twice}, strict=True)["app.payload"]
        is clean_twice
    )
    assert scrub_pii_in_value(clean_twice, strict=True) is clean_twice

    # Shadowed duplicate key carrying PII is dropped and re-encoded twice.
    dup_twice = json.dumps(f'{{"query": "Contact {EMAIL}", "query": "clean"}}')
    scrubbed_dup = scrub_span_attributes({"app.payload": dup_twice}, strict=True)
    assert EMAIL not in scrubbed_dup["app.payload"]
    assert json.loads(json.loads(scrubbed_dup["app.payload"])) == {"query": "clean"}

    # Non-JSON quoted strings under a non-content key stay untouched.
    for plain in (
        f'"just a quoted note with {EMAIL}"',
        f'"unterminated quote with {EMAIL}',
        json.dumps(f'{{"query": "{EMAIL}", broken'),
    ):
        assert (
            scrub_span_attributes({"app.payload": plain}, strict=True)["app.payload"]
            is plain
        )

    # Nested column-source path inside double-encoded JSON is scrubbed whole.
    col_source = {"gen_ai": _encode_json({"request": {"model": f"m {EMAIL}"}}, 2)}
    scrubbed_col = scrub_span_attributes(col_source, strict=True)
    assert json.loads(json.loads(scrubbed_col["gen_ai"])) == {
        "request": {"model": f"m {TOKEN}"}
    }

    # Best-effort mode keeps overly deep JSON under a non-content key and scans
    # raw text under scrub_pii_in_value.
    too_deep = _encode_json({"query": f"Contact {EMAIL}"}, JSON_STRING_MAX_DEPTH + 1)
    assert (
        scrub_span_attributes({"app.payload": too_deep}, strict=False)["app.payload"]
        is too_deep
    )
    best_effort_val = scrub_pii_in_value(too_deep, strict=False)
    assert EMAIL not in best_effort_val
    assert TOKEN in best_effort_val
