import io
import uuid
import zlib
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZIP_BZIP2, ZIP_DEFLATED, ZipFile, ZipInfo

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from minio.error import MinioException
from structlog.testing import capture_logs
from urllib3.exceptions import MaxRetryError

from ee.falcon_ai import views as falcon_views
from ee.falcon_ai.file_text import split_note
from ee.falcon_ai.models import (
    Conversation,
    FalconFile,
    FalconMemory,
    MCPConnector,
    Message,
    Skill,
)
from ee.falcon_ai.tools.context.save_memory import SaveMemoryTool
from tfc.utils import storage_client
from tfc.utils.storage_client import storage_http_client


class FakeStorageSDK:
    """Stands in for the Minio SDK class behind get_storage_client()."""

    instances = []
    put_error = None

    def __init__(
        self,
        endpoint,
        access_key="",
        secret_key="",
        region=None,
        secure=True,
        http_client=None,
    ):
        self.endpoint = endpoint
        self.access_key = access_key
        self.secret_key = secret_key
        self.secure = secure
        self.http_client = http_client
        self.bucket_exists_calls = []
        self.put_calls = []
        self.presign_calls = []
        self.__class__.instances.append(self)

    def bucket_exists(self, bucket):
        self.bucket_exists_calls.append(bucket)
        return True

    def get_bucket_policy(self, bucket):
        return '{"Statement": []}'

    def put_object(
        self,
        bucket_name,
        object_name,
        data,
        length,
        content_type="application/octet-stream",
        metadata=None,
    ):
        if self.put_error is not None:
            raise self.put_error
        self.put_calls.append(
            {
                "bucket": bucket_name,
                "object_key": object_name,
                "data": data.read(),
                "size": length,
                "content_type": content_type,
                "metadata": metadata,
            }
        )

    def presigned_get_object(
        self, bucket, object_key, expires=None, response_headers=None
    ):
        self.presign_calls.append(
            {
                "bucket": bucket,
                "object_key": object_key,
                "expires": expires,
                "response_headers": response_headers,
            }
        )
        scheme = "https" if self.secure else "http"
        return (
            f"{scheme}://{self.endpoint}/{bucket}/{object_key}"
            "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature=fake"
        )


@pytest.mark.django_db
class TestConversationListView:
    URL = "/falcon-ai/conversations/"

    def test_list_empty(self, auth_client):
        resp = auth_client.get(self.URL)
        assert resp.status_code == 200
        assert resp.data["status"] is True
        assert resp.data["results"] == []

    def test_list_with_conversations(self, auth_client, conversation):
        resp = auth_client.get(self.URL)
        assert resp.status_code == 200
        assert len(resp.data["results"]) == 1
        assert resp.data["results"][0]["title"] == "Test Conversation"

    def test_list_includes_message_count(self, auth_client, conversation):
        Message.objects.create(conversation=conversation, role="user", content="Hi")
        Message.objects.create(
            conversation=conversation, role="assistant", content="Hey"
        )
        resp = auth_client.get(self.URL)
        assert resp.data["results"][0]["message_count"] == 2

    def test_create_conversation_with_title(self, auth_client):
        resp = auth_client.post(self.URL, {"title": "My Chat"})
        assert resp.status_code == 201
        assert resp.data["status"] is True
        assert resp.data["result"]["title"] == "My Chat"

    def test_create_conversation_default_title(self, auth_client):
        resp = auth_client.post(self.URL, {})
        assert resp.status_code == 201
        assert resp.data["result"]["title"] == "New conversation"

    def test_create_conversation_with_context_page(self, auth_client):
        resp = auth_client.post(
            self.URL, {"title": "From Data", "context_page": "/dashboard/data"}
        )
        assert resp.status_code == 201
        assert resp.data["result"]["context_page"] == "/dashboard/data"

    def test_create_rejects_unknown_fields(self, auth_client):
        resp = auth_client.post(
            self.URL,
            {"title": "My Chat", "displayName": "legacy alias"},
            format="json",
        )
        assert resp.status_code == 400

    def test_create_rejects_invalid_title_shape(self, auth_client):
        resp = auth_client.post(
            self.URL,
            {"title": {"bad": "shape"}},
            format="json",
        )
        assert resp.status_code == 400
        assert Conversation.objects.count() == 0

    def test_unauthenticated_request(self, api_client):
        resp = api_client.get(self.URL)
        assert resp.status_code in (401, 403)


@pytest.mark.django_db
class TestConversationDetailView:
    def _url(self, conv_id):
        return f"/falcon-ai/conversations/{conv_id}/"

    def test_get_conversation(self, auth_client, conversation):
        resp = auth_client.get(self._url(conversation.id))
        assert resp.status_code == 200
        assert resp.data["status"] is True
        assert resp.data["result"]["id"] == str(conversation.id)

    def test_get_conversation_with_messages(self, auth_client, conversation, message):
        resp = auth_client.get(self._url(conversation.id))
        assert len(resp.data["result"]["messages"]) == 1
        assert resp.data["result"]["messages"][0]["role"] == "assistant"

    def test_get_nonexistent_conversation(self, auth_client):
        fake_id = uuid.uuid4()
        resp = auth_client.get(self._url(fake_id))
        assert resp.status_code == 404
        assert resp.data["status"] is False
        assert resp.data["type"] == "not_found"
        assert resp.data["code"] == "not_found"
        assert resp.data["detail"] == "Conversation not found"

    def test_rename_conversation(self, auth_client, conversation):
        resp = auth_client.patch(self._url(conversation.id), {"title": "Renamed"})
        assert resp.status_code == 200
        assert resp.data["result"]["title"] == "Renamed"
        conversation.refresh_from_db()
        assert conversation.title == "Renamed"

    def test_rename_rejects_unknown_fields(self, auth_client, conversation):
        resp = auth_client.patch(
            self._url(conversation.id),
            {"title": "Renamed", "displayName": "legacy alias"},
            format="json",
        )
        assert resp.status_code == 400
        conversation.refresh_from_db()
        assert conversation.title == "Test Conversation"

    def test_rename_rejects_invalid_title_shape(self, auth_client, conversation):
        resp = auth_client.patch(
            self._url(conversation.id),
            {"title": {"bad": "shape"}},
            format="json",
        )
        assert resp.status_code == 400
        conversation.refresh_from_db()
        assert conversation.title == "Test Conversation"

    def test_delete_conversation(self, auth_client, conversation):
        resp = auth_client.delete(self._url(conversation.id))
        assert resp.status_code == 204
        # Should be soft-deleted
        assert not Conversation.objects.filter(id=conversation.id).exists()
        assert Conversation.all_objects.filter(id=conversation.id).exists()

    def test_workspace_isolation(self, auth_client, user):
        """User cannot access conversations from a different organization."""
        from accounts.models.organization import Organization
        from accounts.models.workspace import Workspace

        other_org = Organization.objects.create(name="Other Org")
        other_ws = Workspace.objects.create(
            name="Other WS",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        other_conv = Conversation.no_workspace_objects.create(
            user=user,  # same user but different org
            organization=other_org,
            workspace=other_ws,
            title="Other Org Conv",
        )
        resp = auth_client.get(f"/falcon-ai/conversations/{other_conv.id}/")
        assert resp.status_code == 404

    def test_same_org_other_workspace_isolation(self, auth_client, user):
        """User cannot access conversations from another active workspace."""
        from accounts.models.workspace import Workspace

        other_ws = Workspace.objects.create(
            name="Other Same Org WS",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_conv = Conversation.no_workspace_objects.create(
            user=user,
            organization=user.organization,
            workspace=other_ws,
            title="Other Workspace Conv",
        )
        message = Message.objects.create(
            conversation=other_conv,
            role="assistant",
            content="Other workspace response",
        )

        resp = auth_client.get(f"/falcon-ai/conversations/{other_conv.id}/")
        assert resp.status_code == 404

        stream_resp = auth_client.get(
            f"/falcon-ai/conversations/{other_conv.id}/stream-status/"
        )
        assert stream_resp.status_code == 404

        feedback_resp = auth_client.post(
            f"/falcon-ai/messages/{message.id}/feedback/",
            {"feedback": "thumbs_up"},
        )
        assert feedback_resp.status_code == 404


@pytest.mark.django_db
class TestMessageFeedbackView:
    def _url(self, msg_id):
        return f"/falcon-ai/messages/{msg_id}/feedback/"

    def test_submit_feedback(self, auth_client, message):
        resp = auth_client.post(self._url(message.id), {"feedback": "thumbs_down"})
        assert resp.status_code == 200
        assert resp.data["status"] is True
        assert resp.data["result"]["feedback"] == "thumbs_down"
        message.refresh_from_db()
        assert message.feedback == "thumbs_down"

    def test_clear_feedback(self, auth_client, message):
        message.feedback = "thumbs_down"
        message.save()
        resp = auth_client.post(self._url(message.id), {"feedback": ""})
        assert resp.status_code == 200
        message.refresh_from_db()
        assert message.feedback == ""

    def test_invalid_feedback_value(self, auth_client, message):
        resp = auth_client.post(self._url(message.id), {"feedback": "invalid_value"})
        assert resp.status_code == 400

    def test_rejects_unknown_feedback_field(self, auth_client, message):
        resp = auth_client.post(
            self._url(message.id),
            {"feedback": "thumbs_up", "legacy_extra": True},
        )
        assert resp.status_code == 400
        assert resp.data["details"]["legacy_extra"] == ["Unknown field."]

    def test_nonexistent_message(self, auth_client):
        fake_id = uuid.uuid4()
        resp = auth_client.post(self._url(fake_id), {"feedback": "thumbs_down"})
        assert resp.status_code == 404
        assert resp.data["status"] is False
        assert resp.data["type"] == "not_found"
        assert resp.data["code"] == "not_found"
        assert resp.data["detail"] == "Message not found"


@pytest.mark.django_db
class TestFileUploadView:
    URL = "/falcon-ai/files/upload/"

    @pytest.fixture
    def storage(self, monkeypatch):
        """The app's shared storage client, with a recording SDK fake.

        A client Falcon builds itself (minio.Minio) fails the test instead of
        trying to reach a storage host that the deployment does not have.
        """
        for name in (
            "MINIO_ENDPOINT",
            "S3_ENDPOINT",
            "S3_ENDPOINT_URL",
            "S3_SECURE",
            "MINIO_URL",
            "MINIO_ROOT_USER",
            "MINIO_ROOT_PASSWORD",
        ):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("S3_ACCESS_KEY", "synthetic-s3-access")
        monkeypatch.setenv("S3_SECRET_KEY", "synthetic-s3-secret")
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
        monkeypatch.setenv("GCS_HMAC_ACCESS_KEY", "synthetic-gcs-access")
        monkeypatch.setenv("GCS_HMAC_SECRET_KEY", "synthetic-gcs-secret")
        FakeStorageSDK.instances = []
        monkeypatch.setattr(storage_client, "Minio", FakeStorageSDK)
        monkeypatch.setattr(
            "minio.Minio",
            Mock(side_effect=AssertionError("Falcon built its own storage client")),
        )
        storage_client.reset_storage_client()
        yield storage_client
        storage_client.reset_storage_client()

    @pytest.mark.parametrize(
        ("backend", "endpoint", "access_key", "secure", "checks_bucket"),
        [
            ("s3", "s3.amazonaws.com", "synthetic-s3-access", True, True),
            # The bucket is provisioned with IAM; no bucket calls on GCS.
            ("gcs", "storage.googleapis.com", "synthetic-gcs-access", True, False),
        ],
    )
    def test_upload_uses_the_platform_storage_backend(
        self,
        auth_client,
        settings,
        monkeypatch,
        storage,
        backend,
        endpoint,
        access_key,
        secure,
        checks_bucket,
    ):
        """No MinIO endpoint is configured in a hosted deployment: the upload
        goes to the backend STORAGE_BACKEND names, never to minio:9000."""
        from tfc.settings.settings import UPLOAD_BUCKET_NAME
        from tfc.utils.private_storage import reset_private_storage_state

        reset_private_storage_state()
        monkeypatch.setattr(storage, "STORAGE_BACKEND", backend)
        expected_bucket = UPLOAD_BUCKET_NAME
        if backend == "gcs":
            expected_bucket = "fi-content-private"
            settings.PRIVATE_STORAGE_BUCKET = expected_bucket
        else:
            settings.PRIVATE_STORAGE_BUCKET = ""
        upload = SimpleUploadedFile(
            "falcon notes.txt",
            b"Falcon file upload text",
            content_type="application/octet-stream",
        )

        resp = auth_client.post(self.URL, {"file": upload}, format="multipart")

        assert resp.status_code == 201
        assert resp["X-Content-Type-Options"] == "nosniff"
        assert resp.data["result"]["name"] == "falcon notes.txt"
        assert resp.data["result"]["content_type"] == "text/plain"
        falcon_file = FalconFile.objects.get(id=resp.data["result"]["id"])
        assert falcon_file.text_content == "Falcon file upload text"
        assert falcon_file.storage_key.endswith("/falcon notes.txt")
        expected_url = storage.get_object_url(expected_bucket, falcon_file.storage_key)
        assert falcon_file.storage_url == expected_url
        assert resp.data["result"]["url"] == f"/falcon-ai/files/{falcon_file.id}/"
        [client] = FakeStorageSDK.instances
        assert client.endpoint == endpoint
        assert client.access_key == access_key
        assert client.secure is secure
        # The proxy-aware transport the app's own storage client uses.
        assert type(client.http_client) is type(storage_http_client())
        assert client.bucket_exists_calls == (
            [expected_bucket] if checks_bucket else []
        )
        [put] = client.put_calls
        assert put["bucket"] == expected_bucket
        assert put["object_key"] == falcon_file.storage_key
        assert put["data"] == b"Falcon file upload text"
        assert put["content_type"] == "text/plain"
        assert client.presign_calls == []

    @pytest.mark.parametrize(
        ("endpoint", "public_url", "host", "secure", "base_url"),
        [
            ("minio:9000", "http://localhost:9005", "minio:9000", False, None),
            ("localhost:9000", "http://localhost:9005", "localhost:9000", False, None),
            # MINIO_URL's path prefix stays in Falcon's URLs, as it always has.
            (
                "http://minio:9000",
                "http://localhost:29005/storage",
                "minio:9000",
                False,
                "http://localhost:29005/storage",
            ),
            (
                "http://minio:9000/",
                "http://localhost:29005/",
                "minio:9000",
                False,
                "http://localhost:29005",
            ),
            # A trailing newline, as a secret file or YAML block scalar leaves.
            (
                "http://minio:9000\n",
                "http://localhost:29005\n",
                "minio:9000",
                False,
                "http://localhost:29005",
            ),
            (
                "https://storage.example.test:9443/prefix",
                "https://storage.example.test/minio/",
                "storage.example.test:9443",
                True,
                "https://storage.example.test/minio",
            ),
        ],
    )
    def test_self_hosted_minio_upload_keeps_its_endpoint_forms(
        self,
        auth_client,
        monkeypatch,
        storage,
        endpoint,
        public_url,
        host,
        secure,
        base_url,
    ):
        from tfc.settings.settings import UPLOAD_BUCKET_NAME

        monkeypatch.setattr(storage, "STORAGE_BACKEND", "minio")
        monkeypatch.setenv("S3_ENDPOINT_URL", endpoint)
        monkeypatch.setattr("tfc.settings.settings.MINIO_URL", public_url)
        upload = SimpleUploadedFile(
            "notes.txt", b"Synthetic notes", content_type="text/plain"
        )

        resp = auth_client.post(self.URL, {"file": upload}, format="multipart")

        assert resp.status_code == 201
        assert resp["X-Content-Type-Options"] == "nosniff"
        falcon_file = FalconFile.objects.get(id=resp.data["result"]["id"])
        expected_url = (
            f"{base_url or public_url}/{UPLOAD_BUCKET_NAME}/{falcon_file.storage_key}"
        )
        assert resp.data["result"]["url"] == f"/falcon-ai/files/{falcon_file.id}/"
        assert falcon_file.storage_url == expected_url
        client = FakeStorageSDK.instances[0]
        assert client.endpoint == host
        assert client.access_key == "synthetic-s3-access"
        assert client.secure is secure
        assert client.bucket_exists_calls == [UPLOAD_BUCKET_NAME]
        assert len(client.put_calls) == 1
        assert client.presign_calls == []

    @pytest.mark.parametrize("setting", ["S3_ENDPOINT", "S3_ENDPOINT_URL", "MINIO_URL"])
    @pytest.mark.parametrize(
        "endpoint", ["", "http://", "minio:bad", "http://user:secret@storage.example"]
    )
    def test_invalid_storage_configuration_is_logged_without_creating_file(
        self, auth_client, monkeypatch, storage, setting, endpoint
    ):
        monkeypatch.setattr(storage, "STORAGE_BACKEND", "minio")
        monkeypatch.setenv("S3_ENDPOINT_URL", "http://minio:9000")
        failing_setting = setting
        if setting == "MINIO_URL":
            monkeypatch.setattr("tfc.settings.settings.MINIO_URL", endpoint)
        else:
            monkeypatch.setenv(setting, endpoint)
            if setting == "S3_ENDPOINT" and not endpoint:
                # An empty S3_ENDPOINT falls through to S3_ENDPOINT_URL.
                monkeypatch.setenv("S3_ENDPOINT_URL", "")
                failing_setting = "S3_ENDPOINT_URL"
        upload = SimpleUploadedFile(
            "notes.txt", b"Synthetic notes", content_type="text/plain"
        )

        with capture_logs() as logs:
            resp = auth_client.post(self.URL, {"file": upload}, format="multipart")

        # A server-side misconfiguration, not a client validation error.
        assert resp.status_code == 503
        assert resp.data["status"] is False
        assert resp.data["type"] == "service_unavailable"
        assert resp.data["code"] == "storage_configuration_error"
        assert resp.data["detail"] == (
            "File upload failed because the server storage endpoint is not configured "
            "correctly. Contact your administrator."
        )
        assert FalconFile.objects.count() == 0
        assert not any(client.put_calls for client in FakeStorageSDK.instances)
        errors = [
            row
            for row in logs
            if row["event"] == "falcon_upload_storage_configuration_error"
        ]
        assert len(errors) == 1
        assert errors[0]["log_level"] == "error"
        # Name the setting an administrator has to fix, never its value.
        assert errors[0]["setting"] == failing_setting
        assert errors[0]["reason"] == (
            "Storage endpoint must be a host[:port] or an HTTP(S) URL"
        )
        assert "secret" not in str(errors)
        assert "secret" not in str(resp.data)
        assert not errors[0].get("exc_info")

    @pytest.mark.parametrize(
        "error",
        [
            MaxRetryError(None, "https://storage.example.test/bucket/key"),
            MinioException("synthetic storage failure"),
        ],
        ids=["unreachable", "storage-error"],
    )
    def test_storage_outage_returns_503_without_creating_file(
        self, auth_client, monkeypatch, storage, error
    ):
        monkeypatch.setattr(storage, "STORAGE_BACKEND", "s3")
        monkeypatch.setattr(FakeStorageSDK, "put_error", error)
        upload = SimpleUploadedFile(
            "notes.txt", b"Synthetic notes", content_type="text/plain"
        )

        with capture_logs() as logs:
            resp = auth_client.post(self.URL, {"file": upload}, format="multipart")

        assert resp.status_code == 503
        assert resp.data["type"] == "service_unavailable"
        assert resp.data["code"] == "storage_unavailable"
        assert resp.data["detail"] == (
            "File upload failed because file storage is unavailable. Try again later."
        )
        assert FalconFile.objects.count() == 0
        warnings = [
            row for row in logs if row["event"] == "falcon_upload_storage_unavailable"
        ]
        assert len(warnings) == 1
        assert warnings[0]["log_level"] == "warning"
        assert warnings[0]["error_type"] == type(error).__name__
        assert not warnings[0].get("exc_info")
        assert "storage.example.test" not in str(warnings)

    def test_upload_rejects_unsupported_type(self, auth_client):
        upload = SimpleUploadedFile(
            "payload.bin",
            b"plain bytes",
            content_type="application/octet-stream",
        )
        resp = auth_client.post(self.URL, {"file": upload}, format="multipart")

        assert resp.status_code == 400
        assert FalconFile.objects.count() == 0

    def test_upload_rejects_html_behind_a_byte_order_mark(self, auth_client):
        upload = SimpleUploadedFile(
            "notes.txt",
            b"\xef\xbb\xbf<html><script>alert(1)</script></html>",
            content_type="text/plain",
        )
        resp = auth_client.post(self.URL, {"file": upload}, format="multipart")

        assert resp.status_code == 400
        assert FalconFile.objects.count() == 0

    def test_upload_rejects_dangerous_signature(self, auth_client):
        upload = SimpleUploadedFile(
            "script.txt",
            b"#!/bin/sh\necho unsafe\n",
            content_type="text/plain",
        )
        resp = auth_client.post(self.URL, {"file": upload}, format="multipart")

        assert resp.status_code == 400
        assert FalconFile.objects.count() == 0

    @staticmethod
    def _minimal_zip_bytes(entries: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with ZipFile(buf, "w", compression=ZIP_DEFLATED) as archive:
            for name, payload in entries.items():
                archive.writestr(name, payload)
        return buf.getvalue()

    @staticmethod
    def _small_xlsx_bytes() -> bytes:
        from openpyxl import Workbook

        book = Workbook(write_only=True)
        first = book.create_sheet("First")
        first.append(["col1", "col2"])
        first.append(["alpha" * 20, "beta"])
        second = book.create_sheet("Second")
        second.append(["other"])
        second.append(["gamma"])
        buf = io.BytesIO()
        book.save(buf)
        book.close()
        return buf.getvalue()

    @staticmethod
    def _small_docx_bytes() -> bytes:
        import docx

        doc = docx.Document()
        doc.add_paragraph(f"First paragraph {'x' * 60}")
        doc.add_paragraph("   ")
        doc.add_paragraph("Second paragraph")
        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()

    def test_commented_xlsx_counts_vml_bytes_but_parses_only_xml(
        self, auth_client, monkeypatch, storage
    ):
        from openpyxl import Workbook
        from openpyxl.comments import Comment

        monkeypatch.setattr(storage, "STORAGE_BACKEND", "s3")
        book = Workbook()
        sheet = book.active
        assert sheet is not None
        sheet["A1"] = "Quarterly total"
        sheet["A1"].comment = Comment("Approved", "Finance")
        buf = io.BytesIO()
        book.save(buf)
        book.close()
        raw = buf.getvalue()
        with ZipFile(io.BytesIO(raw)) as archive:
            parts = archive.infolist()
            vml = [p for p in parts if p.filename.endswith(".vml")]
            assert len(vml) == 1
            expanded = sum(p.file_size for p in parts)

        parse = Mock(wraps=falcon_views.iterparse)
        monkeypatch.setattr(falcon_views, "iterparse", parse)
        upload = SimpleUploadedFile(
            "report.xlsx",
            raw,
            content_type=falcon_views.FileUploadView.XLSX_CONTENT_TYPE,
        )
        resp = auth_client.post(self.URL, {"file": upload}, format="multipart")
        assert resp.status_code == 201
        saved = FalconFile.objects.get(id=resp.data["result"]["id"])
        assert "Quarterly total" in saved.text_content
        parsed = {call.args[0].name for call in parse.call_args_list}
        assert vml[0].filename not in parsed
        assert any("comment" in name and name.endswith(".xml") for name in parsed)

        with pytest.raises(falcon_views._OfficeArchiveError, match="expanded size"):
            falcon_views._prepare_office_archive(
                raw,
                max_expanded_bytes=expanded - vml[0].file_size,
                max_parts=len(parts),
                max_xml_elements=500_000,
                max_xml_depth=128,
            )

    @pytest.mark.parametrize(
        "declaration",
        ['Default Extension="part"', 'Override PartName="/xl/data.part"'],
    )
    def test_manifest_assigns_worksheet_budget_by_type(self, declaration):
        namespace = "http://schemas.openxmlformats.org/package/2006/content-types"
        manifest = (
            f'<Types xmlns="{namespace}">'
            f'<{declaration} ContentType="{falcon_views._WORKSHEET_TYPE}"/>'
            "</Types>"
        )
        raw = self._minimal_zip_bytes(
            {
                "xl/data.part": b"<worksheet><sheetData><row/></sheetData></worksheet>",
                "[Content_Types].xml": manifest.encode(),
            }
        )
        limits = {
            "max_expanded_bytes": 1024,
            "max_parts": 2,
            "max_xml_depth": 3,
            "max_xml_elements": 2,
        }
        with falcon_views._prepare_office_archive(
            raw, max_worksheet_elements=3, **limits
        ) as verified:
            with ZipFile(verified) as archive:
                assert "xl/data.part" in archive.namelist()
        with pytest.raises(falcon_views._OfficeArchiveError, match="element limit"):
            falcon_views._prepare_office_archive(
                raw, max_worksheet_elements=2, **limits
            )

    @pytest.mark.parametrize("match_by", ["content_type", "workbook_rel"])
    def test_shared_strings_uses_worksheet_budget_and_enforces_cap(self, match_by):
        from openpyxl import load_workbook

        ct_ns = "http://schemas.openxmlformats.org/package/2006/content-types"
        rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
        ss_rel = (
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
            "sharedStrings"
        )
        ws_rel = (
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
            "worksheet"
        )
        wb_rel = (
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
            "officeDocument"
        )
        main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

        # 6 unique strings -> 1 <sst> + 6 <si> + 6 <t> = 13 XML elements in sharedStrings.xml.
        # Exceeds max_xml_elements=10 while fitting within max_worksheet_elements=25.
        shared_strings = (
            f'<sst xmlns="{main_ns}" count="6" uniqueCount="6">'
            + "".join(f"<si><t>item-{i}</t></si>" for i in range(6))
            + "</sst>"
        ).encode()
        sheet = (
            f'<worksheet xmlns="{main_ns}"><sheetData>'
            '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
            "</sheetData></worksheet>"
        ).encode()  # 5 elements
        workbook = (
            f'<workbook xmlns="{main_ns}" xmlns:r="{r_ns}">'
            '<sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets>'
            "</workbook>"
        ).encode()  # 3 elements
        root_rels = (
            f'<Relationships xmlns="{rel_ns}">'
            f'<Relationship Id="rId1" Type="{wb_rel}" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ).encode()  # 2 elements
        wb_rels = (
            f'<Relationships xmlns="{rel_ns}">'
            f'<Relationship Id="rId1" Type="{ws_rel}" Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="rId2" Type="{ss_rel}" Target="sharedStrings.xml"/>'
            "</Relationships>"
        ).encode()  # 3 elements

        if match_by == "content_type":
            ss_override = (
                '<Override PartName="/xl/sharedStrings.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.'
                'spreadsheetml.sharedStrings+xml"/>'
            )
            wb_rels_payload = (
                f'<Relationships xmlns="{rel_ns}">'
                f'<Relationship Id="rId1" Type="{ws_rel}" Target="worksheets/sheet1.xml"/>'
                "</Relationships>"
            ).encode()
        else:
            ss_override = ""
            wb_rels_payload = wb_rels

        manifest = (
            f'<Types xmlns="{ct_ns}">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            f"{ss_override}"
            "</Types>"
        ).encode()

        raw = self._minimal_zip_bytes(
            {
                "[Content_Types].xml": manifest,
                "_rels/.rels": root_rels,
                "xl/workbook.xml": workbook,
                "xl/_rels/workbook.xml.rels": wb_rels_payload,
                "xl/worksheets/sheet1.xml": sheet,
                "xl/sharedStrings.xml": shared_strings,
            }
        )
        # Metadata parts (manifest + 2 rels + workbook) take <= 14 elements;
        # sharedStrings (13) + sheet1 (5) = 18 elements.
        # Set max_xml_elements=16 so metadata fits, while sharedStrings would fail
        # if charged to max_xml_elements (14 + 13 = 27 > 16).
        limits = {
            "max_expanded_bytes": 64 * 1024,
            "max_parts": 10,
            "max_xml_depth": 16,
            "max_xml_elements": 16,
        }
        with falcon_views._prepare_office_archive(
            raw, max_worksheet_elements=20, **limits
        ) as verified:
            if match_by == "content_type":
                wb = load_workbook(verified, read_only=True, data_only=True)
                try:
                    assert list(wb["Data"].iter_rows(values_only=True)) == [("item-0",)]
                finally:
                    wb.close()
            else:
                with ZipFile(verified) as archive:
                    assert "xl/sharedStrings.xml" in archive.namelist()

        # Metadata parts (e.g. xl/styles.xml) must remain under max_xml_elements.
        with_bloated_meta = self._minimal_zip_bytes(
            {
                "[Content_Types].xml": manifest,
                "_rels/.rels": root_rels,
                "xl/workbook.xml": workbook,
                "xl/_rels/workbook.xml.rels": wb_rels_payload,
                "xl/worksheets/sheet1.xml": sheet,
                "xl/sharedStrings.xml": shared_strings,
                "xl/styles.xml": (
                    "<styleSheet>" + "<xf/>" * 8 + "</styleSheet>"
                ).encode(),
            }
        )
        with pytest.raises(falcon_views._OfficeArchiveError, match="element limit"):
            falcon_views._prepare_office_archive(
                with_bloated_meta, max_worksheet_elements=20, **limits
            )

        # Exceeding the shared worksheet budget (18 > 17) must still be rejected.
        with pytest.raises(falcon_views._OfficeArchiveError, match="element limit"):
            falcon_views._prepare_office_archive(
                raw, max_worksheet_elements=17, **limits
            )

        # Non-XLSX uploads (max_worksheet_elements=0) must keep sharedStrings under max_xml_elements.
        with pytest.raises(falcon_views._OfficeArchiveError, match="element limit"):
            falcon_views._prepare_office_archive(
                raw, max_worksheet_elements=0, **limits
            )

    def test_archive_directory_limits(self):
        first = ZipInfo("word/document.xml")
        second = ZipInfo("word/styles.xml")
        validate = falcon_views._validate_office_parts
        error = falcon_views._OfficeArchiveError
        with pytest.raises(error, match="too many archive entries"):
            validate([first, second], max_parts=1, max_expanded_bytes=1024)
        with pytest.raises(error, match="duplicate archive entries"):
            validate([first, first], max_parts=2, max_expanded_bytes=1024)
        second.compress_type = ZIP_BZIP2
        with pytest.raises(error, match="compression"):
            validate([second], max_parts=1, max_expanded_bytes=1024)

    def test_workbook_reads_each_sheet_part_once_within_row_budget(self):
        sheet = Mock(_worksheet_path="xl/worksheets/sheet1.xml")
        sheet.iter_rows.return_value = [("one",)]
        next_sheet = Mock(_worksheet_path="xl/worksheets/sheet2.xml")
        next_sheet.iter_rows.return_value = [("two",)]
        last = Mock(_worksheet_path="xl/worksheets/sheet3.xml")
        sheets = {"One": sheet, "Alias": sheet, "Two": next_sheet, "Three": last}
        book = Mock(sheetnames=list(sheets))
        book.__getitem__ = Mock(side_effect=sheets.__getitem__)

        text = falcon_views._extract_xlsx_text(
            book,
            max_chars=1000,
            max_rows_per_sheet=10,
            max_total_rows=2,
            max_sheets=4,
            max_cells=100,
            max_seconds=60,
        )

        assert split_note(text) == (
            "## Sheet: One\none\n\n## Sheet: Two\ntwo",
            # Nobody said how many rows the sheets have, and the budget ended here.
            "Of sheet Two the first 1 rows were kept. "
            "1 more sheets were not kept: Three.",
        )
        sheet.iter_rows.assert_called_once_with(
            max_row=2, max_col=None, values_only=True
        )
        next_sheet.iter_rows.assert_called_once_with(
            max_row=1, max_col=None, values_only=True
        )
        last.iter_rows.assert_not_called()

    @pytest.mark.parametrize(
        ("target", "error"),
        [
            ("ZipFile", zlib.error()),
            ("ZipFile", EOFError()),
            ("ZipFile", LookupError()),
            ("iterparse", ValueError()),
        ],
    )
    def test_office_read_errors_return_bad_request(
        self, auth_client, monkeypatch, storage, target, error
    ):
        raw = self._minimal_zip_bytes({"[Content_Types].xml": b"<Types/>"})
        monkeypatch.setattr(falcon_views, target, Mock(side_effect=error))
        upload = SimpleUploadedFile(
            "notes.docx",
            raw,
            content_type=falcon_views.FileUploadView.DOCX_CONTENT_TYPE,
        )
        resp = auth_client.post(self.URL, {"file": upload}, format="multipart")
        assert resp.status_code == 400
        assert FakeStorageSDK.instances == []
        assert FalconFile.objects.count() == 0

    def test_xlsx_upload_stops_before_later_sheets_once_excerpt_is_full(
        self, auth_client, monkeypatch, storage
    ):
        monkeypatch.setattr(storage, "STORAGE_BACKEND", "s3")
        monkeypatch.setattr(falcon_views.FileUploadView, "MAX_XLSX_TEXT_CHARS", 40)

        class _FirstSheet:
            def iter_rows(self, max_row=None, max_col=None, values_only=False):
                yield ("col1", "col2")
                yield ("x" * 50, "y")
                raise AssertionError("later row should not be iterated")

        class _FakeWorkbook:
            sheetnames = ["First", "Second"]

            def __init__(self):
                self.visited = []
                self.closed = False

            def __getitem__(self, name):
                self.visited.append(name)
                if name == "First":
                    return _FirstSheet()
                raise AssertionError("second sheet should not be accessed")

            def close(self):
                self.closed = True

        fake_wb = _FakeWorkbook()
        monkeypatch.setattr(
            "ee.falcon_ai.views._load_workbook",
            lambda *args, **kwargs: fake_wb,
        )
        raw = self._minimal_zip_bytes({"[Content_Types].xml": b"<Types/>"})
        upload = SimpleUploadedFile(
            "report.xlsx",
            raw,
            content_type=falcon_views.FileUploadView.XLSX_CONTENT_TYPE,
        )

        resp = auth_client.post(self.URL, {"file": upload}, format="multipart")

        assert resp.status_code == 201
        falcon_file = FalconFile.objects.get(id=resp.data["result"]["id"])
        kept, note = split_note(falcon_file.text_content)
        # Not the half of a row.
        assert kept == "## Sheet: First\ncol1,col2"
        assert note == (
            "Of sheet First the first 1 rows were kept. "
            "1 more sheets were not kept: Second."
        )
        assert fake_wb.visited == ["First"]
        assert fake_wb.closed is True

    def test_docx_upload_stops_before_later_paragraphs_once_excerpt_is_full(
        self, auth_client, monkeypatch, storage
    ):
        monkeypatch.setattr(storage, "STORAGE_BACKEND", "s3")
        monkeypatch.setattr(falcon_views.FileUploadView, "MAX_TEXT_CONTENT_CHARS", 25)

        read = []

        def lines(*args):
            read.append(1)
            yield "First paragraph fills budget"
            raise AssertionError("later paragraph should not be iterated")

        monkeypatch.setattr("docx.Document", Mock())
        monkeypatch.setattr(falcon_views, "_docx_lines", lines)
        raw = self._minimal_zip_bytes({"[Content_Types].xml": b"<Types/>"})
        upload = SimpleUploadedFile(
            "notes.docx",
            raw,
            content_type=falcon_views.FileUploadView.DOCX_CONTENT_TYPE,
        )

        resp = auth_client.post(self.URL, {"file": upload}, format="multipart")

        assert resp.status_code == 201
        falcon_file = FalconFile.objects.get(id=resp.data["result"]["id"])
        assert split_note(falcon_file.text_content) == (
            "First paragraph fills bud",
            "Its first 25 characters were kept.",
        )
        assert read == [1]

    @pytest.mark.parametrize(
        ("filename", "content_type"),
        [
            ("report.xlsx", falcon_views.FileUploadView.XLSX_CONTENT_TYPE),
            ("notes.docx", falcon_views.FileUploadView.DOCX_CONTENT_TYPE),
        ],
    )
    def test_office_upload_rejects_over_budget_metadata_before_storage_or_parser(
        self, auth_client, monkeypatch, storage, filename, content_type
    ):
        monkeypatch.setattr(storage, "STORAGE_BACKEND", "s3")
        over_limit = falcon_views.FileUploadView.MAX_OFFICE_EXPANDED_BYTES + 1
        fake_entry = SimpleNamespace(
            filename="word/document.xml",
            file_size=over_limit,
            compress_type=ZIP_DEFLATED,
            is_dir=lambda: False,
        )

        class _OversizedArchive:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def infolist(self):
                return [fake_entry]

            def open(self, *args, **kwargs):
                raise AssertionError("over-budget member should not be opened")

        monkeypatch.setattr(
            falcon_views, "ZipFile", lambda *args, **kwargs: _OversizedArchive()
        )
        xlsx_loader = Mock(side_effect=AssertionError("openpyxl should not be called"))
        docx_loader = Mock(side_effect=AssertionError("docx should not be called"))
        monkeypatch.setattr("ee.falcon_ai.views._load_workbook", xlsx_loader)
        monkeypatch.setattr("docx.Document", docx_loader)

        upload = SimpleUploadedFile(
            filename, b"PK\x03\x04stub", content_type=content_type
        )
        resp = auth_client.post(self.URL, {"file": upload}, format="multipart")

        assert resp.status_code == 400
        assert FalconFile.objects.count() == 0
        assert FakeStorageSDK.instances == []
        xlsx_loader.assert_not_called()
        docx_loader.assert_not_called()

    def test_office_upload_rejects_oversized_stream_before_storage_or_parser(
        self, auth_client, monkeypatch, storage
    ):
        monkeypatch.setattr(storage, "STORAGE_BACKEND", "s3")
        monkeypatch.setattr(
            falcon_views.FileUploadView, "MAX_OFFICE_EXPANDED_BYTES", 128
        )
        fake_entry = SimpleNamespace(
            filename="xl/worksheets/sheet1.xml",
            file_size=10,
            compress_type=ZIP_DEFLATED,
            is_dir=lambda: False,
        )

        class _OversizedStreamArchive:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def infolist(self):
                return [fake_entry]

            def open(self, part):
                return io.BytesIO(b"<worksheet>" + b" " * 256 + b"</worksheet>")

        real_zip = ZipFile

        def _fake_zip(file_obj, mode="r", *args, **kwargs):
            if mode == "w" or not isinstance(file_obj, io.BytesIO):
                return real_zip(file_obj, mode, *args, **kwargs)
            return _OversizedStreamArchive()

        monkeypatch.setattr(falcon_views, "ZipFile", _fake_zip)
        xlsx_loader = Mock(side_effect=AssertionError("openpyxl should not be called"))
        monkeypatch.setattr("ee.falcon_ai.views._load_workbook", xlsx_loader)

        upload = SimpleUploadedFile(
            "report.xlsx",
            b"PK\x03\x04stub",
            content_type=falcon_views.FileUploadView.XLSX_CONTENT_TYPE,
        )
        resp = auth_client.post(self.URL, {"file": upload}, format="multipart")

        assert resp.status_code == 400
        assert "expanded size limit" in str(resp.data)
        assert FalconFile.objects.count() == 0
        assert FakeStorageSDK.instances == []
        xlsx_loader.assert_not_called()

    @pytest.mark.parametrize(
        ("sheet_name", "declared_type"),
        [
            ("xl/worksheets/sheet1.bin", "application/octet-stream"),
            ("xl/worksheets/sheet1.img", "image/png"),
            ("xl/worksheets/sheet1.vml", falcon_views._VML_TYPE),
        ],
    )
    def test_xlsx_upload_validates_rels_target_even_with_non_xml_content_type(
        self, auth_client, monkeypatch, storage, sheet_name, declared_type
    ):
        monkeypatch.setattr(storage, "STORAGE_BACKEND", "s3")
        base_raw = self._small_xlsx_bytes()
        rel_target = sheet_name.removeprefix("xl/")
        dtd_sheet = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<!DOCTYPE worksheet [<!ENTITY a "b">]>'
            b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            b'<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>ok</t></is></c></row></sheetData>'
            b"</worksheet>"
        )
        out = io.BytesIO()
        with (
            ZipFile(io.BytesIO(base_raw)) as src,
            ZipFile(out, "w", compression=ZIP_DEFLATED) as dst,
        ):
            for item in src.infolist():
                payload = src.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    dst.writestr(sheet_name, dtd_sheet)
                    continue
                if item.filename == "[Content_Types].xml":
                    text = payload.decode()
                    text = text.replace(
                        'PartName="/xl/worksheets/sheet1.xml" '
                        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"',
                        f'PartName="/{sheet_name}" ContentType="{declared_type}"',
                    )
                    payload = text.encode()
                elif item.filename == "xl/_rels/workbook.xml.rels":
                    payload = payload.replace(
                        b"worksheets/sheet1.xml", rel_target.encode()
                    )
                dst.writestr(item.filename, payload)

        upload = SimpleUploadedFile(
            "sheet.xlsx",
            out.getvalue(),
            content_type=falcon_views.FileUploadView.XLSX_CONTENT_TYPE,
        )
        resp = auth_client.post(self.URL, {"file": upload}, format="multipart")
        assert resp.status_code == 400
        assert FalconFile.objects.count() == 0
        assert FakeStorageSDK.instances == []

    @staticmethod
    def _with_binary_part(
        raw: bytes,
        *,
        part: str,
        payload: bytes,
        extension: str,
        content_type: str,
        rels_name: str,
        rel_type: str,
        target: str,
    ) -> bytes:
        """Add a binary part, its Default content type and a relationship to it."""
        rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
        relationship = (
            f'<Relationship Id="rIdBin1" Type="{rel_type}" Target="{target}"/>'
        )
        out = io.BytesIO()
        with (
            ZipFile(io.BytesIO(raw)) as src,
            ZipFile(out, "w", compression=ZIP_DEFLATED) as dst,
        ):
            names = src.namelist()
            assert part not in names
            for item in src.infolist():
                data = src.read(item.filename)
                if item.filename == "[Content_Types].xml":
                    text = data.decode()
                    text = text.replace(
                        "<Default ",
                        f'<Default Extension="{extension}" '
                        f'ContentType="{content_type}"/><Default ',
                        1,
                    )
                    data = text.encode()
                elif item.filename == rels_name:
                    text = data.decode()
                    text = text.replace(
                        "</Relationships>", relationship + "</Relationships>"
                    )
                    data = text.encode()
                dst.writestr(item.filename, data)
            if rels_name not in names:
                dst.writestr(
                    rels_name,
                    f'<Relationships xmlns="{rel_ns}">{relationship}</Relationships>',
                )
            dst.writestr(part, payload)
        return out.getvalue()

    def test_office_uploads_keep_relationship_targeted_binary_parts(
        self, auth_client, monkeypatch, storage
    ):
        # Excel writes printer settings and Word writes embedded fonts as
        # binary parts named in a relationship; both must upload unchanged.
        monkeypatch.setattr(storage, "STORAGE_BACKEND", "s3")
        rel_base = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        printer_settings = "Microsoft Print to PDF".encode("utf-16-le") + bytes(200)
        xlsx_raw = self._with_binary_part(
            self._small_xlsx_bytes(),
            part="xl/printerSettings/printerSettings1.bin",
            payload=printer_settings,
            extension="bin",
            content_type=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.printerSettings"
            ),
            rels_name="xl/worksheets/_rels/sheet1.xml.rels",
            rel_type=f"{rel_base}/printerSettings",
            target="../printerSettings/printerSettings1.bin",
        )
        font = bytes((i * 37 + 11) % 256 for i in range(2048))
        docx_raw = self._with_binary_part(
            self._small_docx_bytes(),
            part="word/fonts/font1.odttf",
            payload=font,
            extension="odttf",
            content_type="application/vnd.openxmlformats-officedocument.obfuscatedFont",
            rels_name="word/_rels/fontTable.xml.rels",
            rel_type=f"{rel_base}/font",
            target="fonts/font1.odttf",
        )

        before_puts = sum(len(c.put_calls) for c in FakeStorageSDK.instances)
        xlsx_resp = auth_client.post(
            self.URL,
            {
                "file": SimpleUploadedFile(
                    "printed.xlsx",
                    xlsx_raw,
                    content_type=falcon_views.FileUploadView.XLSX_CONTENT_TYPE,
                )
            },
            format="multipart",
        )
        assert xlsx_resp.status_code == 201, xlsx_resp.data
        xlsx_record = FalconFile.objects.get(id=xlsx_resp.data["result"]["id"])
        assert "## Sheet: First\ncol1,col2\n" in xlsx_record.text_content

        docx_resp = auth_client.post(
            self.URL,
            {
                "file": SimpleUploadedFile(
                    "fonts.docx",
                    docx_raw,
                    content_type=falcon_views.FileUploadView.DOCX_CONTENT_TYPE,
                )
            },
            format="multipart",
        )
        assert docx_resp.status_code == 201, docx_resp.data
        docx_record = FalconFile.objects.get(id=docx_resp.data["result"]["id"])
        assert docx_record.text_content.startswith("First paragraph ")
        assert sum(len(c.put_calls) for c in FakeStorageSDK.instances) == (
            before_puts + 2
        )

    def test_prepare_office_archive_parses_whitespace_padded_markup(self):
        # Markup pushed past the sniff window by leading whitespace is still
        # parsed, so a DTD hidden under a binary-looking name is refused.
        padded = b" " * 8192 + b'<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>'
        raw = self._minimal_zip_bytes({"xl/worksheets/sheet1.bin": padded})
        with pytest.raises(falcon_views._OfficeArchiveError, match="XML content"):
            falcon_views._prepare_office_archive(
                raw,
                max_expanded_bytes=16384,
                max_parts=2,
                max_xml_elements=16,
                max_xml_depth=8,
            )

    def test_prepare_office_archive_case_insensitive_manifest_and_extensionless_part(
        self,
    ):
        manifest = (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="bin" ContentType="application/octet-stream"/>'
            '<Override PartName="/XL/WORKSHEETS/SHEET1.BIN" ContentType="image/png"/>'
            "</Types>"
        )
        xml_payload = (
            b"<worksheet><sheetData><row/><row/><row/></sheetData></worksheet>"
        )
        raw = self._minimal_zip_bytes(
            {
                "xl/worksheets/sheet1.bin": xml_payload,
                "xl/bin": b"\x89PNG\r\n\x1a\nrest",
                "[Content_Types].xml": manifest.encode(),
            }
        )
        with pytest.raises(falcon_views._OfficeArchiveError, match="element limit"):
            falcon_views._prepare_office_archive(
                raw,
                max_expanded_bytes=4096,
                max_parts=4,
                max_xml_elements=4,
                max_xml_depth=8,
            )

    def test_office_upload_rejects_dtd_xml_before_storage_or_parser(
        self, auth_client, monkeypatch, storage
    ):
        monkeypatch.setattr(storage, "STORAGE_BACKEND", "s3")
        dtd_xml = b'<!DOCTYPE foo [<!ENTITY x "y">]><Types/>'
        raw = self._minimal_zip_bytes({"[Content_Types].xml": dtd_xml})
        docx_loader = Mock(side_effect=AssertionError("docx should not be called"))
        monkeypatch.setattr("docx.Document", docx_loader)

        upload = SimpleUploadedFile(
            "notes.docx",
            raw,
            content_type=falcon_views.FileUploadView.DOCX_CONTENT_TYPE,
        )
        resp = auth_client.post(self.URL, {"file": upload}, format="multipart")

        assert resp.status_code == 400
        assert FalconFile.objects.count() == 0
        assert FakeStorageSDK.instances == []
        docx_loader.assert_not_called()

    def test_real_office_uploads_extract_bounded_excerpts_and_enforce_limit(
        self, auth_client, monkeypatch, storage
    ):
        monkeypatch.setattr(storage, "STORAGE_BACKEND", "s3")
        xlsx_bytes = self._small_xlsx_bytes()
        docx_bytes = self._small_docx_bytes()

        xlsx_upload = SimpleUploadedFile(
            "report.xlsx",
            xlsx_bytes,
            content_type=falcon_views.FileUploadView.XLSX_CONTENT_TYPE,
        )
        xlsx_resp = auth_client.post(
            self.URL, {"file": xlsx_upload}, format="multipart"
        )
        assert xlsx_resp.status_code == 201
        xlsx_record = FalconFile.objects.get(id=xlsx_resp.data["result"]["id"])
        assert "## Sheet: First\ncol1,col2\n" in xlsx_record.text_content
        assert "## Sheet: Second\nother\ngamma" in xlsx_record.text_content

        docx_upload = SimpleUploadedFile(
            "notes.docx",
            docx_bytes,
            content_type=falcon_views.FileUploadView.DOCX_CONTENT_TYPE,
        )
        docx_resp = auth_client.post(
            self.URL, {"file": docx_upload}, format="multipart"
        )
        assert docx_resp.status_code == 201
        docx_record = FalconFile.objects.get(id=docx_resp.data["result"]["id"])
        assert docx_record.text_content.startswith("First paragraph ")
        assert docx_record.text_content.endswith("\nSecond paragraph")

        limit = len(xlsx_bytes) + 1
        with ZipFile(io.BytesIO(xlsx_bytes)) as archive:
            assert sum(part.file_size for part in archive.infolist()) > limit
        monkeypatch.setattr(
            falcon_views.FileUploadView, "MAX_OFFICE_EXPANDED_BYTES", limit
        )
        xlsx_loader = Mock(side_effect=AssertionError("openpyxl should not be called"))
        monkeypatch.setattr("ee.falcon_ai.views._load_workbook", xlsx_loader)
        before_puts = sum(len(client.put_calls) for client in FakeStorageSDK.instances)

        rejected_upload = SimpleUploadedFile(
            "over.xlsx",
            xlsx_bytes,
            content_type=falcon_views.FileUploadView.XLSX_CONTENT_TYPE,
        )
        rejected_resp = auth_client.post(
            self.URL, {"file": rejected_upload}, format="multipart"
        )

        assert rejected_resp.status_code == 400
        assert sum(len(c.put_calls) for c in FakeStorageSDK.instances) == before_puts
        xlsx_loader.assert_not_called()


@pytest.mark.django_db
class TestMemoryView:
    URL = "/falcon-ai/memory/"

    def test_create_rejects_unknown_fields(self, auth_client):
        resp = auth_client.post(
            self.URL,
            {"key": "preferred_project", "value": "demo", "displayName": "legacy"},
            format="json",
        )

        assert resp.status_code == 400
        assert FalconMemory.objects.count() == 0

    @pytest.mark.parametrize("source", ["user", "agent"])
    def test_save_after_rest_delete(self, auth_client, falcon_context, source):
        key = "answer_style"
        created = auth_client.post(
            self.URL, {"key": key, "value": "brief"}, format="json"
        )
        assert created.status_code == 201
        detail_url = f"{self.URL}{created.data['result']['id']}/"
        assert auth_client.delete(detail_url).status_code == 204

        def listed():
            response = auth_client.get(self.URL)
            assert response.status_code == 200
            return [row for row in response.data["results"] if row["key"] == key]

        assert listed() == []
        replacement = {"key": key, "value": "detailed"}
        if source == "user":
            saved = auth_client.post(self.URL, replacement, format="json")
            assert saved.status_code == 201
        else:
            assert not SaveMemoryTool().run(replacement, falcon_context).is_error

        [row] = listed()
        assert row["id"] != created.data["result"]["id"]
        assert (row["value"], row["source"]) == ("detailed", source)
        assert auth_client.delete(detail_url).status_code == 404
        assert listed() == [row]

    def test_same_org_other_workspace_delete_isolation(self, auth_client, user):
        from accounts.models.workspace import Workspace

        other_ws = Workspace.objects.create(
            name="Other Falcon Memory WS",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_memory = FalconMemory.no_workspace_objects.create(
            organization=user.organization,
            workspace=other_ws,
            key="other_workspace_key",
            value="other workspace value",
            created_by=user,
        )

        list_resp = auth_client.get(self.URL)
        assert list_resp.status_code == 200
        assert all(
            row["id"] != str(other_memory.id) for row in list_resp.data["results"]
        )

        delete_resp = auth_client.delete(f"{self.URL}{other_memory.id}/")
        assert delete_resp.status_code == 404
        assert FalconMemory.no_workspace_objects.filter(id=other_memory.id).exists()


@pytest.mark.django_db
class TestMCPConnectorDetailView:
    def _url(self, connector_id):
        return f"/falcon-ai/mcp-connectors/{connector_id}/"

    def _connector(self, user, workspace):
        return MCPConnector.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Docs",
            server_url="https://example.com/mcp",
            created_by=user,
        )

    def _other_workspace_connector(self, user):
        from accounts.models.workspace import Workspace

        other_ws = Workspace.objects.create(
            name="Other Falcon Connector WS",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        return MCPConnector.no_workspace_objects.create(
            organization=user.organization,
            workspace=other_ws,
            name="Other Workspace Docs",
            server_url="https://example.com/other-workspace-mcp",
            discovered_tools=[
                {
                    "name": "search_docs",
                    "description": "Other workspace tool",
                }
            ],
            created_by=user,
        )

    def test_update_rejects_unknown_fields(self, auth_client, user, workspace):
        connector = self._connector(user, workspace)

        resp = auth_client.patch(
            self._url(connector.id),
            {"name": "Docs 2", "serverUrl": "https://bad.example.com/mcp"},
            format="json",
        )

        assert resp.status_code == 400
        connector.refresh_from_db()
        assert connector.name == "Docs"
        assert connector.server_url == "https://example.com/mcp"

    def test_update_rejects_invalid_url(self, auth_client, user, workspace):
        connector = self._connector(user, workspace)

        resp = auth_client.patch(
            self._url(connector.id),
            {"server_url": "not-a-url"},
            format="json",
        )

        assert resp.status_code == 400
        connector.refresh_from_db()
        assert connector.server_url == "https://example.com/mcp"

    def test_update_rejects_invalid_transport(self, auth_client, user, workspace):
        connector = self._connector(user, workspace)

        resp = auth_client.patch(
            self._url(connector.id),
            {"transport": "websocket"},
            format="json",
        )

        assert resp.status_code == 400
        connector.refresh_from_db()
        assert connector.transport == "streamable_http"

    def test_update_rejects_a_live_duplicate_name(self, auth_client, user, workspace):
        self._connector(user, workspace)
        other = MCPConnector.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Wiki",
            server_url="https://example.com/wiki-mcp",
            created_by=user,
        )

        resp = auth_client.patch(self._url(other.id), {"name": "Docs"}, format="json")

        assert resp.status_code == 409
        assert resp.data["status"] is False
        other.refresh_from_db()
        assert other.name == "Wiki"

    def test_update_takes_the_name_of_a_deleted_connector(
        self, auth_client, user, workspace
    ):
        deleted = self._connector(user, workspace)
        deleted.delete()
        other = MCPConnector.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Wiki",
            server_url="https://example.com/wiki-mcp",
            created_by=user,
        )

        resp = auth_client.patch(self._url(other.id), {"name": "Docs"}, format="json")

        assert resp.status_code == 200
        other.refresh_from_db()
        assert other.name == "Docs"
        deleted = MCPConnector.all_objects.get(id=deleted.id)
        assert deleted.deleted is True
        assert deleted.name != "Docs"

    def test_get_missing_connector_uses_error_envelope(self, auth_client):
        resp = auth_client.get(self._url(uuid.uuid4()))

        assert resp.status_code == 404
        assert resp.data["status"] is False
        assert resp.data["type"] == "not_found"
        assert resp.data["code"] == "not_found"
        assert resp.data["detail"] == "Connector not found"

    def test_same_org_other_workspace_detail_update_delete_isolation(
        self, auth_client, user
    ):
        other_connector = self._other_workspace_connector(user)

        resp = auth_client.get(self._url(other_connector.id))
        assert resp.status_code == 404

        patch_resp = auth_client.patch(
            self._url(other_connector.id),
            {"name": "mutated"},
            format="json",
        )
        assert patch_resp.status_code == 404

        delete_resp = auth_client.delete(self._url(other_connector.id))
        assert delete_resp.status_code == 404
        other_connector.refresh_from_db()
        assert other_connector.name == "Other Workspace Docs"
        assert MCPConnector.no_workspace_objects.filter(id=other_connector.id).exists()

    @pytest.mark.parametrize(
        ("method", "suffix", "payload"),
        [
            ("post", "discover/", {}),
            ("post", "test/", {}),
            ("post", "authenticate/", {}),
            ("patch", "tools/", {"enabled_tool_names": ["search_docs"]}),
        ],
    )
    def test_same_org_other_workspace_action_isolation(
        self, auth_client, user, method, suffix, payload
    ):
        other_connector = self._other_workspace_connector(user)

        request = getattr(auth_client, method)
        resp = request(
            f"{self._url(other_connector.id)}{suffix}",
            payload,
            format="json",
        )

        assert resp.status_code == 404
        other_connector.refresh_from_db()
        assert other_connector.enabled_tool_names == []


@pytest.mark.django_db
class TestSkillDetailView:
    def _url(self, skill_id):
        return f"/falcon-ai/skills/{skill_id}/"

    def _skill(self, user, workspace):
        return Skill.objects.create(
            organization=user.organization,
            workspace=workspace,
            name="Custom Skill",
            slug="custom-skill",
            description="",
            instructions="",
            is_builtin=False,
            created_by=user,
        )

    def test_update_rejects_unknown_fields(self, auth_client, user, workspace):
        skill = self._skill(user, workspace)

        resp = auth_client.patch(
            self._url(skill.id),
            {"name": "New Skill", "displayName": "legacy alias"},
            format="json",
        )

        assert resp.status_code == 400
        skill.refresh_from_db()
        assert skill.name == "Custom Skill"

    def test_update_rejects_invalid_tool_names_shape(
        self, auth_client, user, workspace
    ):
        skill = self._skill(user, workspace)

        resp = auth_client.patch(
            self._url(skill.id),
            {"tool_names": "not-a-list"},
            format="json",
        )

        assert resp.status_code == 400
        skill.refresh_from_db()
        assert skill.tool_names == []

    def test_get_missing_skill_uses_error_envelope(self, auth_client):
        resp = auth_client.get(self._url(uuid.uuid4()))

        assert resp.status_code == 404
        assert resp.data["status"] is False
        assert resp.data["type"] == "not_found"
        assert resp.data["code"] == "not_found"
        assert resp.data["detail"] == "Skill not found"

    def test_same_org_other_workspace_isolation(self, auth_client, user):
        from accounts.models.workspace import Workspace

        other_ws = Workspace.objects.create(
            name="Other Falcon Skill WS",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_skill = Skill.no_workspace_objects.create(
            organization=user.organization,
            workspace=other_ws,
            name="Other Workspace Skill",
            slug="other-workspace-skill",
            description="",
            instructions="Do not leak",
            is_builtin=False,
            created_by=user,
        )

        resp = auth_client.get(self._url(other_skill.id))
        assert resp.status_code == 404

        patch_resp = auth_client.patch(
            self._url(other_skill.id),
            {"description": "mutated"},
            format="json",
        )
        assert patch_resp.status_code == 404

        delete_resp = auth_client.delete(self._url(other_skill.id))
        assert delete_resp.status_code == 404
        assert Skill.no_workspace_objects.filter(id=other_skill.id).exists()

        other_skill.delete()
        recreate = auth_client.post(
            "/falcon-ai/skills/",
            {
                "name": other_skill.name,
                "instructions": "Summarize the result.",
                "trigger_phrases": ["summarize"],
            },
            format="json",
        )
        assert recreate.status_code == 409
        other_skill.refresh_from_db()
        assert other_skill.deleted and other_skill.workspace_id == other_ws.id


@pytest.mark.django_db
class TestSkillListView:
    URL = "/falcon-ai/skills/"

    def test_create_rejects_name_without_slash_command(self, auth_client, organization):
        name = "周报"
        response = auth_client.post(
            self.URL,
            {
                "name": name,
                "instructions": "Summarize the week",
                "trigger_phrases": ["weekly review"],
            },
            format="json",
        )

        assert response.status_code == 400
        assert response.data["details"]["name"]
        assert not Skill.no_workspace_objects.filter(
            organization=organization, name=name
        ).exists()

    def test_recreate_deleted_custom_skill(self, auth_client):
        original = {
            "name": "Summary Style",
            "description": "Short summary",
            "instructions": "Use one sentence.",
            "trigger_phrases": ["summarize"],
            "tool_names": ["web_search"],
        }
        created = auth_client.post(self.URL, original, format="json")
        assert created.status_code == 201
        slug = created.data["result"]["slug"]
        detail_url = f"{self.URL}{created.data['result']['id']}/"
        assert auth_client.delete(detail_url).status_code == 204
        assert auth_client.get(detail_url).status_code == 404

        def listed():
            response = auth_client.get(self.URL)
            assert response.status_code == 200
            return [row for row in response.data["results"] if row["slug"] == slug]

        assert listed() == []
        replacement = {
            "name": original["name"],
            "instructions": "Include supporting details.",
            "trigger_phrases": ["explain"],
        }
        saved = auth_client.post(self.URL, replacement, format="json")
        assert saved.status_code == 201
        [row] = listed()
        assert row["id"] == saved.data["result"]["id"]
        assert row["id"] != created.data["result"]["id"]
        assert auth_client.patch(detail_url, original, format="json").status_code == 404
        detail = auth_client.get(f"{self.URL}{row['id']}/")
        assert detail.status_code == 200
        skill = detail.data["result"]
        assert skill["instructions"] == replacement["instructions"]
        assert skill["trigger_phrases"] == replacement["trigger_phrases"]
        assert skill["tool_names"] == []
        assert skill["description"] == ""
        assert auth_client.post(self.URL, original, format="json").status_code == 409

    def test_create_rejects_unknown_fields(self, auth_client):
        skill_name = f"invalid-skill-{uuid.uuid4().hex}"
        resp = auth_client.post(
            self.URL,
            {
                "name": skill_name,
                "description": "",
                "instructions": "Help safely",
                "trigger_phrases": ["help safely"],
                "displayName": "legacy alias",
            },
            format="json",
        )

        assert resp.status_code == 400
        # URL import can seed built-in skills on first request; only assert
        # that this rejected request did not create its unique skill.
        assert not Skill.objects.filter(name=skill_name).exists()


def test_message_serializer_serves_history_files_from_authenticated_download():
    from types import SimpleNamespace
    from unittest.mock import patch

    from ee.falcon_ai.models import FalconFile
    from ee.falcon_ai.serializers import MessageSerializer

    fake_file = SimpleNamespace(id="file-uuid-1", organization_id="org-uuid-1")
    fake_msg = SimpleNamespace(
        id="msg-1",
        conversation=SimpleNamespace(pk="conv-1"),
        conversation_id="conv-1",
        role="user",
        content="See attached",
        thoughts=None,
        tool_calls=[],
        completion_card=None,
        files=[
            {
                "id": "file-uuid-1",
                "name": "notes.txt",
                "size": 12,
                "content_type": "text/plain",
                "url": "https://s3.amazonaws.com/bucket/falcon-ai/org/id/notes.txt?X-Amz-Signature=stale",
            }
        ],
        feedback=None,
        input_tokens=0,
        output_tokens=0,
        model_used="",
        latency_ms=0,
        created_at=None,
        updated_at=None,
    )

    with patch.object(FalconFile.objects, "filter", return_value=[fake_file]):
        data = MessageSerializer(fake_msg).data

    assert len(data["files"]) == 1
    rewritten_url = data["files"][0]["url"]
    assert rewritten_url == "/falcon-ai/files/file-uuid-1/"
    assert "X-Amz-Signature" not in rewritten_url
