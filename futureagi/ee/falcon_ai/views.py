from __future__ import annotations

import csv
import io
import posixpath
import time
import uuid
import zlib
from contextlib import closing
from tempfile import SpooledTemporaryFile
from typing import NamedTuple
from xml.etree.ElementTree import Element, ParseError
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, LargeZipFile, ZipFile, ZipInfo

import structlog
from defusedxml import DefusedXmlException
from defusedxml.ElementTree import DefusedXMLParser, iterparse
from django.db.models import Count, Max
from django.http import HttpResponse
from drf_yasg import openapi
from drf_yasg.utils import no_body, swagger_auto_schema
from rest_framework import status
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ee.falcon_ai import file_text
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
from ee.falcon_ai.toolkit.clean import clean_text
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

    # A chat belongs to one person, and a Viewer has chats as everybody does. What
    # Falcon may do in them is decided by ``read_only_role``.
    workspace_write_exempt = True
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

    workspace_write_exempt = True  # One's own chat, as in ``ConversationListView``.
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

    workspace_write_exempt = True  # One's own chat, as in ``ConversationListView``.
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


def falcon_file_download_url(file_id) -> str:
    """Return the authenticated app endpoint URL for a Falcon attachment."""
    return f"/falcon-ai/files/{file_id}/"


class _OfficeArchiveError(ValueError):
    """Raised when an uploaded Office archive fails safety or resource bounds."""


_CONTENT_TYPES = "[Content_Types].xml"
_WORKSHEET_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
)
_SHARED_STRINGS_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedstrings+xml"
)
_VML_TYPE = "application/vnd.openxmlformats-officedocument.vmldrawing"


def _validate_office_parts(
    parts: list[ZipInfo], *, max_parts: int, max_expanded_bytes: int
) -> None:
    if len(parts) > max_parts:
        raise _OfficeArchiveError("Office file contains too many archive entries")
    seen_names: set[str] = set()
    total_declared = 0
    for part in parts:
        if part.file_size < 0:
            raise _OfficeArchiveError("Invalid Office file format")
        total_declared += part.file_size
        if total_declared > max_expanded_bytes:
            raise _OfficeArchiveError("Office file exceeds the expanded size limit")
        if part.is_dir():
            continue
        if part.filename in seen_names:
            raise _OfficeArchiveError("Office file contains duplicate archive entries")
        seen_names.add(part.filename)
        if part.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
            raise _OfficeArchiveError("Unsupported Office archive compression")


_VML_REL_SUFFIX = "/vmldrawing"
_SHARED_STRINGS_REL_SUFFIX = "/sharedstrings"
_REL_KINDS = (_VML_REL_SUFFIX, _SHARED_STRINGS_REL_SUFFIX)


def _normalize_office_part_name(name: str) -> str:
    """Normalize an archive or manifest part path to a lowercase leading-slash key."""
    normalized = posixpath.normpath("/" + name.replace("\\", "/").lstrip("/"))
    return normalized.lower()


def _office_part_extension(filename: str) -> str:
    """Return the lowercase file extension, or empty string for extensionless entries."""
    base = posixpath.basename(filename.replace("\\", "/"))
    if "." not in base:
        return ""
    return base.rsplit(".", 1)[1].lower()


def _resolve_office_rel_target(rels_filename: str, target: str) -> str:
    """Resolve a relative or absolute relationship target against its .rels owner."""
    cleaned = target.strip().replace("\\", "/")
    if cleaned.startswith("/"):
        return _normalize_office_part_name(cleaned)
    rels_dir = posixpath.dirname(rels_filename.replace("\\", "/"))
    if posixpath.basename(rels_dir).lower() == "_rels":
        owner_dir = posixpath.dirname(rels_dir)
    else:
        owner_dir = rels_dir
    joined = posixpath.join(owner_dir, cleaned) if owner_dir else cleaned
    return _normalize_office_part_name(joined)


def _peek_office_head(stream) -> tuple[bytes, bytes]:
    """Return raw leading bytes and ASCII-normalized non-whitespace prefix."""
    raw = stream.peek(128)
    head = raw
    for bom in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff", b"\xef\xbb\xbf"):
        if head.startswith(bom):
            head = head[len(bom) :]
            break
    else:
        if head.startswith((b"\xff\xfe", b"\xfe\xff")):
            head = head[2:].replace(b"\x00", b"")
        elif b"\x00" in head[:8]:
            head = head.replace(b"\x00", b"")
    return raw, head.lstrip(b" \t\r\n")


def _office_part_is_xml(
    stream,
    filename: str,
    content_type: str,
    *,
    rel_types: set[str] | None = None,
) -> bool:
    # A part is XML when its declaration or name says so, or when its first
    # non-whitespace byte is "<" (after BOM/UTF-16 normalisation). Anything
    # else cannot be read as XML by openpyxl or python-docx either, so binary
    # parts (printer settings, embedded fonts, ActiveX, media) stay unparsed;
    # their bytes still count toward the archive budgets. VML is Excel's legacy
    # drawing format for comments and controls; keep genuine .vml drawing parts
    # unparsed unless they carry a DTD declaration or are referenced by a
    # non-VML relationship.
    lower_name = filename.lower()
    if content_type.endswith(("+xml", "/xml")):
        return True
    if lower_name.endswith((".xml", ".rels")):
        return True
    rels = rel_types or set()
    vml_only_rel = bool(rels) and all(t.endswith(_VML_REL_SUFFIX) for t in rels)
    raw_head, stripped_head = _peek_office_head(stream)
    is_genuine_vml = (
        content_type == _VML_TYPE
        and lower_name.endswith(".vml")
        and (not rels or vml_only_rel)
    )
    if is_genuine_vml:
        lowered_head = stripped_head.lower()
        return b"<!doctype" in lowered_head or b"<!entity" in lowered_head
    if stripped_head.startswith(b"<"):
        return True
    # A peek window of only whitespace may hide markup further in; parse it.
    return not stripped_head and any(ws in raw_head for ws in b" \t\r\n")


_MAX_NAMESPACE_CHARS = 1_000


def _refuse_long_namespace(prefix: str | None, uri: str | None) -> None:
    if len(uri or "") > _MAX_NAMESPACE_CHARS:
        raise _OfficeArchiveError("Office file has an XML namespace that is too long")


class LastCell(NamedTuple):
    """The last row and column of a worksheet that hold a value, 0 if none does."""

    row: int
    column: int
    open_formulas: int = 0  # cells with a formula whose result is not in the file


_LAST_COLUMN = 16_384


def _column_of(cell: str) -> int:
    """The number of a cell's column. One that does not say it can be anywhere."""
    letters = cell.rstrip("0123456789")
    if len(letters) > 3:  # XFD is the last one, and an address can have millions.
        return _LAST_COLUMN
    column = 0
    for letter in letters.upper():
        if not "A" <= letter <= "Z":
            return _LAST_COLUMN
        column = column * 26 + ord(letter) - 64
    return min(column or _LAST_COLUMN, _LAST_COLUMN)


def _validate_office_xml_part(
    stream,
    *,
    remaining_elements: int,
    max_xml_depth: int,
    overrides: dict[str, str] | None = None,
    defaults: dict[str, str] | None = None,
    rels_filename: str | None = None,
    rel_targets: dict[str, set[str]] | None = None,
    last_cells: dict[str, LastCell] | None = None,
    part_name: str = "",
) -> int:
    """Stream an XML part, collecting manifest types and relationship targets.

    ``last_cells`` gets the last cell of a worksheet with a value. A formula without a
    stored result, or with "", holds none.
    """
    last_row = last_column = open_formulas = 0
    has_formula = has_result = False
    stack: list[Element] = []
    row_number = column = 0
    parser = DefusedXMLParser(forbid_dtd=True)
    # Every name below it is written out with its namespace: a file of 2 KB can make
    # a hundred billion characters of it. Refused where it is declared.
    parser.parser.StartNamespaceDeclHandler = _refuse_long_namespace
    for event, element in iterparse(
        stream, ("start", "end"), parser=parser, forbid_dtd=True
    ):
        if event == "end":
            stack.pop()
            # worksheet > sheetData > row > c > v, or is > t for a text in the cell
            if (
                last_cells is not None
                and element.text
                and (
                    (len(stack) == 4 and element.tag.endswith("}v"))
                    or (
                        len(stack) > 4
                        and element.tag.endswith("}t")
                        and stack[4].tag.endswith("}is")
                    )
                )
            ):
                last_row = max(last_row, row_number)
                last_column = max(last_column, column)
            if last_cells is not None and len(stack) == 4:
                if element.tag.endswith("}f"):
                    has_formula = True
                elif element.tag.endswith("}v"):
                    # An empty text is a result, and Excel says that it is a text.
                    has_result = bool(element.text) or stack[3].get("t") == "str"
            elif len(stack) == 3:
                open_formulas += has_formula and not has_result
                has_formula = has_result = False
            if stack:
                stack[-1].remove(element)
            element.clear()
            continue
        if len(stack) >= max_xml_depth:
            raise _OfficeArchiveError("Office file XML nesting exceeds limit")
        remaining_elements -= 1
        if remaining_elements < 0:
            raise _OfficeArchiveError("Office file exceeds XML element limit")
        if len(stack) == 1:
            tag = element.tag.rsplit("}", 1)[-1]
            if overrides is not None and defaults is not None:
                # Override keys are normalized absolute part names; Default keys are extensions.
                if tag == "Override":
                    name = _normalize_office_part_name(element.attrib["PartName"])
                    overrides[name] = element.attrib["ContentType"].lower()
                elif tag == "Default":
                    extension = element.attrib["Extension"].strip().lstrip(".").lower()
                    defaults[extension] = element.attrib["ContentType"].lower()
            if (
                rels_filename is not None
                and rel_targets is not None
                and tag == "Relationship"
            ):
                mode = element.attrib.get("TargetMode", "").strip().lower()
                target = element.attrib.get("Target", "").strip()
                if mode != "external" and target:
                    resolved = _resolve_office_rel_target(rels_filename, target)
                    rel_type = element.attrib.get("Type", "").strip().lower()
                    # Only what is asked for later. Any number of types can name one
                    # part, and any number of parts can have that name.
                    kind = next(
                        (one for one in _REL_KINDS if rel_type.endswith(one)), ""
                    )
                    rel_targets.setdefault(resolved, set()).add(kind)
        if len(stack) == 2 and element.tag.endswith("}row"):
            # As openpyxl counts them.
            number = element.attrib.get("r")
            row_number = row_number + 1 if number is None else int(float(number))
            column = 0
        if last_cells is not None and len(stack) == 3:
            # A cell without an address stands beside the one before it.
            address = element.attrib.get("r")
            column = _column_of(address) if address else min(column + 1, _LAST_COLUMN)
        stack.append(element)
    if last_cells is not None:
        last_cells[part_name] = LastCell(last_row, last_column, open_formulas)
    return remaining_elements


def _prepare_office_archive(
    file_bytes: bytes,
    *,
    max_expanded_bytes: int,
    max_parts: int,
    max_xml_elements: int,
    max_xml_depth: int,
    max_worksheet_elements: int = 0,
    last_cells: dict[str, LastCell] | None = None,
) -> SpooledTemporaryFile[bytes]:
    """Validate an Office ZIP container and return a verified copy for parsing.

    ``last_cells`` gets the last row and column with a value of each worksheet, by part
    name.

    Checks archive entry count, declared and actual expanded bytes, compression
    methods, duplicate entry names, and XML structure before any upload is
    stored or passed to openpyxl / python-docx.
    """
    checked: SpooledTemporaryFile[bytes] = SpooledTemporaryFile(max_size=1024 * 1024)
    try:
        try:
            with ZipFile(io.BytesIO(file_bytes)) as source:
                parts = source.infolist()
                _validate_office_parts(
                    parts, max_parts=max_parts, max_expanded_bytes=max_expanded_bytes
                )
                remaining = max_expanded_bytes
                with ZipFile(checked, "w") as target:
                    for part in parts:
                        if part.is_dir():
                            continue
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
        except (
            BadZipFile,
            LargeZipFile,
            OSError,
            RuntimeError,
            ValueError,
            EOFError,
            LookupError,
            zlib.error,
        ) as exc:
            raise _OfficeArchiveError("Invalid Office file format") from exc

        checked.seek(0)
        try:
            overrides: dict[str, str] = {}
            defaults: dict[str, str] = {}
            rel_targets: dict[str, set[str]] = {}
            xml_left = max_xml_elements
            worksheet_left = max_worksheet_elements
            content_types_key = _normalize_office_part_name(_CONTENT_TYPES)
            with ZipFile(checked) as archive:
                # Validate [Content_Types].xml first, then .rels parts so every
                # relationship target is known before inspecting other entries.
                def _part_order(info: ZipInfo) -> int:
                    norm = _normalize_office_part_name(info.filename)
                    if norm == content_types_key:
                        return 0
                    if norm.endswith(".rels"):
                        return 1
                    return 2

                parts = sorted(archive.infolist(), key=_part_order)
                for part in parts:
                    name = part.filename
                    norm_name = _normalize_office_part_name(name)
                    extension = _office_part_extension(name)
                    kind = overrides.get(norm_name, defaults.get(extension, ""))
                    is_manifest = norm_name == content_types_key
                    is_rels = norm_name.endswith(".rels")
                    with archive.open(part) as stream:
                        if not _office_part_is_xml(
                            stream,
                            name,
                            kind,
                            rel_types=rel_targets.get(norm_name),
                        ):
                            continue
                        part_rel_types = rel_targets.get(norm_name) or set()
                        is_shared_strings = (
                            not is_manifest
                            and not is_rels
                            and (
                                kind == _SHARED_STRINGS_TYPE
                                or any(
                                    rel_type.endswith(_SHARED_STRINGS_REL_SUFFIX)
                                    for rel_type in part_rel_types
                                )
                            )
                        )
                        worksheet = max_worksheet_elements > 0 and (
                            kind == _WORKSHEET_TYPE or is_shared_strings
                        )
                        remaining = worksheet_left if worksheet else xml_left
                        left = _validate_office_xml_part(
                            stream,
                            remaining_elements=remaining,
                            max_xml_depth=max_xml_depth,
                            overrides=overrides if is_manifest else None,
                            defaults=defaults if is_manifest else None,
                            rels_filename=name if is_rels else None,
                            rel_targets=rel_targets if is_rels else None,
                            last_cells=last_cells if kind == _WORKSHEET_TYPE else None,
                            part_name=norm_name,
                        )
                        if worksheet:
                            worksheet_left = left
                        else:
                            xml_left = left
        except _OfficeArchiveError:
            raise
        except (
            DefusedXmlException,
            ParseError,
            LookupError,
            OverflowError,
            ValueError,
        ) as exc:
            raise _OfficeArchiveError("Invalid Office XML content") from exc

        checked.seek(0)
        return checked
    except Exception:
        checked.close()
        raise


def _csv_line(row, max_chars: int) -> str:
    """One row as CSV, so that a comma or a line break in a cell stays in it.

    Longer than ``max_chars`` when the row is, but never by more than one cell: many
    cells of a small file can show the same long text.
    """
    cells: list[str] = []
    for cell in row:
        cells.append("" if cell is None else str(cell)[: max_chars + 1])
        max_chars -= len(cells[-1]) + 1
        if max_chars < 0:
            break
    line = io.StringIO()
    csv.writer(line, lineterminator="").writerow(cells)
    return line.getvalue()


def _load_workbook(archive):
    """The workbook for reading. openpyxl, without what can only go wrong here."""
    from openpyxl.chartsheet import Chartsheet
    from openpyxl.reader.excel import ExcelReader

    class Reader(ExcelReader):
        def read_workbook(self):
            super().read_workbook()
            sheets = self.parser.find_sheets

            def each_part_once():
                # A sheet that does not say its size is read through here, for each
                # name again, and no limit counts yet.
                parts = set()
                for sheet, rel in sheets():
                    if rel.target not in parts:
                        parts.add(rel.target)
                        yield sheet, rel

            self.parser.find_sheets = each_part_once
            # Names of cells are not used, and a chart sheet has no place for them.
            self.parser.assign_names = lambda: None

        def read_chartsheet(self, sheet, rel):
            # Only its name. An unusual font in a chart ended the whole loading.
            self.wb._add_sheet(Chartsheet(parent=self.wb, title=sheet.name))

    reader = Reader(archive, read_only=True, data_only=True, keep_links=False)
    reader.read()
    return reader.wb


class _OutOfTime(Exception):
    """Reading this workbook has taken as long as it may."""


class _SheetSource:
    """The XML of a worksheet until the time is up.

    openpyxl can go through millions of cells before it hands out the next row.
    """

    def __init__(self, source, until: float):
        self._source = source
        self._until = until

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._source.close()

    def read(self, size: int = -1) -> bytes:
        if time.thread_time() > self._until:
            raise _OutOfTime
        data: bytes = self._source.read(size)
        return data


def _sheet_rows(ws, *, max_row: int, max_col: int | None, until: float):
    """The rows of a read-only worksheet as tuples of values."""
    if open_source := getattr(ws, "_get_source", None):
        ws._get_source = lambda: _SheetSource(open_source(), until)
    for row in ws.iter_rows(max_row=max_row, max_col=max_col, values_only=True):
        if time.thread_time() > until:
            raise _OutOfTime
        yield row


def _extract_xlsx_text(
    wb,
    *,
    max_chars: int,
    max_rows_per_sheet: int,
    max_total_rows: int,
    max_sheets: int,
    max_cells: int,
    max_seconds: float,
    last_cells: dict[str, LastCell] | None = None,
) -> str:
    """CSV-formatted workbook text, stopping as soon as budgets fill.

    Its last line says what of the workbook is not in it, or that it is whole.
    ``last_cells`` holds the last row and column with a value of each worksheet, by part
    name.

    ``max_cells`` and ``max_seconds`` of this thread's own time bound the work, not
    only what is kept: a file of 5 KB can have a billion cells without a value.
    """
    if max_chars <= 0:
        return ""
    chunks: list[str] = []
    remaining = max_chars
    total_rows = 0
    visited: set[str] = set()
    missing: list[str] = []
    open_formulas = 0
    until = time.thread_time() + max_seconds

    def name_only(sheet_name: str, remark: str) -> None:
        nonlocal remaining
        line = f"\n\n## Sheet: {sheet_name}\n({remark})"
        line = line if chunks else line.lstrip()
        if len(line) <= remaining:
            chunks.append(line)
            remaining -= len(line)

    for sheet_index, sheet_name in enumerate(wb.sheetnames):
        if (
            remaining <= 0
            or total_rows >= max_total_rows
            or sheet_index >= max_sheets
            or max_cells <= 0
            or time.thread_time() > until
        ):
            left = wb.sheetnames[sheet_index:]
            names = ", ".join(file_text.sheet_name(name) for name in left[:20])
            missing.append(f"{len(left)} more sheets were not kept: {names}.")
            break
        ws = wb[sheet_name]
        if not hasattr(ws, "iter_rows"):
            name_only(sheet_name, "a chart, no cells")
            continue
        # The list of sheets can name the same package part twice.
        part_path = getattr(ws, "_worksheet_path", None) or ""
        if part_path:
            if part_path in visited:
                continue
            visited.add(part_path)
        rows_in_all, columns, formulas = (last_cells or {}).get(
            _normalize_office_part_name(part_path), (None, None, 0)
        )
        open_formulas += formulas
        if rows_in_all == 0:
            # Empty, or only formulas whose results are not in the file.
            name_only(sheet_name, "no stored values")
            continue
        row_limit = min(max_rows_per_sheet, max_total_rows - total_rows)
        if rows_in_all is not None:
            # Below and beside these there are only formatted cells and formulas
            # without a result.
            row_limit = min(row_limit, rows_in_all)
        kept_rows = 0
        seen_rows = 0
        # Rows without a value: kept when a row with one follows.
        blank = 0
        prefix = "\n\n" if chunks else ""
        more = False
        # A sheet that does not say its size has rows of different lengths. They are
        # not filled up, or one long row would make all the others as long.
        sized = getattr(ws, "max_column", None) is not None
        rows = _sheet_rows(
            ws, max_row=row_limit, max_col=columns if sized else None, until=until
        )
        try:
            for row in rows:
                max_cells -= len(row) + 1
                if max_cells <= 0:
                    more = True
                    break
                seen_rows += 1
                row = row[:columns]
                if row.count(None) == len(row) or all(
                    cell is None or cell == "" for cell in row
                ):
                    blank += 1
                    continue
                line = ",\n" * blank + _csv_line(row, remaining)
                heading = f"{prefix}## Sheet: {sheet_name}"
                line = f"\n{line}" if kept_rows else f"{heading}\n{line}"
                if len(line) > remaining:
                    # Half a row can hold half a number. Only a first one is cut.
                    more = True
                    if not kept_rows:
                        chunks.append(line[:remaining])
                    remaining = 0
                    break
                kept_rows += blank + 1
                total_rows += blank + 1
                blank = 0
                chunks.append(line)
                remaining -= len(line)
        except _OutOfTime:
            more = more or seen_rows != rows_in_all
        if rows_in_all is None:
            more = more or seen_rows >= row_limit
        else:
            more = more or rows_in_all > seen_rows
        if more:
            name = file_text.sheet_name(sheet_name)
            of = f" of its {rows_in_all:,}" if rows_in_all else ""
            missing.append(
                f"Of sheet {name} the first {kept_rows:,}{of} rows were kept."
            )
        elif not kept_rows:
            # A dialog sheet, or a macro sheet of only formulas: the archive check
            # looks for the last value in worksheets only.
            name_only(sheet_name, "no stored values")

    text = "".join(chunks)
    remark = ""
    if open_formulas:
        cells = (
            "1 cell holds" if open_formulas == 1 else f"{open_formulas:,} cells hold"
        )
        remark = (
            f"{cells} a formula without a stored result. What it gives is not known "
            "here, and the place is empty. Excel stores the results when the file is "
            "opened and saved there."
        )
    if missing:
        return file_text.with_note(text, " ".join([*missing, remark]))
    return file_text.whole_workbook(text, remark) if text else ""


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
# What only stands around paragraphs, tables, rows or cells, such as a form field.
_DOCX_WRAPPERS = frozenset({f"{_W}sdt", f"{_W}sdtContent", f"{_W}customXml"})
# And around the runs of a paragraph. What was deleted or moved away is not here.
_DOCX_INLINE = _DOCX_WRAPPERS | {
    f"{_W}{name}"
    for name in ("hyperlink", "ins", "moveTo", "fldSimple", "smartTag", "dir", "bdo")
}
# Word's own limit. The file can say any number.
_MAX_DOCX_COLUMNS = 63


def _docx_parts(element, *tags: str):
    """The parts of ``element`` with these tags, in the order of the document."""
    for child in element.iterchildren():
        if child.tag in tags:
            yield child
        elif child.tag in _DOCX_WRAPPERS:
            yield from _docx_parts(child, *tags)


def _docx_text(paragraph) -> str:
    """The text of a paragraph as Word shows it, with changes that are only proposed."""
    return "".join(
        part.text if part.tag == f"{_W}r" else _docx_text(part)
        for part in paragraph.iterchildren()
        if part.tag == f"{_W}r" or part.tag in _DOCX_INLINE
    )


def _docx_rows(table):
    """The rows of a table as texts. A merged cell has its text once, and is empty
    where it goes on, so that every column keeps its place."""
    for row in _docx_parts(table, f"{_W}tr"):
        cells = [""] * min(row.grid_before, _MAX_DOCX_COLUMNS)
        for cell in _docx_parts(row, f"{_W}tc"):
            lines = []
            for part in _docx_parts(cell, f"{_W}p", f"{_W}tbl"):
                if part.tag == f"{_W}p":
                    lines.append(_docx_text(part))
                else:
                    # Not as CSV: quotes in quotes double with each table in a table.
                    lines += [" | ".join(inner) for inner in _docx_rows(part)]
            cells.append("\n".join(line for line in lines if line.strip(" |")))
            cells += [""] * (min(cell.grid_span, _MAX_DOCX_COLUMNS) - 1)
        yield cells


def _docx_lines(body, max_chars: int):
    """Each paragraph, and each row of a table as a line of CSV, as in a sheet."""
    for part in _docx_parts(body, f"{_W}p", f"{_W}tbl"):
        if part.tag == f"{_W}p":
            yield _docx_text(part)
            continue
        for cells in _docx_rows(part):
            yield _csv_line(cells, max_chars) if any(cells) else ""


def _extract_docx_text(
    doc,
    *,
    max_chars: int,
    max_paragraphs: int,
    max_seconds: float,
) -> str:
    """The paragraphs and table rows of a DOCX that have a text, in the order of the
    document, stopping once budgets fill. ``max_seconds`` are of this thread's own time.
    """
    if max_chars <= 0:
        return ""
    chunks: list[str] = []
    remaining = max_chars
    missing = ""
    until = time.thread_time() + max_seconds
    for index, text in enumerate(_docx_lines(doc.element.body, max_chars)):
        if index >= max_paragraphs or time.thread_time() > until:
            missing = f"Its first {index:,} paragraphs and table rows were kept."
            break
        if not text.strip():
            continue
        piece = f"\n{text}" if chunks else text
        chunks.append(piece[:remaining])
        if len(piece) > remaining:
            missing = f"Its first {max_chars:,} characters were kept."
            break
        remaining -= len(piece)
    text = "".join(chunks)
    return file_text.with_note(text, missing) if missing else text


class FileUploadView(FalconAILicenseRequired, APIView):
    """Upload a file for use in Falcon AI conversations."""

    workspace_write_exempt = True  # One's own chat, as in ``ConversationListView``.
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser]

    MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
    # The chat shows a part of it and can read on in the rest (``file_text``).
    MAX_TEXT_CONTENT_CHARS = file_text.MAX_KEPT_CHARS
    # Less of a workbook: reading its cells takes seconds, and the upload waits.
    MAX_XLSX_TEXT_CHARS = 400_000
    # Worksheet rows are streamed. Retain the smaller budget for Word, which
    # materializes the document, and a separate element limit for metadata.
    MAX_OFFICE_EXPANDED_BYTES = 12 * MAX_FILE_SIZE
    MAX_DOCX_EXPANDED_BYTES = 32 * 1024 * 1024
    MAX_OFFICE_ARCHIVE_PARTS = 4096
    MAX_OFFICE_XML_ELEMENTS = 500_000
    MAX_OFFICE_XML_DEPTH = 128
    # Roughly 2.5 million numeric cells (a cell and a value element each),
    # shared across all worksheet parts of a 10 MiB upload.
    MAX_XLSX_WORKSHEET_ELEMENTS = MAX_FILE_SIZE // 2
    MAX_XLSX_ROWS_PER_SHEET = 50_000
    MAX_XLSX_TOTAL_ROWS = 100_000
    MAX_XLSX_SHEETS = 20
    # About a second for cells without a value. Cells with one take far longer.
    MAX_XLSX_CELLS = 20_000_000
    MAX_XLSX_READ_SECONDS = 10
    MAX_DOCX_PARAGRAPHS = 5_000  # and table rows
    MAX_DOCX_READ_SECONDS = 10
    MAX_PDF_PAGES = 50
    XLSX_CONTENT_TYPE = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    DOCX_CONTENT_TYPE = (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    ALLOWED_TYPES = {
        "text/plain",
        "text/csv",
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
        "text/markdown",
        "application/json",
    }
    TEXT_EXTENSIONS = {".csv", ".txt", ".json", ".md", ".html"}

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

        conversation = None
        conversation_id = request.data.get("conversation_id")
        if conversation_id:
            conv_filters = {
                "id": conversation_id,
                "user": request.user,
                "organization": org,
            }
            if workspace:
                conv_filters["workspace"] = workspace
            elif not reads_every_workspace(request):
                return _gm.not_found("Conversation not found")
            try:
                conversation = Conversation.objects.get(**conv_filters)
            except (Conversation.DoesNotExist, ValueError):
                return _gm.not_found("Conversation not found")

        import os
        import re

        from tfc.settings.settings import MINIO_URL
        from tfc.utils.private_storage import (
            PrivateStorageConfigurationError,
            put_private_object,
            resolve_private_bucket,
        )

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
                ".xlsx": self.XLSX_CONTENT_TYPE,
                ".docx": self.DOCX_CONTENT_TYPE,
            }
            content_type = ext_map.get(ext, content_type)

        if content_type not in self.ALLOWED_TYPES:
            return _gm.bad_request("File type not allowed")

        # Reject active HTML/SVG payloads even if mislabeled as text/plain. A
        # browser ignores a leading UTF-8 byte order mark, so it is skipped here.
        head_lower = file_bytes[:512].removeprefix(b"\xef\xbb\xbf").lstrip().lower()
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
        last_cells: dict[str, LastCell] = {}
        if is_xlsx or is_docx:
            expanded_limit = self.MAX_OFFICE_EXPANDED_BYTES
            if is_docx:
                expanded_limit = min(expanded_limit, self.MAX_DOCX_EXPANDED_BYTES)
            try:
                verified_office_archive = _prepare_office_archive(
                    file_bytes,
                    max_expanded_bytes=expanded_limit,
                    max_parts=self.MAX_OFFICE_ARCHIVE_PARTS,
                    max_xml_elements=self.MAX_OFFICE_XML_ELEMENTS,
                    max_xml_depth=self.MAX_OFFICE_XML_DEPTH,
                    max_worksheet_elements=(
                        self.MAX_XLSX_WORKSHEET_ELEMENTS if is_xlsx else 0
                    ),
                    last_cells=last_cells,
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
            try:
                private_bucket = resolve_private_bucket()
            except PrivateStorageConfigurationError as error:
                return _storage_configuration_error("PRIVATE_STORAGE_BUCKET", error)

            # Build the URL before writing any object or row, so a bad MINIO_URL
            # fails the upload first.
            if storage_client.STORAGE_BACKEND == "minio":
                # Self-hosted keeps Falcon's URL form: MINIO_URL, path prefix kept.
                try:
                    storage_base_url = storage_client.public_base_url(MINIO_URL)
                except ValueError as error:
                    return _storage_configuration_error("MINIO_URL", error)
                storage_url = f"{storage_base_url}/{private_bucket}/{object_key}"
            else:
                storage_url = storage_client.get_object_url(private_bucket, object_key)

            safe_disp_name = re.sub(r'["\\\r\n]', "_", file_name)
            try:
                put_private_object(
                    object_key,
                    io.BytesIO(file_bytes),
                    len(file_bytes),
                    content_type=content_type,
                    metadata={
                        "Content-Disposition": f'attachment; filename="{safe_disp_name}"',
                        "X-Content-Type-Options": "nosniff",
                    },
                    client=client,
                )
            except (MinioException, StorageTransportError) as error:
                return _storage_unavailable(error)

            # Extract text content for LLM context
            text_content = ""
            if is_text:
                try:
                    decoded, is_readable = file_text.read_text(file_bytes)
                    text_content = file_text.keep_text(
                        decoded,
                        self.MAX_TEXT_CONTENT_CHARS,
                        table=content_type == "text/csv" or ext == ".csv",
                    )
                    if not is_readable:
                        text_content = file_text.with_remark(
                            text_content,
                            "Some of its characters could not be read. Each of them "
                            "stands as \N{REPLACEMENT CHARACTER}.",
                        )
                except Exception:
                    pass

            # Excel (.xlsx) extraction
            elif is_xlsx and verified_office_archive is not None:
                try:
                    with closing(_load_workbook(verified_office_archive)) as wb:
                        text_content = _extract_xlsx_text(
                            wb,
                            max_chars=self.MAX_XLSX_TEXT_CHARS,
                            max_rows_per_sheet=self.MAX_XLSX_ROWS_PER_SHEET,
                            max_total_rows=self.MAX_XLSX_TOTAL_ROWS,
                            max_sheets=self.MAX_XLSX_SHEETS,
                            max_cells=self.MAX_XLSX_CELLS,
                            max_seconds=self.MAX_XLSX_READ_SECONDS,
                            last_cells=last_cells,
                        )
                except ImportError:
                    text_content = "Excel parsing unavailable (openpyxl not installed)"
                except Exception as e:
                    # It can quote the file, an address of millions of letters too.
                    text_content = f"Failed to parse Excel: {str(e)[:300]}"

            # PDF extraction
            elif is_pdf:
                try:
                    import pdfplumber

                    with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
                        pages_text = []
                        for i, page in enumerate(pdf.pages[: self.MAX_PDF_PAGES]):
                            page_text = page.extract_text()
                            if page_text:
                                pages_text.append(f"--- Page {i + 1} ---\n{page_text}")
                        joined = "\n\n".join(pages_text)
                        text_content = file_text.keep_text(
                            joined, self.MAX_TEXT_CONTENT_CHARS, table=False
                        )
                        if joined and len(pdf.pages) > self.MAX_PDF_PAGES:
                            text_content = file_text.with_note(
                                file_text.split_note(text_content)[0],
                                f"The file has {len(pdf.pages):,} pages. Text was "
                                f"taken from its first {self.MAX_PDF_PAGES} pages.",
                            )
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
                        max_seconds=self.MAX_DOCX_READ_SECONDS,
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

        # Postgres takes no NUL, and the text of a file can have one anywhere.
        text_content = clean_text(text_content)

        falcon_file = FalconFile.objects.create(
            organization=org,
            workspace=workspace,
            user=request.user,
            conversation=conversation,
            name=file_name,
            size=file.size,
            content_type=content_type,
            storage_key=object_key,
            storage_url=storage_url,
            text_content=text_content,
        )

        response = Response(
            {
                "status": True,
                "result": {
                    "id": str(falcon_file.id),
                    "name": falcon_file.name,
                    "size": falcon_file.size,
                    "content_type": falcon_file.content_type,
                    "url": falcon_file_download_url(falcon_file.id),
                },
            },
            status=201,
        )
        response["X-Content-Type-Options"] = "nosniff"
        return response


class FileDownloadView(FalconAILicenseRequired, APIView):
    """Serve a private Falcon attachment after checking live conversation access."""

    permission_classes = [IsAuthenticated]
    swagger_schema = None

    def get(self, request, file_id):
        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)
        if not organization:
            return _gm.forbidden_response("No organization context")

        file_filters = {
            "id": file_id,
            "user": request.user,
            "organization": organization,
        }
        if workspace:
            file_filters["workspace"] = workspace
        elif not reads_every_workspace(request):
            return _gm.not_found("File not found")

        try:
            falcon_file = FalconFile.objects.get(**file_filters)
        except FalconFile.DoesNotExist:
            return _gm.not_found("File not found")

        if falcon_file.conversation_id is not None:
            conv_filters = {
                "id": falcon_file.conversation_id,
                "user": request.user,
                "organization": organization,
                "deleted": False,
            }
            if workspace:
                conv_filters["workspace"] = workspace
            if not Conversation.objects.filter(**conv_filters).exists():
                return _gm.not_found("File not found")

        import os
        import re

        from minio.error import MinioException, S3Error
        from urllib3.exceptions import HTTPError as StorageTransportError

        from tfc.utils import storage_client
        from tfc.utils.private_storage import (
            PrivateStorageConfigurationError,
            get_private_object,
        )

        try:
            client = storage_client.get_storage_client()
        except ValueError as error:
            return _storage_configuration_error(
                "S3_ENDPOINT" if os.getenv("S3_ENDPOINT") else "S3_ENDPOINT_URL",
                error,
            )

        storage_resp = None
        try:
            storage_resp = get_private_object(falcon_file.storage_key, client=client)
            file_bytes = storage_resp.read()
        except PrivateStorageConfigurationError as error:
            return _storage_configuration_error("PRIVATE_STORAGE_BUCKET", error)
        except S3Error as error:
            if getattr(error, "code", None) in (
                "NoSuchKey",
                "NoSuchObject",
                "NoSuchBucket",
            ):
                return _gm.not_found("File not found")
            return _storage_unavailable(error)
        except (MinioException, StorageTransportError) as error:
            return _storage_unavailable(error)
        finally:
            if storage_resp is not None:
                try:
                    storage_resp.close()
                finally:
                    release_conn = getattr(storage_resp, "release_conn", None)
                    if callable(release_conn):
                        release_conn()

        safe_name = re.sub(r"[^\w\s\-\.()]", "_", falcon_file.name or "attachment")
        resolved_content_type = falcon_file.content_type or "application/octet-stream"
        response = HttpResponse(
            file_bytes,
            content_type=resolved_content_type,
        )
        # Always force attachment so uploaded bytes are never rendered inline on the app origin.
        response["Content-Disposition"] = f'attachment; filename="{safe_name}"'
        response["Content-Security-Policy"] = "sandbox"
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        return response
