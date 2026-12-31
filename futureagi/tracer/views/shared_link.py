import hashlib
import uuid

import structlog
from django.core.exceptions import ValidationError
from django.db import DatabaseError, models, transaction
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.decorators import (
    action,
    api_view,
    permission_classes,
    renderer_classes,
)
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.utils import get_request_organization
from agentcc.permissions import RefusesSupportWritesMixin
from model_hub.serializers.dataset_share import (
    DatasetPublicLinkInputSerializer,
    DatasetPublicPageQuerySerializer,
)
from model_hub.services import dataset_public_link, dataset_public_links
from model_hub.services.bounded_dataset_read import (
    BoundedDatasetPageDepthExceeded,
    BoundedDatasetReadLimitExceeded,
)
from model_hub.services.dataset_share import respond_to_refusal
from model_hub.services.dataset_table_snapshot import DatasetTableExactLimitExceeded
from tfc.constants.roles import RolePermissions
from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_user,
    get_current_workspace,
    no_workspace_access_bound,
    restored_workspace_context,
    set_workspace_context,
)
from tfc.utils.api_contracts import (
    hide_swagger_schema_for_actions,
    validated_api_request,
    validated_request,
)
from tfc.utils.base_viewset import BaseModelViewSetMixin, reads_no_workspace_rows
from tfc.utils.general_methods import GeneralMethods
from tracer.models.shared_link import (
    HASHED_RESOURCE_TYPES,
    AccessType,
    ResourceType,
    SharedLink,
    SharedLinkAccess,
)
from tracer.renderers import TraceDetailJSONRenderer
from tracer.serializers.feed import (
    FeedDetailCoreSerializer,
    FeedSidebarApiResponseSerializer,
    FeedSidebarQuerySerializer,
    FeedSidebarSerializer,
    OverviewResponseSerializer,
    RcaTrailStepSerializer,
    TracesTabResponseSerializer,
    TrendsTabResponseSerializer,
)
from tracer.serializers.shared_link import (
    AddAccessSerializer,
    SharedIssueTraceQuerySerializer,
    SharedLinkAccessSerializer,
    SharedLinkCreateSerializer,
    SharedLinkDetailSerializer,
    SharedLinkListSerializer,
    SharedLinkResolveErrorSerializer,
    SharedLinkResolveResponseSerializer,
    SharedLinkUpdateSerializer,
)
from tracer.serializers.trace import TraceDetailResponseSerializer

logger = structlog.get_logger(__name__)
_gm = GeneralMethods()

SUPPORTED_SHARED_RESOURCE_TYPES = {
    ResourceType.DATASET.value,
    ResourceType.TRACE.value,
    ResourceType.DASHBOARD.value,
    ResourceType.PROJECT.value,
    ResourceType.CALL_EXECUTION.value,
    ResourceType.ERROR_FEED_ISSUE.value,
    ResourceType.DATASET.value,
}

# The most spans a shared trace is served with. A link is opened with no
# sign-in, so what one request may load is bounded; a longer trace is served
# with its earliest spans and says so (``spans_truncated``).
SHARED_TRACE_MAX_SPANS = 5000


class SharedTraceUnreadable(Exception):
    """A shared trace that exists but is not served: it was not read in time.
    Never answered as a trace that is gone."""

    def __init__(self, status_code, message, code):
        self.status_code = status_code
        self.message = message
        self.code = code
        super().__init__(code)

    @classmethod
    def try_again(cls):
        """A read that did not finish: asking again can help."""
        return cls(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "This trace could not be loaded right now. Please retry.",
            code="service_unavailable",
        )


def _read_shared_trace_spans(trace_id, project_id, deadline):
    """``(spans, truncated)`` of a shared trace, read within ``deadline``: its
    earliest ``SHARED_TRACE_MAX_SPANS`` spans, and whether it holds more.
    Raises ``SharedTraceUnreadable``."""
    from tracer.services.clickhouse.read_budget import (
        is_clickhouse_api_read_unavailable_error,
    )
    from tracer.services.clickhouse.v2 import reader_with_server_cap

    try:
        with reader_with_server_cap(deadline.remaining_ms()) as reader:
            spans = reader.list_by_trace(
                trace_id, project_id=project_id, limit=SHARED_TRACE_MAX_SPANS + 1
            )
    except Exception as exc:  # noqa: BLE001 - re-raised unless unavailable
        if not is_clickhouse_api_read_unavailable_error(exc):
            raise
        raise SharedTraceUnreadable.try_again() from exc
    return spans[:SHARED_TRACE_MAX_SPANS], len(spans) > SHARED_TRACE_MAX_SPANS


def _user_can_write(user, organization, workspace):
    """True when the user has write access in the link's workspace."""
    if workspace is not None:
        return user.can_write_to_workspace(workspace)
    return user.get_organization_role(organization) in (
        RolePermissions.WRITE_ACCESS_ROLES
    )


def _user_is_link_admin(user, link):
    """True when the user is an admin of the link's workspace or organization."""
    if link.workspace is not None:
        role = user.get_workspace_role(link.workspace)
        return role in RolePermissions.ADMIN_ROLES
    # No workspace: only an organization-wide admin counts, as elsewhere.
    return user.has_global_workspace_access(link.organization)


def _can_manage_link(user, link):
    """Only the link's creator or an admin may change or revoke it."""
    if link.created_by_id == user.id:
        return True
    return _user_is_link_admin(user, link)


# Reissue and rotate stay out of the public schema until the link shapes are
# contracted; the frontend calls them directly.
@hide_swagger_schema_for_actions("reissue", "rotate")
class SharedLinkViewSet(RefusesSupportWritesMixin, BaseModelViewSetMixin, ModelViewSet):
    """CRUD for shared links. Requires authentication."""

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    serializer_class = SharedLinkListSerializer
    queryset = SharedLink.objects.all()

    def get_queryset(self):
        qs = super().get_queryset()
        # Filter by resource if query params provided
        resource_type = self.request.query_params.get("resource_type")
        resource_id = self.request.query_params.get("resource_id")
        if resource_type:
            qs = qs.filter(resource_type=resource_type)
        if resource_id:
            qs = qs.filter(resource_id=resource_id)
        # ?mine=true lists only the caller's own links.
        if self.request.query_params.get("mine", "").lower() in {"true", "1"}:
            qs = qs.filter(created_by=self.request.user)
        qs = dataset_public_link.visible_links(
            _scope_shared_links_for_caller(qs, self.request), self.request
        )
        raw_project_id = self.request.query_params.get("project_id")
        if raw_project_id and resource_type == ResourceType.TRACE.value and resource_id:
            try:
                project_id = uuid.UUID(raw_project_id)
                uuid.UUID(resource_id)
            except ValueError:
                raise DRFValidationError(
                    {"project_id": "project_id and resource_id must be UUIDs."}
                ) from None
            qs = qs.filter(
                models.Q(trace_project_id=project_id)
                | models.Q(
                    pk__in=_legacy_trace_link_ids(
                        qs, resource_id, project_id, self.request
                    )
                )
            )
        return qs

    def list(self, request, *args, **kwargs):
        links = list(self.filter_queryset(self.get_queryset()))
        data = self.get_serializer(links, many=True).data
        dataset_fields = dataset_public_link.describe(links)
        return self._gm.success_response(
            [{**item, **dataset_fields.get(str(item["id"]), {})} for item in data]
        )

    def retrieve(self, request, *args, **kwargs):
        return self._gm.success_response(self._detail(self.get_object(), request))

    @staticmethod
    def _detail(link, request):
        data = SharedLinkDetailSerializer(link, context={"request": request}).data
        return {**data, **dataset_public_link.describe([link]).get(str(link.pk), {})}

    def get_serializer_class(self):
        if self.action == "create":
            return SharedLinkCreateSerializer
        if self.action in {"update", "partial_update"}:
            return SharedLinkUpdateSerializer
        if self.action == "add_access":
            return AddAccessSerializer
        if self.action == "retrieve":
            return SharedLinkDetailSerializer
        return SharedLinkListSerializer

    def _dataset_link_is_fixed(self, link):
        """A 400 for a change that would lift a dataset link's limits.

        Its expiry and its audience follow the workspace sharing policy, and one
        that was turned off stays off.
        """
        if link.resource_type != ResourceType.DATASET.value:
            return None
        return self._gm.bad_request(
            "A dataset link can't be changed. Turn it off and create a new one."
        )

    @respond_to_refusal
    def create(self, request, *args, **kwargs):
        serializer = SharedLinkCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        if data["resource_type"] not in SUPPORTED_SHARED_RESOURCE_TYPES:
            return self._gm.bad_request("This resource type cannot be shared yet")

        if data["resource_type"] == ResourceType.DATASET.value:
            dataset_input = DatasetPublicLinkInputSerializer(data=request.data)
            dataset_input.is_valid(raise_exception=True)
            link = dataset_public_link.create(request, dataset_input.validated_data)
            return self._gm.success_response(
                self._detail(link, request), status=status.HTTP_201_CREATED
            )

        organization = get_request_organization(request)
        workspace = getattr(request, "workspace", None)

        trace_project_id = None
        if data["resource_type"] == ResourceType.TRACE.value:
            if organization is not None and not reads_no_workspace_rows(request):
                try:
                    trace_project_id = _get_shared_trace_project_id(
                        data["resource_id"],
                        organization,
                        workspace,
                        data.get("project_id"),
                    )
                except (TypeError, ValueError, ValidationError):
                    trace_project_id = None
            resource_exists = trace_project_id is not None
        else:
            resource_exists = (
                organization is not None
                and not reads_no_workspace_rows(request)
                and _shared_resource_exists(
                    data["resource_type"],
                    data["resource_id"],
                    organization,
                    workspace,
                )
            )

        if not resource_exists:
            return self._gm.not_found("Shared resource not found")

        if data.get(
            "access_type", AccessType.RESTRICTED
        ) == AccessType.PUBLIC and not _user_can_write(
            request.user, organization, workspace
        ):
            return self._gm.forbidden_response(
                "Workspace write access is required to create a public link."
            )

        link = SharedLink.objects.create(
            resource_type=data["resource_type"],
            resource_id=data["resource_id"],
            trace_project_id=trace_project_id,
            access_type=data.get("access_type", AccessType.RESTRICTED),
            expires_at=data.get("expires_at"),
            created_by=request.user,
            organization=organization,
            workspace=_resolve_link_workspace(
                workspace,
                data["resource_type"],
                data["resource_id"],
                organization,
                trace_project_id=trace_project_id,
            ),
        )

        # Add ACL entries if provided
        emails = data.get("emails", [])
        for email in emails:
            _grant_access(link, email, request.user)

        return self._gm.success_response(
            SharedLinkDetailSerializer(link, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    def _deny_change(self, request, link, require_write=True):
        """A 403 response unless the caller may change or revoke the link."""
        if not _can_manage_link(request.user, link):
            return self._gm.forbidden_response(
                "Only the link creator or a workspace admin can change this link."
            )
        if require_write and not _user_can_write(
            request.user, link.organization, link.workspace
        ):
            return self._gm.forbidden_response(
                "Workspace write access is required to change this link."
            )
        return None

    def _deny_acl_change(self, request, link):
        """Like _deny_change, for the email ACL of a link.

        Anyone may create a restricted link and seed its emails, so the
        creator may keep managing that list without write access. Every
        other case still needs write access.
        """
        own_restricted = (
            link.created_by_id == request.user.id
            and link.access_type == AccessType.RESTRICTED
        )
        return self._deny_change(request, link, require_write=not own_restricted)

    def partial_update(self, request, *args, **kwargs):
        link = self.get_object()
        denied = self._deny_change(request, link) or self._dataset_link_is_fixed(link)
        if denied is not None:
            return denied
        if link.revoked_at or not link.is_active:
            return self._gm.bad_request(
                "This link was revoked. Create a new link to share again."
            )
        serializer = SharedLinkUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        for field, value in serializer.validated_data.items():
            setattr(link, field, value)
        link.save()

        return self._gm.success_response(
            SharedLinkDetailSerializer(link, context={"request": request}).data
        )

    def update(self, request, *args, **kwargs):
        return self.partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        link = self.get_object()
        denied = self._deny_change(request, link, require_write=False)
        if denied is not None:
            return denied
        if link.resource_type == ResourceType.DATASET.value:
            dataset_public_link.revoke(request, link)
            return self._gm.success_response({"message": "Link revoked"})
        link.is_active = False
        link.revoked_at = link.revoked_at or timezone.now()
        link.save(update_fields=["is_active", "revoked_at"])
        return self._gm.success_response({"message": "Link revoked"})

    @action(detail=True, methods=["post"], url_path="reissue")
    def reissue(self, request, pk=None):
        """Replace a public dataset link made before versioning."""
        link = self.get_object()
        if link.resource_type != ResourceType.DATASET.value:
            return self._gm.bad_request("Only dataset links can be reissued")
        return dataset_public_links.reissue(request, link)

    @action(detail=True, methods=["post"], url_path="rotate")
    def rotate(self, request, pk=None):
        """Replace a link's token; the new token is returned once."""
        link = self.get_object()
        if link.resource_type not in HASHED_RESOURCE_TYPES:
            return self._gm.bad_request("Only trace and session links can be rotated")
        denied = self._deny_acl_change(request, link)
        if denied is not None:
            return denied
        with transaction.atomic():
            # Lock the link row only: SharedLink.objects can add a nullable
            # outer join on workspace, which FOR UPDATE refuses. get_object()
            # above already applied the caller's scope.
            link = (
                SharedLink.no_workspace_objects.select_for_update(of=("self",))
                .filter(pk=link.pk)
                .first()
            )
            if link is None:
                return self._gm.not_found("Shared link not found")
            if not link.is_accessible:
                return self._gm.bad_request("This link is revoked or expired.")
            link.rotate_token()
        return self._gm.success_response(
            SharedLinkDetailSerializer(link, context={"request": request}).data
        )

    @action(detail=True, methods=["post"], url_path="access")
    def add_access(self, request, pk=None):
        """Add email(s) to the ACL of a shared link."""
        link = self.get_object()
        denied = self._deny_acl_change(request, link) or self._dataset_link_is_fixed(
            link
        )
        if denied is not None:
            return denied
        serializer = AddAccessSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        created = []
        for email in serializer.validated_data["emails"]:
            obj, was_created = _grant_access(link, email, request.user)
            if was_created:
                created.append(SharedLinkAccessSerializer(obj).data)

        return self._gm.success_response(created, status=status.HTTP_201_CREATED)

    @action(
        detail=True,
        methods=["delete"],
        url_path="access/(?P<access_id>[^/.]+)",
    )
    def remove_access(self, request, pk=None, access_id=None):
        """Remove an email from the ACL."""
        link = self.get_object()
        denied = self._deny_acl_change(request, link) or self._dataset_link_is_fixed(
            link
        )
        if denied is not None:
            return denied
        try:
            entry = link.access_list.get(id=access_id, deleted=False)
            entry.delete()
        except SharedLinkAccess.DoesNotExist:
            return self._gm.not_found("Access entry not found")
        return self._gm.success_response({"message": "Access removed"})


# --------------------------------------------------------------------------
# Public token-resolve endpoint (no auth required for public links)
# --------------------------------------------------------------------------


_ASCII_LOWER_TABLE = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "abcdefghijklmnopqrstuvwxyz",
)


def _ascii_lower(value: str) -> str:
    """Fold ASCII letters A-Z to lowercase without folding non-ASCII letters."""
    return value.translate(_ASCII_LOWER_TABLE)


def _creator_has_live_access(user, link) -> bool:
    """Allow the creator exception only while the creator remains an active org member."""
    if not user or not getattr(user, "is_active", False):
        return False
    if link.created_by_id is None or user.id != link.created_by_id:
        return False
    if link.organization_id is None:
        return False

    from accounts.models.organization_membership import OrganizationMembership
    from tfc.routers import force_primary

    with force_primary():
        if OrganizationMembership.no_workspace_objects.filter(
            user_id=user.id,
            organization_id=link.organization_id,
            is_active=True,
            deleted=False,
        ).exists():
            return True
        if OrganizationMembership.all_objects.filter(user_id=user.id).exists():
            return False
        return bool(getattr(user, "organization_id", None) == link.organization_id)


def _check_shared_link_access(request, token):
    """Load a share token's link and apply its access rules.

    Returns ``(link, None)`` when the caller may read it, else
    ``(None, error_response)``.
    """
    try:
        link = _get_shared_link_by_token(token)
    except SharedLink.DoesNotExist:
        return None, _gm.not_found("Shared link not found")
    except DatabaseError:
        logger.exception("shared_link_resolve_database_unavailable")
        return None, _gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Shared link resolver is temporarily unavailable.",
            code="service_unavailable",
        )

    # A dedicated MCP key counts reads in its own organization only. A link
    # resolves in the link's organization, so a key of another organization
    # would read cases whose reads are never counted, public link or not.
    org_api_key = getattr(request, "org_api_key", None)
    if (
        org_api_key is not None
        and getattr(org_api_key, "type", None) == "mcp"
        and link.organization_id != org_api_key.organization_id
    ):
        return None, _gm.forbidden_response(
            "You don't have access to this shared resource"
        )

    if link.resource_type == ResourceType.DATASET.value:
        # Dataset resolution reads the live workspace policy and owns its
        # 404/403/410 answers; it holds no trace or issue.
        return link, None

    if not link.is_accessible:
        reason = "expired" if link.is_expired else "revoked"
        return None, _gm.custom_error_response(
            status.HTTP_410_GONE,
            f"This shared link has been {reason}",
            code="gone",
        )

    # A deleted workspace is kept as an inactive row; its links end with it. A
    # link with no workspace of its own follows its resource's workspace
    # (_workspace_scope_q).
    workspace = link.workspace
    if workspace is not None and (workspace.deleted or not workspace.is_active):
        return None, _gm.not_found("The shared resource no longer exists")

    # Check access for restricted links
    if link.access_type == AccessType.RESTRICTED:
        if not request.user or not request.user.is_authenticated:
            return None, _gm.custom_error_response(
                status.HTTP_401_UNAUTHORIZED,
                "Authentication required to access this link",
                code="not_authenticated",
            )
        user_email = _ascii_lower(request.user.email or "")
        has_access = bool(user_email) and any(
            _ascii_lower(addr) == user_email
            for addr in link.access_list.filter(deleted=False).values_list(
                "email", flat=True
            )
        )
        # Allow the creator only while they remain an active member of the link's org
        if not has_access and not _creator_has_live_access(request.user, link):
            return None, _gm.forbidden_response(
                "You don't have access to this shared resource"
            )

    return link, None


def _resolve_shared_dataset(request, link):
    """One page of a public dataset link.

    A link that is turned off, whose dataset is deleted or whose workspace allows
    no public links answers as one that never existed; an expired one says so.
    """
    dataset, expired = dataset_public_link.shared_dataset(link)
    if dataset is None:
        return _gm.not_found("Shared link not found")
    if expired:
        return _gm.custom_error_response(
            status.HTTP_410_GONE, "This shared link has expired", code="gone"
        )
    asked = request.validated_query_data
    if asked.get("search"):
        wait = dataset_public_link.search_wait(request, link)
        if wait:
            refused = _gm.too_many_requests(
                "This link is being searched too often. Try again in a few seconds."
            )
            refused["Retry-After"] = str(wait)
            return refused
    try:
        data = dataset_public_link.read_page(
            link, dataset, page=asked.get("page", 1), search=asked.get("search", "")
        )
    except BoundedDatasetPageDepthExceeded:
        return _gm.bad_request("This page is past the end of the shared rows.")
    except (BoundedDatasetReadLimitExceeded, DatasetTableExactLimitExceeded):
        return _gm.custom_error_response(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            "These rows are too large for a shared link.",
            code="request_too_large",
        )
    except (DatabaseError, TimeoutError):
        logger.warning("shared_dataset_read_unavailable", link_id=str(link.id))
        return _gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "This dataset could not be loaded right now. Please retry.",
            code="service_unavailable",
        )
    if "page" not in asked and not asked.get("search"):
        dataset_public_link.count_open(request, link)
    response = Response(
        {
            "resource_type": link.resource_type,
            "access_type": link.access_type,
            "data": data,
        }
    )
    # Turning a link off must not leave its rows in a shared cache.
    response["Cache-Control"] = "private, no-store"
    return response


@swagger_auto_schema(
    method="get",
    query_serializer=DatasetPublicPageQuerySerializer,
    responses={
        200: SharedLinkResolveResponseSerializer,
        400: SharedLinkResolveErrorSerializer,
        401: SharedLinkResolveErrorSerializer,
        403: SharedLinkResolveErrorSerializer,
        404: SharedLinkResolveErrorSerializer,
        410: SharedLinkResolveErrorSerializer,
        429: SharedLinkResolveErrorSerializer,
    },
    runtime_request_validation=True,
)
@api_view(["GET"])
@permission_classes([AllowAny])
@validated_api_request(
    query_serializer=DatasetPublicPageQuerySerializer,
    responses={
        200: SharedLinkResolveResponseSerializer,
        400: SharedLinkResolveErrorSerializer,
        401: SharedLinkResolveErrorSerializer,
        403: SharedLinkResolveErrorSerializer,
        404: SharedLinkResolveErrorSerializer,
        410: SharedLinkResolveErrorSerializer,
        429: SharedLinkResolveErrorSerializer,
    },
    document=False,
)
def resolve_shared_link(request, token):
    """
    Resolve a share token to the underlying resource data.
    - Public links: no auth needed
    - Restricted links: user must be authenticated + email in ACL
    """
    link, error = _check_shared_link_access(request, token)
    if error is not None:
        return error
    if link.resource_type == ResourceType.DATASET.value:
        with restored_workspace_context(no_workspace_access=False):
            return _resolve_shared_dataset(request, link)

    # Resolve the resource. The link decides what it shows, so a signed-in
    # viewer with no workspace reads it as an anonymous viewer does.
    try:
        with restored_workspace_context(no_workspace_access=False):
            resource_data = _resolve_resource(link)
    except SharedTraceUnreadable as exc:
        logger.warning(
            "shared_trace_unreadable", link_id=str(link.id), error_code=exc.code
        )
        return _gm.custom_error_response(exc.status_code, exc.message, code=exc.code)
    if resource_data is None:
        return _gm.not_found("The shared resource no longer exists")

    payload = {
        "resource_type": link.resource_type,
        "access_type": link.access_type,
        "data": resource_data,
    }
    if link.resource_type != ResourceType.DASHBOARD.value:
        payload["resource_id"] = link.resource_id
    return Response(payload)


@swagger_auto_schema(
    method="get",
    query_serializer=SharedIssueTraceQuerySerializer,
    responses={
        200: TraceDetailResponseSerializer,
        401: SharedLinkResolveErrorSerializer,
        403: SharedLinkResolveErrorSerializer,
        404: SharedLinkResolveErrorSerializer,
        410: SharedLinkResolveErrorSerializer,
    },
    runtime_request_validation=True,
    runtime_response_validation=True,
)
@api_view(["GET"])
@permission_classes([AllowAny])
@renderer_classes([TraceDetailJSONRenderer])
@validated_api_request(
    query_serializer=SharedIssueTraceQuerySerializer,
    responses={
        200: TraceDetailResponseSerializer,
        401: SharedLinkResolveErrorSerializer,
        403: SharedLinkResolveErrorSerializer,
        404: SharedLinkResolveErrorSerializer,
        410: SharedLinkResolveErrorSerializer,
    },
    document=False,
)
def resolve_shared_issue_trace(request, token, trace_id):
    """One trace of a shared Error Feed issue, under the issue link's rules.

    Only traces linked to the shared issue are readable through its token.
    """
    link, error = _check_shared_link_access(request, token)
    if error is not None:
        return error
    if link.resource_type != ResourceType.ERROR_FEED_ISSUE.value:
        return _gm.not_found("Shared trace not found")

    try:
        detail = _in_link_workspace(
            link, _resolve_shared_issue_trace, request, link, trace_id
        )
    except Exception:
        logger.exception(
            "shared_issue_trace_failed", link_id=str(link.id), trace_id=trace_id
        )
        detail = None
    if detail is None:
        return _gm.not_found("Shared trace not found")
    return _gm.success_response(detail)


class SharedIssueSidebarView(APIView):
    """A shared Error Feed issue's sidebar, scoped to one of its traces.

    Mirrors the issue page: AI metadata and evaluations follow the trace
    picked in Traces affected (``?trace_id=``).
    """

    permission_classes = [AllowAny]

    @validated_request(
        query_serializer=FeedSidebarQuerySerializer,
        responses={
            200: FeedSidebarApiResponseSerializer,
            401: SharedLinkResolveErrorSerializer,
            403: SharedLinkResolveErrorSerializer,
            404: SharedLinkResolveErrorSerializer,
            410: SharedLinkResolveErrorSerializer,
        },
    )
    def get(self, request, token):
        from tracer.utils import feed as feed_service

        link, error = _check_shared_link_access(request, token)
        if error is not None:
            return error
        if link.resource_type != ResourceType.ERROR_FEED_ISSUE.value:
            return _gm.not_found("Shared sidebar not found")

        trace_id = request.validated_query_data.get("trace_id") or None

        def _build():
            from tracer.services.simulation_recordings import request_recording_memo

            scope = _shared_issue_scope(link, trace_id)
            if scope is None:
                return None
            cluster_id, project_ids, group = scope
            result = feed_service.get_sidebar(
                cluster_id,
                project_ids,
                trace_id=trace_id,
                organization=link.organization,
                memo=request_recording_memo(request),
            )
            if result is None:
                return None
            from tracer.utils.shared_trace_projection import project_shared_feed_payload

            sidebar = FeedSidebarSerializer(result).data
            return project_shared_feed_payload({"sidebar": sidebar}, group.project_id)[
                "sidebar"
            ]

        try:
            data = _in_link_workspace(link, _build)
        except Exception:
            logger.exception("shared_issue_sidebar_failed", link_id=str(link.id))
            data = None
        if data is None:
            return _gm.not_found("Shared sidebar not found")
        return _gm.success_response(data)


def _shared_issue_scope(link, trace_id=None):
    """The shared issue behind a link, as ``(cluster_id, project_ids, group)``.

    ``None`` when the sharer lost the licence, the issue is gone, or
    ``trace_id`` is given and is neither one of the issue's traces nor its
    working (passing) trace.
    """
    from tfc.ee_gating import EEFeature, FeatureUnavailable, check_ee_feature
    from tracer.models.trace_error_analysis import TraceErrorGroup
    from tracer.queries.feed import _cluster_has_trace
    from tracer.queries.grouping_redirect import resolve_issue_redirect

    try:
        check_ee_feature(EEFeature.ERROR_FEED, org_id=str(link.organization_id))
    except FeatureUnavailable:
        return None

    project_ids = _shared_feed_project_ids(link.organization, link.workspace)
    if not project_ids:
        return None
    redirect = resolve_issue_redirect(link.resource_id, project_ids)
    if redirect is None:
        return None
    cluster_id = redirect["resolved_cluster_id"]
    group = TraceErrorGroup.objects.filter(
        cluster_id=cluster_id,
        project_id__in=project_ids,
        deleted=False,
        target_type="error_feed",
    ).first()
    if group is None:
        return None
    if (
        trace_id
        and not _cluster_has_trace(cluster_id, trace_id, project_ids)
        and str(trace_id) != _shared_issue_working_trace_id(group, project_ids)
    ):
        return None
    return cluster_id, project_ids, group


def _shared_issue_working_trace_id(group, project_ids):
    """The passing trace the issue page compares against, or ``None``.

    It is not one of the issue's traces by construction, so the shared trace
    read admits this one id besides the members.
    """
    from tracer.utils import feed as feed_service

    if group.success_trace_id:
        return str(group.success_trace_id)
    detail = feed_service.get_feed_detail(group.cluster_id, project_ids)
    if detail is None or detail.success_trace is None:
        return None
    return str(detail.success_trace.trace_id)


def _resolve_shared_issue_trace(request, link, trace_id):
    from types import SimpleNamespace

    from tracer.services.clickhouse.v2.query_builders import trace_detail
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
    from tracer.views.trace import TraceView

    scope = _shared_issue_scope(link, trace_id)
    if scope is None:
        return None
    shared_cluster_id, project_ids, group = scope

    # Read as the link sees it: its organization and workspace, the
    # issue's project, never the viewer's own scope. The projects searched
    # are the ones the issue page itself resolves for this link.
    scoped_request = SimpleNamespace(
        organization=link.organization,
        workspace=link.workspace,
        user=link.created_by,
    )
    view = TraceView()
    view.request = request
    view.format_kwarg = None
    view.kwargs = {"pk": trace_id}
    detail = trace_detail.retrieve_trace_detail_ch(
        view,
        scoped_request,
        trace_id,
        V2AnalyticsQueryService(),
        project_id=str(group.project_id),
        cluster_id=shared_cluster_id,
        restrict_to_cluster=True,
        scope_project_ids=project_ids,
    )
    if isinstance(detail, dict) and "issues" in detail:
        filtered_issues = [
            item
            for item in (detail.get("issues") or [])
            if isinstance(item, dict) and item.get("cluster_id") == shared_cluster_id
        ]
        if filtered_issues:
            detail["issues"] = filtered_issues
            detail["active_cluster_id"] = shared_cluster_id
        else:
            detail.pop("issues", None)
            detail.pop("active_cluster_id", None)
    if link.organization is None and isinstance(detail, dict):
        from typing import cast

        from simulate.utils.recording_visibility import withhold_every_url

        # No call the trace names can be checked in an organization that is
        # unknown, so the trace is served with no URL at all.
        withhold_every_url(cast(dict, detail))
    from tracer.utils.shared_trace_projection import project_shared_trace_detail

    return project_shared_trace_detail(detail, str(group.project_id))


def _resolve_resource(link):
    """
    Fetch resource data by type and ID.
    Returns a dict or None if not found.

    A trace of a known organization is served only once the recording
    evidence of every stored row of it is read, every time; where that read
    fails it returns None, as for any read that cannot complete, and no trace
    is served. A trace whose reads run out of time raises
    ``SharedTraceUnreadable``.
    """
    try:
        if link.resource_type == "trace":
            from tracer.services.clickhouse.read_budget import ReadDeadline
            from tracer.services.clickhouse.v2.span_reader import CHSpanReader
            from tracer.services.clickhouse.v2.trace_detail_reads import (
                TRACE_DETAIL_DEADLINE_MS,
            )
            from tracer.services.simulation_recordings import (
                recording_resource_marks,
            )

            trace_id = str(uuid.UUID(str(link.resource_id)))
            # One wall for the reads of the link, as the trace detail keeps one
            # for its own: the version evidence read takes what is left of it.
            read_deadline = ReadDeadline.start(TRACE_DETAIL_DEADLINE_MS)
            pinned_project_id = getattr(link, "trace_project_id", None)
            if pinned_project_id is not None:
                project_id = _get_shared_trace_project_id(
                    trace_id,
                    link.organization,
                    link.workspace,
                    pinned_project_id,
                )
            else:
                project_id = _get_shared_trace_project_id(
                    trace_id,
                    link.organization,
                    link.workspace,
                )
                if project_id and isinstance(link, SharedLink) and link.pk is not None:
                    try:
                        bound_uuid = uuid.UUID(str(project_id))
                    except (TypeError, ValueError):
                        bound_uuid = None
                    if bound_uuid is not None:
                        SharedLink.objects.filter(
                            pk=link.pk, trace_project_id__isnull=True
                        ).update(trace_project_id=bound_uuid)
            if not project_id:
                return None

            # Spans read from CH 25.3. The reader returns CHSpan dataclasses;
            # `to_django_dict()` shapes them like ObservationSpanSerializer
            # output so the tree-building below stays unchanged.
            ch_spans, spans_truncated = _read_shared_trace_spans(
                trace_id, project_id, read_deadline
            )
            spans_data = [CHSpanReader.to_django_dict(s) for s in ch_spans]
            from tracer.services.clickhouse.v2.query_builders.trace_detail import (
                trace_summary_from_span_dicts,
            )

            # The same rollup the in-app trace detail serves; None (a repeated
            # span id) leaves the totals unknown.
            rollup = trace_summary_from_span_dicts(spans_data) or {}
            # The mark and run fields of each span's resource attributes, in
            # the order of ``spans_data``: gate input only, never served.
            span_resources = [
                recording_resource_marks(getattr(s, "resource_attrs", None))
                for s in ch_spans
            ]
            saved_trace_tags = _apply_saved_shared_tags(
                trace_id, project_id, spans_data
            )
            # The Postgres trace row, read before the gate: its own metadata
            # may link the call too, as the trace detail reads it.
            trace_row = _shared_trace_row(trace_id, project_id)
            # The link serves the latest stored row of each span, yet the
            # trace detail decides recordings by every stored row: the evidence
            # of every stored row of the trace (not its content) is read, as it
            # does, for every trace, so a version stored after the identity
            # read above is read too. Where the organization is unknown every
            # span is served with no URL at all whatever the evidence, so none
            # is read. A read that fails or runs out of time raises: the link
            # then answers as it does any read it cannot complete, with no
            # trace served.
            span_evidence, evidence_strict = (), False
            if link.organization is not None:
                span_evidence, evidence_strict = _shared_trace_version_evidence(
                    project_id, trace_id, read_deadline
                )
            # Before the header reads the root span: as the trace detail does.
            recording_urls = _withhold_shared_trace_recordings(
                link.organization,
                spans_data,
                trace_row,
                span_resources=span_resources,
                span_evidence=span_evidence,
                evidence_strict=evidence_strict,
            )

            # Build tree structure (parent→children)
            span_map = {}
            roots = []
            for s in spans_data:
                entry = {"observation_span": s, "children": []}
                span_map[s["id"]] = entry

            for s in spans_data:
                parent_id = s.get("parent_span_id")
                entry = span_map[s["id"]]
                if parent_id and parent_id in span_map:
                    span_map[parent_id]["children"].append(entry)
                else:
                    roots.append(entry)

            header = _shared_trace_header(trace_id, project_id, roots, trace_row)
            if saved_trace_tags is not None:
                header["tags"] = saved_trace_tags
            if recording_urls is not None:
                from simulate.utils.recording_visibility import (
                    recording_urls_in,
                    withhold_every_url,
                    withhold_span_payload,
                )

                # A Postgres trace row's input, output and metadata too, with
                # no URL at all, as the spans are served.
                withhold_span_payload(
                    header, urls=recording_urls | recording_urls_in(header)
                )
                withhold_every_url(header)

            from tracer.utils.shared_trace_projection import (
                project_shared_trace_detail,
            )

            return project_shared_trace_detail(
                {
                    "trace": header,
                    "observation_spans": roots,
                    "summary": {
                        "total_spans": len(spans_data),
                        "total_duration_ms": rollup.get("total_duration_ms"),
                        "total_tokens": rollup.get("total_tokens"),
                        "total_cost": rollup.get("total_cost"),
                    },
                    **({"spans_truncated": True} if spans_truncated else {}),
                },
                project_id,
            )

        elif link.resource_type == "dashboard":
            dashboard = _get_shared_dashboard(
                link.resource_id,
                link.organization,
                link.workspace,
            )
            if not dashboard:
                return None
            return _serialize_shared_dashboard(dashboard)

        elif link.resource_type == "project":
            project = _get_shared_project(
                link.resource_id,
                link.organization,
                link.workspace,
            )
            if not project:
                return None
            return _serialize_shared_project(project)

        elif link.resource_type == ResourceType.CALL_EXECUTION.value:
            return _in_link_workspace(link, _resolve_shared_call_execution, link)

        elif link.resource_type == ResourceType.ERROR_FEED_ISSUE.value:
            return _in_link_workspace(link, _resolve_shared_error_issue, link)

        # Extend for other resource types as needed
        return None

    except SharedTraceUnreadable:
        # The resource exists; the view answers the status of a trace over its
        # bounds, never the 404 "no longer exists".
        raise
    except Exception:
        logger.exception("Failed to resolve shared resource", link_id=str(link.id))
        return None


def _resolve_shared_call_execution(link):
    from simulate.utils.ended_reason import ended_reason_for_shared_link
    from simulate.utils.recording_visibility import without_urls
    from simulate.views.run_results_v3 import build_call_execution_detail

    call = _get_shared_call_execution(
        link.resource_id,
        link.organization,
        link.workspace,
    )
    if not call:
        return None
    # The call is looked up in the link's organization, so its run decides
    # whether its recordings are served. Where that organization is unknown
    # the call cannot be checked there: it is served with no URL at all.
    data = build_call_execution_detail(
        call, workspace=link.workspace, every_url=link.organization is None
    )
    # A shared link shows a call's stored end reason only when the recorded
    # source is safe to expose publicly or matches a fixed sentence; otherwise
    # it falls back to a generic sentence. Strip raw provider payloads and
    # prior rerun snapshots that shared screens do not display.
    data["ended_reason"] = ended_reason_for_shared_link(call)
    # The outcome of a call its run cut off repeats the stored end reason (with
    # its URLs cut out where recordings are withheld): hidden there, hidden here.
    stored = (call.ended_reason or "").strip()
    if data["ended_reason"] != call.ended_reason and data.get("outcome_reason") in (
        stored,
        without_urls(stored),
    ):
        data["outcome_reason"] = data["ended_reason"]
    data.pop("provider_call_data", None)
    if "rerun_snapshots" in data:
        data["rerun_snapshots"] = []
    return data


def _in_link_workspace(link, build, *args):
    """Run ``build`` scoped to the link's workspace, not the viewer's.

    A viewer whose own request reads no workspace rows still reads the link's
    resource as any other viewer does.
    """
    previous = (
        get_current_workspace(),
        get_current_organization(),
        get_current_user(),
        no_workspace_access_bound(),
    )
    set_workspace_context(
        workspace=link.workspace,
        organization=link.organization,
        no_workspace_access=False,
    )
    try:
        return build(*args)
    finally:
        set_workspace_context(
            workspace=previous[0],
            organization=previous[1],
            user=previous[2],
            no_workspace_access=previous[3],
        )


def _organization_user_for_email(organization, email):
    """Match ``email`` to an active user only within ``organization``."""
    if organization is None:
        return None
    active_membership = models.Q(
        organization_memberships__organization=organization,
        organization_memberships__is_active=True,
        organization_memberships__deleted=False,
    )
    legacy_primary = models.Q(
        ~models.Exists(
            OrganizationMembership._base_manager.filter(
                user_id=models.OuterRef("pk"),
                organization=organization,
            )
        ),
        organization=organization,
    )
    return (
        User.objects.filter(email__iexact=email, is_active=True)
        .filter(active_membership | legacy_primary)
        .distinct()
        .first()
    )


def _grant_access(link, email, granted_by):
    """Add ``email`` to the link's ACL; returns ``(entry, newly_granted)``.

    A removed entry is soft-deleted, and the (link, email) unique constraint
    still counts it, so re-inviting restores that row instead of inserting.
    """
    user = _organization_user_for_email(link.organization, email)
    folded_email = _ascii_lower(email)
    entry = next(
        (
            candidate
            for candidate in SharedLinkAccess.all_objects.filter(shared_link=link)
            if _ascii_lower(candidate.email) == folded_email
        ),
        None,
    )
    if entry is None:
        entry = SharedLinkAccess.objects.create(
            shared_link=link, email=email, user=user, granted_by=granted_by
        )
        return entry, True
    if not entry.deleted:
        return entry, False
    entry.deleted = False
    entry.deleted_at = None
    entry.user = user
    entry.granted_by = granted_by
    entry.save(update_fields=["deleted", "deleted_at", "user", "granted_by"])
    return entry, True


def _get_shared_link_by_token(token):
    # The token alone identifies the link; the viewer's own workspace must not
    # hide it (access is checked after lookup). Trace and session links keep
    # only the token's SHA-256 digest, computed as SharedLink.save() and the
    # 0155 migration compute it; every other kind keeps the token itself.
    if not token:
        raise SharedLink.DoesNotExist
    hashed_kind = models.Q(resource_type__in=HASHED_RESOURCE_TYPES)
    token_hash = hashlib.sha256(str(token).encode()).hexdigest()
    return SharedLink.no_workspace_objects.get(
        (hashed_kind & models.Q(token_hash=token_hash))
        | (~hashed_kind & models.Q(token=token)),
        deleted=False,
    )


def _shared_feed_project_ids(organization, workspace):
    from tracer.models.project import Project

    projects = Project.no_workspace_objects.filter(organization=organization).filter(
        _workspace_scope_q(workspace, "workspace")
    )
    return [str(pid) for pid in projects.values_list("id", flat=True)]


def _get_shared_error_issue(cluster_id, organization, workspace):
    from tracer.utils import feed as feed_service

    project_ids = _shared_feed_project_ids(organization, workspace)
    if not project_ids:
        return None
    return feed_service.get_feed_detail(cluster_id, project_ids)


def _resolve_shared_error_issue(link):
    from tracer.utils import feed as feed_service

    # Same rules as the shared trace and sidebar reads: the sharer's licence,
    # the link's projects, and a merged issue followed to its survivor.
    scope = _shared_issue_scope(link)
    if scope is None:
        return None
    cluster_id, project_ids, group = scope

    # The issue's traces are served under their recording gate in the link's
    # organization, whoever opens the link, and with no URL at all where it
    # is unknown; its RCA is always served with no URL at all. Where the gate
    # reaches no verdict, nothing it gates is served: the link answers as for
    # any read it cannot complete, and a tab is left empty.
    detail = feed_service.get_feed_detail(
        cluster_id, project_ids, organization=link.organization
    )
    if detail is None:
        return None

    # Each tab builds on its own: one failing read (overview's vector store,
    # say) leaves that tab empty instead of taking the whole link down.
    def _tab(name, serializer_class, build, **kwargs):
        try:
            value = build(cluster_id, project_ids, **kwargs)
        except Exception:
            logger.exception(
                "shared_error_issue_tab_failed", link_id=str(link.id), tab=name
            )
            return None
        return serializer_class(value).data if value is not None else None

    issue_data = FeedDetailCoreSerializer(detail).data
    if issue_data.get("rca") is not None:
        try:
            rca_trace = feed_service.get_rca_trace(cluster_id, project_ids)
        except Exception:
            logger.exception(
                "shared_error_issue_tab_failed",
                link_id=str(link.id),
                tab="rca_trace",
            )
            rca_trace = None
        if rca_trace is not None:
            issue_data["rca"]["trace"] = RcaTrailStepSerializer(
                rca_trace, many=True
            ).data

    from tracer.utils.shared_trace_projection import project_shared_feed_payload

    return project_shared_feed_payload(
        {
            "issue": issue_data,
            "overview": _tab(
                "overview",
                OverviewResponseSerializer,
                feed_service.get_overview_tab,
                rep_limit=20,
                organization=link.organization,
            ),
            "traces": _tab(
                "traces",
                TracesTabResponseSerializer,
                feed_service.get_traces_tab,
                # The shared snapshot: its first 200 linked traces, no search.
                limit=200,
                offset=0,
                organization=link.organization,
            ),
            "trends": _tab(
                "trends",
                TrendsTabResponseSerializer,
                feed_service.get_trends_tab,
                days=14,
            ),
            "sidebar": _tab(
                "sidebar",
                FeedSidebarSerializer,
                feed_service.get_sidebar,
                organization=link.organization,
                memo={},
            ),
        },
        group.project_id,
    )


def _shared_resource_exists(resource_type, resource_id, organization, workspace):
    try:
        if resource_type == ResourceType.TRACE.value:
            return (
                _get_shared_trace_project_id(resource_id, organization, workspace)
                is not None
            )
        if resource_type == ResourceType.DASHBOARD.value:
            return (
                _get_shared_dashboard(resource_id, organization, workspace) is not None
            )
        if resource_type == ResourceType.PROJECT.value:
            return _get_shared_project(resource_id, organization, workspace) is not None
        if resource_type == ResourceType.CALL_EXECUTION.value:
            return (
                _get_shared_call_execution(resource_id, organization, workspace)
                is not None
            )
        if resource_type == ResourceType.ERROR_FEED_ISSUE.value:
            return (
                _get_shared_error_issue(resource_id, organization, workspace)
                is not None
            )
    except (TypeError, ValueError, ValidationError):
        return False
    return False


def _workspace_scope_q(workspace, lookup):
    if not workspace:
        # A link without a workspace of its own opens what its organization
        # keeps in an existing workspace, or in none.
        return models.Q(**{f"{lookup}__isnull": True}) | models.Q(
            **{f"{lookup}__is_active": True, f"{lookup}__deleted": False}
        )
    if getattr(workspace, "is_default", False):
        return (
            models.Q(**{lookup: workspace})
            | models.Q(
                **{
                    f"{lookup}__is_default": True,
                    f"{lookup}__organization": workspace.organization,
                }
            )
            | models.Q(**{f"{lookup}__isnull": True})
        )
    return models.Q(**{lookup: workspace})


def _get_shared_trace_project_id(
    resource_id, organization, workspace, pinned_project_id=None
):
    """The trace's project id when its spans live in the org and workspace.

    Collector traces only reach ClickHouse, so the spans decide whether the
    trace exists, as in the trace drawer.
    """
    if pinned_project_id is not None:
        return _resolve_bound_shared_trace_project_id(
            resource_id, pinned_project_id, organization, workspace
        )
    from tracer.models.project import Project
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        TraceDetailReadBuilder,
    )

    trace_id = str(uuid.UUID(str(resource_id)))
    project_ids = [
        str(project_id)
        for project_id in Project.no_workspace_objects.filter(organization=organization)
        .filter(_workspace_scope_q(workspace, "workspace"))
        .values_list("id", flat=True)
    ]
    if not project_ids:
        return None
    query, params = TraceDetailReadBuilder(
        project_ids=project_ids, trace_id=trace_id
    ).build_identity_query()
    rows = V2AnalyticsQueryService().execute_ch_query(query, params).data or []
    live_projects = {
        str(row["project_id"])
        for row in rows
        if row.get("project_id") is not None and not row.get("latest_is_deleted")
    }
    return live_projects.pop() if len(live_projects) == 1 else None


def _legacy_trace_link_ids(qs, resource_id, project_id, request) -> list:
    """Null-pinned links for this trace that resolve would bind to project_id."""
    if reads_no_workspace_rows(request):
        return []
    legacy = list(
        qs.filter(trace_project_id__isnull=True).select_related(
            "organization", "workspace"
        )
    )
    if not legacy:
        return []
    bound = {}
    keep = []
    for link in legacy:
        scope = (link.organization_id, link.workspace_id)
        if scope not in bound:
            try:
                bound[scope] = _get_shared_trace_project_id(
                    resource_id, link.organization, link.workspace
                )
            except Exception:
                logger.warning("shared_link_legacy_lookup_failed", exc_info=True)
                bound[scope] = None
        if str(bound[scope] or "") == str(project_id):
            keep.append(link.pk)
    return keep


def _resolve_bound_shared_trace_project_id(
    resource_id, pinned_project_id, organization, workspace
):
    """Return ``pinned_project_id`` if it is in scope and holds live spans."""
    from tracer.models.project import Project
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        TraceDetailReadBuilder,
    )

    trace_id = str(uuid.UUID(str(resource_id)))
    pinned_str = str(uuid.UUID(str(pinned_project_id)))
    in_scope = (
        Project.no_workspace_objects.filter(id=pinned_str, organization=organization)
        .filter(_workspace_scope_q(workspace, "workspace"))
        .exists()
    )
    if not in_scope:
        return None
    query, params = TraceDetailReadBuilder(
        project_ids=[pinned_str], trace_id=trace_id
    ).build_identity_query()
    rows = V2AnalyticsQueryService().execute_ch_query(query, params).data or []
    live_projects = {
        str(row["project_id"])
        for row in rows
        if row.get("project_id") is not None and not row.get("latest_is_deleted")
    }
    return pinned_str if pinned_str in live_projects else None


def _shared_trace_version_evidence(project_id, trace_id, deadline):
    """What every stored row of the trace names, for its recording verdict,
    read as the trace detail reads it: ``(span_evidence, strict)``.

    Read for every shared trace of a known organization, whatever stored
    rows the identity read saw, so a version stored after that read is read
    too. ``strict`` is set where the read serves the trace in strict mode
    (over its bounds), and ``span_evidence`` is then empty. The read runs
    under what is left of ``deadline``. A read that fails raises
    ``TraceDetailReadUnavailable``: no verdict is reached, so the trace is
    not served. Nor is it where the read runs out of time or memory, which
    raises ``SharedTraceUnreadable``: the trace is there, and its spans may
    have used up the time.
    """
    from tracer.services import simulation_recordings
    from tracer.services.clickhouse.read_budget import is_read_budget_error
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        TraceDetailReadUnavailable,
    )

    key = simulation_recordings.trace_evidence_key(project_id, trace_id)
    try:
        evidence = simulation_recordings.read_trace_evidence(
            [key],
            execute=simulation_recordings.evidence_execute,
            deadline=deadline,
        )
    except simulation_recordings.TraceEvidenceUnavailable as exc:
        cause = exc.__cause__
        if isinstance(cause, Exception) and is_read_budget_error(cause):
            raise SharedTraceUnreadable.try_again() from exc
        raise TraceDetailReadUnavailable("recording_evidence_unavailable") from exc
    if key in evidence.strict:
        return (), True
    return tuple(evidence.elements.get(key, ())), False


def _withhold_shared_trace_recordings(
    organization,
    spans_data,
    trace_row=None,
    span_resources=(),
    *,
    span_evidence=(),
    evidence_strict=False,
):
    """Serve a shared trace's spans without recordings where its run keeps none.

    As the trace detail serves them: where any span, or the metadata of the
    trace's Postgres trace row (``trace_row``, from ``_shared_trace_row``),
    is linked to a simulation call of the link's organization whose run
    keeps no recordings, every span of the trace is served without them
    (``withhold_trace_spans``), whoever opens the link, the linked calls'
    own recording URLs included, and with no URL at all, whether or not the
    links resolve. A span's link is read by the resolver every surface
    shares, its metadata included, and the simulation mark and run
    references held only in its resource attributes are read from
    ``span_resources`` (in the order of ``spans_data``), which is never
    served. ``span_evidence`` holds what every stored row of the trace
    names, those not served included (``_shared_trace_version_evidence``),
    each read as one span more, and ``evidence_strict`` is set where that
    read serves the trace in strict mode: every span is then served without
    recordings and with no URL at all. Where the link's organization is
    unknown no link can be checked there, so every span is served without
    recordings and with no URL at all. Changes the spans in place. Returns
    the recording URLs left out, or ``None`` when nothing is withheld.
    """
    from tracer.services.simulation_recordings import (
        PageRecordingGate,
        withhold_trace_spans,
    )

    if organization is None:
        return withhold_trace_spans(spans_data, every_url=True)
    span_attributes = [span.get("span_attributes") for span in spans_data]
    span_metadata = [span.get("metadata") for span in spans_data]
    resources = (list(span_resources or ()) + [None] * len(spans_data))[
        : len(spans_data)
    ]
    if trace_row is not None:
        # The Postgres trace row's own metadata may link the call too, as
        # the trace detail reads it: one more row with no attributes.
        span_attributes.append({})
        span_metadata.append(trace_row.get("metadata"))
        resources.append(None)
    gate = PageRecordingGate(
        organization,
        span_attributes,
        span_metadata=span_metadata,
        span_resources=resources,
        span_evidence=span_evidence,
    )
    if not gate.withholds_any and not evidence_strict:
        return None
    return withhold_trace_spans(spans_data, gate.call_urls(), every_url=True)


def _read_saved_tags(entity_type, project_id, entity_ids):
    """``{entity_id: tags}`` of the live saved tags among ``entity_ids``. A
    missing ``saved_tags`` table (UNKNOWN_TABLE) reads as no saved tags."""
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
    from tracer.services.clickhouse.v2.saved_tags_guard import (
        read_saved_tags_tolerant,
    )
    from tracer.services.clickhouse.v2.saved_tags_overlay import (
        build_saved_tags_query,
        saved_tags_from_rows,
    )

    if not entity_ids:
        return {}
    query, params = build_saved_tags_query(
        project_id=project_id, entity_type=entity_type, entity_ids=entity_ids
    )
    rows = read_saved_tags_tolerant(
        lambda: V2AnalyticsQueryService().execute_ch_query(query, params).data,
        default=None,
    )
    return saved_tags_from_rows(
        (row["entity_id"], row["latest_tags"]) for row in rows or []
    )


def _apply_saved_shared_tags(trace_id, project_id, spans_data):
    """Show the saved tags of the trace's spans, and return the trace's own
    saved tags (``None`` when it has none). A saved list replaces the ingested
    tags of its span, an empty one included. Nothing is read, and ``None`` is
    returned, while ``FI_SAVED_TAGS_ENABLED`` is off."""
    from tracer.services.clickhouse.v2.saved_tags_flag import saved_tags_enabled

    if not saved_tags_enabled():
        return None
    span_tags = _read_saved_tags(
        "span", project_id, [span["id"] for span in spans_data]
    )
    for span in spans_data:
        if str(span["id"]) in span_tags:
            span["tags"] = span_tags[str(span["id"])]
    return _read_saved_tags("trace", project_id, [trace_id]).get(str(trace_id))


def _shared_trace_row(trace_id, project_id):
    """The Postgres trace row of the trace, as its header, or ``None``."""
    from django.db.utils import ProgrammingError

    from tracer.models.trace import Trace

    try:
        trace = Trace.no_workspace_objects.filter(
            id=trace_id, project_id=project_id
        ).first()
    except ProgrammingError:
        trace = None
    if trace is None:
        return None
    return {
        "id": str(trace.id),
        "name": trace.name,
        "project_id": str(trace.project_id),
        "input": trace.input,
        "output": trace.output,
        "metadata": trace.metadata,
        "tags": trace.tags,
        "created_at": str(trace.created_at) if trace.created_at else None,
    }


def _shared_trace_header(trace_id, project_id, roots, trace_row=None):
    """The Postgres trace row when there is one, else the root span."""
    if trace_row is not None:
        return trace_row
    root = roots[0]["observation_span"] if roots else {}
    start_time = root.get("start_time")
    header = {
        "id": trace_id,
        "name": root.get("name"),
        "project_id": project_id,
        "input": root.get("input"),
        "output": root.get("output"),
        "metadata": root.get("metadata") or {},
        "tags": root.get("tags") or [],
        "created_at": str(start_time) if start_time else None,
    }
    return header


def _get_shared_dashboard(resource_id, organization, workspace):
    from tracer.models.dashboard import Dashboard

    return (
        Dashboard.no_workspace_objects.filter(
            id=resource_id,
            workspace__organization=organization,
        )
        .filter(_workspace_scope_q(workspace, "workspace"))
        .first()
    )


def _serialize_shared_dashboard(dashboard):
    """The dashboard fields the read-only shared view renders, and no others.

    The in-app serializer also carries authors, the workspace and each widget's
    full saved query (project ids, filter values, eval and label ids), none of
    which a link holder needs.
    """
    from tracer.sql_workbench.service import live_sql_widget_presentation

    rows = list(
        dashboard.widgets.filter(deleted=False).order_by("position", "created_at")
    )
    shown = live_sql_widget_presentation(rows)
    widgets = [
        _serialize_shared_dashboard_widget(widget, *shown[str(widget.id)])
        for widget in rows
    ]
    return {
        "name": dashboard.name,
        "description": dashboard.description,
        "widget_count": len(widgets),
        "widgets": widgets,
    }


def _serialize_shared_dashboard_widget(widget, name: str, chart: dict):
    from tracer.serializers.dashboard import (
        DASHBOARD_CHART_TYPES,
        DASHBOARD_TIME_RANGE_PRESETS,
    )

    query_config = _json_object(widget.query_config)
    chart_config = _json_object(chart)
    metrics = query_config.get("metrics")
    if not isinstance(metrics, list):
        metrics = []
    preset = _choice(
        _json_object(query_config.get("time_range")).get("preset"),
        DASHBOARD_TIME_RANGE_PRESETS,
    ) or _choice(
        _json_object(query_config.get("timeRange")).get("preset"),
        DASHBOARD_TIME_RANGE_PRESETS,
    )
    return {
        "name": name,
        "description": widget.description,
        "width": widget.width,
        "height": widget.height,
        "chart_config": {
            "chart_type": _choice(chart_config.get("chart_type"), DASHBOARD_CHART_TYPES)
        },
        "query_config": {
            "metrics": [
                shared
                for shared in map(_serialize_shared_dashboard_metric, metrics)
                if shared is not None
            ],
            "time_range": {"preset": preset},
        },
    }


def _serialize_shared_dashboard_metric(metric):
    """A metric's label and aggregation; its ids, filters and source stay private.

    The label is the display name. Only system metrics fall back to their
    ``name``; for eval, config and column metrics ``name`` is an internal id.
    A missing, blank or UUID-shaped label becomes ``"Metric"``.
    """
    from tracer.constants.dashboard import DASHBOARD_AGGREGATIONS

    if not isinstance(metric, dict):
        return None
    # A metric saved without a type is a system metric, as in the serializer.
    is_system = (metric.get("type") or "system_metric") == "system_metric"
    keys = ("display_name", "displayName") + (("name",) if is_system else ())
    label = next(
        (
            metric[key].strip()
            for key in keys
            if isinstance(metric.get(key), str) and metric[key].strip()
        ),
        None,
    )
    if label is None or _is_uuid(label):
        label = _SHARED_METRIC_FALLBACK_LABEL
    return {
        "display_name": label,
        "aggregation": _choice(metric.get("aggregation"), DASHBOARD_AGGREGATIONS),
    }


_SHARED_METRIC_FALLBACK_LABEL = "Metric"


def _is_uuid(value):
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _json_object(value):
    return value if isinstance(value, dict) else {}


def _choice(value, choices):
    return value if isinstance(value, str) and value in choices else None


def _get_shared_project(resource_id, organization, workspace):
    from tracer.models.project import Project

    return (
        Project.no_workspace_objects.filter(
            id=resource_id,
            organization=organization,
        )
        .filter(_workspace_scope_q(workspace, "workspace"))
        .first()
    )


def _get_shared_call_execution(resource_id, organization, workspace):
    from simulate.models import CallExecution

    return (
        CallExecution.no_workspace_objects.filter(
            id=resource_id,
            test_execution__deleted=False,
            test_execution__run_test__organization=organization,
            test_execution__run_test__deleted=False,
        )
        .filter(_workspace_scope_q(workspace, "test_execution__run_test__workspace"))
        .select_related(
            "scenario",
            "test_execution__run_test",
            "test_execution__agent_definition",
            "test_execution__simulator_agent",
        )
        .prefetch_related("transcripts", "chat_messages", "snapshots")
        .first()
    )


def _serialize_shared_project(project):
    """The project fields the read-only shared view renders, and no others.

    The project's metadata, eval column config, session config, tags and
    organization are never sent to a link holder.
    """
    return {
        "id": str(project.id),
        "name": project.name,
        "trace_type": project.trace_type,
        "model_type": project.model_type,
        "workspace": str(project.workspace_id) if project.workspace_id else None,
        "created_at": str(project.created_at) if project.created_at else None,
        "updated_at": str(project.updated_at) if project.updated_at else None,
        "url_path": _shared_project_url_path(project),
    }


def _shared_project_url_path(project):
    if project.trace_type == "observe":
        return f"/dashboard/observe/{project.id}/llm-tracing"
    return f"/dashboard/prototype/{project.id}"


def _resolve_link_workspace(
    workspace, resource_type, resource_id, organization, *, trace_project_id=None
):
    if workspace is not None:
        return workspace
    if trace_project_id is not None and organization is not None:
        from tracer.models.project import Project

        project = (
            Project.no_workspace_objects.filter(
                id=trace_project_id, organization=organization
            )
            .select_related("workspace")
            .first()
        )
        return project.workspace if project is not None else None
    _, resolved = _shared_resource_workspace(resource_type, resource_id, organization)
    return resolved


def _shared_resource_workspace(
    resource_type, resource_id, organization, *, allow_clickhouse=True
):
    """Return ``(found, workspace)`` for a shared link's target resource.

    ``found`` is True only when the resource is located inside ``organization``
    so callers can distinguish a resource that legitimately has ``workspace=None``
    from an unresolvable or missing resource.
    """
    from django.db.utils import ProgrammingError

    from tracer.models.project import Project

    if organization is None:
        return False, None
    try:
        if resource_type == ResourceType.PROJECT.value:
            project = (
                Project.no_workspace_objects.filter(
                    id=resource_id, organization=organization, deleted=False
                )
                .select_related("workspace")
                .first()
            )
            if project is None:
                return False, None
            return True, project.workspace
        if resource_type == ResourceType.DASHBOARD.value:
            from tracer.models.dashboard import Dashboard

            dashboard = (
                Dashboard.no_workspace_objects.filter(
                    id=resource_id,
                    workspace__organization=organization,
                    deleted=False,
                )
                .select_related("workspace")
                .first()
            )
            if dashboard is None:
                return False, None
            return True, dashboard.workspace
        if resource_type == ResourceType.CALL_EXECUTION.value:
            from simulate.models import CallExecution

            call = (
                CallExecution.no_workspace_objects.filter(
                    id=resource_id,
                    test_execution__deleted=False,
                    test_execution__run_test__organization=organization,
                    test_execution__run_test__deleted=False,
                )
                .select_related("test_execution__run_test__workspace")
                .first()
            )
            if call is None:
                return False, None
            return True, call.test_execution.run_test.workspace
        if resource_type == ResourceType.ERROR_FEED_ISSUE.value:
            from tracer.models.trace_error_analysis import TraceErrorGroup

            group_qs = TraceErrorGroup.no_workspace_objects.filter(
                cluster_id=resource_id,
                project__organization=organization,
                deleted=False,
                target_type="error_feed",
            ).select_related("project__workspace")
            groups = list(group_qs[:2])
            if len(groups) != 1:
                return False, None
            return True, groups[0].project.workspace
        if resource_type == ResourceType.TRACE.value:
            from tracer.models.trace import Trace

            trace_id = str(uuid.UUID(str(resource_id)))
            try:
                trace = (
                    Trace.no_workspace_objects.filter(
                        id=trace_id, project__organization=organization
                    )
                    .select_related("project__workspace")
                    .first()
                )
            except ProgrammingError:
                trace = None
            if trace is not None:
                return True, trace.project.workspace
            if not allow_clickhouse:
                return False, None
            project_id = _get_shared_trace_project_id(trace_id, organization, None)
            if not project_id:
                return False, None
            project = (
                Project.no_workspace_objects.filter(
                    id=project_id, organization=organization
                )
                .select_related("workspace")
                .first()
            )
            if project is None:
                return False, None
            return True, project.workspace
    except (TypeError, ValueError, ValidationError):
        return False, None
    return False, None


def _null_workspace_link_in_default_workspace(link, organization, default_workspace):
    """True only when a workspace=None link's resource is in the default workspace."""
    found, resource_workspace = _shared_resource_workspace(
        link.resource_type,
        link.resource_id,
        organization,
        allow_clickhouse=False,
    )
    if not found:
        return False
    if resource_workspace is None:
        return True
    return resource_workspace.id == default_workspace.id or (
        getattr(resource_workspace, "is_default", False)
        and resource_workspace.organization_id == organization.id
    )


def _scope_shared_links_for_caller(queryset, request):
    """Restrict shared-link reads to workspaces the caller can access.

    Organization Admins and Owners keep the organization-wide view when no
    workspace is selected, and stay inside the selected workspace otherwise.
    Every other caller must have access to the request's workspace and never
    sees links from another workspace, including legacy ``workspace=None``
    links whose target resource belongs to an inaccessible workspace.
    """
    from tfc.utils.base_viewset import reads_no_workspace_rows

    if request is None:
        return queryset.none()
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return queryset.none()

    organization = get_request_organization(request)
    if organization is None:
        return queryset.none()
    queryset = queryset.filter(organization=organization)

    has_global_access_fn = getattr(user, "has_global_workspace_access", None)
    has_global = bool(has_global_access_fn and has_global_access_fn(organization))
    workspace = getattr(request, "workspace", None)

    if has_global:
        if workspace is not None and (
            workspace.organization_id != organization.id
            or workspace.deleted
            or not workspace.is_active
        ):
            return queryset.none()
        return queryset

    if reads_no_workspace_rows(request) or workspace is None:
        return queryset.none()

    can_access_fn = getattr(user, "can_access_workspace", None)
    if (
        workspace.organization_id != organization.id
        or workspace.deleted
        or not workspace.is_active
        or not can_access_fn
        or not can_access_fn(workspace)
    ):
        return queryset.none()

    if not getattr(workspace, "is_default", False):
        return queryset.filter(workspace=workspace)

    default_ws_q = models.Q(workspace=workspace) | models.Q(
        workspace__is_default=True, workspace__organization=organization
    )
    # Default-workspace reads may encounter legacy links stored with
    # workspace=None. Keep those only when the linked resource itself lives in
    # the default workspace (or has no workspace), never another workspace.
    null_ws_links = list(queryset.filter(workspace__isnull=True))
    allowed_null_ids = [
        link.id
        for link in null_ws_links
        if _null_workspace_link_in_default_workspace(link, organization, workspace)
    ]
    if allowed_null_ids:
        return queryset.filter(default_ws_q | models.Q(id__in=allowed_null_ids))
    return queryset.filter(default_ws_q)
