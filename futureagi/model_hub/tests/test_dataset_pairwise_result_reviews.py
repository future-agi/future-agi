"""Pairwise result reviews: A-or-B-or-tie verdicts over two runs' outputs."""

from uuid import uuid4

import pytest
from rest_framework.test import APIClient

from model_hub.models.annotation_queues import (
    AnnotationQueue,
    QueueItem,
    ReviewResultItem,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.tests.test_dataset_result_reviews import (  # noqa: F401
    endpoint,
    invite,
    review_state,
)


@pytest.fixture
def pair_state(review_state):  # noqa: F811
    owner, foreign, client, foreign_client, run, examples, rubric_label = review_state
    other = ExperimentRun.no_workspace_objects.create(
        dataset_version=run.dataset_version
    )
    for example_id in examples:
        ExperimentRunItem.no_workspace_objects.create(
            run=other,
            example_id=example_id,
            trial_number=1,
            status="completed",
            output="Seven",
        )
    label = AnnotationsLabels.no_workspace_objects.create(
        name="Overall preference",
        type="categorical",
        settings={
            "kind": "pairwise",
            "options": [{"label": "A"}, {"label": "Tie"}, {"label": "B"}],
            "multi_choice": False,
            "higher_is_better": True,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
        organization=owner["dataset"].organization,
        workspace=owner["dataset"].workspace,
    )
    return {
        "owner": owner,
        "client": client,
        "foreign_client": foreign_client,
        "run_a": run,
        "run_b": other,
        "examples": examples,
        "label": label,
        "rubric_label": rubric_label,
    }


def post_pair(state, **extra):
    body = {
        "name": f"Pair {uuid4()}",
        "mode": "pairwise",
        "run_id": str(state["run_a"].id),
        "run_b_id": str(state["run_b"].id),
        "example_ids": state["examples"],
        "label_ids": [str(state["label"].id)],
        **extra,
    }
    body = {k: v for k, v in body.items() if v is not None}
    return state["client"].post(endpoint(state["owner"]), body, format="json")


def create_pair(state, **extra):
    response = post_pair(state, **extra)
    assert response.status_code == 201, response.content
    return response.data["result"]


def counts():
    return (
        AnnotationQueue.no_workspace_objects.count(),
        QueueItem.no_workspace_objects.count(),
        ReviewResultItem.objects.count(),
    )


@pytest.mark.django_db
def test_capabilities_offer_pairwise(pair_state):
    response = pair_state["client"].get(endpoint(pair_state["owner"]))
    assert response.status_code == 200
    assert response.data["result"]["modes"] == ["rubric", "pairwise"]


@pytest.mark.django_db
def test_pairwise_review_keeps_both_runs_and_both_outputs(pair_state):
    created = create_pair(pair_state)
    assert created["added"] == len(pair_state["examples"])
    queue = AnnotationQueue.no_workspace_objects.get(pk=created["queue_id"])
    assert queue.metadata["mode"] == "pairwise"
    assert queue.metadata["run_b"] == str(pair_state["run_b"].id)
    stored = ReviewResultItem.objects.filter(item__queue=queue)
    assert stored.count() == len(pair_state["examples"])
    for entry in stored:
        assert entry.run_id == pair_state["run_a"].id
        assert entry.pair_run_id == pair_state["run_b"].id
        assert entry.content["output_a"] == "Six"
        assert entry.content["output_b"] == "Seven"
        assert entry.content["left"] in {"A", "B"}


@pytest.mark.django_db
def test_unblinded_pairwise_review_shows_side_a_first(pair_state):
    queue_id = create_pair(pair_state, blind=False)["queue_id"]
    lefts = set(
        ReviewResultItem.objects.filter(item__queue_id=queue_id).values_list(
            "content__left", flat=True
        )
    )
    assert lefts == {"A"}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"run_b_id": None}, "second run"),
        ({"run_b_id": "same"}, "different runs"),
        ({"label_ids": ["one", "two"]}, "one preference label"),
    ],
)
def test_malformed_pairwise_requests_are_rejected(pair_state, extra, message):
    if extra.get("run_b_id") == "same":
        extra = {"run_b_id": str(pair_state["run_a"].id)}
    if extra.get("label_ids"):
        extra = {
            "label_ids": [
                str(pair_state["label"].id),
                str(pair_state["rubric_label"].id),
            ]
        }
    before = counts()
    response = post_pair(pair_state, **extra)
    assert response.status_code == 400, response.content
    assert message in response.json()["detail"]
    assert counts() == before


@pytest.mark.django_db
def test_pairwise_needs_the_preference_label(pair_state):
    before = counts()
    response = post_pair(pair_state, label_ids=[str(pair_state["rubric_label"].id)])
    assert response.status_code == 400, response.content
    assert "preference label" in response.json()["detail"]
    assert counts() == before


@pytest.mark.django_db
def test_rubric_review_refuses_the_preference_label(pair_state):
    before = counts()
    response = pair_state["client"].post(
        endpoint(pair_state["owner"]),
        {
            "name": "Rubric with preference",
            "mode": "rubric",
            "run_id": str(pair_state["run_a"].id),
            "example_ids": pair_state["examples"],
            "label_ids": [str(pair_state["label"].id)],
        },
        format="json",
    )
    assert response.status_code == 400, response.content
    assert "pairwise review" in response.json()["detail"]
    assert counts() == before


@pytest.mark.django_db
def test_second_run_must_have_a_completed_result_for_every_row(pair_state):
    ExperimentRunItem.no_workspace_objects.filter(
        run=pair_state["run_b"], example_id=pair_state["examples"][0]
    ).update(status="failed")
    before = counts()
    response = post_pair(pair_state)
    assert response.status_code == 404, response.content
    assert counts() == before


@pytest.mark.django_db
def test_unknown_second_run_is_not_found(pair_state):
    before = counts()
    response = post_pair(pair_state, run_b_id=str(uuid4()))
    assert response.status_code == 404, response.content
    assert counts() == before


@pytest.mark.django_db
def test_another_workspace_cannot_start_a_pairwise_review(pair_state):
    before = counts()
    response = pair_state["foreign_client"].post(
        endpoint(pair_state["owner"]),
        {
            "name": "Foreign",
            "mode": "pairwise",
            "run_id": str(pair_state["run_a"].id),
            "run_b_id": str(pair_state["run_b"].id),
            "example_ids": pair_state["examples"],
            "label_ids": [str(pair_state["label"].id)],
        },
        format="json",
    )
    assert response.status_code in {403, 404}, response.content
    assert counts() == before


@pytest.mark.django_db
def test_appending_requires_the_same_pair(pair_state):
    first = create_pair(pair_state, example_ids=pair_state["examples"][:1])
    again = create_pair(pair_state, queue_id=first["queue_id"])
    assert again["added"] == len(pair_state["examples"]) - 1
    third = ExperimentRun.no_workspace_objects.create(
        dataset_version=pair_state["run_a"].dataset_version
    )
    response = post_pair(pair_state, queue_id=first["queue_id"], run_b_id=str(third.id))
    assert response.status_code == 404, response.content


@pytest.mark.django_db
def test_outside_reviewer_gets_two_blind_responses_and_picks_a_side(pair_state):
    queue_id = create_pair(pair_state)["queue_id"]
    state = (
        pair_state["owner"],
        None,
        pair_state["client"],
        None,
        pair_state["run_a"],
        pair_state["examples"],
        pair_state["label"],
    )
    _, token = invite(state, queue_id)
    public = APIClient()
    root = f"/model-hub/review-links/{token}/"
    page = public.get(root).json()["result"]
    label = page["queue"]["labels"][0]
    assert label["settings"]["kind"] == "pairwise"
    item = public.get(f"{root}items/{page['next_item_id']}/")
    assert item.status_code == 200, item.content
    content = item.json()["result"]["content"]
    assert content["mode"] == "pairwise"
    assert [c["slot"] for c in content["candidates"]] == [1, 2]
    assert {c["side"] for c in content["candidates"]} == {"A", "B"}
    assert {c["output"] for c in content["candidates"]} == {"Six", "Seven"}
    assert set(content) == {"input", "expected", "mode", "candidates"}
    assert str(pair_state["run_a"].id) not in item.content.decode()
    assert str(pair_state["run_b"].id) not in item.content.decode()
    path = f"{root}items/{page['next_item_id']}/"
    saved = public.post(
        path,
        {"values": [{"label_id": label["id"], "value": {"selected": ["Tie"]}}]},
        format="json",
    )
    assert saved.status_code == 200, saved.content
    bad = public.post(
        path,
        {"values": [{"label_id": label["id"], "value": {"selected": ["C"]}}]},
        format="json",
    )
    assert bad.status_code == 400, bad.content


@pytest.mark.django_db
def test_deleted_second_run_removes_its_review_items(pair_state):
    queue_id = create_pair(pair_state)["queue_id"]
    state = (
        pair_state["owner"],
        None,
        pair_state["client"],
        None,
        pair_state["run_a"],
        pair_state["examples"],
        pair_state["label"],
    )
    _, token = invite(state, queue_id)
    pair_state["run_b"].deleted = True
    pair_state["run_b"].save(update_fields=["deleted"])
    page = APIClient().get(f"/model-hub/review-links/{token}/").json()["result"]
    assert page["item_ids"] == []


@pytest.mark.django_db
def test_signed_in_reviewer_reads_both_responses(pair_state):
    from model_hub.utils.annotation_queue_helpers import resolve_source_content

    queue_id = create_pair(pair_state)["queue_id"]
    item = QueueItem.no_workspace_objects.filter(queue_id=queue_id).first()
    content = resolve_source_content(item)
    assert set(content["fields"]) == {"Input", "Expected", "Response 1", "Response 2"}
    assert {c["output"] for c in content["candidates"]} == {"Six", "Seven"}
