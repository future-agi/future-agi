"""Support sessions may read annotations and labels, not write them for the person."""

from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.permissions import SAFE_METHODS

from accounts.authentication import WORKSPACE_WRITE_DENIED, bearer_is_support_session
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.legacy_org_helpers import key_headers, user_key
from model_hub.models.choices import (
    AnnotationTypeChoices,
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_annotations import Annotations, AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.score import Score
from model_hub.tests.annotation_queue_auth import create_workspace_viewer
from model_hub.views.develop_annotations import (
    AnnotationsLabelsViewSet,
    AnnotationsViewSet,
)
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

ANNOTATIONS_URL = "/model-hub/annotations/"
LABELS_URL = "/model-hub/annotations-labels/"
RATING = {"min": 0, "max": 10, "step_size": 1, "display_type": "slider"}
# Each write handler, and the status it answers when the write is allowed.
ANNOTATION_WRITES = {
    "create": status.HTTP_200_OK,
    "update": status.HTTP_200_OK,
    "partial_update": status.HTTP_200_OK,
    "destroy": status.HTTP_200_OK,
    "bulk_destroy": status.HTTP_200_OK,
    "update_cells": status.HTTP_200_OK,
    "reset_annotations": status.HTTP_200_OK,
}
# POSTs that only read, so support sessions keep them.
ANNOTATION_READ_POSTS = {"preview_annotations"}
# GETs that work out a task's progress, which a person's own session saves.
PROGRESS_READS = ("list", "retrieve", "annotate_row")
LABEL_WRITES = {
    "create": status.HTTP_200_OK,
    "update": status.HTTP_200_OK,
    "partial_update": status.HTTP_200_OK,
    "destroy": status.HTTP_204_NO_CONTENT,
    "restore": status.HTTP_200_OK,
}
WRITES = [
    *(("annotations", handler) for handler in ANNOTATION_WRITES),
    *(("labels", handler) for handler in LABEL_WRITES),
]
every_write = pytest.mark.parametrize(
    ("resource", "handler"), WRITES, ids=["-".join(write) for write in WRITES]
)


@pytest.fixture
def scene(user, organization, workspace):
    """A dataset row whose rating the owner, its annotator, has answered."""
    dataset = Dataset.no_workspace_objects.create(
        name="Support answers",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    question = Column.no_workspace_objects.create(
        name="Question",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    row = Row.no_workspace_objects.create(dataset=dataset, order=0)
    Cell.no_workspace_objects.create(
        dataset=dataset, column=question, row=row, value="How do I reset it?"
    )
    label = _label(organization, workspace, "Helpfulness")
    archived = _label(organization, workspace, "Old rating", deleted=True)
    annotation = Annotations.no_workspace_objects.create(
        name="Weekly review",
        organization=organization,
        workspace=workspace,
        dataset=dataset,
        responses=1,
        summary={"label_requirements": {str(label.id): False}},
    )
    annotation.assigned_users.add(user)
    annotation.labels.add(label)
    answers = Column.no_workspace_objects.create(
        name="Weekly review:Helpfulness:0",
        dataset=dataset,
        data_type=DataTypeChoices.FLOAT.value,
        source=SourceChoices.ANNOTATION_LABEL.value,
        source_id=f"{annotation.id}-sourceid-{label.id}",
    )
    annotation.columns.add(answers)
    dataset.column_order = [str(question.id), str(answers.id)]
    dataset.column_config = {
        str(column.id): {"is_frozen": False, "is_visible": True}
        for column in (question, answers)
    }
    dataset.save(update_fields=["column_order", "column_config"])
    answer = Cell.no_workspace_objects.create(
        dataset=dataset,
        column=answers,
        row=row,
        value="4",
        feedback_info={
            "description": "Clear steps",
            "annotation": {
                "user_id": str(user.id),
                "auto_annotate": False,
                "verified": False,
                "label_id": str(label.id),
                "annotation_id": str(annotation.id),
                "time_taken": None,
            },
        },
    )
    return SimpleNamespace(
        organization=organization,
        annotator=user,
        dataset=dataset,
        question=question,
        row=row,
        label=label,
        archived=archived,
        annotation=annotation,
        answers=answers,
        answer=answer,
    )


@pytest.fixture
def unanswered_row(scene):
    """A second row, with no cell yet for the annotator's rating."""
    row = Row.no_workspace_objects.create(dataset=scene.dataset, order=1)
    Cell.no_workspace_objects.create(
        dataset=scene.dataset, column=scene.question, row=row, value="Where is it?"
    )
    return row


@pytest.fixture(params=["requirements", "empty", "null"])
def stored_summary(request, scene):
    """The task's stored summary; without requirements, a read fills them in."""
    summary = {
        "requirements": {"label_requirements": {str(scene.label.id): False}},
        "empty": {},
        "null": None,
    }[request.param]
    Annotations._base_manager.filter(pk=scene.annotation.pk).update(summary=summary)
    return summary


@pytest.fixture
def text_label(monkeypatch, scene, unanswered_row, user, organization, workspace):
    """A text label with an answer on each row and no word statistics saved yet.

    The plan check and the language toolkit behind the statistics are replaced.
    """

    def count_words(sentences):
        words = sorted({word for text in sentences for word in text.split()})
        lengths = [len(text.split()) for text in sentences]
        average = sum(lengths) / len(lengths)
        return words, words[:20], min(lengths), max(lengths), average

    monkeypatch.setattr(
        "ee.usage.services.entitlements.Entitlements.check_feature",
        lambda *args, **kwargs: SimpleNamespace(allowed=True, reason=""),
    )
    monkeypatch.setattr(
        "model_hub.views.develop_annotations.corpus_builder",
        SimpleNamespace(build_annotation_corpus=count_words),
    )
    label = AnnotationsLabels.no_workspace_objects.create(
        name="Notes",
        type=AnnotationTypeChoices.TEXT.value,
        settings={"min_length": 1, "max_length": 200, "placeholder": "Notes"},
        organization=organization,
        workspace=workspace,
        metadata={},
    )
    for row, text in ((scene.row, "clear steps"), (unanswered_row, "misses one step")):
        Score.no_workspace_objects.create(
            source_type="dataset_row",
            dataset_row=row,
            label=label,
            annotator=user,
            value={"text": text},
            score_source="human",
            organization=organization,
            workspace=workspace,
        )
    return label


@pytest.fixture
def viewer(scene, organization, workspace):
    return create_workspace_viewer(
        organization, workspace, email_prefix="annotations-viewer"
    )


def _label(organization, workspace, name, *, deleted=False):
    return AnnotationsLabels.no_workspace_objects.create(
        name=name,
        type=AnnotationTypeChoices.NUMERIC.value,
        settings=RATING,
        organization=organization,
        workspace=workspace,
        deleted=deleted,
    )


def _own_sign_in(user, workspace):
    return sign_in(user, workspace=workspace)


def _support_session(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _user_key(user, workspace):
    client = SignedInClient()
    client.credentials(**key_headers(user_key(user, workspace.organization, workspace)))
    return client


def _annotation_body(scene, name):
    return {
        "name": name,
        "dataset": str(scene.dataset.id),
        "labels": [{"id": str(scene.label.id), "required": False}],
        "responses": 1,
    }


def _annotation_request(handler, scene):
    detail = f"{scene.annotation.id}/"
    second_review = {
        **_annotation_body(scene, "Second review"),
        "assigned_users": [str(scene.annotator.id)],
    }
    rating = {
        "row_id": str(scene.row.id),
        "label_id": str(scene.label.id),
        "column_id": str(scene.answers.id),
        "value": 7,
    }
    return {
        "create": ("post", "", second_review),
        "update": ("put", detail, _annotation_body(scene, "Renamed")),
        "partial_update": ("patch", detail, {"name": "Renamed"}),
        "destroy": ("delete", detail, None),
        "bulk_destroy": (
            "post",
            "bulk_destroy/",
            {"annotation_ids": [str(scene.annotation.id)]},
        ),
        "update_cells": ("post", f"{detail}update_cells/", {"label_values": [rating]}),
        "reset_annotations": (
            "post",
            f"{detail}reset_annotations/",
            {"row_id": str(scene.row.id)},
        ),
    }[handler]


def _label_request(handler, scene):
    detail = f"{scene.label.id}/"
    body = {"type": AnnotationTypeChoices.NUMERIC.value, "settings": RATING}
    return {
        "create": ("post", "", {**body, "name": "Tone"}),
        "update": ("put", detail, {**body, "name": "Renamed"}),
        "partial_update": ("patch", detail, {"name": "Renamed"}),
        "destroy": ("delete", detail, None),
        "restore": ("post", f"{scene.archived.id}/restore/", {}),
    }[handler]


def _write(client, resource, handler, scene):
    """Send the request that reaches ``handler`` and changes the scene's rows."""
    if resource == "annotations":
        base, request_for = ANNOTATIONS_URL, _annotation_request
    else:
        base, request_for = LABELS_URL, _label_request
    method, path, body = request_for(handler, scene)
    return getattr(client, method)(f"{base}{path}", body, format="json")


def _read(client, handler, scene, row):
    """Send the read that reaches ``handler``, for ``row`` where it takes one."""
    detail = f"{ANNOTATIONS_URL}{scene.annotation.id}/"
    if handler == "list":
        return client.get(ANNOTATIONS_URL)
    if handler == "retrieve":
        return client.get(detail)
    if handler == "annotate_row":
        return client.get(f"{detail}annotate_row/", {"row_order": row.order})
    return client.post(
        f"{ANNOTATIONS_URL}preview_annotations/",
        {
            "dataset_id": str(scene.dataset.id),
            "static_column": [str(scene.question.id)],
        },
        format="json",
    )


def _saved_progress(scene):
    """What a read could save: the task's progress and new cells."""
    annotation = Annotations._base_manager.get(pk=scene.annotation.pk)
    return {
        "cells": Cell._base_manager.count(),
        "summary": annotation.summary,
        "lowest_unfinished_row": annotation.lowest_unfinished_row,
        "updated_at": annotation.updated_at,
    }


def _saved_rows(scene):
    """Every row these requests can write, soft-deleted rows included."""
    organization = scene.organization
    links = [
        relation.through.objects.filter(annotations__organization=organization)
        for relation in (
            Annotations.assigned_users,
            Annotations.labels,
            Annotations.columns,
        )
    ]
    querysets = [
        Annotations._base_manager.filter(organization=organization),
        AnnotationsLabels._base_manager.filter(organization=organization),
        Dataset._base_manager.filter(organization=organization),
        Column._base_manager.filter(dataset__organization=organization),
        Row._base_manager.filter(dataset__organization=organization),
        Cell._base_manager.filter(dataset__organization=organization),
        *links,
    ]
    return [list(queryset.order_by("pk").values()) for queryset in querysets]


def _answer(scene):
    """The stored rating and who gave it."""
    cell = Cell._base_manager.get(pk=scene.answer.pk)
    return cell.value, cell.feedback_info["annotation"]["user_id"]


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    payload = response.json()
    assert payload["code"] == "support_session"
    assert payload["detail"] == RefusesSupportSession.message


@pytest.mark.parametrize(
    ("view", "covered"),
    [
        (AnnotationsViewSet, {*ANNOTATION_WRITES, *ANNOTATION_READ_POSTS}),
        (AnnotationsLabelsViewSet, set(LABEL_WRITES)),
    ],
)
def test_every_write_route_is_covered(view, covered):
    routed = {"create", "update", "partial_update", "destroy"}
    for action in view.get_extra_actions():
        for method, handler in action.mapping.items():
            if method.upper() not in SAFE_METHODS:
                routed.add(handler)

    assert routed == covered


@every_write
def test_support_session_cannot_write(user, workspace, scene, resource, handler):
    saved = _saved_rows(scene)

    response = _write(_support_session(user, workspace), resource, handler, scene)

    _assert_support_refused(response)
    assert _saved_rows(scene) == saved


@pytest.mark.parametrize("handler", ["update_cells", "reset_annotations"])
def test_support_session_cannot_change_the_annotators_answer(
    user, workspace, scene, handler
):
    assert scene.annotation.assigned_users.filter(pk=user.pk).exists()

    response = _write(_support_session(user, workspace), "annotations", handler, scene)

    _assert_support_refused(response)
    assert _answer(scene) == ("4", str(user.id))


def test_support_session_reads_annotations(user, workspace, scene):
    client = _support_session(user, workspace)
    detail = f"{ANNOTATIONS_URL}{scene.annotation.id}/"

    listed = client.get(ANNOTATIONS_URL)
    retrieved = client.get(detail)
    row = client.get(f"{detail}annotate_row/", {"row_order": 0})

    for response in (listed, retrieved, row):
        assert response.status_code == status.HTTP_200_OK, response.content
    ids = [annotation["id"] for annotation in listed.json()["results"]]
    assert ids == [str(scene.annotation.id)]
    assert retrieved.json()["name"] == "Weekly review"
    (rating,) = row.json()["result"]["data"]["label"]
    assert rating["cell_value"] == 4.0
    assert rating["cell_description"] == "Clear steps"
    assert _answer(scene) == ("4", str(user.id))


@pytest.mark.parametrize("handler", [*PROGRESS_READS, *ANNOTATION_READ_POSTS])
def test_support_session_reads_save_nothing(
    user, workspace, scene, unanswered_row, stored_summary, handler
):
    client = _support_session(user, workspace)
    progress = _saved_progress(scene)
    saved = _saved_rows(scene)
    assert progress["summary"] == stored_summary
    assert progress["lowest_unfinished_row"] == 0

    response = _read(client, handler, scene, unanswered_row)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _saved_progress(scene) == progress
    assert _saved_rows(scene) == saved


@pytest.mark.parametrize("handler", PROGRESS_READS)
def test_support_session_reads_what_the_person_reads(
    user, workspace, scene, unanswered_row, stored_summary, handler
):
    before = _saved_progress(scene)
    seen = _read(_support_session(user, workspace), handler, scene, unanswered_row)
    assert _saved_progress(scene) == before

    own = _read(_own_sign_in(user, workspace), handler, scene, unanswered_row)

    assert own.status_code == status.HTTP_200_OK, own.content
    assert seen.status_code == status.HTTP_200_OK, seen.content
    assert seen.json() == own.json()
    # The person's own read still saves, so the reads above had rows to write.
    after = _saved_progress(scene)
    assert after["lowest_unfinished_row"] > 0
    new_cells = 1 if handler == "annotate_row" else 0
    assert after["cells"] == before["cells"] + new_cells
    if not stored_summary:
        assert after["summary"] == {"label_requirements": {}}
        assert after["updated_at"] > before["updated_at"]


def test_support_session_summary_saves_no_word_statistics(
    user, workspace, scene, text_label
):
    url = f"/model-hub/dataset/{scene.dataset.id}/annotation-summary/"
    before = AnnotationsLabels._base_manager.get(pk=text_label.pk)
    saved = _saved_rows(scene)
    assert before.metadata == {}

    seen = _support_session(user, workspace).get(url)

    assert seen.status_code == status.HTTP_200_OK, seen.content
    (notes,) = seen.json()["result"]["labels"]
    words = ["clear", "misses", "one", "step", "steps"]
    assert notes["label_id"] == str(text_label.id)
    assert notes["count_records"] == 2
    assert notes["vocab_size"] == 5
    assert notes["key_terms"] == words
    assert notes["len_range"] == "2-3"
    assert notes["avg_len"] == 2.5
    after = AnnotationsLabels._base_manager.get(pk=text_label.pk)
    assert after.metadata == {}
    assert after.updated_at == before.updated_at
    assert _saved_rows(scene) == saved

    # The person's own read answers the same and still saves the statistics.
    own = _own_sign_in(user, workspace).get(url)

    assert own.status_code == status.HTTP_200_OK, own.content
    assert own.json() == seen.json()
    text_label.refresh_from_db()
    assert text_label.metadata == {
        str(scene.dataset.id): {
            "vocab": words,
            "top_20": words,
            "min_len": 2,
            "max_len": 3,
            "avg_len": 2.5,
        }
    }


def test_support_session_previews_annotations(user, workspace, scene):
    saved = _saved_rows(scene)

    response = _support_session(user, workspace).post(
        f"{ANNOTATIONS_URL}preview_annotations/",
        {
            "dataset_id": str(scene.dataset.id),
            "static_column": [str(scene.question.id)],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    (field,) = response.json()["result"]["preview_data"]["static_fields"]
    assert field["value"] == "How do I reset it?"
    assert _saved_rows(scene) == saved


def test_support_session_reads_labels(user, workspace, scene):
    client = _support_session(user, workspace)

    listed = client.get(LABELS_URL)
    archived = client.get(LABELS_URL, {"archived": "true"})
    retrieved = client.get(f"{LABELS_URL}{scene.label.id}/")

    for response in (listed, archived, retrieved):
        assert response.status_code == status.HTTP_200_OK, response.content
    assert [row["name"] for row in listed.json()["results"]] == ["Helpfulness"]
    assert [row["name"] for row in archived.json()["results"]] == ["Old rating"]
    assert retrieved.json()["name"] == "Helpfulness"


@every_write
@pytest.mark.parametrize("client_for", [_own_sign_in, _user_key])
def test_own_sign_in_and_api_key_write(
    user, workspace, scene, client_for, resource, handler
):
    saved = _saved_rows(scene)

    response = _write(client_for(user, workspace), resource, handler, scene)

    allowed = ANNOTATION_WRITES if resource == "annotations" else LABEL_WRITES
    assert response.status_code == allowed[handler], response.content
    assert _saved_rows(scene) != saved


@pytest.mark.parametrize("client_for", [_own_sign_in, _user_key])
def test_own_sign_in_and_api_key_change_the_answer(user, workspace, scene, client_for):
    client = client_for(user, workspace)

    updated = _write(client, "annotations", "update_cells", scene)

    assert updated.status_code == status.HTTP_200_OK, updated.content
    assert _answer(scene) == ("7", str(user.id))

    reset = _write(client, "annotations", "reset_annotations", scene)

    assert reset.status_code == status.HTTP_200_OK, reset.content
    assert _answer(scene) == (None, None)


@every_write
@pytest.mark.parametrize("client_for", [_own_sign_in, _support_session])
def test_viewer_keeps_the_workspace_refusal(
    viewer, workspace, scene, client_for, resource, handler
):
    saved = _saved_rows(scene)

    response = _write(client_for(viewer, workspace), resource, handler, scene)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    payload = response.json()
    assert payload["code"] == "permission_denied"
    assert payload["detail"] == WORKSPACE_WRITE_DENIED
    assert _saved_rows(scene) == saved


@every_write
def test_unauthenticated_write_is_401(scene, resource, handler):
    saved = _saved_rows(scene)

    response = _write(SignedInClient(), resource, handler, scene)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.content
    assert _saved_rows(scene) == saved
