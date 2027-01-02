"""Annotation tools tell an agent when a call did nothing, and what to send."""

from uuid import uuid4

import pytest

from mcp_server.api_executor import (
    APIExecutionError,
    DjangoAPIExecutor,
    MCPRequestContext,
)
from mcp_server.generated_registry import registry
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueLabel,
    QueueItem,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.tests.test_annotation_workflow_api import (  # noqa: F401
    dataset_rows,
    items_url,
    submit_annotations_url,
)

pytestmark = pytest.mark.django_db

LABELS = {
    "star": (
        {"no_of_stars": 5},
        {"rating": 4},
        '{"rating": <whole number from 1 to 5>}',
    ),
    "numeric": (
        {"min": 0, "max": 1, "step_size": 0.1, "display_type": "slider"},
        {"value": 0.8},
        '{"value": <number from 0 to 1 in steps of 0.1>}',
    ),
    "categorical": (
        {
            "options": [{"label": "Correct"}, {"label": "Wrong"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
        {"selected": ["Correct"]},
        '{"selected": [<one of: Correct, Wrong>]}',
    ),
    "text": (
        {"min_length": 1, "max_length": 100, "placeholder": ""},
        {"text": "Quoted the old policy"},
        '{"text": "<your text>"}',
    ),
    "thumbs_up_down": ({}, {"value": "down"}, '{"value": "up"} or {"value": "down"}'),
}


@pytest.fixture
def item(organization, workspace, user, dataset_rows):  # noqa: F811
    queue = AnnotationQueue.objects.create(
        name="Refund QA",
        organization=organization,
        workspace=workspace,
        created_by=user,
        status="active",
    )
    for kind, (settings, _, _) in LABELS.items():
        label = AnnotationsLabels.objects.create(
            name=f"{kind} label",
            type=kind,
            settings=settings,
            organization=organization,
            workspace=workspace,
        )
        AnnotationQueueLabel.objects.create(queue=queue, label=label)
    return QueueItem.objects.create(
        queue=queue,
        organization=organization,
        workspace=workspace,
        source_type="dataset_row",
        dataset_row=dataset_rows[1][0],
    )


@pytest.fixture
def submit(item, organization, workspace, user):
    def call(*annotations, **extra):
        return DjangoAPIExecutor().execute_sync(
            registry.get("submit_annotation"),
            {
                "queue_id": str(item.queue_id),
                "id": str(item.id),
                "annotations": [
                    {"label_id": str(label_id), "value": value}
                    for label_id, value in annotations
                ],
                **extra,
            },
            MCPRequestContext(user, organization, workspace),
        )

    return call


def _label(item, kind):
    return item.queue.queue_labels.get(label__type=kind)


@pytest.mark.parametrize("kind", LABELS)
def test_the_value_format_named_in_the_guide_is_saved(item, submit, kind):
    row, value = _label(item, kind), LABELS[kind][1]

    assert submit((row.label_id, value))["submitted"] == 1

    score = Score.objects.get(queue_item=item)
    assert score.value == value
    # What the tool's description says: an agent's answer is the person's answer.
    assert score.score_source == "human"


def test_an_unknown_label_is_an_error_that_names_the_right_ones(item, submit):
    star = _label(item, "star")
    # The row's own id is next to label_id in the detail answer: an easy mix-up.
    with pytest.raises(APIExecutionError) as refused:
        submit((star.id, {"rating": 4}), (uuid4(), {"rating": 4}))

    assert refused.value.status_code == 400
    message = str(refused.value)
    assert message.startswith("Nothing was saved.")
    assert str(star.id) in message
    assert f"star label (star): label_id {star.label_id}" in message
    for _, _, expected in LABELS.values():
        assert expected in message
    assert not Score.objects.filter(queue_item=item).exists()


def test_one_unknown_label_saves_none_of_the_others(item, submit):
    with pytest.raises(APIExecutionError, match="Nothing was saved"):
        submit((_label(item, "star").label_id, {"rating": 4}), (uuid4(), {"rating": 4}))
    assert not Score.objects.filter(queue_item=item).exists()


@pytest.mark.parametrize("kind", LABELS)
def test_a_value_under_the_wrong_key_names_the_expected_one(item, submit, kind):
    with pytest.raises(APIExecutionError) as refused:
        submit((_label(item, kind).label_id, {"score": 4}))
    assert LABELS[kind][2] in str(refused.value)


def test_an_empty_value_is_an_error_unless_a_note_is_sent(item, submit):
    star = _label(item, "star").label_id
    thumbs = _label(item, "thumbs_up_down").label_id
    with pytest.raises(APIExecutionError, match="the value for star label is empty"):
        submit((thumbs, {"value": "up"}), (star, {"rating": None}))
    assert not Score.objects.filter(queue_item=item).exists()

    assert submit((star, {"rating": None}), item_notes="Unclear")["submitted"] == 0


def test_the_web_app_still_gets_its_count(item, auth_client):
    response = auth_client.post(
        submit_annotations_url(item.queue_id, item.id),
        {"annotations": [{"label_id": str(uuid4()), "value": {"rating": 4}}]},
        format="json",
    )
    assert response.status_code == 200
    assert response.json()["result"]["submitted"] == 0


@pytest.mark.parametrize(
    "name, wrong, right",
    [("status", "open", "pending"), ("source_type", "row", "dataset_row")],
)
def test_an_unknown_item_filter_is_an_error_not_an_empty_queue(
    item, organization, workspace, user, auth_client, name, wrong, right
):
    def listed(value):
        return DjangoAPIExecutor().execute_sync(
            registry.get("list_annotation_queue_items"),
            {"queue_id": str(item.queue_id), name: value},
            MCPRequestContext(user, organization, workspace),
        )

    assert listed(right)["count"] == 1
    with pytest.raises(APIExecutionError, match=f"Unknown {name}: {wrong}.*{right}"):
        listed(f"{right},{wrong}")

    web = auth_client.get(items_url(item.queue_id), {name: wrong})
    assert web.status_code == 200 and web.json()["count"] == 0


@pytest.mark.parametrize(
    "status",
    "pending in_progress completed skipped in_review resubmitted needs_changes".split(),
)
def test_every_item_status_the_guide_names_is_accepted(
    item, organization, workspace, user, status
):
    answer = DjangoAPIExecutor().execute_sync(
        registry.get("list_annotation_queue_items"),
        {"queue_id": str(item.queue_id), "status": status},
        MCPRequestContext(user, organization, workspace),
    )
    assert answer["count"] == (1 if status == "pending" else 0)


def test_a_label_sent_again_without_notes_loses_its_note(item, submit):
    """What the guide of submit_annotation says about notes."""
    row = _label(item, "star")
    AnnotationsLabels.objects.filter(id=row.label_id).update(allow_notes=True)
    entry = {"label_id": str(row.label_id), "value": {"rating": 4}}

    submit(annotations=[{**entry, "notes": "Quoted the old policy"}])
    assert Score.objects.get(queue_item=item).notes == "Quoted the old policy"

    submit(annotations=[entry])
    assert Score.objects.get(queue_item=item).notes == ""


def test_a_choice_is_saved_as_a_list(item, submit, auth_client):
    label_id = _label(item, "categorical").label_id
    sent = {"selected": "Correct"}

    submit((label_id, sent))
    assert Score.objects.get(label_id=label_id).value == {"selected": ["Correct"]}

    # What a REST caller sends is stored as sent.
    response = auth_client.post(
        submit_annotations_url(item.queue_id, item.id),
        {"annotations": [{"label_id": str(label_id), "value": sent}]},
        format="json",
    )
    assert response.status_code == 200, response.data
    assert Score.objects.get(label_id=label_id).value == sent
