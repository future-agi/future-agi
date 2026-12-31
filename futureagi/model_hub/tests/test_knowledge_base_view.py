"""What a caller of ``/model-hub/knowledge-base/`` is told about the outcome."""

import uuid
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import resolve

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import StatusType
from model_hub.models.develop_dataset import Files, KnowledgeBaseFile
from model_hub.views.develop_dataset import CreateKnowledgeBaseView
from tfc.utils.error_codes import get_error_message

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

MODULE = "model_hub.views.develop_dataset"
ENTITLEMENTS = "ee.usage.services.entitlements.Entitlements"
URL = "/model-hub/knowledge-base/"


@pytest.fixture(autouse=True)
def boundaries(mocker):
    allowed = mocker.MagicMock(allowed=True, reason="")
    mocker.patch(f"{ENTITLEMENTS}.can_create", return_value=allowed)
    mocker.patch(f"{ENTITLEMENTS}.check_feature", return_value=allowed)
    mocker.patch(f"{MODULE}.schedule_kb_ingestion_on_commit")


@pytest.fixture
def make_kb(organization):
    def make(
        name,
        org=organization,
        workspace=None,
        status=StatusType.COMPLETED.value,
        files=(),
    ):
        kb = KnowledgeBaseFile.no_workspace_objects.create(
            name=name,
            organization=org,
            workspace=workspace,
            status=status,
            created_by="Tester",
            size=1,
        )
        for file_name in files:
            kb.files.add(
                Files.objects.create(
                    name=file_name,
                    status=StatusType.COMPLETED.value,
                    updated_by="Tester",
                )
            )
        return kb

    return make


def _file(name):
    return SimpleUploadedFile(name, b"some text", content_type="text/plain")


def _status(kb_id):
    return KnowledgeBaseFile.no_workspace_objects.get(id=kb_id).status


# The SDK's create_kb(name) sends JSON when it has no files; the page sends a form.
@pytest.mark.parametrize("body_format", ["multipart", "json"])
def test_knowledge_base_without_files_is_not_started(auth_client, body_format):
    response = auth_client.post(URL, {"name": "empty"}, format=body_format)

    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["file_ids"] == []
    assert _status(result["kb_id"]) == StatusType.NOT_STARTED.value


def test_knowledge_base_with_files_waits_for_indexing(auth_client):
    with patch(
        f"{MODULE}.CreateKnowledgeBaseView._upload_file_to_s3_background",
        return_value="https://example.com/a.txt",
    ):
        response = auth_client.post(
            URL, {"name": "full", "file": [_file("a.txt")]}, format="multipart"
        )

    assert response.status_code == 200, response.content
    assert _status(response.json()["result"]["kb_id"]) == StatusType.PROCESSING.value


def test_knowledge_base_from_a_dataset_waits_for_indexing(
    auth_client, organization, workspace
):
    from model_hub.tests.test_knowledge_base_create import _dataset_with_column

    dataset, column = _dataset_with_column(organization, workspace)
    with patch(f"{MODULE}.schedule_dataset_kb_ingestion_on_commit") as schedule:
        response = auth_client.post(
            URL,
            {
                "name": "from dataset",
                "dataset_id": str(dataset.id),
                "column_ids": [str(column.id)],
            },
            format="multipart",
        )

    assert response.status_code == 200, response.content
    schedule.assert_called_once()
    assert _status(response.json()["result"]["kb_id"]) == StatusType.PROCESSING.value


def _assert_named(response, message_code, names):
    message = get_error_message(message_code)
    assert response.status_code == 400
    body = response.json()
    assert body["message"] == message
    assert body["result"]["not_uploaded"] is True
    assert body["result"]["files"] == [
        {"name": name, "error": message} for name in names
    ]


def test_the_same_file_twice_is_refused_by_name(auth_client, make_kb):
    files = [_file("a.txt"), _file("b.txt"), _file("a.txt")]
    created = auth_client.post(URL, {"name": "dup", "file": files}, format="multipart")
    _assert_named(created, "DUPLICATE_FILES", ["a.txt"])
    assert not KnowledgeBaseFile.no_workspace_objects.filter(name="dup").exists()

    files = [_file("a.txt"), _file("a.txt")]
    body = {"kb_id": str(make_kb("kb").id), "file": files}
    added = auth_client.patch(URL, body, format="multipart")
    _assert_named(added, "DUPLICATE_FILES", ["a.txt"])


def test_a_file_the_knowledge_base_has_is_refused_by_name(auth_client, make_kb):
    kb = make_kb("kb", files=["a.txt", "c.txt"])
    make_kb("other", files=["b.txt"])
    body = {"kb_id": str(kb.id), "file": [_file("b.txt"), _file("a.txt")]}

    response = auth_client.patch(URL, body, format="multipart")

    _assert_named(response, "FILE_ALREADY_EXISTS", ["a.txt"])


def test_other_refusals_keep_their_text(auth_client, make_kb):
    make_kb("taken")
    response = auth_client.post(URL, {"name": "taken"}, format="multipart")
    assert response.status_code == 400
    assert response.json()["result"] == get_error_message(
        "KNOWLEDGE_BASE_ALREADY_EXISTS"
    )


@pytest.fixture
def removal():
    with (
        patch(f"{MODULE}.cancel_kb_ingestion_workflow"),
        patch(f"{MODULE}.remove_kb_files.delay") as remove,
    ):
        yield remove


def _delete(client, *ids):
    return client.delete(URL, {"kb_ids": [str(i) for i in ids]}, format="json")


def test_delete_that_matches_nothing_is_not_reported_as_done(
    auth_client, make_kb, removal
):
    foreign = make_kb("foreign", org=Organization.objects.create(name="Other org"))
    gone = make_kb("gone")
    assert _delete(auth_client, gone.id).status_code == 200
    removal.reset_mock()

    for ids in ([foreign.id], [uuid.uuid4()], [gone.id]):
        response = _delete(auth_client, *ids)
        assert response.status_code == 404
        assert response.json()["message"] == get_error_message(
            "KNOWLEDGE_BASE_NOT_FOUND"
        )
    removal.assert_not_called()
    foreign.refresh_from_db()
    assert not foreign.deleted


def test_delete_with_one_match_deletes_that_one(auth_client, make_kb, removal):
    foreign = make_kb("foreign", org=Organization.objects.create(name="Other org"))
    own = make_kb("own")

    assert _delete(auth_client, foreign.id, own.id).status_code == 200

    own = KnowledgeBaseFile.all_objects.get(id=own.id)
    foreign.refresh_from_db()
    assert own.deleted and not foreign.deleted


def test_delete_in_another_workspace_is_not_found_and_keeps_kb(
    auth_client, make_kb, removal, organization, user, workspace
):
    other_workspace = Workspace.objects.create(
        name="Other KB Workspace",
        organization=organization,
        created_by=user,
    )
    foreign = make_kb("foreign-workspace", workspace=other_workspace)

    response = _delete(auth_client, foreign.id)

    assert response.status_code == 404
    assert response.json()["message"] == get_error_message("KNOWLEDGE_BASE_NOT_FOUND")
    foreign.refresh_from_db()
    assert not foreign.deleted
    removal.assert_not_called()


def test_delete_in_the_current_workspace_succeeds(
    auth_client, make_kb, removal, workspace
):
    own = make_kb("current-workspace", workspace=workspace)

    response = _delete(auth_client, own.id)

    assert response.status_code == 200
    own.refresh_from_db()
    assert own.deleted
    removal.assert_called_once()


@pytest.mark.parametrize("ids", [[], ["not-a-uuid"], "not-a-list"])
def test_malformed_delete_is_a_bad_request(auth_client, ids):
    response = auth_client.delete(URL, {"kb_ids": ids}, format="json")
    assert response.status_code == 400


@pytest.mark.parametrize("method", ["get", "post", "patch", "delete"])
def test_the_documented_contract_is_the_one_of_the_base_view(method):
    view = resolve(URL).func.view_class
    documented = getattr(getattr(view, method), "_swagger_auto_schema", None)
    base = getattr(CreateKnowledgeBaseView, method)
    assert documented and documented == base._swagger_auto_schema
