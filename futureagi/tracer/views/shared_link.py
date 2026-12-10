import functools
import hashlib
import json
import uuid

import structlog
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, models, transaction
from django.utils import timezone
from django.utils.decorators import method_decorator
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.decorators import (
    action,
    api_view,
    permission_classes,
    renderer_classes,
)
from rest_framework.exceptions import ValidationError as RequestValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet

from accounts.authentication import allows_no_organization
from accounts.models.user import User
from accounts.utils import get_request_organization
from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_user,
    get_current_workspace,
    set_workspace_context,
)
from tfc.routers import force_primary
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import BaseModelViewSetMixin
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.tenant_scope import acts_in_organization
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
    TracesTabResponseSerializer,
    TrendsTabResponseSerializer,
)
from tracer.serializers.shared_link import (
    AddAccessSerializer,
    SharedLinkAccessSerializer,
    SharedLinkCreateSerializer,
    SharedLinkCreatorInspector,
    SharedLinkDetailSerializer,
    SharedLinkListingResponseSerializer,
    SharedLinkListSerializer,
    SharedLinkMutationResponseSerializer,
    SharedLinkResolveErrorSerializer,
    SharedLinkResolveResponseSerializer,
    SharedLinkRevokeResponseSerializer,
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
    ResourceType.SESSION.value,
}


from model_hub.services import dataset_public_links, dataset_share  # noqa: E402


def _invalid_shared_link_request(errors):
    # Keep the generic link API on its existing DRF error envelope.
    raise RequestValidationError(errors)


class SharedLinkViewSet(BaseModelViewSetMixin, ModelViewSet):
    """CRUD for shared links. Requires authentication."""

    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    serializer_class = SharedLinkListSerializer
    queryset = SharedLink.objects.all()

    def get_queryset(self):
        qs = super().get_queryset()
        if self.action in {"rotate", "reissue", "destroy", "partial_update", "update"}:
            qs = qs.select_for_update(of=("self",))
        # Filter by resource if query params provided
        resource_type = self.request.query_params.get("resource_type")
        resource_id = self.request.query_params.get("resource_id")
        if resource_type:
            qs = qs.filter(resource_type=resource_type)
        if resource_id:
            qs = qs.filter(resource_id=resource_id)
        # Generic list/detail/ACL actions must not expose dataset tokens to members.
        workspace = getattr(self.request, "workspace", None)
        if not workspace or not dataset_share.admin(self.request, workspace):
            qs = qs.exclude(resource_type="dataset")
        return qs

    @swagger_auto_schema(
        responses={200: SharedLinkListingResponseSerializer},
        field_inspectors=[SharedLinkCreatorInspector],
    )
    def list(self, request, *args, **kwargs):
        if request.query_params.get("resource_type") == "dataset":
            return dataset_public_links.listing(request)
        # A trace link the 0145 backfill could not bind to a project always
        # 404s on resolve; it must not be shown as the trace's current link.
        qs = self.filter_queryset(self.get_queryset()).exclude(
            resource_type__in=HASHED_RESOURCE_TYPES, trace_project_id__isnull=True
        )
        serializer = self.get_serializer(qs, many=True)
        return self._gm.success_response(serializer.data)

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = SharedLinkDetailSerializer(instance, context={"request": request})
        return self._gm.success_response(serializer.data)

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

    @dataset_public_links.route_dataset_create
    @validated_request(
        request_serializer=SharedLinkCreateSerializer,
        validation_error_response=_invalid_shared_link_request,
        responses={201: SharedLinkMutationResponseSerializer},
        field_inspectors=[SharedLinkCreatorInspector],
    )
    def create(self, request, *args, **kwargs):
        data = request.validated_data

        if data["resource_type"] not in SUPPORTED_SHARED_RESOURCE_TYPES:
            return self._gm.bad_request("This resource type cannot be shared yet")

        organization = get_request_organization(request)
        workspace = getattr(request, "workspace", None)

        resource_id = data["resource_id"]
        trace_project_id = None
        resource_type = data["resource_type"]
        if resource_type in {ResourceType.TRACE.value, ResourceType.SESSION.value}:
            # Bind the link to the one project the trace was authorized in
            # now; resolution never reselects a project by trace id alone.
            try:
                resource_id = str(uuid.UUID(str(resource_id)))
            except (TypeError, ValueError):
                return self._gm.not_found("Shared resource not found")
            project_getter = (
                _get_shared_session_project_id
                if resource_type == ResourceType.SESSION.value
                else _get_shared_trace_project_id
            )
            trace_project_id = project_getter(resource_id, organization, workspace)
            if trace_project_id is None:
                return self._gm.not_found("Shared resource not found")
        elif not _shared_resource_exists(
            data["resource_type"],
            resource_id,
            organization,
            workspace,
        ):
            return self._gm.not_found("Shared resource not found")

        with transaction.atomic():
            # One accessible link per (organization, trace, project): a
            # retried or duplicated create (e.g. after a lost response) must
            # not issue a second bearer; the client rereads the list instead.
            # The advisory lock serializes creates even when no row exists
            # yet, which row locks alone cannot do, and is released at
            # commit/rollback. Locking the accessible rows also waits out a
            # concurrent revoke of one of them.
            if trace_project_id is not None and _lock_accessible_trace_links(
                organization.id,
                trace_project_id,
                resource_id,
                resource_type=resource_type,
            ):
                return self._active_trace_link_conflict(resource_type)
            link = SharedLink.objects.create(
                resource_type=data["resource_type"],
                resource_id=resource_id,
                trace_project_id=trace_project_id,
                access_type=data.get("access_type", AccessType.RESTRICTED),
                expires_at=data.get("expires_at"),
                created_by=request.user,
                organization=organization,
                workspace=workspace,
            )

            # Add ACL entries if provided
            emails = data.get("emails", [])
            for email in emails:
                _grant_access(link, email, request.user)

        return self._gm.success_response(
            SharedLinkDetailSerializer(
                link,
                context={
                    "request": request,
                    "issued_token": getattr(link, "_issued_token", None),
                },
            ).data,
            status=status.HTTP_201_CREATED,
        )

    def _active_trace_link_conflict(self, resource_type=ResourceType.TRACE.value):
        return self._gm.custom_error_response(
            status.HTTP_409_CONFLICT,
            f"This {resource_type} already has an active share link.",
            code="active_link_exists",
        )

    @dataset_share.respond_to_refusal
    @transaction.atomic
    def partial_update(self, request, *args, **kwargs):
        link = self.get_object()
        if link.resource_type == "dataset":
            dataset_share.fail(400, "Create a new dataset link to change its options.")
        serializer = SharedLinkUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        is_trace = link.resource_type in (ResourceType.TRACE, "session")
        if is_trace:
            if link.revoked_at or not link.is_active:
                return self._gm.bad_request("Revoked trace links cannot be changed")
            if serializer.validated_data.get("is_active") is False:
                link.revoked_at = timezone.now()
        was_accessible = link.is_accessible
        for field, value in serializer.validated_data.items():
            setattr(link, field, value)
        # Reviving an expired trace link is a second bearer unless no other
        # link to the trace is live: the same lock and check as create.
        if (
            is_trace
            and not was_accessible
            and link.is_accessible
            and _lock_accessible_trace_links(
                link.organization_id,
                link.trace_project_id,
                link.resource_id,
                exclude_pk=link.pk,
                resource_type=link.resource_type,
            )
        ):
            return self._active_trace_link_conflict(link.resource_type)
        link.save()

        return self._gm.success_response(
            SharedLinkDetailSerializer(link, context={"request": request}).data
        )

    def update(self, request, *args, **kwargs):
        return self.partial_update(request, *args, **kwargs)

    @swagger_auto_schema(
        responses={200: SharedLinkRevokeResponseSerializer},
        field_inspectors=[SharedLinkCreatorInspector],
    )
    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        link = self.get_object()
        if link.resource_type == "dataset":
            return dataset_public_links.revoke(request, link)
        link.is_active = False
        if link.resource_type in (ResourceType.TRACE, "session"):
            link.revoked_at = link.revoked_at or timezone.now()
        link.save(update_fields=["is_active", "revoked_at"])
        return self._gm.success_response({"message": "Link revoked"})

    @action(detail=True, methods=["post"], url_path="rotate")
    @transaction.atomic
    def rotate(self, request, pk=None):
        # Scoped get_object and row lock serialize rotation against revocation.
        link = self.get_object()
        if (
            link.resource_type not in (ResourceType.TRACE, "session")
            or not link.is_accessible
        ):
            return self._gm.bad_request("Only active trace links can be rotated")
        token = link.rotate_trace_token()
        return self._gm.success_response(
            SharedLinkDetailSerializer(
                link,
                context={"request": request, "issued_token": token},
            ).data
        )

    @action(detail=True, methods=["post"], url_path="reissue")
    @transaction.atomic
    def reissue(self, request, pk=None):
        """Reissue a legacy pre-versioning public dataset share link."""
        link = self.get_object()
        if link.resource_type != "dataset":
            return self._gm.bad_request("Only dataset links can be reissued")
        return dataset_public_links.reissue(request, link)

    @action(detail=True, methods=["post"], url_path="access")
    @dataset_share.respond_to_refusal
    def add_access(self, request, pk=None):
        """Add email(s) to the ACL of a shared link."""
        link = self.get_object()
        if link.resource_type == "dataset":
            dataset_share.fail(400, "Dataset links use the workspace sharing policy.")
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
    @dataset_share.respond_to_refusal
    def remove_access(self, request, pk=None, access_id=None):
        """Remove an email from the ACL."""
        link = self.get_object()
        if link.resource_type == "dataset":
            dataset_share.fail(400, "Dataset links use the workspace sharing policy.")
        try:
            entry = link.access_list.get(id=access_id, deleted=False)
            entry.delete()
        except SharedLinkAccess.DoesNotExist:
            return self._gm.not_found("Access entry not found")
        return self._gm.success_response({"message": "Access removed"})


# --------------------------------------------------------------------------
# Public token-resolve endpoint (no auth required for public links)
# --------------------------------------------------------------------------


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
        # Driver exceptions can include SQL parameters; never log bearer digests.
        logger.error("shared_link_resolve_database_unavailable")
        return None, _gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Shared link resolver is temporarily unavailable.",
            code="service_unavailable",
        )

    if link.resource_type == "dataset":
        # Dataset resolution owns the live policy and its exact 404/403/410 contract.
        return link, None

    if not link.is_accessible:
        reason = "expired" if link.is_expired else "revoked"
        return None, _gm.custom_error_response(
            status.HTTP_410_GONE,
            f"This shared link has been {reason}",
            code="gone",
        )

    # Check access for restricted links
    if link.access_type == AccessType.RESTRICTED:
        if not request.user or not request.user.is_authenticated:
            return None, _gm.custom_error_response(
                status.HTTP_401_UNAUTHORIZED,
                "Authentication required to access this link",
                code="not_authenticated",
            )
        # Every access decision reads the primary, never a lagging replica.
        with force_primary():
            # A link that has a workspace has its access list read in that
            # workspace.
            has_access = _in_link_scope(
                link, _link_names_email, link, request.user.email
            )
            # The account that created the link is served without being on
            # the list while it acts in the link's organization.
            if not has_access and not _is_acting_creator(request.user, link):
                return None, _gm.forbidden_response(
                    "You don't have access to this shared resource"
                )

    return link, None


def _no_store(view):
    """Every response of a public resolver endpoint, error or not, is uncacheable.

    Each read needs a fresh server decision: a revoked, rotated or re-scoped
    link must not keep serving from a browser or proxy cache.
    """

    @functools.wraps(view)
    def wrapped(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        response["Pragma"] = "no-cache"
        return response

    return wrapped


def _link_names_email(link, email):
    """Whether the link's access list names ``email``."""
    return link.access_list.filter(email__iexact=email, deleted=False).exists()


def _is_acting_creator(user, link):
    """Whether ``user`` created ``link`` and still acts in its organization."""
    return user == link.created_by and acts_in_organization(user, link.organization_id)


@swagger_auto_schema(
    method="get",
    responses={
        200: SharedLinkResolveResponseSerializer,
        401: SharedLinkResolveErrorSerializer,
        403: SharedLinkResolveErrorSerializer,
        404: SharedLinkResolveErrorSerializer,
        410: SharedLinkResolveErrorSerializer,
    },
)
@allows_no_organization
@_no_store
@api_view(["GET"])
@permission_classes([AllowAny])
def resolve_shared_link(request, token):
    """
    Resolve a share token to the underlying resource data.
    - Public links: no auth needed
    - Restricted links: user must be authenticated + email in ACL
    """
    link, error = _check_shared_link_access(request, token)
    if error is not None:
        return error

    if link.resource_type == "dataset":
        return _in_link_scope(link, dataset_public_links.resolve, request, link)

    if link.resource_type == ResourceType.SESSION.value:
        # A session is read a page of traces at a time.
        try:
            link.session_offset = min(
                max(int(request.query_params.get("offset", 0)), 0), SESSION_MAX_TRACES
            )
        except (TypeError, ValueError):
            link.session_offset = 0

    # A link that has a workspace has its resource read in that workspace.
    resource_data = _in_link_scope(link, _resolve_resource, link)
    if resource_data is None:
        return _gm.not_found("The shared resource no longer exists")

    return Response(
        {
            "resource_type": link.resource_type,
            "resource_id": link.resource_id,
            "access_type": link.access_type,
            "data": resource_data,
        }
    )


@swagger_auto_schema(
    method="get",
    responses={
        200: TraceDetailResponseSerializer,
        401: SharedLinkResolveErrorSerializer,
        403: SharedLinkResolveErrorSerializer,
        404: SharedLinkResolveErrorSerializer,
        410: SharedLinkResolveErrorSerializer,
    },
)
@_no_store
@api_view(["GET"])
@permission_classes([AllowAny])
@renderer_classes([TraceDetailJSONRenderer])
def resolve_shared_issue_trace(request, token, trace_id):
    """One trace of a shared Error Feed issue, under the issue link's rules.

    Only traces linked to the shared issue are readable through its token.
    """
    link, error = _check_shared_link_access(request, token)
    if error is not None:
        return error
    if link.resource_type == ResourceType.SESSION.value:
        resolver = _resolve_shared_session_trace
    elif link.resource_type == ResourceType.ERROR_FEED_ISSUE.value:
        resolver = _resolve_shared_issue_trace
    else:
        return _gm.not_found("Shared trace not found")

    try:
        detail = _in_link_workspace(link, resolver, request, link, trace_id)
    except Exception:
        logger.exception(
            "shared_issue_trace_failed", link_id=str(link.id), trace_id=trace_id
        )
        detail = None
    if detail is None:
        return _gm.not_found("Shared trace not found")
    return _gm.success_response(detail)


@method_decorator(_no_store, name="dispatch")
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
        from tracer.utils.shared_trace_projection import project_shared_feed_payload

        link, error = _check_shared_link_access(request, token)
        if error is not None:
            return error
        if link.resource_type != ResourceType.ERROR_FEED_ISSUE.value:
            return _gm.not_found("Shared sidebar not found")

        trace_id = request.validated_query_data.get("trace_id") or None

        def _build():
            scope = _shared_issue_scope(link, trace_id)
            if scope is None:
                return None
            cluster_id, project_ids, group = scope
            result = feed_service.get_sidebar(
                cluster_id, project_ids, trace_id=trace_id
            )
            if result is None:
                return None
            # The same projection as the sidebar inside resolve: eval values
            # and trace content follow the issue project's current policy.
            return project_shared_feed_payload(
                {"sidebar": FeedSidebarSerializer(result).data},
                str(group.project_id),
            )["sidebar"]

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
    from tracer.utils.shared_trace_projection import project_shared_trace_detail
    from tracer.views.trace import TraceView

    scope = _shared_issue_scope(link, trace_id)
    if scope is None:
        return None
    _, _, group = scope

    # Read as the link sees it: its organization and workspace, the
    # issue's project, never the viewer's own scope.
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
    )
    # Same rule as a shared trace link: a public issue link carries no
    # annotation names or values; a restricted one keeps what the builder put
    # on each span.
    if link.access_type != AccessType.RESTRICTED:
        _drop_shared_trace_annotations(detail)
    if link.organization is None and isinstance(detail, dict):
        from typing import cast

        from simulate.utils.recording_visibility import withhold_every_url

        # No call the trace names can be checked in an organization that is
        # unknown, so the trace is served with no URL at all.
        withhold_every_url(cast(dict, detail))
    return project_shared_trace_detail(detail, str(group.project_id))


def _resolve_resource(link):
    """
    Fetch resource data by type and ID.
    Returns a dict or None if not found.
    """
    try:
        if link.resource_type == "trace":
            trace_id = str(uuid.UUID(str(link.resource_id)))
            # Only the (project, trace) pair the link was issued for. A legacy
            # link tracer.0145 could not bind (a collector trace) is bound by
            # its first successful resolve, or fails closed.
            if not link.trace_project_id:
                return _resolve_legacy_trace_link(link, trace_id)
            project_id = _get_shared_trace_project_id(
                trace_id,
                link.organization,
                link.workspace,
                bound_project_id=link.trace_project_id,
            )
            if not project_id:
                return None

            return _in_link_workspace(
                link, _resolve_shared_trace, link, trace_id, project_id
            )

        elif link.resource_type == "dashboard":
            from tracer.serializers.dashboard import SharedDashboardSerializer

            dashboard = _get_shared_dashboard(
                link.resource_id,
                link.organization,
                link.workspace,
            )
            if not dashboard:
                return None
            return SharedDashboardSerializer(dashboard).data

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

        elif link.resource_type == ResourceType.SESSION.value:
            return _in_link_workspace(link, _resolve_shared_session, link)

        # Extend for other resource types as needed
        return None

    except Exception:
        logger.exception("Failed to resolve shared resource", link_id=str(link.id))
        return None


def _resolve_legacy_trace_link(link, trace_id):
    """Serve a trace link tracer.0145 left unbound, binding it; else None.

    0145 binds only where Postgres establishes the project, so a link to a
    collector trace (spans only in ClickHouse) keeps ``trace_project_id``
    NULL. Nothing records which project such a link was shared from, so it
    binds only when that is unambiguous: every copy of the trace in the
    link's organization and workspace scope, live or deleted, is in one
    project, that copy is live, Postgres names no other project, and no
    other link is live for that (organization, project, trace). The project
    and the canonical trace id are stored only while the link is still
    unbound, in the transaction that reads the trace, so a failed read
    stores nothing; from then on the link reads only that project, like
    any link. Anything else (no or several projects, a ClickHouse error, a
    conflict) fails closed as before and stores nothing.
    """
    project_id = _sole_legacy_trace_project_id(link, trace_id)
    if not project_id:
        return None
    # The write and its read-back stay on the primary.
    with force_primary(), transaction.atomic():
        # The create path's lock: one accessible link per (organization,
        # project, trace). A link shared since the upgrade stays the current
        # one; the hidden legacy link does not come back beside it.
        if _lock_accessible_trace_links(
            link.organization_id, project_id, trace_id, exclude_pk=link.pk
        ):
            return None
        SharedLink._base_manager.filter(
            pk=link.pk, trace_project_id__isnull=True
        ).update(trace_project_id=project_id, resource_id=trace_id)
        # Whoever bound it first wins; serve only the project now stored.
        stored = (
            SharedLink._base_manager.filter(pk=link.pk)
            .values_list("trace_project_id", flat=True)
            .first()
        )
        if stored is None or str(stored) != project_id:
            return None
        # Raises (and rolls the binding back) on any failed read.
        data = _in_link_workspace(
            link, _resolve_shared_trace, link, trace_id, project_id
        )
    link.trace_project_id = stored
    link.resource_id = trace_id
    logger.info(
        "shared_trace_link_bound_on_resolve",
        link_id=str(link.id),
        project_id=project_id,
    )
    return data


def _sole_legacy_trace_project_id(link, trace_id):
    """The one project holding the trace for an unbound legacy link, or None.

    The same ClickHouse identity read a link is issued with, over the link's
    organization and workspace scope; a copy in any other project, even a
    deleted one, makes the choice ambiguous. The read is capped, so the other
    projects are read once more on their own. The Postgres read is 0145's.
    """
    from tracer.models.trace import Trace

    project_ids = _shared_trace_scope_project_ids(link.organization, link.workspace)
    if not project_ids:
        return None
    rows = _shared_trace_identity_rows(project_ids, trace_id)
    holding = {str(row["project_id"]) for row in rows}
    live = {str(row["project_id"]) for row in rows if not row.get("latest_is_deleted")}
    if len(holding) != 1 or holding != live:
        return None
    project_id = live.pop()
    others = [pid for pid in project_ids if pid != project_id]
    if others and _shared_trace_identity_rows(others, trace_id):
        return None
    pg_project_ids = {
        str(pid)
        for pid in Trace._base_manager.filter(
            id=trace_id, project__organization_id=link.organization_id
        ).values_list("project_id", flat=True)[:2]
    }
    if pg_project_ids - {project_id}:
        return None
    return project_id


def _resolve_shared_trace(link, trace_id, project_id):
    from types import SimpleNamespace

    from tracer.services.clickhouse.v2.query_builders import trace_detail
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        TraceDetailReadUnavailable,
    )
    from tracer.utils.shared_trace_projection import project_shared_trace_detail
    from tracer.views.trace import TraceView

    # The canonical builder includes project-authorized evaluations and their
    # unavailable states. Neither its request nor its managers may use the
    # viewer scope when resolving a share token.
    scoped_request = SimpleNamespace(
        organization=link.organization,
        workspace=link.workspace,
        user=link.created_by,
    )
    view = TraceView()
    view.request = scoped_request
    view.format_kwarg = None
    view.kwargs = {"pk": trace_id}
    try:
        detail = trace_detail.retrieve_trace_detail_ch(
            view,
            scoped_request,
            trace_id,
            V2AnalyticsQueryService(),
            project_id=project_id,
        )
    except TraceDetailReadUnavailable as exc:
        # A trace over the full read's span, eval or annotation limit still
        # opens through its link, with its spans only. Any other incomplete
        # read (deadline, read budget, ClickHouse error) is raised as before.
        if exc.code not in TraceView._TRACE_TOO_LARGE_MESSAGES:
            raise
        logger.warning(
            "shared_trace_detail_limited",
            link_id=str(link.id),
            trace_id=trace_id,
            reason=exc.code,
        )
        return _shared_trace_spans_only(
            trace_id, project_id, exc.code, organization=link.organization
        )
    # Keep the shared header contract (project_id and created_at) while leaving
    # the canonical span entries, rollups, summary and graph intact.
    trace_row = _shared_trace_row(trace_id, project_id)
    detail["trace"] = _shared_trace_header(
        trace_id, project_id, detail["observation_spans"], trace_row
    )
    if link.organization is None and isinstance(detail, dict):
        from typing import cast

        from simulate.utils.recording_visibility import withhold_every_url

        withhold_every_url(cast(dict, detail))
    # Annotations leave only through a restricted ("Only specific people")
    # link, whose access check has passed by now. A public link carries none:
    # no label names, no values (a free-text value is a note), no annotator
    # names, matching the page's "This link does not include annotations".
    # The drop runs on the built detail, so the in-app trace detail keeps
    # them. On a restricted link a failed annotation read leaves the tab
    # empty; the trace still opens.
    if link.access_type != AccessType.RESTRICTED:
        _drop_shared_trace_annotations(detail)
        return project_shared_trace_detail(detail, project_id)
    try:
        _attach_shared_annotations(
            link, trace_id, project_id, detail["observation_spans"]
        )
    except Exception:
        logger.exception("shared_trace_annotations_failed", link_id=str(link.id))
    return project_shared_trace_detail(detail, project_id)


def _shared_trace_spans_only(trace_id, project_id, reason, organization=None):
    """A shared trace too large for the full read: its spans as a tree.

    One read of every span of the trace in its project, with no row cap, built
    into the same parent and child tree the shared page renders. It carries no
    evaluations and no annotations, on a public or a restricted link alike.
    ``detail_limited`` and ``detail_limited_reason`` (the full read's limit
    code) tell the page why they are missing.
    """
    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.clickhouse.v2.span_reader import CHSpanReader
    from tracer.utils.shared_trace_projection import project_shared_trace_detail

    # Spans read from CH 25.3. The reader returns CHSpan dataclasses;
    # `to_django_dict()` shapes them like ObservationSpanSerializer output.
    with get_reader() as reader:
        ch_spans = reader.list_by_trace(trace_id, project_id=project_id)
    spans_data = [CHSpanReader.to_django_dict(s) for s in ch_spans]
    trace_row = _shared_trace_row(trace_id, project_id)
    recording_urls = _withhold_shared_trace_recordings(
        organization, spans_data, trace_row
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
    if recording_urls is not None:
        from simulate.utils.recording_visibility import (
            recording_urls_in,
            withhold_every_url,
            withhold_span_payload,
        )

        withhold_span_payload(
            header, urls=recording_urls | recording_urls_in(header)
        )
        withhold_every_url(header)

    detail = {
        "trace": header,
        "observation_spans": roots,
        "summary": {
            "total_spans": len(spans_data),
        },
        "detail_limited": True,
        "detail_limited_reason": reason,
    }
    return project_shared_trace_detail(detail, project_id)


def _drop_shared_trace_annotations(detail):
    """Remove every annotation from a trace detail a public link returns.

    The trace-detail builder puts ``annotations`` (label id, name, type and
    value) on every span entry, children included; the restricted-link read
    may add ``shared_annotations``. Both go. Nothing else in the detail
    carries an annotation: the summary, graph and capture coverage are built
    from the spans alone.
    """
    pending = list((detail or {}).get("observation_spans") or [])
    while pending:
        entry = pending.pop()
        if not isinstance(entry, dict):
            continue
        entry.pop("annotations", None)
        entry.pop("shared_annotations", None)
        pending.extend(entry.get("children") or [])


def _attach_shared_annotations(link, trace_id, project_id, roots):
    """Put on each span entry the annotations its Annotations tab lists.

    Restricted links only: for a public link the caller drops every
    annotation instead (``_drop_shared_trace_annotations``). On a restricted
    link the tab otherwise reads ``/model-hub/scores/for-source/`` with the
    viewer's own session, so an invited teammate outside the sharer's
    organization saw "No annotations yet". This runs only inside the shared trace read: after the link's
    access check, in the link's workspace (``_in_link_workspace``), for the
    spans of the one trace the link names, pinned to that trace's project as
    the owner's pinned read is. It reads and never writes.

    Each entry gets ``shared_annotations``: ``scores`` (the span's and the
    trace's, as the tab merges them) and ``span_notes`` (the span's and the
    trace's whole-item notes). Annotators show as "Reviewer 1", "Reviewer 2"
    and so on, numbered per response in order of first appearance, the same
    person keeping one label across scores and notes; never a name or email.
    No queue ids leave through a link.
    """
    from accounts.models.organization_membership import OrganizationMembership
    from model_hub.models.annotation_queues import QueueItemNote
    from model_hub.models.score import Score
    from model_hub.utils.annotation_queue_helpers import (
        scores_in_their_own_organization,
    )
    from tracer.models.span_notes import SpanNotes, span_notes_readable_in

    entries, span_ids = [], set()
    pending = list(roots or [])
    while pending:
        entry = pending.pop()
        entries.append(entry)
        pending.extend(entry.get("children") or [])
        span_id = (entry.get("observation_span") or {}).get("id")
        if span_id:
            span_ids.add(str(span_id))
    if not span_ids:
        return
    trace_id = str(trace_id)
    # Keyed by user id, as dataset public links label their reviewers.
    reviewer = dataset_public_links._reviewers()

    scores = (
        scores_in_their_own_organization(
            Score.objects.filter(
                models.Q(tracer_project_id=project_id)
                | models.Q(tracer_project_id__isnull=True),
                models.Q(
                    source_type="observation_span", observation_span_id__in=span_ids
                )
                | models.Q(source_type="trace", trace_id=trace_id),
                organization=link.organization,
                deleted=False,
            )
        )
        .select_related("label")
        .order_by("label__name", "-created_at")
    )
    span_scores, trace_scores = {}, []
    for score in scores:
        is_span = score.source_type == "observation_span"
        row = {
            "id": str(score.id),
            "source_type": score.source_type,
            "source_id": str(score.observation_span_id if is_span else trace_id),
            "label_id": str(score.label_id),
            "label_name": score.label.name,
            "label_type": score.label.type,
            "value": score.value,
            "score_source": score.score_source,
            "notes": score.notes,
            "annotator_name": reviewer(score.annotator_id),
            "updated_at": score.updated_at.isoformat() if score.updated_at else None,
        }
        if is_span:
            span_scores.setdefault(str(score.observation_span_id), []).append(row)
        else:
            trace_scores.append(row)

    # Whole-item notes, one per (annotator, queue item), as the owner's tab
    # reads them: on the span's queue items and on the trace's.
    queue_notes = (
        QueueItemNote.objects.filter(
            models.Q(queue_item__project_id=project_id)
            | models.Q(queue_item__project_id__isnull=True),
            models.Q(queue_item__observation_span_id__in=span_ids)
            | models.Q(queue_item__trace_id=trace_id),
            organization=link.organization,
            queue_item__organization=link.organization,
            queue_item__deleted=False,
            deleted=False,
        )
        .select_related("queue_item")
        .order_by("-updated_at", "-created_at")
    )
    span_notes, trace_notes = {}, []
    span_note_authors, trace_note_authors = {}, set()
    seen = set()
    for note in queue_notes:
        key = (note.annotator_id, note.queue_item_id)
        if key in seen:
            continue
        seen.add(key)
        row = {
            "id": str(note.id),
            "notes": note.notes,
            "annotator": reviewer(note.annotator_id),
            "created_at": note.created_at.isoformat(),
        }
        item_span_id = note.queue_item.observation_span_id
        if item_span_id and str(item_span_id) in span_ids:
            span_notes.setdefault(str(item_span_id), []).append(row)
            span_note_authors.setdefault(str(item_span_id), set()).add(
                note.annotator_id
            )
        else:
            trace_notes.append(row)
            trace_note_authors.add(note.annotator_id)

    # Legacy span notes carry no organization or project, and span ids repeat
    # across organizations, so only notes written in the link's organization
    # come through (span_notes_readable_in). A link also shows no more than it
    # did before that rule: only notes whose author's stored organization is
    # the link's, or whose author is an active member of it. One subquery, no
    # join on memberships, so no note repeats.
    active_member = OrganizationMembership._base_manager.filter(
        user_id=models.OuterRef("created_by_user_id"),
        organization=link.organization,
        is_active=True,
        deleted=False,
    )
    legacy_notes = SpanNotes.objects.filter(
        span_notes_readable_in(link.organization),
        models.Q(created_by_user__organization=link.organization)
        | models.Q(models.Exists(active_member)),
        span_id__in=span_ids,
    ).order_by("-created_at")
    for note in legacy_notes:
        span_id = str(note.span_id)
        if note.created_by_user_id in trace_note_authors or (
            note.created_by_user_id in span_note_authors.get(span_id, set())
        ):
            continue
        span_notes.setdefault(span_id, []).append(
            {
                "id": str(note.id),
                "notes": note.notes,
                "annotator": reviewer(note.created_by_user_id),
                "created_at": note.created_at.isoformat(),
            }
        )

    for entry in entries:
        span_id = str((entry.get("observation_span") or {}).get("id") or "")
        entry["shared_annotations"] = {
            "scores": span_scores.get(span_id, []) + trace_scores,
            "span_notes": span_notes.get(span_id, []) + trace_notes,
        }


def _resolve_shared_call_execution(link):
    from simulate.utils.ended_reason import ended_reason_for_shared_link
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
    # A shared link shows a call's stored end reason when the source recorded
    # for it is one a shared link shows or it is one of our fixed sentences,
    # and "The call ended." otherwise. It sends no provider payload, which can
    # hold the provider's own error text, and none of the call's earlier runs
    # (an empty list), which no shared screen shows. The organization's own
    # answers send all of it as stored.
    data["ended_reason"] = ended_reason_for_shared_link(call)
    data.pop("provider_call_data", None)
    if "rerun_snapshots" in data:
        data["rerun_snapshots"] = []
    return data


def _in_link_workspace(link, build, *args):
    """Run ``build`` scoped to the link's workspace, not the viewer's."""
    previous = (
        get_current_workspace(),
        get_current_organization(),
        get_current_user(),
    )
    set_workspace_context(workspace=link.workspace, organization=link.organization)
    try:
        return build(*args)
    finally:
        set_workspace_context(
            workspace=previous[0], organization=previous[1], user=previous[2]
        )


def _in_link_scope(link, build, *args):
    """Run ``build`` in the link's workspace when the link has one.

    The link's access list and what it serves then read the same for every
    viewer, signed in or not, whatever workspace the viewer acts in. A link
    with no workspace is read in the request's own scope.
    """
    if link.workspace_id is None:
        return build(*args)
    return _in_link_workspace(link, build, *args)


def _grant_access(link, email, granted_by):
    """Add ``email`` to the link's ACL; returns ``(entry, newly_granted)``.

    A removed entry is soft-deleted, and the (link, email) unique constraint
    still counts it, so re-inviting restores that row instead of inserting.
    """
    user = User.objects.filter(email=email).first()
    entry = SharedLinkAccess.all_objects.filter(
        shared_link=link, email__iexact=email
    ).first()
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


def _lock_accessible_trace_links(
    organization_id,
    trace_project_id,
    resource_id,
    exclude_pk=None,
    resource_type=ResourceType.TRACE.value,
):
    """Accessible link ids for one (organization, project, trace), locked.

    A transaction-scoped advisory lock serializes every path that can make a
    trace link live (create, and a PATCH reviving an expired link) even when
    no row exists yet; locking the accessible rows also waits out a
    concurrent revoke of one of them. Released at commit or rollback.
    """
    key = f"shared_link:{resource_type}:{organization_id}:{trace_project_id}:{resource_id}"
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [key])
    accessible = (
        SharedLink._base_manager.select_for_update()
        .filter(
            organization_id=organization_id,
            resource_type=resource_type,
            resource_id=resource_id,
            trace_project_id=trace_project_id,
            is_active=True,
            revoked_at__isnull=True,
            deleted=False,
        )
        .filter(
            models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=timezone.now())
        )
    )
    if exclude_pk is not None:
        accessible = accessible.exclude(pk=exclude_pk)
    return list(accessible.values_list("pk", flat=True))


def _get_shared_link_by_token(token):
    # The token alone identifies the link, whatever scope the viewer's own
    # request has: an exact match on the token, read outside every workspace
    # filter. Access is checked after lookup.
    # A digest is never accepted directly: trace inputs are always hashed.
    # Always the primary: a lagging replica could still serve a revoked,
    # rotated or re-scoped link.
    # A trace link is looked up by digest only, so a live trace bearer never
    # reaches Postgres (log_statement, error logs). Only a token that matches
    # no stored trace digest is looked up raw, and only among other types;
    # that includes a dead trace bearer (rotated out or soft-deleted), which
    # cannot be told apart from a non-trace token.
    with force_primary():
        try:
            return SharedLink._base_manager.get(
                models.Q(
                    resource_type=ResourceType.TRACE,
                    token_hash=hashlib.sha256(token.encode()).hexdigest(),
                )
                | models.Q(
                    resource_type="session",
                    token_hash=hashlib.sha256(token.encode()).hexdigest(),
                ),
                deleted=False,
            )
        except SharedLink.DoesNotExist:
            return SharedLink._base_manager.get(
                ~(
                    models.Q(resource_type=ResourceType.TRACE)
                    | models.Q(resource_type="session")
                )
                & models.Q(token=token),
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
    from tracer.utils.shared_trace_projection import project_shared_feed_payload

    # Same rules as the shared trace and sidebar reads: the sharer's licence,
    # the link's projects, and a merged issue followed to its survivor.
    scope = _shared_issue_scope(link)
    if scope is None:
        return None
    cluster_id, project_ids, group = scope

    detail = feed_service.get_feed_detail(cluster_id, project_ids)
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

    payload = {
        "issue": FeedDetailCoreSerializer(detail).data,
        "overview": _tab(
            "overview",
            OverviewResponseSerializer,
            feed_service.get_overview_tab,
            rep_limit=20,
        ),
        "traces": _tab(
            "traces",
            TracesTabResponseSerializer,
            feed_service.get_traces_tab,
            # Same page size the issue page's Traces tab asks for.
            limit=200,
            offset=0,
        ),
        "trends": _tab(
            "trends", TrendsTabResponseSerializer, feed_service.get_trends_tab, days=14
        ),
        "sidebar": _tab("sidebar", FeedSidebarSerializer, feed_service.get_sidebar),
    }
    # The issue's trace content (previews, evidence, reels, key moments, row
    # inputs, eval values) leaves under the issue project's current policy.
    return project_shared_feed_payload(payload, str(group.project_id))


def _shared_resource_exists(resource_type, resource_id, organization, workspace):
    try:
        if resource_type == ResourceType.TRACE.value:
            return (
                _get_shared_trace_project_id(resource_id, organization, workspace)
                is not None
            )
        if resource_type == ResourceType.SESSION.value:
            return (
                _get_shared_session_project_id(resource_id, organization, workspace)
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
        from tfc.utils.workspace_scope import empty_workspace_filter

        return empty_workspace_filter()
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
    resource_id, organization, workspace, bound_project_id=None
):
    """The trace's project id when its spans live in the org and workspace.

    Collector traces only reach ClickHouse, so the spans decide whether the
    trace exists, as in the trace drawer. With ``bound_project_id`` (a link's
    issuing project) only that project is considered: it must still be in the
    organization and workspace scope and hold a live copy of the trace.
    """
    trace_id = str(uuid.UUID(str(resource_id)))
    project_ids = _shared_trace_scope_project_ids(
        organization, workspace, bound_project_id
    )
    if not project_ids:
        return None
    rows = _shared_trace_identity_rows(project_ids, trace_id)
    live_projects = {
        str(row["project_id"]) for row in rows if not row.get("latest_is_deleted")
    }
    return live_projects.pop() if len(live_projects) == 1 else None


def _shared_trace_scope_project_ids(organization, workspace, bound_project_id=None):
    """Project ids of the organization in the workspace scope (or just the bound one)."""
    from tracer.models.project import Project

    projects = Project.no_workspace_objects.filter(organization=organization).filter(
        _workspace_scope_q(workspace, "workspace")
    )
    if bound_project_id is not None:
        projects = projects.filter(id=bound_project_id)
    return [str(project_id) for project_id in projects.values_list("id", flat=True)]


def _shared_trace_identity_rows(project_ids, trace_id):
    """The trace's span identity rows in ``project_ids`` (capped), live or deleted."""
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        TraceDetailReadBuilder,
    )

    query, params = TraceDetailReadBuilder(
        project_ids=project_ids, trace_id=trace_id
    ).build_identity_query()
    return V2AnalyticsQueryService().execute_ch_query(query, params).data or []


SESSION_PAGE_SIZE = 50
# Membership is ids only, but it is still a read: a session with more traces
# than this serves its first SESSION_MAX_TRACES by start time and says so.
SESSION_MAX_TRACES = 2000
# ClickHouse 25.3 turns skip indexes off under FINAL; trace_id and
# parent_span_id are stable across versions, so their bloom indexes are safe.
_FINAL_SKIP_INDEX_SETTINGS = {"use_skip_indexes_if_final": 1}


def _ch_rows(query, params, settings=None):
    from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService

    result = V2AnalyticsQueryService().execute_ch_query(
        query, params, settings=settings
    )
    return result.data or []


def _ch_session_fields(session_id, project_ids):
    """The live curated session, when it belongs to one of ``project_ids``."""
    from tracer.services.clickhouse.v2.trace_session_dict_reader import (
        resolve_session_fields,
    )

    return resolve_session_fields(
        [session_id], project_ids=project_ids, include_overlay=False
    ).get(session_id)


def _ch_session_aliases(session_id):
    """``(survivor, {raw id -> survivor})`` for the session's id-remap group."""
    from tracer.services.clickhouse.v2 import get_reader

    with get_reader() as reader:
        askers, aliases = reader.resolve_ids("trace_session_id_remap", [session_id])
    return next(iter(askers)), aliases


def _ch_session_members(project_id, session_id, *, limit, trace_id=None):
    """Member trace ids in root-span start order, sorted and limited in ClickHouse.

    Membership is the spans' (remap-resolved) session id, as in
    ``SpanReader.session_trace_ids``, but kept as a subquery so no id list is
    ever bound into a statement, whatever the session's size. A trace with no
    root span sorts last. A trace whose latest ``traces`` version is
    tombstoned is not a member. With ``trace_id`` it is a membership check of
    that one trace.
    """
    from tracer.services.clickhouse.v2.id_remap_sql import (
        literal_survivor_map_subquery,
        resolved_id_expr,
    )

    survivor, aliases = _ch_session_aliases(session_id)
    remap = literal_survivor_map_subquery(
        any_ids_param="remap_ids", survivor_ids_param="remap_survivors"
    )
    params = {
        "p": str(project_id),
        "sid": survivor,
        "aliases": tuple(aliases),
        "remap_ids": list(aliases),
        "remap_survivors": list(aliases.values()),
        "limit": int(limit),
    }
    only = ""
    if trace_id is not None:
        only = "AND spans.trace_id = %(tid)s "
        params["tid"] = str(trace_id)
    # The candidates are found without FINAL (a span whose session changed in
    # a later version is still one); the resolved predicate under FINAL decides.
    # No is_deleted predicate: the engine drops tombstones under FINAL, and the
    # skip-index setting must not see one.
    membership = (
        "SELECT DISTINCT spans.trace_id FROM spans FINAL "
        f"LEFT JOIN ({remap}) AS ts_remap "
        "ON spans.trace_session_id = ts_remap.any_id "
        "WHERE spans.project_id = %(p)s "
        f"{only}"
        "AND spans.trace_id IN (SELECT trace_id FROM spans "
        "WHERE project_id = %(p)s AND trace_session_id IN %(aliases)s) "
        f"AND {resolved_id_expr('spans.trace_session_id', 'ts_remap')} = %(sid)s"
    )
    # A trace whose latest traces version is a tombstone is not a member,
    # whatever its spans say: the list hides it, so the drawer must not serve
    # it. FINAL drops tombstones, so every version is read and the latest
    # one's is_deleted decides.
    tombstoned = (
        "SELECT toString(id) FROM traces "
        "WHERE project_id = %(p)s "
        "AND id IN (SELECT toUUIDOrNull(trace_id) "
        f"FROM ({membership})) "
        "GROUP BY id HAVING argMax(is_deleted, _version) = 1"
    )
    rows = _ch_rows(
        "SELECT toString(trace_id) AS tid, "
        "minIf(start_time, parent_span_id = '') AS st, "
        "countIf(parent_span_id = '') = 0 AS rootless "
        "FROM spans FINAL "
        f"WHERE project_id = %(p)s AND trace_id IN ({membership}) "
        f"AND trace_id NOT IN ({tombstoned}) "
        "GROUP BY trace_id "
        "ORDER BY rootless, st, tid "
        "LIMIT %(limit)s",
        params,
        settings=_FINAL_SKIP_INDEX_SETTINGS,
    )
    return [str(row["tid"]) for row in rows]


def _shared_session_row(resource_id, organization, workspace, bound_project_id=None):
    """The live session when its project is in the org and workspace scope.

    Live sessions exist in ClickHouse only, so the curated row decides, pinned
    to the project(s) in scope. A session that only has a legacy Postgres row
    is still found. With ``bound_project_id`` (a link's issuing project) the
    session must belong to exactly that project.
    """
    from types import SimpleNamespace

    from tracer.models.project import Project
    from tracer.models.trace_session import TraceSession

    session_id = uuid.UUID(str(resource_id))
    projects = Project.no_workspace_objects.filter(organization=organization).filter(
        _workspace_scope_q(workspace, "workspace")
    )
    if bound_project_id is not None:
        projects = projects.filter(id=bound_project_id)
    by_id = {str(project.id): project for project in projects}
    if not by_id:
        return None
    fields = _ch_session_fields(str(session_id), sorted(by_id))
    if fields:
        project = by_id.get(str(fields["project_id"]))
        if project is None:
            return None
        return SimpleNamespace(
            id=session_id,
            project_id=project.id,
            name=fields.get("external_session_id"),
            project=project,
        )
    return (
        TraceSession.no_workspace_objects.filter(
            id=session_id, project__in=projects, deleted=False
        )
        .select_related("project")
        .first()
    )


def _get_shared_session_project_id(
    resource_id, organization, workspace, bound_project_id=None
):
    """The session's project id when it is shareable in this scope, else None."""
    session = _shared_session_row(
        resource_id, organization, workspace, bound_project_id
    )
    return session.project_id if session else None


def _bound_shared_session(link):
    """The link's session in its issuing project only; unbound links fail closed."""
    if not link.trace_project_id:
        return None
    return _shared_session_row(
        link.resource_id,
        link.organization,
        link.workspace,
        bound_project_id=link.trace_project_id,
    )


def _shared_session_trace_ids(session, limit=SESSION_MAX_TRACES + 1):
    """Member trace ids in start order, at most ``limit``.

    Membership is the spans' session id, as everywhere else. A legacy session
    with no spans falls back to its Postgres traces.
    """
    project_id, session_id = str(session.project_id), str(session.id)
    ids = _ch_session_members(project_id, session_id, limit=limit)
    session.legacy = not ids
    if ids:
        return ids
    from tracer.models.trace import Trace

    return [
        str(pk)
        for pk in Trace.no_workspace_objects.filter(
            session_id=session.id, project_id=session.project_id, deleted=False
        )
        .order_by("created_at", "id")
        .values_list("id", flat=True)[:limit]
    ]


def _is_shared_session_member(session, trace_id):
    """Whether ``trace_id`` is a member trace, checked without the full list."""
    from tracer.models.trace import Trace

    project_id, session_id = str(session.project_id), str(session.id)
    if _ch_session_members(project_id, session_id, limit=1, trace_id=trace_id):
        return True
    if _ch_session_members(project_id, session_id, limit=1):
        return False  # a ClickHouse session: spans decide membership
    return Trace.no_workspace_objects.filter(
        id=trace_id,
        session_id=session.id,
        project_id=session.project_id,
        deleted=False,
    ).exists()


def _shared_session_page(session, trace_ids):
    """Name, start and content for one page of traces, ids and columns bounded."""
    if not trace_ids:
        return []
    if getattr(session, "legacy", False):
        from tracer.models.trace import Trace

        by_id = {
            str(t.id): t
            for t in Trace.no_workspace_objects.filter(
                id__in=trace_ids, project_id=session.project_id, deleted=False
            ).only("id", "name", "created_at", "input", "output")
        }
        return [
            {
                "trace_id": t,
                "name": by_id[t].name,
                "start_time": by_id[t].created_at.isoformat()
                if by_id[t].created_at
                else None,
                "input": by_id[t].input,
                "output": by_id[t].output,
            }
            for t in trace_ids
            if t in by_id
        ]
    project_id = str(session.project_id)
    rows = {
        str(row["id"]): row
        for row in _ch_rows(
            # No is_deleted predicate: the engine drops tombstones under
            # FINAL, and the skip-index setting must not see one.
            "SELECT toString(id) AS id, name, created_at, input, output "
            "FROM traces FINAL "
            "WHERE project_id = %(pid)s AND id IN %(ids)s "
            "LIMIT %(limit)s",
            {"pid": project_id, "ids": tuple(trace_ids), "limit": len(trace_ids)},
            settings=_FINAL_SKIP_INDEX_SETTINGS,
        )
    }
    missing = [t for t in trace_ids if t not in rows]
    if missing:
        # Only a trace with no traces row at all reads its root span; one
        # whose row is tombstoned (any version, so no FINAL) serves nothing.
        known = {
            str(row["id"])
            for row in _ch_rows(
                "SELECT DISTINCT toString(id) AS id FROM traces "
                "WHERE project_id = %(pid)s AND id IN %(ids)s",
                {"pid": project_id, "ids": tuple(missing)},
            )
        }
        missing = [t for t in missing if t not in known]
    roots = {}
    if missing:
        roots = {
            str(row["id"]): row
            for row in _ch_rows(
                "SELECT toString(trace_id) AS id, name, start_time AS created_at, "
                "input, output FROM spans FINAL "
                "WHERE project_id = %(pid)s AND trace_id IN %(ids)s "
                "AND parent_span_id = '' "
                "LIMIT 1 BY trace_id LIMIT %(limit)s",
                {"pid": project_id, "ids": tuple(missing), "limit": len(missing)},
                settings=_FINAL_SKIP_INDEX_SETTINGS,
            )
        }

    def _decoded(value):
        if isinstance(value, str) and value:
            try:
                return json.loads(value)
            except ValueError:
                return value
        return value or None

    traces = []
    for trace_id in trace_ids:
        row = rows.get(trace_id) or roots.get(trace_id) or {}
        created = row.get("created_at")
        traces.append(
            {
                "trace_id": trace_id,
                "name": row.get("name") or None,
                "start_time": created.isoformat() if created else None,
                "input": _decoded(row.get("input")),
                "output": _decoded(row.get("output")),
            }
        )
    return traces


def _resolve_shared_session(link):
    """A shared session: one page of its traces, under the privacy projection."""
    from tracer.utils.shared_trace_projection import project_shared_session_payload

    session = _bound_shared_session(link)
    if session is None:
        return None
    all_ids = _shared_session_trace_ids(session)
    truncated = len(all_ids) > SESSION_MAX_TRACES
    all_ids = all_ids[:SESSION_MAX_TRACES]
    offset = max(0, int(getattr(link, "session_offset", 0) or 0))
    page_ids = all_ids[offset : offset + SESSION_PAGE_SIZE]
    payload = {
        "session_id": str(session.id),
        "name": session.name,
        "project": {"id": str(session.project_id), "name": session.project.name},
        "traces": _shared_session_page(session, page_ids),
    }
    projected = project_shared_session_payload(payload, str(session.project_id))
    if isinstance(projected, dict):
        projected["traces_page"] = {
            "offset": offset,
            "limit": SESSION_PAGE_SIZE,
            "total": len(all_ids),
            "has_more": offset + len(page_ids) < len(all_ids),
            "truncated": truncated,
        }
    return projected


def _resolve_shared_session_trace(request, link, trace_id):
    """One trace of a shared session, through the shared trace read."""
    session = _bound_shared_session(link)
    if session is None:
        return None
    try:
        trace_id = str(uuid.UUID(str(trace_id)))
    except (TypeError, ValueError):
        return None
    if not _is_shared_session_member(session, trace_id):
        return None
    return _resolve_shared_trace(link, trace_id, str(session.project_id))


def _withhold_shared_trace_recordings(organization, spans_data, trace_row=None):
    """Serve a shared trace's spans without recordings where its run keeps none.

    As the trace detail serves them: where any span, or the metadata of the
    trace's Postgres trace row (``trace_row``, from ``_shared_trace_row``),
    is linked to a simulation call of the link's organization whose run
    keeps no recordings, every span of the trace is served without them
    (``withhold_trace_spans``), whoever opens the link, the linked calls'
    own recording URLs included, and with no URL at all, whether or not the
    links resolve. A span's link is read by the resolver every surface
    shares, its metadata included. Where the link's organization is unknown
    no link can be checked there, so every span is served without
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
    if trace_row is not None:
        # The Postgres trace row's own metadata may link the call too, as
        # the trace detail reads it: one more row with no attributes.
        span_attributes.append({})
        span_metadata.append(trace_row.get("metadata"))
    gate = PageRecordingGate(organization, span_attributes, span_metadata=span_metadata)
    if not gate.withholds_any:
        return None
    return withhold_trace_spans(spans_data, gate.call_urls(), every_url=True)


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
    return {
        "id": trace_id,
        "name": root.get("name"),
        "project_id": project_id,
        "input": root.get("input"),
        "output": root.get("output"),
        "metadata": root.get("metadata") or {},
        "tags": root.get("tags") or [],
        "created_at": str(start_time) if start_time else None,
    }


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
    return {
        "id": str(project.id),
        "name": project.name,
        "trace_type": project.trace_type,
        "model_type": project.model_type,
        "metadata": project.metadata,
        "config": project.config,
        "session_config": project.session_config,
        "tags": project.tags,
        "organization": str(project.organization_id),
        "workspace": str(project.workspace_id) if project.workspace_id else None,
        "created_at": str(project.created_at) if project.created_at else None,
        "updated_at": str(project.updated_at) if project.updated_at else None,
        "url_path": _shared_project_url_path(project),
    }


def _shared_project_url_path(project):
    if project.trace_type == "observe":
        return f"/dashboard/observe/{project.id}/llm-tracing"
    return f"/dashboard/prototype/{project.id}"
