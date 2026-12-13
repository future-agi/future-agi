import io
import os
import re
import uuid

import structlog
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.db.models import Count, Max
from django.http import HttpResponse
from django.urls import reverse
from drf_yasg import openapi
from drf_yasg.utils import no_body, swagger_auto_schema
from rest_framework import status
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ee.falcon_ai._permissions import FalconAILicenseRequired
from ee.falcon_ai.models import Conversation, FalconFile, Message
from ee.falcon_ai.serializers import (
    ConversationDetailSerializer,
    ConversationListSerializer,
    MessageFeedbackSerializer,
)
from ee.falcon_ai.serializers_contracts import (
    ConversationCreateRequestSerializer,
    ConversationDetailResponseSerializer,
    ConversationListResponseSerializer,
    ConversationUpdateRequestSerializer,
    FalconErrorResponseSerializer,
    FileUploadResponseSerializer,
    MessageFeedbackResponseSerializer,
    StreamStatusResponseSerializer,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import reads_every_workspace, without_workspace
from tfc.utils.general_methods import GeneralMethods

FALCON_FILE_UPLOAD_PARAMETERS = [
    openapi.Parameter(
        "file",
        openapi.IN_FORM,
        type=openapi.TYPE_FILE,
        required=True,
        description="File to upload into the Falcon conversation context.",
    )
]

_gm = GeneralMethods()
logger = structlog.get_logger(__name__)


def _storage_configuration_error(setting, error):
    """A server-side storage misconfiguration, not a problem with the upload.

    Settings may contain credentials: log only the setting's name and the
    parser's fixed reason, never the configured value or a traceback.
    """
    logger.error(
        "falcon_upload_storage_configuration_error", setting=setting, reason=str(error)
    )
    return _gm.custom_error_response(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "File upload failed because the server storage endpoint is not "
        "configured correctly. Contact your administrator.",
        code="storage_configuration_error",
    )


def _storage_unavailable(error):
    """The storage service refused or could not be reached; nothing was saved.

    Log only the error's type: storage errors can carry request URLs and
    resource names, and a traceback adds nothing to an outage.
    """
    logger.warning("falcon_upload_storage_unavailable", error_type=type(error).__name__)
    return _gm.custom_error_response(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "File upload failed because file storage is unavailable. Try again later.",
        code="storage_unavailable",
    )


class StreamStatusView(FalconAILicenseRequired, APIView):
    """Check if there is an active or recent agent stream for a conversation."""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: StreamStatusResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
        }
    )
    def get(self, request, conversation_id):
        from ee.falcon_ai.stream_buffer import StreamBuffer

        # Verify conversation belongs to this user
        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)
        if not organization:
            return _gm.forbidden_response("No organization context")

        filters = {
            "id": conversation_id,
            "user": request.user,
            "organization": organization,
        }
        if workspace:
            filters["workspace"] = workspace
        elif not reads_every_workspace(request):
            return _gm.not_found("Conversation not found")

        try:
            Conversation.objects.get(**filters)
        except Conversation.DoesNotExist:
            return _gm.not_found("Conversation not found")

        buffer = StreamBuffer(conversation_id)
        stream_status = buffer.get_status()
        return Response(
            {
                "status": True,
                "result": {
                    "stream_status": stream_status or "none",
                },
            }
        )


class ConversationListView(FalconAILicenseRequired, APIView):
    """List and create conversations."""

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: ConversationListResponseSerializer,
            403: FalconErrorResponseSerializer,
        }
    )
    def get(self, request):
        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)

        if not organization:
            return _gm.forbidden_response("No organization context")

        # `metadata__hidden=True` against an empty JSONB `{}` returns NULL in
        # Postgres, which makes `exclude(...)` drop every row (NULL is not TRUE
        # but also not FALSE). Use `metadata__contains={"hidden": True}` which
        # compiles to `@>` — returns a proper boolean.
        conversations = (
            Conversation.objects.filter(
                user=request.user,
                organization=organization,
            )
            .exclude(metadata__contains={"hidden": True})
            .annotate(
                message_count=Count("messages"),
                last_message_at=Max("messages__created_at"),
            )
            .order_by("-updated_at")
        )

        # Filter by workspace if available
        if workspace:
            conversations = conversations.filter(workspace=workspace)
        else:
            conversations = without_workspace(conversations, request)

        # Search by title
        search = request.query_params.get("search", "").strip()
        if search:
            conversations = conversations.filter(title__icontains=search)

        # Pagination
        try:
            limit = min(int(request.query_params.get("limit", 20)), 100)
        except (ValueError, TypeError):
            limit = 20
        try:
            offset = max(int(request.query_params.get("offset", 0)), 0)
        except (ValueError, TypeError):
            offset = 0

        total = conversations.count()
        page = conversations[offset : offset + limit]

        serializer = ConversationListSerializer(page, many=True)
        return Response(
            {
                "status": True,
                "results": serializer.data,
                "total": total,
                "limit": limit,
                "offset": offset,
                "has_more": (offset + limit) < total,
            }
        )

    @validated_request(
        ConversationCreateRequestSerializer,
        responses={
            201: ConversationDetailResponseSerializer,
            403: FalconErrorResponseSerializer,
        },
    )
    def post(self, request):
        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)

        if not organization:
            return _gm.forbidden_response("No organization context")

        data = request.validated_data
        title = data.get("title") or "New conversation"
        context_page = data.get("context_page", "")
        # Internal/embedded conversations (Fix-tab RCA) ask to be hidden from
        # the chat-history list via the metadata.hidden mechanism the list view
        # already excludes on.
        metadata = {"hidden": True} if data.get("hidden") else {}

        conversation = Conversation.objects.create(
            user=request.user,
            organization=organization,
            workspace=workspace,
            title=title,
            context_page=context_page,
            metadata=metadata,
        )

        serializer = ConversationDetailSerializer(conversation)
        return Response(
            {"status": True, "result": serializer.data},
            status=status.HTTP_201_CREATED,
        )


class ConversationDetailView(FalconAILicenseRequired, APIView):
    """Get, update, or delete a conversation."""

    permission_classes = [IsAuthenticated]

    def _get_conversation(self, request, conversation_id):
        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)
        if not organization:
            return None, _gm.forbidden_response("No organization context")

        filters = {
            "id": conversation_id,
            "user": request.user,
            "organization": organization,
        }
        if workspace:
            filters["workspace"] = workspace
        elif not reads_every_workspace(request):
            return None, _gm.not_found("Conversation not found")

        try:
            conversation = Conversation.objects.get(**filters)
            return conversation, None
        except Conversation.DoesNotExist:
            return None, _gm.not_found("Conversation not found")

    @swagger_auto_schema(
        responses={
            200: ConversationDetailResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
        }
    )
    def get(self, request, conversation_id):
        conversation, error = self._get_conversation(request, conversation_id)
        if error:
            return error

        serializer = ConversationDetailSerializer(conversation)
        return Response({"status": True, "result": serializer.data})

    @validated_request(
        ConversationUpdateRequestSerializer,
        responses={
            200: ConversationDetailResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
        },
    )
    def patch(self, request, conversation_id):
        conversation, error = self._get_conversation(request, conversation_id)
        if error:
            return error

        data = request.validated_data
        if "title" in data:
            conversation.title = data["title"]
            conversation.save(update_fields=["title", "updated_at"])

        serializer = ConversationDetailSerializer(conversation)
        return Response({"status": True, "result": serializer.data})

    @swagger_auto_schema(
        responses={
            204: "Conversation deleted",
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
        }
    )
    def delete(self, request, conversation_id):
        conversation, error = self._get_conversation(request, conversation_id)
        if error:
            return error

        # Soft delete via BaseModel.delete()
        conversation.delete()
        return Response({"status": True}, status=status.HTTP_204_NO_CONTENT)


class MessageFeedbackView(FalconAILicenseRequired, APIView):
    """Update feedback on a message."""

    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=MessageFeedbackSerializer,
        responses={
            200: MessageFeedbackResponseSerializer,
            403: FalconErrorResponseSerializer,
            404: FalconErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, message_id):
        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)
        if not organization:
            return _gm.forbidden_response("No organization context")

        filters = {
            "id": message_id,
            "conversation__user": request.user,
            "conversation__organization": organization,
        }
        if workspace:
            filters["conversation__workspace"] = workspace
        elif not reads_every_workspace(request):
            return _gm.not_found("Message not found")

        try:
            message = Message.objects.select_related("conversation").get(**filters)
        except Message.DoesNotExist:
            return _gm.not_found("Message not found")

        message.feedback = request.validated_data["feedback"]
        message.save(update_fields=["feedback", "updated_at"])

        return Response({"status": True, "result": {"feedback": message.feedback}})


class FileUploadView(FalconAILicenseRequired, APIView):
    """Upload a file for use in Falcon AI conversations."""

    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser]

    MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
    ALLOWED_TYPES = {
        "text/plain",
        "text/csv",
        "text/markdown",
        "application/json",
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
    }

    # Text-based types where we can extract content for LLM context
    TEXT_TYPES = {
        "text/plain",
        "text/csv",
        "text/markdown",
        "application/json",
    }

    # Extensions that browsers may execute as active HTML/SVG/script content.
    BLOCKED_EXTENSIONS = frozenset(
        {".html", ".htm", ".xhtml", ".shtml", ".svg", ".svgz", ".js", ".mjs", ".xml"}
    )

    @swagger_auto_schema(
        request_body=no_body,
        manual_parameters=FALCON_FILE_UPLOAD_PARAMETERS,
        runtime_request_validation=True,
        responses={
            201: FileUploadResponseSerializer,
            400: FalconErrorResponseSerializer,
            403: FalconErrorResponseSerializer,
            503: FalconErrorResponseSerializer,
        },
    )
    def post(self, request):
        file = request.FILES.get("file")
        if not file:
            return _gm.bad_request("No file provided")

        if file.size > self.MAX_FILE_SIZE:
            return _gm.bad_request("File too large (max 10MB)")

        org = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)

        if not org:
            return _gm.forbidden_response("No organization context")

        import os
        import re

        from tfc.settings.settings import MINIO_URL, UPLOAD_BUCKET_NAME

        # Sanitize filename to prevent path traversal
        if not re.match(r"^[\w\s\-\.()]+$", file.name):
            file_name = re.sub(r"[^\w\s\-\.()]", "_", file.name)
        else:
            file_name = file.name

        object_key = f"falcon-ai/{org.id}/{uuid.uuid4()}/{file_name}"
        file_bytes = file.read()

        # Detect content type from extension if browser didn't set it.
        ext = os.path.splitext(file_name)[1].lower()
        if ext in self.BLOCKED_EXTENSIONS:
            return _gm.bad_request("File type not allowed")

        content_type = (
            (file.content_type or "application/octet-stream")
            .split(";")[0]
            .strip()
            .lower()
        )
        if content_type == "application/octet-stream":
            ext_map = {
                ".csv": "text/csv",
                ".txt": "text/plain",
                ".json": "application/json",
                ".md": "text/markdown",
                ".pdf": "application/pdf",
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".gif": "image/gif",
                ".webp": "image/webp",
                ".xlsx": (
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                ),
                ".docx": (
                    "application/vnd.openxmlformats-officedocument"
                    ".wordprocessingml.document"
                ),
            }
            content_type = ext_map.get(ext, content_type)

        if content_type not in self.ALLOWED_TYPES:
            return _gm.bad_request("File type not allowed")

        # Reject active HTML/SVG payloads even if mislabeled as text/plain.
        head_lower = file_bytes[:512].lstrip(b"\xef\xbb\xbf").lstrip().lower()
        if any(
            head_lower.startswith(marker)
            for marker in (b"<!doctype html", b"<html", b"<script", b"<svg")
        ):
            return _gm.bad_request("File type not allowed")

        # Check for dangerous file content signatures
        DANGEROUS_SIGNATURES = [
            b"MZ",  # Windows executables
            b"\x7fELF",  # Linux executables
            b"#!/",  # Shell scripts
            b"PK\x03\x04",  # Could be ZIP/JAR with executables
        ]
        safe_binary_types = (
            "application/pdf",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
        file_head = file_bytes[:4]
        for sig in DANGEROUS_SIGNATURES:
            if file_head.startswith(sig) and content_type not in safe_binary_types:
                return _gm.bad_request("File type not allowed")

        from minio.error import MinioException
        from urllib3.exceptions import HTTPError as StorageTransportError

        from tfc.utils import storage_client

        # The app's shared storage client: STORAGE_BACKEND picks S3, GCS (HMAC
        # keys) or a self-hosted MinIO, with the proxy-aware transport.
        try:
            client = storage_client.get_storage_client()
        except ValueError as error:
            return _storage_configuration_error(
                "S3_ENDPOINT" if os.getenv("S3_ENDPOINT") else "S3_ENDPOINT_URL",
                error,
            )
        # Build the URL before writing any object or row, so a bad MINIO_URL
        # fails the upload first.
        if storage_client.STORAGE_BACKEND == "minio":
            # Self-hosted keeps Falcon's URL form: MINIO_URL, path prefix kept.
            try:
                storage_base_url = storage_client.public_base_url(MINIO_URL)
            except ValueError as error:
                return _storage_configuration_error("MINIO_URL", error)
            storage_url = f"{storage_base_url}/{UPLOAD_BUCKET_NAME}/{object_key}"
        else:
            storage_url = storage_client.get_object_url(UPLOAD_BUCKET_NAME, object_key)

        safe_disp_name = re.sub(r'["\\\r\n]', "_", file_name)
        try:
            storage_client.ensure_bucket(client, UPLOAD_BUCKET_NAME)
            client.put_object(
                UPLOAD_BUCKET_NAME,
                object_key,
                io.BytesIO(file_bytes),
                len(file_bytes),
                content_type=content_type,
                metadata={
                    "Content-Disposition": f'attachment; filename="{safe_disp_name}"',
                    "X-Content-Type-Options": "nosniff",
                },
            )
        except (MinioException, StorageTransportError) as error:
            return _storage_unavailable(error)

        # Extract text content for LLM context
        text_content = ""
        is_text = content_type in self.TEXT_TYPES or file_name.endswith(
            (".csv", ".txt", ".json", ".md")
        )
        if is_text:
            try:
                text_content = file_bytes.decode("utf-8", errors="replace")[:50000]
            except Exception:
                pass

        # Excel (.xlsx) extraction
        elif content_type in (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ) or file_name.endswith(".xlsx"):
            try:
                import openpyxl

                wb = openpyxl.load_workbook(
                    io.BytesIO(file_bytes), read_only=True, data_only=True
                )
                sheets_text = []
                for sheet_name in wb.sheetnames:
                    ws = wb[sheet_name]
                    rows = []
                    for row in ws.iter_rows(
                        max_row=200, values_only=True
                    ):  # Limit to 200 rows
                        rows.append(
                            [str(cell) if cell is not None else "" for cell in row]
                        )
                    if rows:
                        # First row as headers
                        header = ",".join(rows[0])
                        data_rows = [",".join(r) for r in rows[1:]]
                        sheet_text = f"## Sheet: {sheet_name}\n{header}\n" + "\n".join(
                            data_rows
                        )
                        sheets_text.append(sheet_text)
                wb.close()
                text_content = "\n\n".join(sheets_text)[:50000]
            except ImportError:
                text_content = "Excel parsing unavailable (openpyxl not installed)"
            except Exception as e:
                text_content = f"Failed to parse Excel: {str(e)}"

        # PDF extraction
        elif content_type == "application/pdf" or file_name.endswith(".pdf"):
            try:
                import pdfplumber

                with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
                    pages_text = []
                    for i, page in enumerate(pdf.pages[:50]):  # Limit to 50 pages
                        page_text = page.extract_text()
                        if page_text:
                            pages_text.append(f"--- Page {i + 1} ---\n{page_text}")
                    text_content = "\n\n".join(pages_text)[:50000]
            except ImportError:
                text_content = "PDF parsing unavailable (pdfplumber not installed)"
            except Exception as e:
                text_content = f"Failed to parse PDF: {str(e)}"

        # DOCX extraction
        elif (
            content_type
            == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            or file_name.endswith(".docx")
        ):
            try:
                import docx

                doc = docx.Document(io.BytesIO(file_bytes))
                paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
                text_content = "\n".join(paragraphs)[:50000]
            except ImportError:
                text_content = "DOCX parsing unavailable (python-docx not installed)"
            except Exception as e:
                text_content = f"Failed to parse DOCX: {str(e)}"

        falcon_file = FalconFile.objects.create(
            organization=org,
            workspace=workspace,
            user=request.user,
            name=file_name,
            size=file.size,
            content_type=content_type,
            storage_key=object_key,
            storage_url=storage_url,
            text_content=text_content,
        )

        download_url = build_falcon_file_download_url(request, falcon_file)

        response = Response(
            {
                "status": True,
                "result": {
                    "id": str(falcon_file.id),
                    "name": falcon_file.name,
                    "size": falcon_file.size,
                    "content_type": falcon_file.content_type,
                    "url": download_url,
                },
            },
            status=201,
        )
        response["X-Content-Type-Options"] = "nosniff"
        return response


FALCON_DOWNLOAD_SIGNER_SALT = "falcon-ai-file-download"
FALCON_DOWNLOAD_URL_TTL_SECONDS = 900


def build_falcon_file_download_url(request, falcon_file: FalconFile) -> str:
    """Return a short-lived signed backend download URL for a Falcon file.

    Serving through the backend guarantees ``Content-Disposition: attachment``
    and ``X-Content-Type-Options: nosniff`` on every storage backend (MinIO,
    S3, and GCS), including backends whose presigned URLs cannot override
    ``X-Content-Type-Options``.
    """
    signer = TimestampSigner(salt=FALCON_DOWNLOAD_SIGNER_SALT)
    token = signer.sign_object(
        {
            "file_id": str(falcon_file.id),
            "org_id": str(falcon_file.organization_id),
        }
    )
    path = reverse("falcon-file-download", kwargs={"token": token})
    if request is None:
        return path
    return str(request.build_absolute_uri(path))


class FalconFileDownloadView(APIView):
    """Serve a private Falcon upload via short-lived signed token with safe headers."""

    authentication_classes: list[type] = []
    permission_classes = [AllowAny]

    def get(self, request, token: str):
        from minio.error import MinioException
        from urllib3.exceptions import HTTPError as StorageTransportError

        from tfc.settings.settings import UPLOAD_BUCKET_NAME
        from tfc.utils import storage_client

        signer = TimestampSigner(salt=FALCON_DOWNLOAD_SIGNER_SALT)
        try:
            payload = signer.unsign_object(
                token, max_age=FALCON_DOWNLOAD_URL_TTL_SECONDS
            )
        except (SignatureExpired, BadSignature, ValueError):
            return _gm.forbidden_response("Invalid or expired download link")

        file_id = payload.get("file_id") if isinstance(payload, dict) else None
        org_id = payload.get("org_id") if isinstance(payload, dict) else None
        if not file_id or not org_id:
            return _gm.forbidden_response("Invalid download link")

        falcon_file = FalconFile.objects.filter(
            id=file_id, organization_id=org_id
        ).first()
        if falcon_file is None or not falcon_file.storage_key:
            return _gm.not_found("File not found")

        try:
            client = storage_client.get_storage_client()
        except ValueError as error:
            return _storage_configuration_error(
                "S3_ENDPOINT" if os.getenv("S3_ENDPOINT") else "S3_ENDPOINT_URL",
                error,
            )

        obj = None
        try:
            obj = client.get_object(UPLOAD_BUCKET_NAME, falcon_file.storage_key)
            data = obj.read()
        except (MinioException, StorageTransportError) as error:
            return _storage_unavailable(error)
        finally:
            if obj is not None:
                try:
                    obj.close()
                    if hasattr(obj, "release_conn"):
                        obj.release_conn()
                except Exception as close_err:  # noqa: BLE001 - best-effort stream cleanup after read
                    structlog.get_logger(__name__).warning(
                        "falcon_file_stream_close_failed",
                        error=str(close_err),
                    )

        safe_content_type = (
            falcon_file.content_type
            if falcon_file.content_type in FileUploadView.ALLOWED_TYPES
            else "application/octet-stream"
        )
        safe_disp_name = re.sub(r'["\\\r\n]', "_", falcon_file.name or "download")
        resp = HttpResponse(data, content_type=safe_content_type)
        resp["Content-Disposition"] = f'attachment; filename="{safe_disp_name}"'
        resp["X-Content-Type-Options"] = "nosniff"
        resp["Cache-Control"] = "private, no-store"
        resp["Content-Security-Policy"] = "sandbox"
        return resp
