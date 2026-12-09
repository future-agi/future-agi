"""Result review provenance and capability links never cross tenant boundaries."""

import hashlib
from datetime import timedelta
from uuid import uuid4

import pytest
from django.apps import apps
from django.utils import timezone
from rest_framework.test import APIClient

from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.experiments import ExperimentRun, ExperimentRunItem
from model_hub.serializers import dataset_result_reviews as contracts
from model_hub.tests.test_dataset_stars import _login_client
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _tenant


@pytest.fixture
def review_state(db):
    owner, foreign = _tenant("review-owner"), _tenant("review-foreign")
    dataset = owner["dataset"]
    version = DatasetVersion.no_workspace_objects.create(dataset=dataset)
    run = ExperimentRun.no_workspace_objects.create(dataset_version=version)
    examples = []
    for row in owner["rows"]:
        example = DatasetVersionItem.no_workspace_objects.create(
            dataset_version=version,
            legacy_row=row,
            input={"question": "What is six?"},
            expected={"answer": "6"},
        )
        ExperimentRunItem.no_workspace_objects.create(
            run=run,
            example_id=example.example_id,
            trial_number=1,
            status="completed",
            output="Six",
        )
        examples.append(str(example.example_id))
    label = AnnotationsLabels.no_workspace_objects.create(
        name="Quality",
        type="thumbs_up_down",
        organization=dataset.organization,
        workspace=dataset.workspace,
    )
    return (
        owner,
        foreign,
        _login_client(owner),
        _login_client(foreign),
        run,
        examples,
        label,
    )


def endpoint(owner):
    return f"/model-hub/datasets/{owner['dataset'].id}/result-reviews/"


def post_review(state, **extra):
    owner, _, client, _, run, examples, label = state
    return client.post(
        endpoint(owner),
        {
            "name": f"Review {uuid4()}",
            "mode": "rubric",
            "run_id": str(run.id),
            "example_ids": examples,
            "label_ids": [str(label.id)],
            **extra,
        },
        format="json",
    )


def create_review(state, **extra):
    response = post_review(state, **extra)
    assert response.status_code == 201, response.content
    return response.data["result"]


def post_invites(state, queue_id):
    return state[2].post(
        f"/model-hub/annotation-queues/{queue_id}/invites/",
        {
            "emails": ["reviewer@example.test"],
            "expires_in_days": 7,
            "sample": {
                "mode": "count",
                "value": 1,
                "seed": 8,
                "filter": {"key": "all", "metric": None},
                "split": "same",
            },
        },
        format="json",
    )


def invite(state, queue_id):
    response = post_invites(state, queue_id)
    assert response.status_code == 201, response.content
    record = response.data["result"]["invites"][0]
    token = record["url_path"].rstrip("/").split("/")[-1]
    return record, token


def assert_response_contract(response, status, contract):
    assert response.status_code == status, response.content
    view = response.renderer_context["view"]
    method = getattr(view, view.request.method.lower())
    assert method._swagger_auto_schema["responses"][status] is contract
    payload = response.json()
    assert payload["status"] is True
    serializer = contract(data=payload)
    assert serializer.is_valid(), serializer.errors

    # DRF silently drops undeclared fields. Check nested projections as well as
    # the envelope without requiring decoded UUIDs or datetimes to be strings.
    def assert_no_dropped_fields(sent, validated):
        if isinstance(sent, dict):
            assert sent.keys() <= validated.keys()
            for key, value in sent.items():
                assert_no_dropped_fields(value, validated[key])
        elif isinstance(sent, list):
            for item, checked in zip(sent, validated, strict=True):
                assert_no_dropped_fields(item, checked)

    assert_no_dropped_fields(payload, serializer.validated_data)
    return payload["result"]


@pytest.mark.django_db
def test_result_review_response_contracts(review_state):
    root = endpoint(review_state[0])
    assert_response_contract(
        review_state[2].get(root),
        200,
        contracts.ResultReviewCapabilitiesResponseSerializer,
    )
    created = assert_response_contract(
        post_review(review_state), 201, contracts.ResultReviewCreatedResponseSerializer
    )
    repeated = assert_response_contract(
        post_review(review_state, queue_id=created["queue_id"]),
        201,
        contracts.ResultReviewCreatedResponseSerializer,
    )
    assert repeated["added"] == 0
    assert repeated["item_ids"] == created["item_ids"]


@pytest.mark.django_db
def test_review_invite_collection_response_contracts(review_state):
    queue_id = create_review(review_state)["queue_id"]
    root = f"/model-hub/annotation-queues/{queue_id}/invites/"
    created = assert_response_contract(
        post_invites(review_state, queue_id),
        201,
        contracts.ReviewInvitesCreatedResponseSerializer,
    )
    listed = assert_response_contract(
        review_state[2].get(root), 200, contracts.ReviewInvitesPageResponseSerializer
    )
    assert created["invites"][0]["url_path"]
    assert listed["invites"][0]["url_path"] is None


@pytest.mark.django_db
def test_review_invite_detail_response_contracts(review_state):
    queue_id = create_review(review_state)["queue_id"]
    record, _ = invite(review_state, queue_id)
    path = f"/model-hub/annotation-queues/{queue_id}/invites/{record['id']}/"
    assert_response_contract(
        review_state[2].patch(path, {"approve": True}, format="json"),
        200,
        contracts.ReviewInviteDetailResponseSerializer,
    )
    assert_response_contract(
        review_state[2].delete(path),
        200,
        contracts.ReviewInviteRevokedResponseSerializer,
    )


@pytest.mark.django_db
def test_public_review_link_and_item_response_contracts(review_state):
    queue_id = create_review(review_state)["queue_id"]
    _, token = invite(review_state, queue_id)
    public = APIClient()
    root = f"/model-hub/review-links/{token}/"
    page = assert_response_contract(
        public.get(root), 200, contracts.PublicReviewPageResponseSerializer
    )
    path = f"{root}items/{page['next_item_id']}/"
    item_contract = contracts.PublicReviewItemResponseSerializer
    unanswered = assert_response_contract(public.get(path), 200, item_contract)
    assert unanswered["my_answer"] is None
    body = {"values": [{"label_id": str(review_state[6].id), "value": {"value": "up"}}]}
    for _ in range(2):
        saved = assert_response_contract(
            public.post(path, body, format="json"),
            200,
            contracts.PublicReviewSavedResponseSerializer,
        )
        assert saved["next_item_id"] is None
    answered = assert_response_contract(public.get(path), 200, item_contract)
    assert answered["my_answer"] == body
    finished = assert_response_contract(
        public.get(root), 200, contracts.PublicReviewPageResponseSerializer
    )
    assert finished["next_item_id"] is None


@pytest.mark.django_db
@pytest.mark.parametrize("row_state", ["rowless", "deleted"])
@pytest.mark.parametrize("append", [False, True])
def test_unsupported_rows_rejected_without_side_effects(
    review_state, row_state, append
):
    from model_hub.models.annotation_queues import (
        AnnotationQueueLabel,
        QueueItemAssignment,
        ReviewResultItem,
    )

    owner, _, client, _, run, examples, label = review_state
    extra = {}
    if append:
        extra["queue_id"] = create_review(review_state, example_ids=examples[:1])[
            "queue_id"
        ]
    example = DatasetVersionItem.no_workspace_objects.get(
        dataset_version=run.dataset_version, example_id=examples[-1]
    )
    if row_state == "rowless":
        example.legacy_row = None
        example.save(update_fields=["legacy_row"])
    else:
        row = example.legacy_row
        row.deleted = True
        row.save(update_fields=["deleted"])

    def counts():
        return (
            AnnotationQueue.no_workspace_objects.count(),
            AnnotationQueueLabel.no_workspace_objects.count(),
            QueueItem.no_workspace_objects.count(),
            QueueItemAssignment.no_workspace_objects.count(),
            ReviewResultItem.objects.count(),
        )

    before = counts()
    response = client.post(
        endpoint(owner),
        {
            "name": "Unsupported rows",
            "mode": "rubric",
            "run_id": str(run.id),
            "example_ids": examples,
            "label_ids": [str(label.id)],
            **extra,
        },
        format="json",
    )
    assert response.status_code == 404, response.content
    assert counts() == before


@pytest.mark.django_db
@pytest.mark.parametrize(
    "access,expected", [("none", 403), ("view", 403), ("edit", 201)]
)
def test_dataset_acl_limits_queue_manager_invites(review_state, access, expected):
    from model_hub.models.annotation_queues import AnnotationQueueAnnotator
    from model_hub.models.dataset_share import DatasetAccessRecord
    from model_hub.tests.test_dataset_stars import _workspace_actor
    from tfc.constants.levels import Level

    out = create_review(review_state)
    actor = _workspace_actor(review_state[0], "Member", Level.MEMBER)
    AnnotationQueueAnnotator.no_workspace_objects.create(
        queue_id=out["queue_id"], user=actor["user"], role="manager", roles=["manager"]
    )
    DatasetAccessRecord.objects.create(
        dataset=review_state[0]["dataset"], workspace_level=access
    )
    response = _login_client(actor).post(
        f"/model-hub/annotation-queues/{out['queue_id']}/invites/",
        {
            "emails": ["reviewer@example.test"],
            "sample": {"mode": "all"},
            "expires_in_days": 7,
        },
        format="json",
    )
    assert response.status_code == expected, response.content


@pytest.mark.django_db
def test_workspace_viewer_cannot_create_or_share_result_reviews(review_state):
    from model_hub.tests.test_dataset_stars import _workspace_actor
    from tfc.constants.levels import Level

    viewer = _login_client(_workspace_actor(review_state[0], "Viewer", Level.VIEWER))
    out = create_review(review_state)
    assert (
        viewer.post(
            endpoint(review_state[0]),
            {
                "name": "Viewer review",
                "mode": "rubric",
                "run_id": str(review_state[4].id),
                "example_ids": review_state[5],
                "label_ids": [str(review_state[6].id)],
            },
            format="json",
        ).status_code
        == 403
    )
    assert (
        viewer.post(
            f"/model-hub/annotation-queues/{out['queue_id']}/invites/",
            {
                "emails": ["reviewer@example.test"],
                "sample": {"mode": "all"},
                "expires_in_days": 7,
            },
            format="json",
        ).status_code
        == 403
    )


@pytest.mark.django_db
def test_sibling_workspace_cannot_read_or_administer_review(review_state):
    from accounts.models.workspace import Workspace

    owner = review_state[0]
    sibling = Workspace.no_workspace_objects.create(
        organization=owner["org"], name=f"Sibling {uuid4()}", created_by=owner["user"]
    )
    client = _login_client({**owner, "workspace": sibling})
    out = create_review(review_state)
    assert client.get(endpoint(owner)).status_code == 404
    assert (
        client.get(
            f"/model-hub/annotation-queues/{out['queue_id']}/invites/"
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/model-hub/annotation-queues/{out['queue_id']}/update-status/",
            {"status": "paused"},
            format="json",
        ).status_code
        == 404
    )


@pytest.mark.django_db
def test_invite_management_is_tenant_scoped_and_bearer_is_not_relisted(review_state):
    out = create_review(review_state)
    record, _ = invite(review_state, out["queue_id"])
    root = f"/model-hub/annotation-queues/{out['queue_id']}/invites/"
    assert review_state[2].get(root).data["result"]["invites"][0]["url_path"] is None
    assert record["url_path"].startswith("/review/")
    assert (
        review_state[3]
        .post(
            root,
            {
                "emails": ["other@example.test"],
                "sample": {"mode": "all"},
                "expires_in_days": 7,
            },
            format="json",
        )
        .status_code
        == 404
    )
    assert (
        review_state[3]
        .patch(f"{root}{record['id']}/", {"approve": True}, format="json")
        .status_code
        == 404
    )
    assert review_state[2].get(root, {"limit": 101}).status_code == 400


@pytest.mark.django_db
def test_public_transport_ignores_stale_auth_and_rejects_extra_fields(review_state):
    out = create_review(review_state)
    _, token = invite(review_state, out["queue_id"])
    public = APIClient()
    public.credentials(HTTP_AUTHORIZATION="Bearer invalid-session")
    root = f"/model-hub/review-links/{token}/"
    view = public.get(root)
    assert view.status_code == 200
    assert view["Cache-Control"] == "no-store"
    assert view["Referrer-Policy"] == "no-referrer"
    path = f"{root}items/{view.data['result']['next_item_id']}/"
    body = {"values": [{"label_id": str(review_state[6].id), "value": {"value": "up"}}]}
    assert (
        public.post(
            path, {**body, "corrected_expected": "no"}, format="json"
        ).status_code
        == 400
    )
    assert public.post(path + "?unexpected=1", body, format="json").status_code == 400
    assert public.post(path, body, format="json").status_code == 200


@pytest.mark.django_db
def test_native_result_snapshot_is_available_and_provenance_is_immutable(review_state):
    from model_hub.serializers.annotation_queues import QueueItemSerializer
    from model_hub.utils.annotation_queue_helpers import resolve_source_content

    version = review_state[4].dataset_version
    row = review_state[0]["rows"][0]
    # Native snapshots still need a live dataset row to be eligible for review.
    example = DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version,
        legacy_row=row,
        input={"q": "native"},
        expected={},
    )
    ExperimentRunItem.no_workspace_objects.create(
        run=review_state[4],
        example_id=example.example_id,
        trial_number=1,
        status="completed",
        output="native answer",
    )
    ExperimentRunItem.no_workspace_objects.create(
        run=review_state[4],
        example_id=example.example_id,
        trial_number=2,
        status="completed",
        output="later answer",
    )
    out = create_review(review_state, example_ids=[str(example.example_id)])
    item = QueueItem.no_workspace_objects.get(pk=out["item_ids"][0])
    assert item.dataset_row_id == row.id
    assert resolve_source_content(item)["fields"] == {
        "Input": {"q": "native"},
        "Expected": {},
        "Output": "native answer",
    }
    serializer = QueueItemSerializer(
        instance=item, data={"metadata": {"kind": "other"}}, partial=True
    )
    assert not serializer.is_valid()


@pytest.mark.django_db
def test_status_transition_controls_public_submission(review_state):
    out = create_review(review_state)
    _, token = invite(review_state, out["queue_id"])
    status_path = f"/model-hub/annotation-queues/{out['queue_id']}/update-status/"
    assert (
        review_state[3]
        .post(status_path, {"status": "paused"}, format="json")
        .status_code
        == 404
    )
    assert (
        review_state[2]
        .post(status_path, {"status": "paused"}, format="json")
        .status_code
        == 200
    )
    public = APIClient()
    root = f"/model-hub/review-links/{token}/"
    item_id = public.get(root).data["result"]["next_item_id"]
    body = {"values": [{"label_id": str(review_state[6].id), "value": {"value": "up"}}]}
    assert (
        public.post(f"{root}items/{item_id}/", body, format="json").status_code == 400
    )
    assert (
        review_state[2]
        .post(status_path, {"status": "active"}, format="json")
        .status_code
        == 200
    )
    assert (
        public.post(f"{root}items/{item_id}/", body, format="json").status_code == 200
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "kind,settings,good,bad",
    [
        (
            "numeric",
            {"min": 0, "max": 10, "step_size": 2, "display_type": "slider"},
            {"value": 4},
            {"value": 3},
        ),
        ("star", {"no_of_stars": 5}, {"rating": 3}, {"rating": 6}),
        (
            "text",
            {"max_length": 5, "min_length": 0, "placeholder": "Answer"},
            {"text": "good"},
            {"text": "too long"},
        ),
        (
            "categorical",
            {
                "options": [{"label": "yes"}, {"label": "no"}],
                "multi_choice": False,
                "rule_prompt": "",
                "auto_annotate": False,
                "strategy": None,
            },
            {"selected": ["yes"]},
            {"selected": "yes"},
        ),
    ],
)
def test_outside_label_constraints_are_enforced(
    review_state, kind, settings, good, bad
):
    label = review_state[6]
    label.type, label.settings = kind, settings
    label.save(update_fields=["type", "settings"])
    out = create_review(review_state)
    _, token = invite(review_state, out["queue_id"])
    public = APIClient()
    root = f"/model-hub/review-links/{token}/"
    item_id = public.get(root).data["result"]["next_item_id"]
    path = f"{root}items/{item_id}/"
    assert (
        public.post(
            path, {"values": [{"label_id": str(label.id), "value": bad}]}, format="json"
        ).status_code
        == 400
    )
    assert (
        public.post(
            path,
            {"values": [{"label_id": str(label.id), "value": good}]},
            format="json",
        ).status_code
        == 200
    )


def test_serializer_is_strict_and_bounds_selection():
    from model_hub.serializers.dataset_result_reviews import ResultReviewSerializer

    body = {
        "name": "Quality",
        "mode": "rubric",
        "run_id": str(uuid4()),
        "example_ids": [str(uuid4())],
        "label_ids": [str(uuid4())],
    }
    valid = ResultReviewSerializer(data=body)
    assert valid.is_valid(), valid.errors
    for patch in (
        {"unknown": 1},
        {"mode": "pairwise"},
        {"example_ids": []},
        {"example_ids": [str(uuid4()) for _ in range(501)]},
    ):
        assert not ResultReviewSerializer(data={**body, **patch}).is_valid()


@pytest.mark.django_db
def test_selected_results_keep_exact_provenance(review_state):
    out = create_review(review_state)
    queue = AnnotationQueue.no_workspace_objects.get(pk=out["queue_id"])
    assert queue.metadata == {
        "kind": "experiment_review",
        "mode": "rubric",
        "dataset_id": str(review_state[0]["dataset"].id),
        "run_id": str(review_state[4].id),
    }
    items = list(QueueItem.no_workspace_objects.filter(queue=queue).order_by("order"))
    assert len(items) == out["added"] == 2
    assert [item.metadata["example_id"] for item in items] == review_state[5]
    assert items[0].metadata["content"] == {
        "input": {"question": "What is six?"},
        "expected": {"answer": "6"},
        "output": "Six",
    }


@pytest.mark.django_db
@pytest.mark.parametrize("method", ["get", "post"])
def test_other_tenant_cannot_read_or_create_review(review_state, method):
    owner, _, _, stranger, *_ = review_state
    response = getattr(stranger, method)(endpoint(owner), {}, format="json")
    assert response.status_code == 404
    assert not AnnotationQueue.no_workspace_objects.filter(
        dataset=owner["dataset"]
    ).exists()


@pytest.mark.django_db
def test_unknown_example_is_rejected_atomically(review_state):
    owner, _, client, _, run, _, label = review_state
    response = client.post(
        endpoint(owner),
        {
            "name": "Unknown example",
            "mode": "rubric",
            "run_id": str(run.id),
            "example_ids": [str(uuid4())],
            "label_ids": [str(label.id)],
        },
        format="json",
    )
    assert response.status_code == 404
    assert not AnnotationQueue.no_workspace_objects.filter(
        dataset=owner["dataset"]
    ).exists()


@pytest.mark.django_db
def test_link_is_hashed_sampled_and_anonymous(review_state):
    out = create_review(review_state)
    record, token = invite(review_state, out["queue_id"])
    stored = apps.get_model("model_hub", "ReviewInvite").objects.get(pk=record["id"])
    assert stored.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in str(stored.__dict__)
    public = APIClient()
    response = public.get(f"/model-hub/review-links/{token}/")
    assert response.status_code == 200
    view = response.data["result"]
    assert view["progress"] == {"done": 0, "total": 1}
    assert len(view["item_ids"]) == 1
    hidden = next(item for item in out["item_ids"] if item not in view["item_ids"])
    assert (
        public.get(f"/model-hub/review-links/{token}/items/{hidden}/").status_code
        == 404
    )
    item = public.get(
        f"/model-hub/review-links/{token}/items/{view['next_item_id']}/"
    ).data["result"]
    assert item["content"]["output"] == "Six"
    assert item["content"]["candidates"] == [
        {"slot": 1, "status": "completed", "output": "Six"}
    ]
    assert set(item) == {"item_id", "index", "total", "content", "labels", "my_answer"}
    assert "organization" not in item
    assert (
        review_state[3]
        .get(f"/model-hub/annotation-queues/{out['queue_id']}/invites/")
        .status_code
        == 404
    )


@pytest.mark.django_db
def test_answer_scope_validation_and_idempotent_progress(review_state):
    out = create_review(review_state)
    _, token = invite(review_state, out["queue_id"])
    public = APIClient()
    root = f"/model-hub/review-links/{token}/"
    view = public.get(root).data["result"]
    path = f"{root}items/{view['next_item_id']}/"
    for values in (
        [],
        [{"label_id": str(uuid4()), "value": {"value": "up"}}],
        [{"label_id": str(review_state[6].id), "value": {"value": "invalid"}}],
    ):
        assert public.post(path, {"values": values}, format="json").status_code == 400
    body = {"values": [{"label_id": str(review_state[6].id), "value": {"value": "up"}}]}
    for _ in range(2):
        response = public.post(path, body, format="json")
        assert response.status_code == 200, response.content
        assert response.data["result"] == {
            "saved": True,
            "progress": {"done": 1, "total": 1},
            "next_item_id": None,
        }
    assert public.get(path).data["result"]["my_answer"]["values"] == body["values"]


@pytest.mark.django_db
def test_revocation_and_expiry_close_read_and_write(review_state):
    out = create_review(review_state)
    record, token = invite(review_state, out["queue_id"])
    model = apps.get_model("model_hub", "ReviewInvite")
    model.objects.filter(pk=record["id"]).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    public = APIClient()
    assert public.get(f"/model-hub/review-links/{token}/").status_code == 410
    model.objects.filter(pk=record["id"]).update(
        expires_at=timezone.now() + timedelta(days=1)
    )
    path = f"/model-hub/annotation-queues/{out['queue_id']}/invites/{record['id']}/"
    assert review_state[3].delete(path).status_code == 404
    assert review_state[2].delete(path).status_code == 200
    assert public.get(f"/model-hub/review-links/{token}/").status_code == 410
    assert (
        public.post(
            f"/model-hub/review-links/{token}/items/{out['item_ids'][0]}/",
            {
                "values": [
                    {"label_id": str(review_state[6].id), "value": {"value": "up"}}
                ]
            },
            format="json",
        ).status_code
        == 410
    )
