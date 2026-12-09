"""Categorical annotation usage is keyed to a row in a workflow run."""

from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from temporalio import activity

from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Row
from model_hub.tests import test_auto_annotate_tenant_scope as scope_tests
from model_hub.utils import auto_annotate

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]
tenants = scope_tests.tenants


@pytest.fixture
def row_event_ids(monkeypatch, tenants):
    from ee.usage.schemas.event_types import BillingEventType

    own = tenants[0]
    row_ids = {
        str(own.row.id),
        str(Row.objects.create(dataset=own.dataset, order=1).id),
    }
    agent = SimpleNamespace(
        llm=None,
        evaluate=Mock(return_value={"choices": "Yes", "explanation": "Test response"}),
    )
    embeddings = Mock()
    embeddings.inputs_type_list.return_value = []
    config = Mock()
    config.calculate_ai_credits.return_value = 1
    monkeypatch.setattr(auto_annotate, "DeterministicAgent", lambda: agent)
    monkeypatch.setattr(auto_annotate, "EmbeddingManager", lambda: embeddings)
    monkeypatch.setattr("ee.usage.services.config.BillingConfig.get", lambda: config)
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda *_args: SimpleNamespace(allowed=True),
    )

    def run(annotation, label, *, run_id=None, attempt=1):
        emitted = []
        info = SimpleNamespace(
            workflow_id="annotation-task", workflow_run_id=run_id, attempt=attempt
        )
        with (
            patch.object(activity, "in_activity", return_value=run_id is not None),
            patch.object(activity, "info", return_value=info),
            patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        ):
            auto_annotate.generate_annotations_task._original_func(
                label.id, annotation.id, own.organization.id
            )
        assert len(emitted) == len(row_ids)
        assert all(e.event_type == BillingEventType.AUTO_ANNOTATION for e in emitted)
        ids = {e.properties["row_id"]: e.event_id for e in emitted}
        assert ids.keys() == row_ids
        return ids

    return run


def test_annotation_retry_reuses_each_row_event_id(tenants, row_event_ids):
    own = tenants[0]
    annotation, _ = scope_tests._annotation(own)
    other_annotation, _ = scope_tests._annotation(own)
    other_label = AnnotationsLabels.objects.create(
        name="Another category",
        organization=own.organization,
        workspace=own.workspace,
        type=own.label.type,
        settings=own.label.settings,
    )
    annotation.labels.add(other_label)
    scope_tests._output_column(
        own.dataset, f"{annotation.id}-sourceid-{other_label.id}"
    )
    run_id = str(uuid4())

    first = row_event_ids(annotation, own.label, run_id=run_id)
    retry = row_event_ids(annotation, own.label, run_id=run_id, attempt=2)
    assert retry == first

    new_dispatch = row_event_ids(annotation, own.label, run_id=str(uuid4()))
    other_label_ids = row_event_ids(annotation, other_label, run_id=run_id)
    other_annotation_ids = row_event_ids(other_annotation, own.label, run_id=run_id)
    independent_ids = [
        event_id
        for ids in (first, new_dispatch, other_label_ids, other_annotation_ids)
        for event_id in ids.values()
    ]
    assert all(independent_ids)
    assert len(set(independent_ids)) == len(independent_ids)


def test_annotation_outside_an_activity_emits_fresh_row_event_ids(tenants, row_event_ids):
    own = tenants[0]
    annotation, _ = scope_tests._annotation(own)
    first = row_event_ids(annotation, own.label)
    second = row_event_ids(annotation, own.label)
    assert all(first.values()) and all(second.values())
    assert set(first.values()).isdisjoint(second.values())
