"""Call and run link ids in span and trace metadata survive PII redaction."""

import json
import re
import uuid
from types import SimpleNamespace
from unittest import mock

import pytest
from django.test import override_settings

from model_hub.tests.test_eval_playground_call_recording_gate import RECORDING_URL
from tracer.models.project import AIModel, Project
from tracer.services import simulation_recordings
from tracer.services.simulation_recordings import PageRecordingGate, span_call_links
from tracer.tests.id_tokens import TEST_ID_TOKEN_SECRET
from tracer.tests.test_simulation_call_recordings import linked_call
from tracer.utils import (
    create_otel_span,
    langfuse_upsert,
    observability_provider,
    pii_scrubber,
)
from tracer.utils.pii_scrubber import (
    scrub_pii_in_metadata,
    scrub_pii_in_span_batch,
    scrub_pii_in_value,
    scrub_span_attributes,
)

EMAIL = "synthetic.person@example.test"
EMAIL_TOKEN = "<EMAIL_ADDRESS>"
PHONE_TOKEN = "<PHONE_NUMBER>"
# A UUID whose final 12 characters are a digit run an analyzer can flag as a phone.
PII_LIKE_UUID = "01941555-5013-4000-8000-141555501340"
PII_LIKE_TAIL = "141555501340"


@pytest.fixture(autouse=True)
def _reset_engines():
    """Reset module-level singletons between tests."""
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False
    with override_settings(ID_TOKEN_SECRET=TEST_ID_TOKEN_SECRET):
        yield
    pii_scrubber._analyzer = None
    pii_scrubber._anonymizer = None
    pii_scrubber._INIT_FAILED = False


def _install_fake_engines(monkeypatch, flagged_tokens: dict[str, str]) -> None:
    """Install stand-in Presidio engines recognizing *flagged_tokens*."""

    def find(*, text, **_kwargs):
        return [
            SimpleNamespace(entity_type=entity, start=m.start(), end=m.end(), score=1.0)
            for needle, entity in flagged_tokens.items()
            for m in re.finditer(re.escape(needle), text)
        ]

    def anonymize(*, text, **_kwargs):
        for needle, entity in flagged_tokens.items():
            text = text.replace(needle, f"<{entity}>")
        return SimpleNamespace(text=text)

    analyzer = mock.Mock()
    analyzer.analyze = mock.Mock(side_effect=find)
    anonymizer = mock.Mock()
    anonymizer.anonymize = mock.Mock(side_effect=anonymize)
    monkeypatch.setattr(pii_scrubber, "_analyzer", analyzer)
    monkeypatch.setattr(pii_scrubber, "_anonymizer", anonymizer)
    monkeypatch.setattr(pii_scrubber, "_get_operator_config", lambda: {})
    monkeypatch.setattr(pii_scrubber, "_INIT_FAILED", False)


def _redacting_project(organization, workspace) -> Project:
    return Project.objects.create(
        name=f"pii-call-link-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={"pii_redaction_enabled": True},
    )


def test_exempt_link_keys_match_simulation_recordings_contract():
    nested_prefix = ".".join(simulation_recordings._NESTED_LINK_PARENT) + "."
    mark_prefix = ".".join(simulation_recordings._MARK_PARENT) + "."
    nested_links = {
        nested_prefix + key for key in simulation_recordings._NESTED_LINK_KEYS
    }
    run_refs = {
        mark_prefix + field for field in simulation_recordings._RUN_REFERENCE_FIELDS
    }
    expected_flat = (
        set(simulation_recordings.SIMULATOR_CALL_EXECUTION_KEYS)
        | nested_links
        | run_refs
    )
    assert pii_scrubber._METADATA_LINK_ID_KEYS == expected_flat
    assert pii_scrubber._METADATA_NESTED_LINK_ID_KEYS == {
        "simulator": frozenset(simulation_recordings._NESTED_LINK_KEYS),
        "simulation": frozenset(simulation_recordings._RUN_REFERENCE_FIELDS),
    }


@pytest.mark.parametrize(
    "link_key",
    [
        "fi.simulator.call_execution_id",
        "fi.simulator.callExecutionId",
        "call_execution_id",
        "callExecutionId",
        "fi.simulation.run_id",
        "fi.simulation.run_test_id",
    ],
)
@pytest.mark.parametrize(
    "uuid_spelling",
    [
        PII_LIKE_UUID,
        PII_LIKE_UUID.replace("-", ""),
        "{" + PII_LIKE_UUID.upper() + "}",
        f"  {PII_LIKE_UUID}  ",
    ],
)
def test_scrub_pii_in_metadata_preserves_flat_link_ids_and_scrubs_siblings(
    monkeypatch, link_key, uuid_spelling
):
    _install_fake_engines(
        monkeypatch, {EMAIL: "EMAIL_ADDRESS", PII_LIKE_TAIL: "PHONE_NUMBER"}
    )
    # Control: plain scrub_pii_in_value alters the PII-like UUID tail.
    assert PHONE_TOKEN in scrub_pii_in_value(uuid_spelling, strict=True)

    raw = {link_key: uuid_spelling, "contact": f"Write {EMAIL}"}
    scrubbed_dict = scrub_pii_in_metadata(raw, strict=True)
    assert scrubbed_dict == {link_key: uuid_spelling, "contact": f"Write {EMAIL_TOKEN}"}

    scrubbed_json = scrub_pii_in_metadata(json.dumps(raw), strict=True)
    assert json.loads(scrubbed_json) == {
        link_key: uuid_spelling,
        "contact": f"Write {EMAIL_TOKEN}",
    }

    scrubbed_double = scrub_pii_in_metadata(json.dumps(json.dumps(raw)), strict=True)
    assert json.loads(json.loads(scrubbed_double)) == {
        link_key: uuid_spelling,
        "contact": f"Write {EMAIL_TOKEN}",
    }


def test_scrub_pii_in_metadata_preserves_nested_fi_links_and_scrubs_siblings(
    monkeypatch,
):
    _install_fake_engines(
        monkeypatch, {EMAIL: "EMAIL_ADDRESS", PII_LIKE_TAIL: "PHONE_NUMBER"}
    )
    raw = {
        "fi": {
            "simulator": {
                "call_execution_id": PII_LIKE_UUID,
                "callExecutionId": PII_LIKE_UUID,
                "note": EMAIL,
            },
            "simulation": {
                "origin": "simulation",
                "run_id": PII_LIKE_UUID,
                "run_test_id": PII_LIKE_UUID,
                "owner": EMAIL,
            },
            "extra": EMAIL,
        },
        "contact": EMAIL,
    }

    scrubbed = scrub_pii_in_metadata(raw, strict=True)
    assert scrubbed == {
        "fi": {
            "simulator": {
                "call_execution_id": PII_LIKE_UUID,
                "callExecutionId": PII_LIKE_UUID,
                "note": EMAIL_TOKEN,
            },
            "simulation": {
                "origin": "simulation",
                "run_id": PII_LIKE_UUID,
                "run_test_id": PII_LIKE_UUID,
                "owner": EMAIL_TOKEN,
            },
            "extra": EMAIL_TOKEN,
        },
        "contact": EMAIL_TOKEN,
    }


def test_scrub_pii_in_metadata_scrubs_non_uuid_values_and_repeated_json_keys(
    monkeypatch,
):
    _install_fake_engines(
        monkeypatch, {EMAIL: "EMAIL_ADDRESS", PII_LIKE_TAIL: "PHONE_NUMBER"}
    )
    smuggled = {
        "call_execution_id": EMAIL,
        "callExecutionId": {"note": EMAIL},
        "fi": {"simulator": {"call_execution_id": f"call {EMAIL}"}},
    }
    assert scrub_pii_in_metadata(smuggled, strict=True) == {
        "call_execution_id": EMAIL_TOKEN,
        "callExecutionId": {"note": EMAIL_TOKEN},
        "fi": {"simulator": {"call_execution_id": f"call {EMAIL_TOKEN}"}},
    }

    # Repeated JSON key smuggling must drop the shadowed PII value.
    repeated = (
        f'{{"call_execution_id": "{EMAIL}", "call_execution_id": "{PII_LIKE_UUID}"}}'
    )
    scrubbed_repeated = scrub_pii_in_metadata(repeated, strict=True)
    assert EMAIL not in scrubbed_repeated
    assert json.loads(scrubbed_repeated) == {"call_execution_id": PII_LIKE_UUID}

    scrubbed_double = scrub_pii_in_metadata(json.dumps(repeated), strict=True)
    assert EMAIL not in scrubbed_double
    assert json.loads(json.loads(scrubbed_double)) == {
        "call_execution_id": PII_LIKE_UUID
    }


def test_span_attributes_and_adapter_metadata_preserve_link_id(monkeypatch):
    _install_fake_engines(
        monkeypatch, {EMAIL: "EMAIL_ADDRESS", PII_LIKE_TAIL: "PHONE_NUMBER"}
    )
    attrs = {
        "metadata": json.dumps({"call_execution_id": PII_LIKE_UUID, "note": EMAIL}),
        "user.metadata": {"call_execution_id": PII_LIKE_UUID, "note": EMAIL},
        "input.value": {"call_execution_id": PII_LIKE_UUID, "note": EMAIL},
    }
    scrubbed_attrs = scrub_span_attributes(attrs, strict=True)
    assert json.loads(scrubbed_attrs["metadata"]) == {
        "call_execution_id": PII_LIKE_UUID,
        "note": EMAIL_TOKEN,
    }
    assert scrubbed_attrs["user.metadata"] == {
        "call_execution_id": PII_LIKE_UUID,
        "note": EMAIL_TOKEN,
    }
    # Non-metadata content keys are still scrubbed whole.
    assert PHONE_TOKEN in scrubbed_attrs["input.value"]["call_execution_id"]

    adapter_attrs = {
        "langfuse.observation.metadata": json.dumps(
            {"call_execution_id": PII_LIKE_UUID, "contact": EMAIL}
        ),
        "langfuse.observation.metadata.call_execution_id": PII_LIKE_UUID,
        "langfuse.observation.metadata.fi.simulator.call_execution_id": PII_LIKE_UUID,
        "langfuse.observation.metadata.contact": EMAIL,
        "traceloop.association.properties.call_execution_id": PII_LIKE_UUID,
        "traceloop.association.properties.callExecutionId": EMAIL,
    }
    scrubbed_adapter = create_otel_span._scrub_adapter_keys(adapter_attrs)
    assert json.loads(scrubbed_adapter["langfuse.observation.metadata"]) == {
        "call_execution_id": PII_LIKE_UUID,
        "contact": EMAIL_TOKEN,
    }
    assert (
        scrubbed_adapter["langfuse.observation.metadata.call_execution_id"]
        == PII_LIKE_UUID
    )
    assert (
        scrubbed_adapter["langfuse.observation.metadata.fi.simulator.call_execution_id"]
        == PII_LIKE_UUID
    )
    assert scrubbed_adapter["langfuse.observation.metadata.contact"] == EMAIL_TOKEN
    assert (
        scrubbed_adapter["traceloop.association.properties.call_execution_id"]
        == PII_LIKE_UUID
    )
    assert (
        scrubbed_adapter["traceloop.association.properties.callExecutionId"]
        == EMAIL_TOKEN
    )

    pulled_metadata = {"call_execution_id": PII_LIKE_UUID, "note": EMAIL}
    pulled = {"span_attributes": {"metadata": pulled_metadata}}
    observability_provider._scrub_pulled_call(pulled, "retell")
    assert pulled["span_attributes"]["metadata"] == {
        "call_execution_id": PII_LIKE_UUID,
        "note": EMAIL_TOKEN,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "metadata_builder",
    [
        lambda call_id: {"call_execution_id": call_id, "contact": EMAIL},
        lambda call_id: {
            "fi": {"simulator": {"call_execution_id": call_id, "contact": EMAIL}}
        },
    ],
    ids=["flat", "nested"],
)
def test_redacted_span_metadata_link_still_gates_call_recordings(
    monkeypatch, organization, workspace, metadata_builder
):
    call = linked_call(organization, workspace, "traces")
    call_id = str(call.id)
    call_tail = call_id.rsplit("-", 1)[1]
    _install_fake_engines(
        monkeypatch, {EMAIL: "EMAIL_ADDRESS", call_tail: "PHONE_NUMBER"}
    )
    project = _redacting_project(organization, workspace)

    row = {
        "id": f"span-{uuid.uuid4().hex[:12]}",
        "project": project,
        "span_attributes": {"recording_url": RECORDING_URL},
        "metadata": metadata_builder(call_id),
    }
    create_otel_span.scrub_pii_in_span_rows([row])

    assert EMAIL not in json.dumps(row["metadata"])
    links, _ = span_call_links(row["span_attributes"], metadata=row["metadata"])
    assert links == frozenset({call_id})

    gate = PageRecordingGate(
        organization, [row["span_attributes"]], span_metadata=[row["metadata"]]
    )
    assert gate.withholds(row["span_attributes"], metadata=row["metadata"]) is True
    served = gate.attributes(row["span_attributes"], metadata=row["metadata"])
    assert RECORDING_URL not in json.dumps(served)


@pytest.mark.django_db
def test_redacted_otlp_metadata_attribute_and_span_field_still_gate_recordings(
    monkeypatch, organization, workspace
):
    call = linked_call(organization, workspace, "traces")
    call_id = str(call.id)
    call_tail = call_id.rsplit("-", 1)[1]
    _install_fake_engines(
        monkeypatch, {EMAIL: "EMAIL_ADDRESS", call_tail: "PHONE_NUMBER"}
    )
    project = _redacting_project(organization, workspace)

    otel_span = {
        "project_name": project.name,
        "name": f"call for {EMAIL}",
        "metadata": {"callExecutionId": call_id, "owner": EMAIL},
        "attributes": {
            "recording_url": RECORDING_URL,
            "metadata": json.dumps({"call_execution_id": call_id, "owner": EMAIL}),
        },
    }
    pii_settings = {project.name: True}
    scrub_pii_in_span_batch([otel_span], pii_settings)
    create_otel_span.scrub_otel_span_fields([otel_span], pii_settings)

    assert otel_span["metadata"] == {"callExecutionId": call_id, "owner": EMAIL_TOKEN}
    assert json.loads(otel_span["attributes"]["metadata"]) == {
        "call_execution_id": call_id,
        "owner": EMAIL_TOKEN,
    }

    # Gate using the metadata attribute alone (no separate span metadata column).
    gate = PageRecordingGate(organization, [otel_span["attributes"]])
    assert gate.withholds(otel_span["attributes"]) is True
    served = gate.attributes(otel_span["attributes"])
    assert RECORDING_URL not in json.dumps(served)


@pytest.mark.django_db
def test_redacted_trace_row_and_langfuse_metadata_links_still_gate_recordings(
    monkeypatch, organization, workspace
):
    call = linked_call(organization, workspace, "traces")
    call_id = str(call.id)
    call_tail = call_id.rsplit("-", 1)[1]
    _install_fake_engines(
        monkeypatch, {EMAIL: "EMAIL_ADDRESS", call_tail: "PHONE_NUMBER"}
    )
    project = _redacting_project(organization, workspace)

    trace_row = {
        "project": project,
        "name": f"trace for {EMAIL}",
        "metadata": {"call_execution_id": call_id, "contact": EMAIL},
    }
    create_otel_span.scrub_pii_in_trace_rows([trace_row])
    assert trace_row["metadata"] == {
        "call_execution_id": call_id,
        "contact": EMAIL_TOKEN,
    }

    attrs = {"recording_url": RECORDING_URL}
    trace_gate = PageRecordingGate(
        organization, [attrs], span_metadata=[trace_row["metadata"]]
    )
    assert trace_gate.withholds(attrs, metadata=trace_row["metadata"]) is True
    assert RECORDING_URL not in json.dumps(
        trace_gate.attributes(attrs, metadata=trace_row["metadata"])
    )

    langfuse_trace = {
        "id": f"lf-trace-{uuid.uuid4().hex[:8]}",
        "metadata": {"call_execution_id": call_id, "contact": EMAIL},
        "observations": [
            {
                "id": f"lf-obs-{uuid.uuid4().hex[:8]}",
                "metadata": {
                    "fi": {"simulator": {"call_execution_id": call_id, "note": EMAIL}}
                },
            }
        ],
    }
    (redacted_trace,) = langfuse_upsert.redact_langfuse_traces(
        [langfuse_trace], project.pk, redact=True
    )
    assert redacted_trace["metadata"] == {
        "call_execution_id": call_id,
        "contact": EMAIL_TOKEN,
    }
    obs_metadata = redacted_trace["observations"][0]["metadata"]
    assert obs_metadata == {
        "fi": {"simulator": {"call_execution_id": call_id, "note": EMAIL_TOKEN}}
    }
    obs_gate = PageRecordingGate(organization, [attrs], span_metadata=[obs_metadata])
    assert obs_gate.withholds(attrs, metadata=obs_metadata) is True
