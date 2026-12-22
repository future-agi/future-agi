"""Tests for private Falcon chat attachments, bucket policy, and soft-delete revocation."""

import base64
import io
import json
from unittest.mock import Mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from minio.error import S3Error
from rest_framework.test import APIClient

from ee.falcon_ai.consumers import FalconAIConsumer
from ee.falcon_ai.models import Conversation, FalconFile, Message
from ee.falcon_ai.serializers import MessageSerializer
from tfc.utils import storage_client

SYNTHETIC_PDF = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"
SYNTHETIC_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake-png-bytes"


class _FakeObjectResponse:
    def __init__(self, payload: bytes):
        self._stream = io.BytesIO(payload)
        self.closed = False
        self.released = False

    def read(self, amt: int = -1) -> bytes:
        return self._stream.read(amt)

    def close(self) -> None:
        self.closed = True

    def release_conn(self) -> None:
        self.released = True


class _InMemoryPolicyStorageSDK:
    """In-memory storage fake tracking objects, bucket policy, and removals."""

    instances: list["_InMemoryPolicyStorageSDK"] = []

    def __init__(self, *args, **kwargs):
        self.objects: dict[tuple[str, str], bytes] = {}
        self.removed: list[tuple[str, str]] = []
        self.policy: dict = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"AWS": ["*"]},
                    "Action": ["s3:GetObject"],
                    "Resource": ["arn:aws:s3:::futureagi/*"],
                }
            ],
        }
        self.__class__.instances.append(self)

    def bucket_exists(self, bucket: str) -> bool:
        return True

    def make_bucket(self, bucket: str) -> None:
        return None

    def get_bucket_policy(self, bucket: str) -> str:
        return json.dumps(self.policy)

    def set_bucket_policy(self, bucket: str, policy_json: str) -> None:
        self.policy = json.loads(policy_json)

    def delete_bucket_policy(self, bucket: str) -> None:
        self.policy = {"Version": "2012-10-17", "Statement": []}

    def put_object(
        self,
        bucket_name: str,
        object_name: str,
        data,
        length,
        content_type="application/octet-stream",
        metadata=None,
    ):
        self.objects[(bucket_name, object_name)] = data.read()

    def get_object(self, bucket: str, object_key: str):
        if (bucket, object_key) not in self.objects:
            raise S3Error(
                None,
                "NoSuchKey",
                "The specified key does not exist.",
                object_key,
                "",
                "",
            )
        return _FakeObjectResponse(self.objects[(bucket, object_key)])

    def remove_object(self, bucket: str, object_key: str):
        self.removed.append((bucket, object_key))
        self.objects.pop((bucket, object_key), None)


def _policy_allows_anonymous_get(policy: dict, bucket: str, key: str) -> bool:
    """Evaluate S3/MinIO-style Allow/Deny statements for an anonymous GetObject."""
    target_arn = f"arn:aws:s3:::{bucket}/{key}"
    allowed = False
    for stmt in policy.get("Statement", []):
        actions = stmt.get("Action") or []
        if isinstance(actions, str):
            actions = [actions]
        if "s3:GetObject" not in actions and "s3:*" not in actions:
            continue
        resources = stmt.get("Resource") or []
        if isinstance(resources, str):
            resources = [resources]
        matched = any(
            (r.endswith("*") and target_arn.startswith(r[:-1])) or r == target_arn
            for r in resources
        )
        if not matched:
            continue
        if stmt.get("Effect") == "Deny":
            return False
        if stmt.get("Effect") == "Allow":
            allowed = True
    return allowed


@pytest.fixture
def private_storage(monkeypatch):
    monkeypatch.setenv("S3_ACCESS_KEY", "synthetic-access")
    monkeypatch.setenv("S3_SECRET_KEY", "synthetic-secret")
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setattr("tfc.settings.settings.MINIO_URL", "http://localhost:9005")
    monkeypatch.setattr(storage_client, "STORAGE_BACKEND", "minio")
    monkeypatch.setattr(storage_client, "STORAGE_BUNDLED", True)
    _InMemoryPolicyStorageSDK.instances = []
    monkeypatch.setattr(storage_client, "Minio", _InMemoryPolicyStorageSDK)
    storage_client.reset_storage_client()
    yield storage_client
    storage_client.reset_storage_client()


@pytest.mark.django_db
class TestPrivateFalconAttachments:
    def test_bucket_policy_blocks_anonymous_reads_for_falcon_prefix(
        self, private_storage
    ):
        sdk = _InMemoryPolicyStorageSDK()
        private_storage.ensure_bucket(sdk, "futureagi")

        assert "falcon-ai/" in private_storage.PRIVATE_PREFIXES
        assert not _policy_allows_anonymous_get(
            sdk.policy, "futureagi", "falcon-ai/org-1/doc-id/budget.pdf"
        )

    def test_pdf_attachment_access_and_conversation_soft_delete(
        self,
        auth_client,
        conversation,
        private_storage,
    ):
        from accounts.models import Organization, User, Workspace

        other_org = Organization.objects.create(name="Other Falcon Tenant")
        other_user = User.objects.create_user(
            email="other-falcon-tenant@example.com",
            password="test-password-123!",
            organization=other_org,
        )
        other_workspace = Workspace.objects.create(
            name="Other Falcon Workspace",
            organization=other_org,
            created_by=other_user,
        )
        upload = SimpleUploadedFile(
            "budget.pdf",
            SYNTHETIC_PDF,
            content_type="application/pdf",
        )
        upload_resp = auth_client.post(
            "/falcon-ai/files/upload/",
            {"file": upload, "conversation_id": str(conversation.id)},
            format="multipart",
        )
        assert upload_resp.status_code == 201
        result = upload_resp.data["result"]
        file_id = result["id"]
        download_url = result["url"]
        assert download_url == f"/falcon-ai/files/{file_id}/"
        assert "localhost:9005" not in download_url

        falcon_file = FalconFile.objects.get(id=file_id)
        assert falcon_file.conversation_id == conversation.id

        # Owner can read the live attachment bytes.
        owner_resp = auth_client.get(download_url)
        assert owner_resp.status_code == 200
        assert owner_resp.content == SYNTHETIC_PDF
        assert owner_resp["Content-Type"] == "application/pdf"
        assert owner_resp["Content-Disposition"].startswith("attachment;")
        assert owner_resp["Content-Security-Policy"] == "sandbox"
        assert owner_resp["X-Content-Type-Options"] == "nosniff"
        assert "no-store" in owner_resp["Cache-Control"]

        # Unauthenticated client receives no PDF bytes.
        anon_client = APIClient()
        anon_resp = anon_client.get(download_url)
        assert anon_resp.status_code in (401, 403, 404)
        assert SYNTHETIC_PDF not in anon_resp.content

        # Unrelated tenant receives 404 and no PDF bytes.
        other_client = APIClient()
        other_client.force_authenticate(user=other_user)
        other_client.defaults["HTTP_X_WORKSPACE_ID"] = str(other_workspace.id)
        other_resp = other_client.get(download_url)
        assert other_resp.status_code in (403, 404)
        assert SYNTHETIC_PDF not in other_resp.content

        # Soft-deleting the conversation invalidates the previously issued link
        # without deleting the stored object bytes.
        del_resp = auth_client.delete(f"/falcon-ai/conversations/{conversation.id}/")
        assert del_resp.status_code == 204
        assert not Conversation.objects.filter(id=conversation.id).exists()
        assert _InMemoryPolicyStorageSDK.instances[0].removed == []

        after_delete_resp = auth_client.get(download_url)
        assert after_delete_resp.status_code == 404
        assert SYNTHETIC_PDF not in after_delete_resp.content

    def test_html_attachment_served_as_sandboxed_attachment(
        self, auth_client, conversation, user, workspace, private_storage
    ):
        from tfc.settings.settings import UPLOAD_BUCKET_NAME

        html_bytes = b"<html><body><p>report</p></body></html>"
        upload = SimpleUploadedFile(
            "report.html",
            html_bytes,
            content_type="text/html",
        )
        upload_resp = auth_client.post(
            "/falcon-ai/files/upload/",
            {"file": upload, "conversation_id": str(conversation.id)},
            format="multipart",
        )
        assert upload_resp.status_code == 400

        # Legacy active-content rows must still download sandboxed as attachment.
        object_key = f"falcon-ai/{user.organization_id}/legacy-html/report.html"
        sdk = private_storage.get_storage_client()
        sdk.put_object(
            UPLOAD_BUCKET_NAME,
            object_key,
            io.BytesIO(html_bytes),
            len(html_bytes),
            content_type="text/html",
        )
        falcon_file = FalconFile.objects.create(
            organization=user.organization,
            workspace=workspace,
            user=user,
            conversation=conversation,
            name="report.html",
            size=len(html_bytes),
            content_type="text/html",
            storage_key=object_key,
            storage_url=f"http://localhost:9005/{UPLOAD_BUCKET_NAME}/{object_key}",
        )

        resp = auth_client.get(f"/falcon-ai/files/{falcon_file.id}/")
        assert resp.status_code == 200
        assert resp.content == html_bytes
        assert resp["Content-Disposition"] == 'attachment; filename="report.html"'
        assert resp["Content-Security-Policy"] == "sandbox"
        assert resp["X-Content-Type-Options"] == "nosniff"

    def test_message_serializer_rewrites_legacy_storage_url_to_authenticated_endpoint(
        self, conversation, user, workspace
    ):
        falcon_file = FalconFile.objects.create(
            organization=user.organization,
            workspace=workspace,
            user=user,
            conversation=conversation,
            name="budget.pdf",
            size=len(SYNTHETIC_PDF),
            content_type="application/pdf",
            storage_key=f"falcon-ai/{user.organization_id}/legacy/budget.pdf",
            storage_url=f"http://localhost:9005/futureagi/falcon-ai/{user.organization_id}/legacy/budget.pdf",
        )
        msg = Message.objects.create(
            conversation=conversation,
            role="user",
            content="Check this file",
            files=[
                {
                    "id": str(falcon_file.id),
                    "name": falcon_file.name,
                    "size": falcon_file.size,
                    "content_type": falcon_file.content_type,
                    "url": falcon_file.storage_url,
                }
            ],
        )

        serialized = MessageSerializer(msg).data
        assert serialized["files"][0]["url"] == f"/falcon-ai/files/{falcon_file.id}/"

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.asyncio
    async def test_consumer_loads_private_images_via_storage_client_not_public_http(
        self, user, workspace, private_storage, monkeypatch
    ):
        from channels.db import database_sync_to_async

        from tfc.settings.settings import UPLOAD_BUCKET_NAME

        object_key = f"falcon-ai/{user.organization_id}/img-1/chart.png"
        sdk = private_storage.get_storage_client()
        sdk.put_object(
            UPLOAD_BUCKET_NAME,
            object_key,
            io.BytesIO(SYNTHETIC_PNG),
            len(SYNTHETIC_PNG),
            content_type="image/png",
        )

        falcon_file = await database_sync_to_async(FalconFile.objects.create)(
            organization=user.organization,
            workspace=workspace,
            user=user,
            name="chart.png",
            size=len(SYNTHETIC_PNG),
            content_type="image/png",
            storage_key=object_key,
            storage_url=f"http://localhost:9005/{UPLOAD_BUCKET_NAME}/{object_key}",
        )

        from ee.falcon_ai import consumers as falcon_consumers

        monkeypatch.setattr(
            falcon_consumers, "_get_attachment_storage_client", lambda: sdk
        )
        monkeypatch.setattr(
            "httpx.get",
            Mock(side_effect=AssertionError("Must not fetch private image over HTTP")),
        )

        consumer = FalconAIConsumer()
        consumer.user = user
        consumer.organization = user.organization
        consumer.organization_id = str(user.organization_id)
        consumer.workspace = workspace
        consumer.workspace_id = str(workspace.id)

        loaded = await consumer._load_file_contents([str(falcon_file.id)])
        assert len(loaded["images"]) == 1
        assert loaded["images"][0]["source"]["media_type"] == "image/png"
        assert loaded["images"][0]["source"]["data"] == base64.b64encode(
            SYNTHETIC_PNG
        ).decode("utf-8")

        meta = await consumer._get_files_metadata([str(falcon_file.id)])
        assert meta[0]["url"] == f"/falcon-ai/files/{falcon_file.id}/"

    @pytest.mark.parametrize(
        "filename,content_type,payload",
        [
            ("chart.png", "image/png", b"\x89PNG\r\n\x1a\nfake-png"),
            ("notes.txt", "text/plain", b"hello falcon"),
        ],
    )
    def test_safe_listed_uploads_also_force_attachment_disposition(
        self,
        auth_client,
        conversation,
        private_storage,
        filename,
        content_type,
        payload,
    ):
        upload = SimpleUploadedFile(filename, payload, content_type=content_type)
        upload_resp = auth_client.post(
            "/falcon-ai/files/upload/",
            {"file": upload, "conversation_id": str(conversation.id)},
            format="multipart",
        )
        assert upload_resp.status_code == 201
        download_resp = auth_client.get(upload_resp.data["result"]["url"])
        assert download_resp.status_code == 200
        assert download_resp["Content-Disposition"].startswith("attachment;")
        assert download_resp["X-Content-Type-Options"] == "nosniff"
        assert download_resp["Content-Security-Policy"] == "sandbox"
