"""PII redaction on the batch OTLP ingest path (bulk_create_observation_span_task).

The task runs over spans as its request parser returns them, up to its first
write, with stand-in engines that recognise only emails. What it would store is
compared with what bulk create's row scrubber stores for the same value.
"""

import copy
import json
import re
import uuid
from collections import Counter
from types import SimpleNamespace
from unittest import mock

import pytest
from django.utils.crypto import salted_hmac

from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.services.clickhouse.v2.deterministic_id import deterministic_end_user_id
from tracer.utils import pii_scrubber, trace_ingestion
from tracer.utils.create_otel_span import (
    create_single_otel_span,
    scrub_pii_in_span_rows,
)

pytestmark = pytest.mark.django_db

EMAIL = "jane.doe@example.com"
EMAIL_2 = "john.roe@example.com"
TOKEN = "<EMAIL_ADDRESS>"
# The key behind the keyed id tokens is derived with this purpose and the project.
ID_TOKEN_PURPOSE = "tracer.span-row.id-token.v1"
_EMAIL_PATTERN = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def _scrub(text, *, strict=False):
    """Stands in for Presidio: each email becomes its token."""
    return _EMAIL_PATTERN.sub(TOKEN, text)


def _find(*, text, **_kwargs):
    """Stands in for Presidio's analyzer, which ids are scanned with: each email
    is one hit."""
    return [
        SimpleNamespace(
            entity_type="EMAIL_ADDRESS", start=hit.start(), end=hit.end(), score=1
        )
        for hit in _EMAIL_PATTERN.finditer(text)
    ]


@pytest.fixture(autouse=True)
def engines():
    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=_find)
    with (
        mock.patch.object(pii_scrubber, "_ensure_engines", return_value=True),
        mock.patch.object(pii_scrubber, "_analyzer", analyzer),
        mock.patch.object(pii_scrubber, "scrub_pii_in_string", side_effect=_scrub),
    ):
        yield


def _project(organization, workspace, *, redaction):
    return Project.objects.create(
        name=f"pii-batch-span-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"pii_redaction_enabled": redaction},
    )


def _batch_span(project, **attributes):
    """A span as the request parser returns it, with *attributes*."""
    resource = {
        "project_name": project.name,
        "project_type": "observe",
        "service.name": "svc",
    }
    return {
        "resource": {"attributes": resource},
        "scope": {},
        "trace_id": uuid.uuid4().hex,
        "span_id": uuid.uuid4().hex[:16],
        "name": "chat",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "attributes": {"fi.span.kind": "LLM", **attributes},
        "events": [],
        "links": [],
        "dropped_events_count": 0,
        "dropped_links_count": 0,
        "status": "OK",
        "status_message": None,
        "parent_id": None,
        "project_name": project.name,
        "project_type": "observe",
        "project_version_name": None,
        "project_version_id": None,
        "latency": 1000,
        "eval_tags": None,
        "metadata": None,
        "session_name": None,
    }


class _Stopped(Exception):
    """Raised in place of the task's first write."""


def _converted(spans, organization, workspace):
    """What the task would store for *spans*: its converted spans, read where it
    starts writing."""
    captured = []

    def stop(parsed_data_list):
        captured.extend(parsed_data_list)
        raise _Stopped

    task = trace_ingestion.bulk_create_observation_span_task
    with (
        mock.patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=True),
        mock.patch.object(
            trace_ingestion.payload_storage, "retrieve", return_value=b"x"
        ),
        mock.patch.object(trace_ingestion, "deserialize_trace_payload"),
        mock.patch.object(trace_ingestion, "_parse_otel_request", return_value=spans),
        mock.patch.object(trace_ingestion, "_fetch_or_create_traces", side_effect=stop),
        pytest.raises(_Stopped),
    ):
        task._original_func(
            "payload:in", str(organization.id), None, str(workspace.id), "protobuf"
        )
    return captured


def _id_token(project, value):
    """The keyed token that replaces the email *value* in an id of *project*'s
    spans, worked out independently: HMAC-SHA256 with a key derived from
    SECRET_KEY, the purpose label and the project, cut to 12 hex digits."""
    salt = f"{ID_TOKEN_PURPOSE}:{project.pk}"
    digest = salted_hmac(salt, value.encode(), algorithm="sha256").hexdigest()
    return f"<EMAIL_ADDRESS:{digest[:12]}>"


def _bulk_stored(project, field, value):
    """What bulk create stores in *field* of a span of *project* sent with
    *value*: the result of its own row scrubber."""
    row = {"project": project, field: value}
    scrub_pii_in_span_rows([row])
    return row[field]


# Each stored field the batch converter fills from the request: the span's
# top-level keys and attributes that carry a value for it, and that value as bulk
# create receives it in the field.
CONVERTED_FIELDS = [
    ("name", {"name": f"call for {EMAIL}"}, {}, f"call for {EMAIL}"),
    (
        "status_message",
        {"status_message": f"Failed for {EMAIL}"},
        {},
        f"Failed for {EMAIL}",
    ),
    ("metadata", {"metadata": {"contact": EMAIL}}, {}, {"contact": EMAIL}),
    ("model", {}, {"llm.model_name": f"model for {EMAIL}"}, f"model for {EMAIL}"),
    ("provider", {}, {"llm.system": f"vendor for {EMAIL}"}, f"vendor for {EMAIL}"),
    ("tags", {}, {"tag.tags": ["chat", f"owner {EMAIL}"]}, ["chat", f"owner {EMAIL}"]),
    ("input", {}, {"input.value": f"Contact {EMAIL}"}, f"Contact {EMAIL}"),
    ("output", {}, {"output.value": f"Reply to {EMAIL}"}, f"Reply to {EMAIL}"),
]


@pytest.mark.parametrize("redaction", [True, False])
@pytest.mark.parametrize("field,top,attrs,sent", CONVERTED_FIELDS)
def test_each_converted_field_is_stored_as_bulk_create_stores_it(
    organization, workspace, redaction, field, top, attrs, sent
):
    project = _project(organization, workspace, redaction=redaction)
    span = _batch_span(project, **attrs)
    span.update(top)

    (parsed,) = _converted([span], organization, workspace)

    expected = _bulk_stored(project, field, sent)
    assert parsed["observation_span"][field] == expected
    if redaction:
        assert EMAIL not in json.dumps(expected)
    else:
        assert expected == sent


@pytest.mark.parametrize("redaction", [True, False])
def test_the_metadata_attributes_are_tokens_only_when_redacting(
    organization, workspace, redaction
):
    """The span's metadata attribute, which the adapters copy to its metadata,
    and the resource's, which the parser copies there."""
    project = _project(organization, workspace, redaction=redaction)
    metadata = json.dumps({"contact": EMAIL})
    span = _batch_span(project, metadata=metadata)
    span["resource"]["attributes"]["metadata"] = metadata

    (parsed,) = _converted([span], organization, workspace)

    row = parsed["observation_span"]
    value = TOKEN if redaction else EMAIL
    assert row["metadata"] == {"contact": value}
    assert row["span_attributes"]["metadata"] == {"contact": value}
    stored = json.loads(row["resource_attributes"]["metadata"])
    assert stored == {"contact": value}


@pytest.mark.parametrize("redaction", [True, False])
def test_event_names_and_link_attributes_are_tokens_only_when_redacting(
    organization, workspace, redaction
):
    """As on the single-span path: every value of an event, and the content keys
    of a link's attributes, also nested in JSON text. Conversion stores JSON text
    of an object as the object."""
    project = _project(organization, workspace, redaction=redaction)
    span = _batch_span(project)
    span["events"] = [
        {
            "name": f"reply to {EMAIL}",
            "dropped_attributes_count": 0,
            "attributes": {"note": f"write to {EMAIL}"},
            "timestamp": None,
        }
    ]
    nested = {"query": f"Contact {EMAIL}", "note": f"turn of {EMAIL}"}
    span["links"] = [
        {
            "trace_id": uuid.uuid4().hex,
            "span_id": uuid.uuid4().hex[:16],
            "attributes": {"fi.agent.turn.id": json.dumps(nested)},
            "dropped_attributes_count": 0,
        }
    ]

    (parsed,) = _converted([span], organization, workspace)

    row = parsed["observation_span"]
    value = TOKEN if redaction else EMAIL
    assert row["span_events"] == [
        {
            "name": f"reply to {value}",
            "dropped_attributes_count": 0,
            "attributes": {"note": f"write to {value}"},
            "timestamp": None,
        }
    ]
    (link,) = row["span_attributes"]["fi.otel.links"]
    assert link["attributes"] == {
        "fi.agent.turn.id": {"query": f"Contact {value}", "note": f"turn of {EMAIL}"},
    }


@pytest.mark.parametrize("redaction", [True, False])
def test_the_end_user_id_and_metadata_are_tokens_only_when_redacting(
    organization, workspace, redaction
):
    """In the span's attributes and in the end user row written to the analytics
    store, whose id is derived from the stored user id."""
    project = _project(organization, workspace, redaction=redaction)
    span = _batch_span(project)
    span["attributes"]["user.id"] = f"user-{EMAIL}"
    span["attributes"]["user.metadata"] = json.dumps({"contact": EMAIL})

    parsed = _converted([span], organization, workspace)
    ids, rows = trace_ingestion._resolve_end_user_ids(parsed, str(organization.id))

    user_id = f"user-{_id_token(project, EMAIL)}" if redaction else f"user-{EMAIL}"
    metadata = {"contact": TOKEN if redaction else EMAIL}
    attributes = parsed[0]["observation_span"]["span_attributes"]
    assert attributes["user.id"] == user_id
    assert attributes["user.metadata"] == metadata
    (row,) = rows
    assert row.user_id == user_id
    assert json.loads(row.metadata) == metadata
    end_user_id = deterministic_end_user_id(
        project.id, str(organization.id), user_id, None
    )
    assert row.end_user_id == end_user_id
    assert list(ids.values()) == [end_user_id]


def test_end_users_stay_one_per_user_when_redacting(organization, workspace):
    """The users list groups spans by the end user id: the same user keeps one id
    and two users keep two."""
    project = _project(organization, workspace, redaction=True)
    spans = [_batch_span(project) for _ in range(3)]
    for span, user_id in zip(spans, (EMAIL, EMAIL, EMAIL_2), strict=True):
        span["attributes"]["user.id"] = user_id

    parsed = _converted(spans, organization, workspace)
    ids, rows = trace_ingestion._resolve_end_user_ids(parsed, str(organization.id))

    assert sorted(row.user_id for row in rows) == sorted(
        [_id_token(project, EMAIL), _id_token(project, EMAIL_2)]
    )
    assert len(set(ids.values())) == 2


# Each column conversion fills from an attribute, that attribute, and the value
# sent in it.
COLUMN_SOURCES = [
    ("model", "llm.model_name", f"model for {EMAIL}"),
    ("provider", "llm.system", f"vendor for {EMAIL}"),
    ("operation_name", "gen_ai.operation.name", f"chat for {EMAIL}"),
    ("model_parameters", "gen_ai.request.parameters", {"user": EMAIL}),
    ("tags", "tag.tags", ["chat", f"owner {EMAIL}"]),
]


@pytest.mark.parametrize("redaction", [True, False])
def test_each_column_and_the_attribute_it_is_read_from_agree(
    organization, workspace, redaction
):
    """A redacting project stores the same token in both, so no copy of the
    value is left in the attributes; another project stores the value in both."""
    project = _project(organization, workspace, redaction=redaction)
    span = _batch_span(project, **{key: sent for _column, key, sent in COLUMN_SOURCES})

    (parsed,) = _converted([span], organization, workspace)

    row = parsed["observation_span"]
    for column, key, sent in COLUMN_SOURCES:
        assert row["span_attributes"][key] == row[column], column
        assert row["eval_attributes"][key] == row[column], column
        if redaction:
            assert EMAIL not in json.dumps(row[column]), column
        else:
            assert row[column] == sent, column


# A card number that passes the checksum, written in hex digits only, so it can
# be a span id as OTel writes one (16 hex digits).
CARD_DIGITS = "4111111111111111"


def _find_card_too(*, text, **_kwargs):
    """``_find``, and ``CARD_DIGITS`` as a card number wherever it occurs."""
    cards = [
        SimpleNamespace(
            entity_type="CREDIT_CARD", start=hit.start(), end=hit.end(), score=1
        )
        for hit in re.finditer(CARD_DIGITS, text)
    ]
    return _find(text=text) + cards


@pytest.mark.parametrize(
    "span_id,parent_id,kept",
    [
        (CARD_DIGITS, "00f067aa0ba902b7", True),
        (CARD_DIGITS * 2, "00f067aa0ba902b7", True),
        (f"span-{EMAIL}", f"parent-{EMAIL}", False),
    ],
    ids=["16-hex-digits", "32-hex-digits", "not-hex"],
)
def test_the_single_span_and_batch_paths_store_the_same_ids(
    organization, workspace, span_id, parent_id, kept
):
    """An id written as OTel writes one is stored as sent on both paths, even
    where the analyser reads a card number in its digits; any other id gets the
    project's keyed token on both. The trace id is stored as sent on both."""
    pii_scrubber._analyzer.analyze.side_effect = _find_card_too
    project = _project(organization, workspace, redaction=True)
    span = _batch_span(project)
    span.update({"span_id": span_id, "parent_id": parent_id})
    single = copy.deepcopy(span)

    (parsed,) = _converted([span], organization, workspace)
    stored = create_single_otel_span(
        single, str(organization.id), None, str(workspace.id)
    )
    stored.refresh_from_db()

    batch = parsed["observation_span"]
    assert stored.id == batch["id"]
    assert stored.parent_span_id == batch["parent_span_id"]
    if kept:
        assert (batch["id"], batch["parent_span_id"]) == (span_id, parent_id)
    else:
        assert batch["id"] == f"span-{_id_token(project, EMAIL)}"
        assert batch["parent_span_id"] == f"parent-{_id_token(project, EMAIL)}"
    assert batch["trace_id"] == span["trace_id"]
    assert stored.trace_id == uuid.UUID(span["trace_id"])


def test_the_batch_scans_identical_text_of_a_project_once(organization, workspace):
    """The whole-value scrubs after the attribute scrub (the name, and the
    columns conversion fills) take the batch's results by project, so identical
    text in several spans is scanned once."""
    project = _project(organization, workspace, redaction=True)
    spans = [
        _batch_span(project, **{"llm.model_name": f"model for {EMAIL}"})
        for _ in range(3)
    ]
    for span in spans:
        span["name"] = f"call for {EMAIL}"

    parsed = _converted(spans, organization, workspace)

    scanned = pii_scrubber.scrub_pii_in_string.call_args_list
    scans = Counter(call.args[0] for call in scanned)
    assert scans[f"call for {EMAIL}"] == 1
    assert scans[f"model for {TOKEN}"] == 1
    assert all(count == 1 for count in scans.values()), scans
    for result in parsed:
        assert result["observation_span"]["name"] == f"call for {TOKEN}"
        assert result["observation_span"]["model"] == f"model for {TOKEN}"
