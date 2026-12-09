"""A lost auto-annotation worker can replay a published row safely."""

import asyncio
from collections import Counter
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from temporalio.testing import ActivityEnvironment

from accounts.models.organization import Organization
from model_hub.models.choices import AnnotationTypeChoices, StatusType
from model_hub.models.develop_annotations import Annotations, AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.tests.test_auto_annotate_tenant_scope import _output_column
from model_hub.utils import auto_annotate
from tfc.temporal.drop_in.decorator import get_temporal_activities

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.requires_ee]


class WorkerLost(BaseException):
    """Simulate worker loss rather than an error the row loop can handle."""


def test_activity_retries_after_publishing_a_row_before_final_status(monkeypatch):
    from ee.usage.schemas.event_types import BillingEventType

    org = Organization.objects.create(name="Annotation retry organization")
    dataset = Dataset.objects.create(
        name="Annotation retry dataset", organization=org
    )
    rows = [Row.objects.create(dataset=dataset, order=i) for i in range(2)]
    labels = [
        AnnotationsLabels.objects.create(
            name=name,
            organization=org,
            type=AnnotationTypeChoices.CATEGORICAL.value,
            settings={
                "rule_prompt": "Choose a category",
                "options": [{"label": "Yes"}, {"label": "No"}],
                "multi_choice": False,
                "auto_annotate": True,
                "strategy": None,
                "inputs": [],
            },
        )
        for name in ("First label", "Other label")
    ]
    annotation, other_annotation = [
        Annotations.objects.create(name=name, organization=org, dataset=dataset)
        for name in ("First annotation", "Other annotation")
    ]
    label, other_label = labels
    annotation.labels.add(*labels)
    other_annotation.labels.add(label)
    column = _output_column(dataset, f"{annotation.id}-sourceid-{label.id}")
    _output_column(dataset, f"{annotation.id}-sourceid-{other_label.id}")
    _output_column(dataset, f"{other_annotation.id}-sourceid-{label.id}")

    monkeypatch.setattr(
        auto_annotate,
        "DeterministicAgent",
        lambda: SimpleNamespace(
            llm=None,
            evaluate=lambda _: {"choices": "Yes", "explanation": "Synthetic response"},
        ),
    )
    activity_wrapper = next(
        fn
        for fn in get_temporal_activities(queue="tasks_l")
        if fn.__temporal_activity_definition.name == "generate_annotations_task"
    )
    sent = []
    accepted = {}

    def run(annotation, label, run_id, *, attempt=1, lose_worker=False):
        def publish(event):
            sent.append(event)
            key = (
                event.properties["row_id"],
                event.properties["annotation_id"],
                str(label.id),
            )
            accepted.setdefault(event.event_id or str(uuid4()), key)
            if lose_worker:
                raise WorkerLost("worker lost after publishing a row")

        env = ActivityEnvironment()
        env.info = replace(
            env.info,
            workflow_id="annotation-retry",
            workflow_run_id=run_id,
            attempt=attempt,
        )
        input_data = {"args": [str(label.id), str(annotation.id), str(org.id)]}
        with monkeypatch.context() as boundary:
            boundary.setattr("ee.usage.services.emitter.emit", publish)
            return asyncio.run(env.run(activity_wrapper, input_data))

    def expected(annotation, label):
        return Counter((str(row.id), str(annotation.id), str(label.id)) for row in rows)

    run_id = str(uuid4())
    with pytest.raises(WorkerLost, match="worker lost after publishing a row"):
        run(annotation, label, run_id, lose_worker=True)
    assert len(sent) == len(accepted) == 1
    column.refresh_from_db()
    assert column.status == StatusType.RUNNING.value

    assert run(annotation, label, run_id, attempt=2)["status"] == "completed"
    column.refresh_from_db()
    assert column.status == StatusType.COMPLETED.value
    assert len(sent) == 3
    assert Counter(accepted.values()) == expected(annotation, label)

    for distinct_annotation, distinct_label in (
        (annotation, other_label),
        (other_annotation, label),
    ):
        assert run(distinct_annotation, distinct_label, run_id)["status"] == "completed"
    assert Counter(accepted.values()) == (
        expected(annotation, label)
        + expected(annotation, other_label)
        + expected(other_annotation, label)
    )

    for next_run_id in (str(uuid4()), None):
        previous_ids = set(accepted)
        start = len(sent)
        assert run(annotation, label, next_run_id)["status"] == "completed"
        new_ids = accepted.keys() - previous_ids
        assert Counter(accepted[event_id] for event_id in new_ids) == expected(
            annotation, label
        )
        assert len(sent[start:]) == len(rows)
        assert all(
            ("event_id" in event.model_fields_set) == (next_run_id is not None)
            for event in sent[start:]
        )

    assert all(event.event_type == BillingEventType.AUTO_ANNOTATION for event in sent)
