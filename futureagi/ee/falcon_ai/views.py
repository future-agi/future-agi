from __future__ import annotations

import io
import uuid
from contextlib import closing
from tempfile import SpooledTemporaryFile
from xml.etree.ElementTree import Element, ParseError
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, LargeZipFile, ZipFile

import structlog
from defusedxml import DefusedXmlException
from defusedxml.ElementTree import iterparse
from django.db.models import Count, Max
from drf_yasg import openapi
from drf_yasg.utils import no_body, swagger_auto_schema
from rest_framework import status
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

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


class StreamStatusView(APIView):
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


class ConversationListView(APIView):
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


class ConversationDetailView(APIView):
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


class MessageFeedbackView(APIView):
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


class _OfficeArchiveError(ValueError):
    """Raised when an uploaded Office archive fails safety or resource bounds."""


def _validate_office_xml_part(
    stream,
    filename: str,
    *,
    xml_elements: int,
    max_xml_elements: int,
    max_xml_depth: int,
) -> int:
    """Inspect an archive member for DTDs, nesting depth, and element count."""
    named_xml = filename.lower().endswith((".xml", ".rels"))
    stack: list[Element] = []
    root = None
    try:
        for event, element in iterparse(stream, ("start", "end"), forbid_dtd=True):
            if event == "end":
                stack.pop()
                if stack:
                    stack[-1].remove(element)
                element.clear()
                continue
            if not stack:
                root = element.tag
            if len(stack) >= max_xml_depth:
                raise _OfficeArchiveError("Office file XML nesting exceeds limit")
            xml_elements += 1
            if xml_elements > max_xml_elements:
                raise _OfficeArchiveError("Office file exceeds XML element limit")
            stack.append(element)
    except ParseError:
        if root is not None or named_xml:
            raise
    return xml_elements


def _prepare_office_archive(
    file_bytes: bytes,
    *,
    max_expanded_bytes: int,
    max_parts: int,
    max_xml_elements: int,
    max_xml_depth: int,
) -> SpooledTemporaryFile[bytes]:
    """Validate an Office ZIP container and return a verified copy for parsing.

    Checks archive entry count, declared and actual expanded bytes, compression
    methods, duplicate entry names, and XML structure before any upload is
    stored or passed to openpyxl / python-docx.
    """
    checked: SpooledTemporaryFile[bytes] = SpooledTemporaryFile(max_size=1024 * 1024)
    try:
        try:
            with ZipFile(io.BytesIO(file_bytes)) as source:
                parts = source.infolist()
                if len(parts) > max_parts:
                    raise _OfficeArchiveError(
                        "Office file contains too many archive entries"
                    )
                total_declared = 0
                for part in parts:
                    if part.file_size < 0:
                        raise _OfficeArchiveError("Invalid Office file format")
                    total_declared += part.file_size
                    if total_declared > max_expanded_bytes:
                        raise _OfficeArchiveError(
                            "Office file exceeds the expanded size limit"
                        )
                remaining = max_expanded_bytes
                seen_names: set[str] = set()
                with ZipFile(checked, "w") as target:
                    for part in parts:
                        if part.is_dir():
                            continue
                        if part.filename in seen_names:
                            raise _OfficeArchiveError(
                                "Office file contains duplicate archive entries"
                            )
                        seen_names.add(part.filename)
                        if part.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
                            raise _OfficeArchiveError(
                                "Unsupported Office archive compression"
                            )
                        with (
                            source.open(part) as src,
                            target.open(part.filename, "w") as dst,
                        ):
                            while chunk := src.read(64 * 1024):
                                remaining -= len(chunk)
                                if remaining < 0:
                                    raise _OfficeArchiveError(
                                        "Office file exceeds the expanded size limit"
                                    )
                                dst.write(chunk)
        except _OfficeArchiveError:
            raise
        except (BadZipFile, LargeZipFile, OSError, RuntimeError, ValueError) as exc:
            raise _OfficeArchiveError("Invalid Office file format") from exc

        checked.seek(0)
        try:
            xml_elements = 0
            with ZipFile(checked) as archive:
                for part in archive.infolist():
                    if part.is_dir():
                        continue
                    with archive.open(part) as stream:
                        xml_elements = _validate_office_xml_part(
                            stream,
                            part.filename,
                            xml_elements=xml_elements,
                            max_xml_elements=max_xml_elements,
                            max_xml_depth=max_xml_depth,
                        )
        except _OfficeArchiveError:
            raise
        except (DefusedXmlException, ParseError) as exc:
            raise _OfficeArchiveError("Invalid Office XML content") from exc

        checked.seek(0)
        return checked
    except Exception:
        checked.close()
        raise


def _extract_xlsx_text(
    wb,
    *,
    max_chars: int,
    max_rows_per_sheet: int,
    max_total_rows: int,
    max_sheets: int,
) -> str:
    """Extract CSV-formatted workbook text, stopping as soon as budgets fill."""
    if max_chars <= 0:
        return ""
    chunks: list[str] = []
    remaining = max_chars
    total_rows = 0
    has_sheet = False

    def append_text(piece: str) -> bool:
        nonlocal remaining
        if remaining <= 0:
            return False
        if len(piece) >= remaining:
            chunks.append(piece[:remaining])
            remaining = 0
            return False
        chunks.append(piece)
        remaining -= len(piece)
        return True

    for sheet_index, sheet_name in enumerate(wb.sheetnames):
        if remaining <= 0 or total_rows >= max_total_rows:
            break
        if sheet_index >= max_sheets:
            break
        ws = wb[sheet_name]
        row_limit = min(max_rows_per_sheet, max_total_rows - total_rows)
        first_row = True
        for row in ws.iter_rows(max_row=row_limit, values_only=True):
            total_rows += 1
            row_parts: list[str] = []
            row_len = 0
            row_cap = remaining
            for cell in row:
                text = str(cell)[:row_cap] if cell is not None else ""
                if row_parts:
                    row_len += 1
                row_parts.append(text)
                row_len += len(text)
                if row_len >= row_cap:
                    break
            line = ",".join(row_parts)
            if first_row:
                prefix = "\n\n" if has_sheet else ""
                first_row = False
                has_sheet = True
                if not append_text(f"{prefix}## Sheet: {sheet_name}\n{line}"):
                    break
            else:
                if not append_text(f"\n{line}"):
                    break
            if total_rows >= max_total_rows:
                break
        if remaining <= 0 or total_rows >= max_total_rows:
            break

    return "".join(chunks)


def _extract_docx_text(
    doc,
    *,
    max_chars: int,
    max_paragraphs: int,
) -> str:
    """Extract non-empty DOCX paragraphs, stopping once budgets fill."""
    if max_chars <= 0:
        return ""
    chunks: list[str] = []
    remaining = max_chars
    has_paragraph = False
    for index, paragraph in enumerate(doc.paragraphs):
        if remaining <= 0 or index >= max_paragraphs:
            break
        text = paragraph.text
        if not text or not text.strip():
            continue
        if has_paragraph:
            if remaining <= 1:
                chunks.append("\n")
                remaining = 0
                break
            piece = f"\n{text[: remaining - 1]}"
        else:
            piece = text[:remaining]
        has_paragraph = True
        if len(piece) >= remaining:
            chunks.append(piece[:remaining])
            remaining = 0
            break
        chunks.append(piece)
        remaining -= len(piece)
    return "".join(chunks)


class FileUploadView(APIView):
    """Upload a file for use in Falcon AI conversations."""

    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser]

    MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
    MAX_TEXT_CONTENT_CHARS = 50_000
    MAX_OFFICE_EXPANDED_BYTES = 32 * 1024 * 1024  # 32MB
    MAX_OFFICE_ARCHIVE_PARTS = 4096
    MAX_OFFICE_XML_ELEMENTS = 500_000
    MAX_OFFICE_XML_DEPTH = 128
    MAX_XLSX_ROWS_PER_SHEET = 200
    MAX_XLSX_TOTAL_ROWS = 1_000
    MAX_XLSX_SHEETS = 100
    MAX_DOCX_PARAGRAPHS = 5_000
    XLSX_CONTENT_TYPE = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    DOCX_CONTENT_TYPE = (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    ALLOWED_TYPES = {
        "text/plain",
        "text/csv",
        "text/html",
        "text/markdown",
        "application/json",
        "application/pdf",
        XLSX_CONTENT_TYPE,
        DOCX_CONTENT_TYPE,
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
    }

    # Text-based types where we can extract content for LLM context
    TEXT_TYPES = {
        "text/plain",
        "text/csv",
        "text/html",
        "text/markdown",
        "application/json",
    }
    TEXT_EXTENSIONS = {".csv", ".txt", ".json", ".md", ".html"}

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
        if len(file_bytes) > self.MAX_FILE_SIZE:
            return _gm.bad_request("File too large (max 10MB)")

        # Detect content type from extension if browser didn't set it.
        ext = os.path.splitext(file_name)[1].lower()
        content_type = file.content_type or "application/octet-stream"
        if content_type == "application/octet-stream":
            ext_map = {
                ".csv": "text/csv",
                ".txt": "text/plain",
                ".json": "application/json",
                ".html": "text/html",
                ".md": "text/markdown",
                ".pdf": "application/pdf",
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".gif": "image/gif",
                ".webp": "image/webp",
                ".xlsx": self.XLSX_CONTENT_TYPE,
                ".docx": self.DOCX_CONTENT_TYPE,
            }
            content_type = ext_map.get(ext, content_type)

        if content_type not in self.ALLOWED_TYPES:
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
            self.XLSX_CONTENT_TYPE,
            self.DOCX_CONTENT_TYPE,
        )
        file_head = file_bytes[:4]
        for sig in DANGEROUS_SIGNATURES:
            if file_head.startswith(sig) and content_type not in safe_binary_types:
                return _gm.bad_request("File type not allowed")

        is_text = content_type in self.TEXT_TYPES or ext in self.TEXT_EXTENSIONS
        is_xlsx = False
        is_pdf = False
        is_docx = False
        if not is_text:
            if content_type == self.XLSX_CONTENT_TYPE or ext == ".xlsx":
                is_xlsx = True
            elif content_type == "application/pdf" or ext == ".pdf":
                is_pdf = True
            elif content_type == self.DOCX_CONTENT_TYPE or ext == ".docx":
                is_docx = True

        verified_office_archive: SpooledTemporaryFile[bytes] | None = None
        if is_xlsx or is_docx:
            try:
                verified_office_archive = _prepare_office_archive(
                    file_bytes,
                    max_expanded_bytes=self.MAX_OFFICE_EXPANDED_BYTES,
                    max_parts=self.MAX_OFFICE_ARCHIVE_PARTS,
                    max_xml_elements=self.MAX_OFFICE_XML_ELEMENTS,
                    max_xml_depth=self.MAX_OFFICE_XML_DEPTH,
                )
            except _OfficeArchiveError as error:
                return _gm.bad_request(str(error))

        try:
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
                storage_url = storage_client.get_object_url(
                    UPLOAD_BUCKET_NAME, object_key
                )

            try:
                storage_client.ensure_bucket(client, UPLOAD_BUCKET_NAME)
                client.put_object(
                    UPLOAD_BUCKET_NAME,
                    object_key,
                    io.BytesIO(file_bytes),
                    len(file_bytes),
                    content_type=content_type,
                )
            except (MinioException, StorageTransportError) as error:
                return _storage_unavailable(error)

            # Extract text content for LLM context
            text_content = ""
            if is_text:
                try:
                    decoded = file_bytes.decode("utf-8", errors="replace")
                    text_content = decoded[: self.MAX_TEXT_CONTENT_CHARS]
                except Exception:
                    pass

            # Excel (.xlsx) extraction
            elif is_xlsx and verified_office_archive is not None:
                try:
                    import openpyxl

                    with closing(
                        openpyxl.load_workbook(
                            verified_office_archive,
                            read_only=True,
                            data_only=True,
                            keep_links=False,
                        )
                    ) as wb:
                        text_content = _extract_xlsx_text(
                            wb,
                            max_chars=self.MAX_TEXT_CONTENT_CHARS,
                            max_rows_per_sheet=self.MAX_XLSX_ROWS_PER_SHEET,
                            max_total_rows=self.MAX_XLSX_TOTAL_ROWS,
                            max_sheets=self.MAX_XLSX_SHEETS,
                        )
                except ImportError:
                    text_content = "Excel parsing unavailable (openpyxl not installed)"
                except Exception as e:
                    text_content = f"Failed to parse Excel: {str(e)}"

            # PDF extraction
            elif is_pdf:
                try:
                    import pdfplumber

                    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
                        pages_text = []
                        for i, page in enumerate(pdf.pages[:50]):  # Limit to 50 pages
                            page_text = page.extract_text()
                            if page_text:
                                pages_text.append(f"--- Page {i + 1} ---\n{page_text}")
                        joined = "\n\n".join(pages_text)
                        text_content = joined[: self.MAX_TEXT_CONTENT_CHARS]
                except ImportError:
                    text_content = "PDF parsing unavailable (pdfplumber not installed)"
                except Exception as e:
                    text_content = f"Failed to parse PDF: {str(e)}"

            # DOCX extraction
            elif is_docx and verified_office_archive is not None:
                try:
                    import docx

                    doc = docx.Document(verified_office_archive)
                    text_content = _extract_docx_text(
                        doc,
                        max_chars=self.MAX_TEXT_CONTENT_CHARS,
                        max_paragraphs=self.MAX_DOCX_PARAGRAPHS,
                    )
                except ImportError:
                    text_content = (
                        "DOCX parsing unavailable (python-docx not installed)"
                    )
                except Exception as e:
                    text_content = f"Failed to parse DOCX: {str(e)}"
        finally:
            if verified_office_archive is not None:
                verified_office_archive.close()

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

        return Response(
            {
                "status": True,
                "result": {
                    "id": str(falcon_file.id),
                    "name": falcon_file.name,
                    "size": falcon_file.size,
                    "content_type": falcon_file.content_type,
                    "url": storage_url,
                },
            },
            status=201,
        )
