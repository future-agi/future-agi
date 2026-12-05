"""A span that names a prompt by label resolves it only through live labels.

Deleting a label is a soft delete and leaves its version links in place. The bulk
ingestion path (``_fetch_prompt_versions`` + ``_link_prompt_version``) and the
single-span path (``create_single_otel_span``) must match the label name and its
live status on the same label row, so a deleted label resolves to nothing and a
label deleted and recreated under the same name resolves through the new one.
All data here is synthetic.
"""

import inspect
import json
import uuid
from unittest.mock import Mock

import pytest

from model_hub.models.prompt_label import LabelTypeChoices, PromptLabel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tracer.models.observation_span import ObservationSpan
from tracer.utils import create_otel_span, trace_ingestion
from tracer.utils.trace_ingestion import _fetch_prompt_versions, _link_prompt_version

pytestmark = pytest.mark.django_db

TEMPLATE_NAME = "Label ingestion template"
LABEL_NAME = "canary"


@pytest.fixture
def template_with_versions(observe_project):
    template = PromptTemplate.no_workspace_objects.create(
        name=TEMPLATE_NAME,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
    )
    first = PromptVersion.no_workspace_objects.create(
        original_template=template, template_version="v1"
    )
    # v2 is created later, so it is the newest version of the template.
    second = PromptVersion.no_workspace_objects.create(
        original_template=template, template_version="v2"
    )
    return template, first, second


def _label(project, version=None, name=LABEL_NAME):
    label = PromptLabel.no_workspace_objects.create(
        name=name,
        type=LabelTypeChoices.CUSTOM.value,
        organization=project.organization,
        workspace=project.workspace,
    )
    if version is not None:
        version.labels.add(label)
    return label


def _prompt_details(label_name=LABEL_NAME):
    return {
        "prompt_template_name": TEMPLATE_NAME,
        "prompt_template_version": None,
        "prompt_template_label": label_name,
    }


def _resolve_bulk(project):
    """(prompt_version_id, prompt_label_id) the bulk path links, or (None, None)."""
    parsed = {
        "prompt_details": _prompt_details(),
        "observation_span": {"observation_type": "llm"},
    }
    organization_id = str(project.organization_id)
    cache = _fetch_prompt_versions([parsed], organization_id)
    span_data = {}
    _link_prompt_version(span_data, parsed, cache, organization_id)
    return span_data.get("prompt_version_id"), span_data.get("prompt_label_id")


def _resolve_single(project, user, monkeypatch):
    """(prompt_version_id, prompt_label_id) the single-span path stores."""
    real_convert = create_otel_span.convert_otel_span_to_observation_span

    def convert(*args, **kwargs):
        parsed = real_convert(*args, **kwargs)
        # Name the prompt by label and make the span an LLM span.
        parsed["prompt_details"] = _prompt_details()
        parsed["observation_span"]["observation_type"] = "llm"
        return parsed

    monkeypatch.setattr(
        create_otel_span, "convert_otel_span_to_observation_span", convert
    )
    payload = {
        "trace_id": str(uuid.uuid4()),
        "span_id": uuid.uuid4().hex,
        "parent_id": None,
        "name": "synthetic-llm",
        "start_time": 1_700_000_000_000_000_000,
        "end_time": 1_700_000_001_000_000_000,
        "attributes": {"fi.span.kind": "LLM"},
        "events": [],
        "status": "OK",
        "project_name": project.name,
        "project_type": "observe",
    }
    span = create_otel_span.create_single_otel_span(
        payload,
        str(project.organization_id),
        str(user.id),
        str(project.workspace_id),
        pii_scrubbed=True,
    )
    return (
        str(span.prompt_version_id) if span.prompt_version_id else None,
        str(span.prompt_label_id) if span.prompt_label_id else None,
    )


@pytest.fixture(params=["bulk", "single"])
def resolve(request, observe_project, user, monkeypatch):
    if request.param == "bulk":
        return lambda: _resolve_bulk(observe_project)
    return lambda: _resolve_single(observe_project, user, monkeypatch)


def test_live_label_resolves_its_version(
    resolve, observe_project, template_with_versions
):
    _, first, _ = template_with_versions
    label = _label(observe_project, first)

    assert resolve() == (str(first.id), str(label.id))


def test_deleted_label_resolves_to_nothing(
    resolve, observe_project, template_with_versions
):
    _, _, second = template_with_versions
    label = _label(observe_project, second)
    label.delete()
    # The soft delete leaves the version link behind.
    assert PromptVersion.labels.through.objects.filter(
        promptlabel_id=label.id, promptversion_id=second.id
    ).exists()

    assert resolve() == (None, None)


def test_recreated_label_resolves_to_the_new_version(
    resolve, observe_project, template_with_versions
):
    _, first, second = template_with_versions
    old_label = _label(observe_project, second)
    old_label.delete()
    new_label = _label(observe_project, first)

    # v2 (newer) still holds the deleted label's link; only the new label counts.
    assert resolve() == (str(first.id), str(new_label.id))


def test_live_label_on_deleted_version_resolves_to_nothing(
    resolve, observe_project, template_with_versions
):
    """Regression guard: deleted versions were already excluded before this fix."""
    _, first, _ = template_with_versions
    _label(observe_project, first)
    first.delete()

    assert resolve() == (None, None)


def test_live_label_on_version_of_deleted_template_resolves_to_nothing(
    resolve, observe_project, template_with_versions
):
    template, first, _ = template_with_versions
    _label(observe_project, first)
    template.delete()

    assert resolve() == (None, None)


def test_recreated_label_wins_over_deleted_one_next_to_another_live_label(
    resolve, observe_project, template_with_versions
):
    """Fails if ``labels__deleted`` is moved to a chained ``filter()`` or dropped.

    The newer v2 holds the deleted ``canary`` and a live ``other``; the older v1
    holds the recreated live ``canary``. With the name and the live status on
    different label rows, v2 would match (its deleted ``canary`` by name, its live
    ``other`` by status) and, being newest, win.
    """
    _, first, second = template_with_versions
    old_label = _label(observe_project, second)
    old_label.delete()
    _label(observe_project, second, name="other")
    new_label = _label(observe_project, first)

    assert resolve() == (str(first.id), str(new_label.id))


def test_batch_with_a_span_naming_a_deleted_label_stores_both_spans(
    monkeypatch, observe_project, user, template_with_versions
):
    """One span names a deleted label, another a live one; neither fails the batch.

    A deleted label used to leave no label to link, and the bulk path then raised
    inside the transaction, which dropped every span of the batch.
    """
    _, first, _ = template_with_versions
    gone = _label(observe_project, first, name="gone")
    gone.delete()
    live = _label(observe_project, first)

    trace_ids = [uuid.uuid4(), uuid.uuid4()]
    spans = [
        {
            "trace_id": trace_id.hex,
            "span_id": uuid.uuid4().hex[:16],
            "name": "synthetic-llm",
            "start_time_unix_nano": 1_750_000_000_000_000_000,
            "end_time_unix_nano": 1_750_000_000_001_000_000,
            "attributes": [
                {"key": "fi.span.kind", "value": {"string_value": "LLM"}},
            ],
        }
        for trace_id in trace_ids
    ]
    resource = {
        "attributes": [
            {"key": "project_name", "value": {"string_value": observe_project.name}},
            {"key": "project_type", "value": {"string_value": "observe"}},
        ]
    }
    payload = json.dumps(
        {"resource_spans": [{"resource": resource, "scope_spans": [{"spans": spans}]}]}
    ).encode()
    monkeypatch.setattr(
        trace_ingestion.payload_storage, "retrieve", lambda key: payload
    )
    monkeypatch.setattr(trace_ingestion, "emit_span_ingestion_usage", Mock())

    real_convert = trace_ingestion.bulk_convert_otel_spans_to_observation_spans

    def convert(*args, **kwargs):
        parsed = real_convert(*args, **kwargs)
        assert len(parsed) == 2
        # Name the prompt by label on each span, in batch order, and make them LLM spans.
        for item, label_name in zip(parsed, ["gone", LABEL_NAME], strict=True):
            item["prompt_details"] = _prompt_details(label_name)
            item["observation_span"]["observation_type"] = "llm"
        return parsed

    monkeypatch.setattr(
        trace_ingestion, "bulk_convert_otel_spans_to_observation_spans", convert
    )

    inspect.unwrap(trace_ingestion.bulk_create_observation_span_task)(
        "label-batch",
        str(observe_project.organization_id),
        str(user.pk),
        str(observe_project.workspace_id),
    )

    stored = ObservationSpan.no_workspace_objects.using("default")
    deleted_span = stored.get(trace_id=trace_ids[0])
    live_span = stored.get(trace_id=trace_ids[1])
    # The span naming the deleted label is stored without a prompt version or label.
    assert deleted_span.prompt_version_id is None
    assert deleted_span.prompt_label_id is None
    # The other span in the same batch is linked through its live label.
    assert str(live_span.prompt_version_id) == str(first.id)
    assert str(live_span.prompt_label_id) == str(live.id)


def test_deleted_label_is_not_matched_through_another_live_label(
    resolve, observe_project, template_with_versions
):
    _, _, second = template_with_versions
    old_label = _label(observe_project, second)
    old_label.delete()
    # An unrelated live label on the same version must not make the deleted one match.
    _label(observe_project, second, name="other")

    assert resolve() == (None, None)
