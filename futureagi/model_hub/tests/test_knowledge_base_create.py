"""Functional coverage for the legacy ``/model-hub/knowledge-base/`` endpoint.

S3 upload, file parsing and Temporal ingestion are patched at their boundaries,
and entitlements are patched on the class, so the module behaves identically
with and without ``ee/`` on the path.
"""

import json
import sys
import types
import uuid

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status

from model_hub.constants import MAX_KB_SIZE
from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    Dataset,
    Files,
    KnowledgeBaseFile,
    Row,
)
from tfc.constants.api_calls import APICallStatusChoices

VIEW = "model_hub.views.develop_dataset.CreateKnowledgeBaseView"
MODULE = "model_hub.views.develop_dataset"
ENTITLEMENTS = "ee.usage.services.entitlements.Entitlements"
KB_URL = "/model-hub/knowledge-base/"


def _upload(name="kb-doc.txt", content=b"knowledge base content"):
    return SimpleUploadedFile(name, content, content_type="text/plain")


def _existing_file(name="already-there.txt"):
    return Files.objects.create(
        name=name,
        status=StatusType.COMPLETED.value,
        metadata=json.dumps({"size": 12}),
        updated_by="Test User",
        uploaded_url="https://example.com/test.txt",
    )


def _dataset_with_column(organization, workspace=None, column_name="content"):
    dataset = Dataset.objects.create(
        name="kb-source-dataset",
        source=DatasetSourceChoices.BUILD.value,
        organization=organization,
        workspace=workspace,
    )
    column = Column.objects.create(
        name=column_name,
        data_type=DataTypeChoices.TEXT.value,
        dataset=dataset,
        source=SourceChoices.OTHERS.value,
        status=StatusType.COMPLETED.value,
    )
    return dataset, column


@pytest.fixture
def allow_entitlements(mocker):
    """Both entitlement gates open, for tests targeting a later branch."""
    allowed = mocker.MagicMock(allowed=True, reason="")
    mocker.patch(f"{ENTITLEMENTS}.can_create", return_value=allowed)
    mocker.patch(f"{ENTITLEMENTS}.check_feature", return_value=allowed)


@pytest.fixture
def stub_upload_pipeline(mocker):
    """Patch every side-effecting boundary of the create pipeline."""
    mocker.patch(
        f"{VIEW}.validate_all_files",
        return_value={"valid": True, "files_with_issues": []},
    )
    created_file = _existing_file("uploaded-doc.txt")
    create_files = mocker.patch(
        f"{VIEW}.create_files_and_upload",
        return_value={
            "files": [str(created_file.id)],
            "file_metadata": {
                str(created_file.id): {"name": "kb-doc.txt", "extension": "txt"}
            },
        },
    )
    schedule = mocker.patch(f"{MODULE}.schedule_kb_ingestion_on_commit")
    return {
        "created_file": created_file,
        "create_files": create_files,
        "schedule": schedule,
    }


@pytest.mark.integration
@pytest.mark.api
class TestLegacyKbCreateGuards:
    """Every reject branch of ``CreateKnowledgeBaseView.post``, in view order."""

    def test_duplicate_filenames_are_rejected(
        self, auth_client, allow_entitlements, organization
    ):
        response = auth_client.post(
            KB_URL,
            {
                "name": "dup-file-kb",
                "file": [_upload("same.txt"), _upload("same.txt")],
            },
            format="multipart",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not KnowledgeBaseFile.objects.filter(name="dup-file-kb").exists()

    def test_upload_over_size_cap_is_rejected(
        self, mocker, auth_client, allow_entitlements
    ):
        mocker.patch(f"{VIEW}.calculate_total_size", return_value=MAX_KB_SIZE + 1)

        response = auth_client.post(
            KB_URL,
            {"name": "oversize-kb", "file": _upload()},
            format="multipart",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not KnowledgeBaseFile.objects.filter(name="oversize-kb").exists()

    def test_can_create_entitlement_denied_returns_403(self, mocker, auth_client):
        mocker.patch(
            f"{ENTITLEMENTS}.can_create",
            return_value=mocker.MagicMock(allowed=False, reason="KB quota reached"),
        )

        response = auth_client.post(
            KB_URL, {"name": "quota-kb", "file": _upload()}, format="multipart"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not KnowledgeBaseFile.objects.filter(name="quota-kb").exists()

    def test_check_feature_entitlement_denied_returns_403(self, mocker, auth_client):
        mocker.patch(
            f"{ENTITLEMENTS}.can_create",
            return_value=mocker.MagicMock(allowed=True, reason=""),
        )
        mocker.patch(
            f"{ENTITLEMENTS}.check_feature",
            return_value=mocker.MagicMock(allowed=False, reason="KB not in plan"),
        )

        response = auth_client.post(
            KB_URL, {"name": "unplanned-kb", "file": _upload()}, format="multipart"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not KnowledgeBaseFile.objects.filter(name="unplanned-kb").exists()

    @pytest.mark.parametrize(
        "call_log_row_factory",
        [
            pytest.param(lambda mocker: None, id="no-call-log-row"),
            pytest.param(
                lambda mocker: mocker.MagicMock(
                    status=APICallStatusChoices.RESOURCE_LIMIT.value
                ),
                id="resource-limit-status",
            ),
        ],
    )
    def test_resource_limit_returns_429_when_entitlements_absent(
        self, mocker, auth_client, call_log_row_factory
    ):
        """With no entitlements module the view falls back to cost metering."""
        mocker.patch.dict("sys.modules", {"ee.usage.services.entitlements": None})
        mocker.patch(
            f"{MODULE}.log_and_deduct_cost_for_resource_request",
            return_value=call_log_row_factory(mocker),
        )

        response = auth_client.post(
            KB_URL, {"name": "throttled-kb", "file": _upload()}, format="multipart"
        )

        assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert not KnowledgeBaseFile.objects.filter(name="throttled-kb").exists()

    def test_unreadable_files_are_reported_before_any_kb_is_created(
        self, mocker, auth_client, allow_entitlements
    ):
        mocker.patch(
            f"{VIEW}.validate_all_files",
            return_value={
                "valid": False,
                "files_with_issues": [
                    {"name": "broken.txt", "error": "Unable to upload broken.txt"}
                ],
            },
        )
        create_files = mocker.patch(f"{VIEW}.create_files_and_upload")

        response = auth_client.post(
            KB_URL,
            {"name": "unreadable-kb", "file": _upload("broken.txt")},
            format="multipart",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert "broken.txt" in json.dumps(body)
        create_files.assert_not_called()
        assert not KnowledgeBaseFile.objects.filter(name="unreadable-kb").exists()

    def test_duplicate_kb_name_is_rejected(
        self, auth_client, allow_entitlements, stub_upload_pipeline, organization
    ):
        KnowledgeBaseFile.objects.create(
            name="taken-name",
            organization=organization,
            status=StatusType.COMPLETED.value,
            created_by="Test User",
            size=12,
        )

        response = auth_client.post(
            KB_URL, {"name": "taken-name", "file": _upload()}, format="multipart"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            KnowledgeBaseFile.objects.filter(
                name="taken-name", organization=organization
            ).count()
            == 1
        )
        stub_upload_pipeline["schedule"].assert_not_called()


@pytest.mark.integration
@pytest.mark.api
class TestLegacyKbCreateHappyPath:
    def test_creates_kb_attaches_files_and_schedules_ingestion(
        self, auth_client, allow_entitlements, stub_upload_pipeline, organization
    ):
        response = auth_client.post(
            KB_URL, {"name": "brand-new-kb", "file": _upload()}, format="multipart"
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["detail"] == "Creating Knowledge Base"
        assert result["kb_name"] == "brand-new-kb"

        kb = KnowledgeBaseFile.objects.get(id=result["kb_id"])
        assert kb.organization_id == organization.id
        assert list(kb.files.values_list("id", flat=True)) == [
            stub_upload_pipeline["created_file"].id
        ]
        stub_upload_pipeline["schedule"].assert_called_once()

    def test_omitted_name_autogenerates_sequential_names(
        self, auth_client, allow_entitlements, stub_upload_pipeline, organization
    ):
        first = auth_client.post(KB_URL, {"file": _upload()}, format="multipart")

        assert first.status_code == status.HTTP_200_OK
        assert first.json()["result"]["kb_name"] == "Knowledge Base - 1"

        second = auth_client.post(KB_URL, {"file": _upload()}, format="multipart")

        assert second.status_code == status.HTTP_200_OK
        assert second.json()["result"]["kb_name"] == "Knowledge Base - 2"

    def test_kb_created_without_files_is_scoped_to_caller_org(
        self, auth_client, allow_entitlements, stub_upload_pipeline, organization
    ):
        response = auth_client.post(KB_URL, {"name": "empty-kb"}, format="multipart")

        assert response.status_code == status.HTTP_200_OK
        kb = KnowledgeBaseFile.objects.get(id=response.json()["result"]["kb_id"])
        assert kb.organization_id == organization.id
        assert kb.size == 0

    @pytest.mark.parametrize("body_format", ["json", "multipart"])
    def test_kb_created_without_files_waits_for_them(
        self, mocker, auth_client, allow_entitlements, body_format
    ):
        """``create_kb(name)`` of the SDK sends no files (as JSON); ``update_kb``
        adds them later. Until then nothing is being processed."""
        created = auth_client.post(KB_URL, {"name": "later"}, format=body_format)

        assert created.status_code == status.HTTP_200_OK
        assert created.json()["result"]["file_ids"] == []
        kb_id = created.json()["result"]["kb_id"]
        kb = KnowledgeBaseFile.objects.get(id=kb_id)
        assert kb.status == StatusType.NOT_STARTED.value
        table = auth_client.get(f"{KB_URL}get/").json()["result"]["table_data"]
        assert [(row["status"], row["files_uploaded"]) for row in table] == [
            ("NotStarted", 0)
        ]
        files = auth_client.post(f"{KB_URL}files/", {"kb_id": kb_id}, format="json")
        assert files.json()["result"]["status"] == "NotStarted"
        # Completed without files means "filled from a dataset": not this one.
        ready = auth_client.get(f"{KB_URL}list/", {"status": "indexed"})
        assert ready.json()["result"]["table_data"] == []

        added = _existing_file("added-later.txt")
        mocker.patch(
            f"{VIEW}.create_files_and_upload",
            return_value={"files": [str(added.id)], "file_metadata": {}},
        )
        updated = auth_client.patch(
            KB_URL, {"kb_id": kb_id, "file": _upload()}, format="multipart"
        )

        assert updated.status_code == status.HTTP_200_OK
        assert updated.json()["result"]["status"] == "Processing"

    def test_sdk_create_reports_kb_id_in_analytics_properties(
        self, mocker, auth_client, allow_entitlements, stub_upload_pipeline
    ):
        track = mocker.patch(f"{MODULE}.track_mixpanel_event")

        response = auth_client.post(
            KB_URL,
            {"name": "sdk-kb", "file": _upload()},
            format="multipart",
            HTTP_X_API_KEY="sdk-client",
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        track.assert_called_once()
        event, properties = track.call_args.args
        assert event == "SDK_kb_create"
        assert properties.get("kb_id") == str(result["kb_id"])
        assert properties.get("file_ids") == result["file_ids"]


@pytest.mark.integration
@pytest.mark.api
class TestLegacyKbCreateFromDataset:
    """``dataset_id``/``column_ids`` as an alternative source to ``file`` uploads."""

    def test_missing_dataset_is_rejected(
        self, auth_client, allow_entitlements, organization
    ):
        response = auth_client.post(
            KB_URL,
            {
                "name": "ghost-dataset-kb",
                "dataset_id": "00000000-0000-0000-0000-000000000000",
            },
            format="multipart",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not KnowledgeBaseFile.objects.filter(name="ghost-dataset-kb").exists()

    def test_no_columns_selected_is_rejected(
        self, auth_client, allow_entitlements, organization
    ):
        dataset, _column = _dataset_with_column(organization)

        response = auth_client.post(
            KB_URL,
            {"name": "no-columns-kb", "dataset_id": str(dataset.id)},
            format="multipart",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not KnowledgeBaseFile.objects.filter(name="no-columns-kb").exists()

    def test_column_from_another_dataset_is_rejected(
        self, auth_client, allow_entitlements, organization
    ):
        dataset, _column = _dataset_with_column(organization)
        _other_dataset, foreign_column = _dataset_with_column(
            organization, column_name="other"
        )

        response = auth_client.post(
            KB_URL,
            {
                "name": "wrong-column-kb",
                "dataset_id": str(dataset.id),
                "column_ids": [str(foreign_column.id)],
            },
            format="multipart",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not KnowledgeBaseFile.objects.filter(name="wrong-column-kb").exists()

    def test_creates_kb_with_no_files_and_schedules_dataset_ingestion(
        self, mocker, auth_client, allow_entitlements, organization
    ):
        # Posted as multipart, matching how the drawer actually submits this
        # (CreateKnowledgeBaseDrawer.jsx appends dataset_id/column_ids to a
        # FormData) — a JSON body would mask a QueryDict-only parsing bug.
        dataset, column = _dataset_with_column(organization)
        schedule = mocker.patch(f"{MODULE}.schedule_dataset_kb_ingestion_on_commit")

        response = auth_client.post(
            KB_URL,
            {
                "name": "dataset-sourced-kb",
                "dataset_id": str(dataset.id),
                "column_ids": [str(column.id)],
            },
            format="multipart",
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["file_ids"] == []

        kb = KnowledgeBaseFile.objects.get(id=result["kb_id"])
        assert kb.organization_id == organization.id
        assert kb.workspace_id == dataset.workspace_id
        # No cells for this column in this dataset, so no content to size.
        assert kb.size == 0
        assert kb.files.count() == 0

        # column_ids is a ListField(UUIDField) — validated_data holds UUID
        # objects, not the strings that were posted.
        schedule.assert_called_once_with(
            dataset.id, [column.id], kb.id, organization.id
        )

    def test_duplicate_column_ids_are_deduped_before_scheduling(
        self, mocker, auth_client, allow_entitlements, organization
    ):
        dataset, column = _dataset_with_column(organization)
        schedule = mocker.patch(f"{MODULE}.schedule_dataset_kb_ingestion_on_commit")

        response = auth_client.post(
            KB_URL,
            {
                "name": "dedup-columns-kb",
                "dataset_id": str(dataset.id),
                "column_ids": [str(column.id), str(column.id)],
            },
            format="multipart",
        )

        assert response.status_code == status.HTTP_200_OK
        kb = KnowledgeBaseFile.objects.get(id=response.json()["result"]["kb_id"])
        schedule.assert_called_once_with(
            dataset.id, [column.id], kb.id, organization.id
        )

    def test_kb_size_reflects_selected_column_content(
        self, mocker, auth_client, allow_entitlements, organization
    ):
        """size must come from the actual cell content, not stay pinned at 0
        (a create-time quota gate that reads kb.size would fail open otherwise)."""
        dataset, column = _dataset_with_column(organization)
        row = Row.objects.create(dataset=dataset, order=0)
        Cell.objects.create(
            dataset=dataset, column=column, row=row, value="twelve chars"
        )
        mocker.patch(f"{MODULE}.schedule_dataset_kb_ingestion_on_commit")

        response = auth_client.post(
            KB_URL,
            {
                "name": "sized-dataset-kb",
                "dataset_id": str(dataset.id),
                "column_ids": [str(column.id)],
            },
            format="multipart",
        )

        assert response.status_code == status.HTTP_200_OK
        kb = KnowledgeBaseFile.objects.get(id=response.json()["result"]["kb_id"])
        assert kb.size == len("twelve chars")

    def test_dataset_in_another_workspace_is_rejected(
        self, mocker, auth_client, allow_entitlements, organization, user, workspace
    ):
        """The picker is org-wide (GetDatasetsView), but indexing must stay
        workspace-scoped like every other dataset lookup in this file."""
        from accounts.models.workspace import Workspace

        other_workspace = Workspace.objects.create(
            name="other-workspace",
            organization=organization,
            is_default=False,
            created_by=user,
        )
        dataset, column = _dataset_with_column(organization, workspace=other_workspace)
        schedule = mocker.patch(f"{MODULE}.schedule_dataset_kb_ingestion_on_commit")

        response = auth_client.post(
            KB_URL,
            {
                "name": "cross-workspace-kb",
                "dataset_id": str(dataset.id),
                "column_ids": [str(column.id)],
            },
            format="multipart",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not KnowledgeBaseFile.objects.filter(name="cross-workspace-kb").exists()
        schedule.assert_not_called()

    def test_dataset_and_files_together_is_rejected(
        self, auth_client, allow_entitlements, organization
    ):
        dataset, column = _dataset_with_column(organization)

        response = auth_client.post(
            KB_URL,
            {
                "name": "mixed-source-kb",
                "dataset_id": str(dataset.id),
                "column_ids": [str(column.id)],
                "file": _upload(),
            },
            format="multipart",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not KnowledgeBaseFile.objects.filter(name="mixed-source-kb").exists()


@pytest.mark.integration
@pytest.mark.api
class TestLegacyKbSdkSnippet:
    """``GET /model-hub/knowledge-base/`` returns a copy-paste SDK snippet."""

    def test_create_branch_embeds_kb_name_and_create_call(self, auth_client):
        response = auth_client.get(KB_URL, {"name": "snippet-kb"})

        assert response.status_code == status.HTTP_200_OK
        code = response.json()["result"]["code"]
        assert 'client.create_kb(name="snippet-kb"' in code
        assert "from fi.kb.client import KnowledgeBase" in code

    def test_update_branch_is_selected_by_type_param(self, auth_client):
        response = auth_client.get(KB_URL, {"name": "snippet-kb", "type": "update"})

        assert response.status_code == status.HTTP_200_OK
        code = response.json()["result"]["code"]
        assert "create_kb(name=" not in code
        assert "snippet-kb" in code

    @pytest.mark.parametrize("kind", ["create", "update"])
    def test_snippet_runs_against_the_sdk_signatures(
        self, auth_client, monkeypatch, kind
    ):
        """The snippet is executed. The class copies the signatures of
        ``fi.kb.client.KnowledgeBase`` (futureagi-sdk), which is not installed
        here; its real ``__init__`` also hides unknown names in ``**kwargs``."""
        calls = []

        class KnowledgeBase:
            def __init__(
                self,
                kb_name=None,
                fi_api_key=None,
                fi_secret_key=None,
                fi_base_url=None,
            ):
                assert fi_api_key and fi_secret_key

            def create_kb(self, name=None, file_paths=None):
                calls.append(("create", name, None, file_paths))

            def update_kb(self, kb_name, new_name=None, file_paths=None):
                calls.append(("update", kb_name, new_name, file_paths))

        client_module = types.ModuleType("fi.kb.client")
        client_module.__dict__["KnowledgeBase"] = KnowledgeBase
        monkeypatch.setitem(sys.modules, "fi", types.ModuleType("fi"))
        monkeypatch.setitem(sys.modules, "fi.kb", types.ModuleType("fi.kb"))
        monkeypatch.setitem(sys.modules, "fi.kb.client", client_module)

        response = auth_client.get(KB_URL, {"name": "snippet-kb", "type": kind})
        exec(response.json()["result"]["code"], {})  # noqa: S102

        new_name = "UPDATED_KB_NAME" if kind == "update" else None
        assert calls == [
            (kind, "snippet-kb", new_name, ["PATH_TO_FILE_1", "PATH_TO_FILE_2"])
        ]

    def test_defaults_to_create_branch_without_type(self, auth_client):
        default = auth_client.get(KB_URL, {"name": "snippet-kb"})
        explicit = auth_client.get(KB_URL, {"name": "snippet-kb", "type": "create"})

        assert default.json()["result"]["code"] == explicit.json()["result"]["code"]


@pytest.mark.requires_ee
@pytest.mark.integration
@pytest.mark.api
class TestKbFileStorageUsage:
    """A file is billed once its rows are stored, under an id of its own."""

    @pytest.fixture
    def refused(self, mocker, allow_entitlements):
        """The names of the files that storage refuses."""
        names: set[str] = set()

        def put(object_key, data, length, **kwargs):
            if data.getvalue().decode() in names:
                raise OSError("storage refused the file")
            return "bucket"

        mocker.patch("tfc.utils.storage.get_storage_client")
        mocker.patch("tfc.utils.storage.put_private_object", side_effect=put)
        mocker.patch(
            "tfc.utils.storage.get_object_url", return_value="https://storage.test/1"
        )
        mocker.patch(f"{MODULE}.schedule_kb_ingestion_on_commit")
        return names

    @pytest.fixture
    def events(self, monkeypatch):
        seen: list = []
        monkeypatch.setattr("ee.usage.services.emitter.emit", seen.append)
        return seen

    def _send(self, send, capture, data, contents):
        files = [
            _upload(f"{index}.txt", content.encode())
            for index, content in enumerate(contents)
        ]
        with capture(execute=True):
            return send(KB_URL, {**data, "file": files}, format="multipart")

    def test_a_create_that_fails_bills_nothing_and_the_next_one_each_file_once(
        self, auth_client, refused, events, django_capture_on_commit_callbacks
    ):
        contents = ["first file", "second", "third one"]
        create = (auth_client.post, django_capture_on_commit_callbacks)
        refused.add("third one")

        response = self._send(*create, {"name": "metered-kb"}, contents)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not KnowledgeBaseFile.objects.filter(name="metered-kb").exists()
        assert events == []

        refused.clear()
        response = self._send(*create, {"name": "metered-kb"}, contents)
        assert response.status_code == status.HTTP_200_OK, response.content
        assert [event.amount for event in events] == [len(c) for c in contents]
        assert {event.event_type for event in events} == {"kb_storage"}
        result = response.json()["result"]
        assert {e.properties["kb_id"] for e in events} == {str(result["kb_id"])}
        assert [event.event_id for event in events] == [
            str(uuid.uuid5(uuid.NAMESPACE_URL, f"futureagi:kb-file:{file_id}"))
            for file_id in result["file_ids"]
        ]

    def test_files_added_to_a_knowledge_base_are_billed_when_they_are_kept(
        self,
        auth_client,
        organization,
        refused,
        events,
        django_capture_on_commit_callbacks,
    ):
        kb = KnowledgeBaseFile.objects.create(
            name="grown-kb", organization=organization, created_by="Test User", size=0
        )
        add = (auth_client.patch, django_capture_on_commit_callbacks)
        refused.add("second")

        response = self._send(*add, {"kb_id": str(kb.id)}, ["first file", "second"])
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert events == []

        refused.clear()
        response = self._send(*add, {"kb_id": str(kb.id)}, ["first file", "second"])
        assert response.status_code == status.HTTP_200_OK, response.content
        assert [event.amount for event in events] == [10, 6]
