"""Experiment reviews: what a reviewer is shown and how a queue is found again."""

import json
from uuid import uuid4

import pytest
from django.urls import path, resolve
from drf_yasg import openapi
from drf_yasg.generators import OpenAPISchemaGenerator

from conftest import WorkspaceAwareAPIClient
from model_hub.models.annotation_queues import ReviewInvite, ReviewResultItem
from model_hub.models.dataset_share import WorkspaceSharingPolicy
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.tests.test_annotation_queues_api import create_workspace_admin_user
from model_hub.tests.test_w4_results_native_example_view import native_world
from model_hub.utils.annotation_queue_helpers import _annotator_pair_agreement

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

QUEUES = "/model-hub/annotation-queues/"


def _scope(workspace):
    return {"organization": workspace.organization, "workspace": workspace}


def _label(workspace, *, pairwise=False):
    if not pairwise:
        return AnnotationsLabels.no_workspace_objects.create(
            name="Comment", type="text", **_scope(workspace)
        )
    return AnnotationsLabels.no_workspace_objects.create(
        name="Overall preference",
        type="categorical",
        settings={
            "kind": "pairwise",
            "options": [{"label": "A"}, {"label": "Tie"}, {"label": "B"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
        **_scope(workspace),
    )


def _runs(workspace, outputs, *, examples=1, **example):
    """A dataset with ``examples`` rows and one run per output, all completed."""
    dataset = Dataset.no_workspace_objects.create(
        name="Golden set", **_scope(workspace)
    )
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    items = [
        DatasetVersionItem.no_workspace_objects.create(
            dataset_version=version,
            legacy_row=Row.no_workspace_objects.create(dataset=dataset, order=order),
            **example,
        )
        for order in range(examples)
    ]
    runs = []
    for output in outputs:
        run = ExperimentRun.no_workspace_objects.create(
            dataset_version=version, status="completed"
        )
        for item in items:
            ExperimentRunItem.no_workspace_objects.create(
                run=run,
                example_id=item.example_id,
                status="completed",
                output=output,
            )
        runs.append(run)
    return dataset, items, runs


def _start(client, dataset, example_ids, runs, label, **body):
    pair = {"run_b_id": str(runs[1].pk)} if len(runs) > 1 else {}
    response = client.post(
        f"/model-hub/datasets/{dataset.pk}/result-reviews/",
        {
            "mode": "pairwise" if pair else "rubric",
            "run_id": str(runs[0].pk),
            "example_ids": [str(pk) for pk in example_ids],
            "label_ids": [str(label.pk)],
            "name": "Quality review",
            **pair,
            **body,
        },
        format="json",
    )
    assert response.status_code == 201, response.data
    return response.data["result"]


def _opened(client, created):
    (item,) = created["item_ids"]
    response = client.get(
        f"{QUEUES}{created['queue_id']}/items/{item}/annotate-detail/"
    )
    assert response.status_code == 200, response.data
    return response.json()["result"]["item"]


def test_a_reviewer_sees_the_answer_of_a_rubric_review(auth_client, workspace):
    dataset, items, runs = _runs(
        workspace, ["four"], input={"question": "2 + 2"}, expected={"answer": "4"}
    )
    created = _start(
        auth_client, dataset, [items[0].example_id], runs, _label(workspace)
    )

    item = _opened(auth_client, created)

    assert item["source_type"] == "dataset_row"
    assert item["review_content"] == {
        "input": {"question": "2 + 2"},
        "expected": {"answer": "4"},
        "output": "four",
        "mode": "rubric",
        "candidates": [{"slot": 1, "status": "completed", "output": "four"}],
    }


@pytest.mark.parametrize("left", ["A", "B"])
def test_a_reviewer_sees_both_answers_of_a_pairwise_review(
    auth_client, workspace, left
):
    dataset, items, runs = _runs(workspace, ["four", "five"], input={"question": "2+2"})
    created = _start(
        auth_client,
        dataset,
        [items[0].example_id],
        runs,
        _label(workspace, pairwise=True),
    )
    stored = ReviewResultItem.objects.get()
    ReviewResultItem.objects.update(content={**stored.content, "left": left})

    item = _opened(auth_client, created)

    sides = {
        "A": {"side": "A", "status": "completed", "output": "four"},
        "B": {"side": "B", "status": "completed", "output": "five"},
    }
    second = "B" if left == "A" else "A"
    assert item["review_content"] == {
        "input": {"question": "2+2"},
        "expected": None,
        "mode": "pairwise",
        "candidates": [{"slot": 1, **sides[left]}, {"slot": 2, **sides[second]}],
    }
    assert str(runs[0].pk) not in str(item["review_content"])


def test_an_item_of_another_queue_has_no_review_content(auth_client, workspace):
    dataset, items, _ = _runs(workspace, ["four"], input={"question": "2 + 2"})
    queue = auth_client.post(
        QUEUES,
        {"name": "Plain", "label_ids": [str(_label(workspace).pk)]},
        format="json",
    )
    assert queue.status_code == 201, queue.data
    created = queue.json()
    queue_id = (created.get("result") or created)["id"]
    added = auth_client.post(
        f"{QUEUES}{queue_id}/items/add-items/",
        {
            "items": [
                {
                    "source_type": "dataset_row",
                    "source_id": str(items[0].legacy_row_id),
                }
            ]
        },
        format="json",
    )
    assert added.status_code == 200, added.data
    listed = auth_client.get(f"{QUEUES}{queue_id}/items/").json()
    (item,) = (listed.get("result") or listed)["results"]

    opened = _opened(auth_client, {"queue_id": queue_id, "item_ids": [item["id"]]})

    assert opened["review_content"] is None
    assert opened["source_content"]["type"] == "dataset_row"
    assert auth_client.get(QUEUES).json()["results"][0]["review"] is None


def test_an_experiment_run_here_is_shown_by_column_name(
    auth_client, organization, workspace, user, prompt_version
):
    world = native_world(
        organization, workspace, user, prompt_version, pick_expected=True
    )
    example = DatasetVersionItem.no_workspace_objects.get(
        dataset_version_id=world.run.dataset_version_id,
        deleted=False,
        legacy_row__order=0,
    )
    ExperimentRunItem.no_workspace_objects.create(
        run=world.run, example_id=example.example_id, status="completed", output="Lyon"
    )

    created = _start(
        auth_client,
        world.dataset,
        [example.example_id],
        [world.run],
        _label(workspace),
    )

    shown = _opened(auth_client, created)["review_content"]
    assert shown["input"] == {"input": "France"}
    assert shown["expected"] == {"expected_output": "Paris"}
    assert shown["output"] == "Lyon"


@pytest.mark.parametrize("value", ["plain text", ["a", "b"], 4])
def test_an_example_of_one_plain_value_is_kept_as_it_is(auth_client, workspace, value):
    dataset, items, runs = _runs(workspace, ["four"], input=value, expected=value)
    created = _start(
        auth_client, dataset, [items[0].example_id], runs, _label(workspace)
    )
    shown = _opened(auth_client, created)["review_content"]
    assert (shown["input"], shown["expected"]) == (value, value)


def test_the_queue_list_names_the_reviewed_runs_and_rows_are_added_to_it(
    auth_client, workspace
):
    dataset, items, runs = _runs(
        workspace, ["four", "five"], examples=2, input={"question": "2 + 2"}
    )
    first, second = (item.example_id for item in items)
    label = _label(workspace, pairwise=True)
    created = _start(auth_client, dataset, [first], runs, label, blind=False)

    (queue,) = auth_client.get(QUEUES, {"include_counts": True}).json()["results"]

    assert queue["review"] == {
        "kind": "experiment_review",
        "mode": "pairwise",
        "dataset_id": str(dataset.pk),
        "run_id": str(runs[0].pk),
        "run_a": str(runs[0].pk),
        "run_b": str(runs[1].pk),
        "blind": False,
    }
    # The web app tells the two ways to start a review apart by this name.
    assert "metadata" not in queue
    assert (queue["item_count"], queue["completed_count"]) == (1, 0)
    # What "Add to existing" sends: the label ids and the choices of the queue.
    again = _start(
        auth_client,
        dataset,
        [first, second],
        runs,
        label,
        blind=queue["review"]["blind"],
        label_ids=[entry["label_id"] for entry in queue["labels"]],
        name=queue["name"],
        queue_id=queue["id"],
    )
    assert (again["queue_id"], again["added"]) == (created["queue_id"], 1)


def test_the_analytics_mark_the_preference_label(auth_client, workspace):
    """Its A and B are the runs; a label added later can have an A of its own."""
    dataset, items, runs = _runs(workspace, ["four", "five"], input={"question": "2+2"})
    preference = _label(workspace, pairwise=True)
    created = _start(auth_client, dataset, [items[0].example_id], runs, preference)
    grade = AnnotationsLabels.no_workspace_objects.create(
        name="Grade",
        type="categorical",
        settings={
            "options": [{"label": "A"}, {"label": "B"}, {"label": "C"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
        **_scope(workspace),
    )
    queue = f"{QUEUES}{created['queue_id']}/"
    added = auth_client.post(
        f"{queue}add-label/", {"label_id": str(grade.pk)}, format="json"
    )
    assert added.status_code == 200, added.data
    chosen = {"selected": ["A"]}
    answered = auth_client.post(
        f"{queue}items/{created['item_ids'][0]}/annotations/submit/",
        {
            "annotations": [
                {"label_id": str(label.pk), "value": chosen}
                for label in (preference, grade)
            ]
        },
        format="json",
    )
    assert answered.status_code == 200, answered.data

    analytics = auth_client.get(f"{queue}analytics/").json()["result"]

    # Keyed by the answer as JSON, which the page reads back.
    values = {json.dumps(chosen): 1}
    assert analytics["label_distribution"] == {
        str(preference.pk): {
            "name": "Overall preference",
            "type": "categorical",
            "kind": "pairwise",
            "values": values,
        },
        str(grade.pk): {
            "name": "Grade",
            "type": "categorical",
            "kind": None,
            "values": values,
        },
    }


def test_a_review_has_rows_for_its_own_annotators_only(
    auth_client, user, organization, workspace
):
    dataset, items, runs = _runs(workspace, ["four"], input={"question": "2 + 2"})
    created = _start(
        auth_client, dataset, [items[0].example_id], runs, _label(workspace)
    )
    admin = WorkspaceAwareAPIClient()
    admin.force_authenticate(user=create_workspace_admin_user(organization, workspace))
    admin.set_workspace(workspace)

    def seen_by(client):
        (queue,) = client.get(QUEUES, {"include_counts": True}).json()["results"]
        answer = client.get(f"{QUEUES}{created['queue_id']}/items/next-item/")
        assert answer.status_code == 200, answer.data
        return queue, answer.json()["result"]["item"]

    queue, item = seen_by(auth_client)
    assert item["id"] == created["item_ids"][0]
    (annotator,) = queue["annotators"]
    annotator.pop("id")
    assert annotator == {
        "user_id": str(user.pk),
        "name": user.name,
        "email": user.email,
        "role": "manager",
        "roles": ["manager", "reviewer", "annotator"],
    }

    # An admin has every role on the queue, but none of its rows: the web app
    # finds "my review" by the annotators, not by the viewer's roles.
    queue, item = seen_by(admin)
    assert item is None
    assert queue["viewer_roles"] == ["manager", "reviewer", "annotator"]
    assert [entry["user_id"] for entry in queue["annotators"]] == [str(user.pk)]


def test_no_link_for_outside_reviewers_is_made_or_offered(auth_client, workspace):
    WorkspaceSharingPolicy.objects.update_or_create(
        workspace=workspace, defaults={"public_links": True, "max_days": 30}
    )
    dataset, items, runs = _runs(workspace, ["four"], input={"question": "2 + 2"})
    created = _start(
        auth_client, dataset, [items[0].example_id], runs, _label(workspace)
    )
    invites = f"{QUEUES}{created['queue_id']}/invites/"
    body = {
        "emails": ["reviewer@example.com"],
        "sample": {"mode": "all"},
        "expires_in_days": 7,
    }

    refused = auth_client.post(invites, body, format="json")

    assert refused.status_code == 403
    assert (
        refused.json()["result"] == "Links for outside reviewers are not available yet."
    )
    assert not ReviewInvite.objects.exists()
    assert auth_client.get(invites).json()["result"]["can_invite"] is False
    served = auth_client.get(f"/model-hub/datasets/{dataset.pk}/result-reviews/")
    assert served.json()["result"]["outside_reviews"] is False


def test_a_pair_of_annotators_is_named(user):
    entries = [(user.pk, {"selected": ["A"]}), (None, {"selected": ["A"]})]

    (pair,) = _annotator_pair_agreement({("item", "label"): entries})

    named = {
        pair["annotator_1_id"]: pair["annotator_1_name"],
        pair["annotator_2_id"]: pair["annotator_2_name"],
    }
    # A score without a person has no name, and does not fail the read.
    assert named == {str(user.pk): user.name or user.email, "None": None}


def test_the_api_contract_declares_the_reviewed_runs_and_the_pair_names():
    agreement = resolve(f"{QUEUES}{uuid4()}/agreement/").func
    declared = (
        OpenAPISchemaGenerator(
            info=openapi.Info(title="Annotation queues", default_version="v1"),
            patterns=[
                path(QUEUES.lstrip("/"), resolve(QUEUES).func),
                path(f"{QUEUES.lstrip('/')}<uuid:pk>/agreement/", agreement),
            ],
        )
        .get_schema(request=None, public=True)
        .definitions
    )

    queue = declared["AnnotationQueue"]["properties"]
    review = queue["review"]
    assert (review["type"], review["x-nullable"]) == ("object", True)
    assert review["readOnly"] is True
    # The web app would start reviews through the plain queue create with it.
    assert "metadata" not in queue
    pair = declared["QueueAgreementAnnotatorPair"]
    for name in ("annotator_1_name", "annotator_2_name"):
        shown = pair["properties"][name]
        assert (shown["type"], shown["x-nullable"]) == ("string", True)
        assert name not in pair["required"]
