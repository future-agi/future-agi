"""Comment threads with @mentions on observe spans, traces and sessions."""

import uuid
from typing import Any, cast
from urllib.parse import quote

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import Count
from rest_framework.permissions import IsAuthenticated
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.observe_comment import ObserveComment
from tracer.serializers.observe_comment import (
    ObserveCommentCountsQuerySerializer,
    ObserveCommentCountsResponseSerializer,
    ObserveCommentCreateSerializer,
    ObserveCommentDeleteResponseSerializer,
    ObserveCommentListQuerySerializer,
    ObserveCommentListResponseSerializer,
    ObserveCommentResponseSerializer,
    ObserveCommentSerializer,
)
from tracer.utils.workspace_scope import (
    get_request_organization,
    project_queryset_for_request,
)

logger = structlog.get_logger(__name__)

ERROR_RESPONSES = dict.fromkeys((400, 401, 403, 404), ApiErrorResponseSerializer)
PROJECT_NOT_FOUND = "Project not found."
COMMENT_NOT_FOUND = "Comment not found."
TARGET_NOT_FOUND = "Comment target not found in this project."
MENTION_NOT_ALLOWED = "Mentioned users must be members of this project's workspace."
# The list returns at most this many comments: the newest, oldest first.
OBSERVE_COMMENT_LIST_LIMIT = 200


class ObserveCommentCreateThrottle(UserRateThrottle):
    """Per-user cap on creating comments; each may mail up to 50 mentions.

    Reads (GET) on the same view are not throttled.
    """

    scope = "observe_comment_create"
    rate = "30/min"

    def allow_request(self, request, view):
        if request.method != "POST":
            return True
        return super().allow_request(request, view)


def _target_read_cap_ms() -> int:
    """The server cap of one target lookup: the interactive analytics wall."""
    return int(cast(Any, settings).INTERACTIVE_ANALYTICS_DEFAULT_WALL_MS)


def _scoped_project(request, project_id):
    """The project if it is the caller's (organization and workspace), else None."""
    return project_queryset_for_request(request).filter(pk=project_id).first()


def _trace_exists(project_id, trace_id):
    """Whether the project has a live span in ``trace_id``: one bounded point
    query that reads no payload column (a lean trace read still selects
    input/output, which runs ClickHouse out of memory on a large voice trace)."""
    from tracer.services.clickhouse.v2 import reader_with_server_cap
    from tracer.services.clickhouse.v2.span_reader import _FINAL_SKIP_INDEX_SETTINGS

    with reader_with_server_cap(_target_read_cap_ms()) as reader:
        # Without the setting, FINAL ignores the trace-id index and merges the
        # whole project. No is_deleted predicate: the engine already drops
        # deleted rows (see _FINAL_SKIP_INDEX_SETTINGS).
        rows = reader._client.query(
            "SELECT 1 FROM spans FINAL "
            "WHERE project_id = %(pid)s AND trace_id = %(tid)s LIMIT 1",
            parameters={"pid": project_id, "tid": trace_id},
            settings=_FINAL_SKIP_INDEX_SETTINGS,
        ).result_rows
    return bool(rows)


def _target_exists(project, target_type, target_id):
    """Whether ``target_id`` names a live span, trace or session of ``project``.

    Reads the same ClickHouse v2 sources the Observe drawers use, pinned to the
    project so an id that only exists in another project does not count. The
    span and trace reads carry a server cap (``_target_read_cap_ms``).
    """
    from tracer.services.clickhouse.v2 import reader_with_server_cap

    project_id = str(project.id)
    if target_type == "span":
        with reader_with_server_cap(_target_read_cap_ms()) as reader:
            return target_id in reader.scope_by_ids(
                [target_id], project_ids=[project_id]
            )
    try:
        uuid.UUID(target_id)
    except (ValueError, AttributeError):
        return False
    if target_type == "trace":
        return _trace_exists(project_id, target_id)
    from tracer.services.clickhouse.v2.trace_session_dict_reader import (
        session_exists,
    )

    return session_exists(project_id, target_id)


def _canonical_target_id(target_type, target_id):
    """A trace or session id in its canonical UUID spelling (lowercase,
    hyphenated); any other id, and a value that is not a UUID, as given."""
    if target_type not in ("trace", "session"):
        return target_id
    try:
        return str(uuid.UUID(str(target_id)))
    except ValueError:
        return target_id


def _scoped_comments(request):
    organization = get_request_organization(request)
    if organization is None:
        return ObserveComment.no_workspace_objects.none()
    return ObserveComment.no_workspace_objects.filter(
        organization=organization,
        project__in=project_queryset_for_request(request),
        deleted=False,
    )


def _mentionable_users(organization, workspace, user_ids):
    """The active users among ``user_ids`` with an active membership here
    who can also access ``workspace`` (the commented project's workspace)."""
    memberships = OrganizationMembership.no_workspace_objects.filter(
        organization=organization,
        is_active=True,
        deleted=False,
        user__is_active=True,
        user_id__in=user_ids,
    ).select_related("user")
    users = {m.user_id: m.user for m in memberships}
    if workspace is None:
        # A project with no workspace is only seen from the organization's
        # default workspace (workspace_scope.project_workspace_scope_q), so
        # its mentions need access to that one, not just the organization.
        workspace = (
            Workspace.no_workspace_objects.filter(
                organization=organization, is_default=True, is_active=True
            )
            .order_by("created_at")
            .first()
        )
        if workspace is None:
            return {}
    return {
        user_id: user
        for user_id, user in users.items()
        if user.can_access_workspace(workspace)
    }


def _target_url(project, target_type, target_id):
    base = settings.FRONTEND_BASE_URL or ""
    if target_type == "trace":
        path = f"/dashboard/observe/{project.id}/trace/{quote(str(target_id), safe='')}"
    else:
        path = f"/dashboard/observe/{project.id}"
    return f"{base}{path}"


def _notify_mentions(comment, project, mentioned_user_ids):
    # Same transport and template as annotation-queue discussion mentions.
    import model_hub.views.annotation_queues as _queue_views

    notify_comment_mentions = cast(Any, _queue_views).notify_comment_mentions
    notify_comment_mentions(
        actor=comment.author,
        mentioned_user_ids=mentioned_user_ids,
        comment_text=comment.body,
        context_name=project.name,
        item_label=f"{comment.target_type} {str(comment.target_id)[:16]}",
        item_url=_target_url(project, comment.target_type, comment.target_id),
        notification_key=f"observe-comment-{comment.id}",
    )


class CommentTargetNotFound(Exception):
    """The target is not a live span, trace or session of the project."""


class CommentMentionNotAllowed(Exception):
    """A mentioned user cannot access the project's workspace."""


def _audit_created(comment, mentioned_users, *, source, api_key):
    AuditLog.objects.create(
        organization_id=comment.organization_id,
        actor=comment.author,
        action=AuditAction.OBSERVE_COMMENT_CREATED,
        scope=AuditScope.WORKSPACE,
        target_id=comment.id,
        metadata={
            "source": source,
            "project_id": str(comment.project_id),
            "workspace_id": (
                str(comment.workspace_id) if comment.workspace_id else None
            ),
            "api_key_id": str(api_key.pk) if api_key is not None else None,
            "comment_id": str(comment.id),
            "target_type": comment.target_type,
            "target_id": str(comment.target_id),
            "mentioned_user_ids": [str(user.id) for user in mentioned_users],
        },
    )


def create_observe_comment(
    *,
    project,
    organization,
    author,
    target_type,
    target_id,
    body,
    mentioned_user_ids=(),
    audit_source=None,
    api_key=None,
):
    """Add a comment to a live target of ``project`` and mail its mentions.

    Shared by the Observe UI and the public API. Raises
    ``CommentTargetNotFound`` when ``target_id`` is not a live span, trace or
    session of the project, and ``CommentMentionNotAllowed`` when a mentioned
    user cannot access the project's workspace; nothing is written then. With
    ``audit_source``, one audit entry (ids only) is written in the same
    transaction as the comment. Trace and session ids are stored in their
    canonical UUID spelling.
    """
    target_id = _canonical_target_id(target_type, target_id)
    if not _target_exists(project, target_type, target_id):
        raise CommentTargetNotFound(TARGET_NOT_FOUND)

    mention_ids = list(dict.fromkeys(mentioned_user_ids or []))
    members = _mentionable_users(organization, project.workspace, mention_ids)
    if len(members) != len(mention_ids):
        raise CommentMentionNotAllowed(MENTION_NOT_ALLOWED)
    mentioned_users = [members[user_id] for user_id in mention_ids]

    with transaction.atomic():
        comment = ObserveComment(
            organization=organization,
            workspace_id=project.workspace_id,
            project=project,
            target_type=target_type,
            target_id=target_id,
            author=author,
            body=body,
        )
        comment.save()
        if mentioned_users:
            comment.mentioned_users.set(mentioned_users)
        if audit_source is not None:
            _audit_created(
                comment, mentioned_users, source=audit_source, api_key=api_key
            )
        _notify_mentions(comment, project, [u.id for u in mentioned_users])

    logger.info(
        "observe_comment_created",
        comment_id=str(comment.id),
        project_id=str(project.id),
        target_type=comment.target_type,
        mention_count=len(mentioned_users),
    )
    return (
        ObserveComment.no_workspace_objects.select_related("author")
        .prefetch_related("mentioned_users")
        .get(pk=comment.pk)
    )


class ObserveCommentListView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ObserveCommentCreateThrottle]

    @validated_request(
        query_serializer=ObserveCommentListQuerySerializer,
        responses={200: ObserveCommentListResponseSerializer, **ERROR_RESPONSES},
        operation_id="observe_comments_list",
    )
    def get(self, request):
        gm = GeneralMethods(request=request)
        query = request.validated_query_data
        project = _scoped_project(request, query["project_id"])
        if project is None:
            return gm.not_found(PROJECT_NOT_FOUND)
        newest = list(
            _scoped_comments(request)
            .filter(
                project=project,
                target_type=query["target_type"],
                target_id=query["target_id"],
            )
            .select_related("author")
            .prefetch_related("mentioned_users")
            .order_by("-created_at", "-id")[: OBSERVE_COMMENT_LIST_LIMIT + 1]
        )
        has_more = len(newest) > OBSERVE_COMMENT_LIST_LIMIT
        comments = list(reversed(newest[:OBSERVE_COMMENT_LIST_LIMIT]))
        data = ObserveCommentSerializer(
            comments, many=True, context={"request": request}
        ).data
        return gm.success_response(
            {"comments": data, "count": len(data), "has_more": has_more}
        )

    @validated_request(
        request_serializer=ObserveCommentCreateSerializer,
        responses={201: ObserveCommentResponseSerializer, **ERROR_RESPONSES},
        operation_id="observe_comments_create",
    )
    def post(self, request):
        gm = GeneralMethods(request=request)
        data = request.validated_data
        project = _scoped_project(request, data["project_id"])
        if project is None:
            return gm.not_found(PROJECT_NOT_FOUND)
        try:
            comment = create_observe_comment(
                project=project,
                organization=get_request_organization(request),
                author=request.user,
                target_type=data["target_type"],
                target_id=data["target_id"],
                body=data["body"],
                mentioned_user_ids=data.get("mentioned_user_ids"),
            )
        except CommentTargetNotFound:
            return gm.not_found(TARGET_NOT_FOUND)
        except CommentMentionNotAllowed:
            return gm.bad_request(MENTION_NOT_ALLOWED)
        return gm.success_response(
            ObserveCommentSerializer(comment, context={"request": request}).data,
            status=201,
        )


class ObserveCommentDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={200: ObserveCommentDeleteResponseSerializer, **ERROR_RESPONSES},
        operation_id="observe_comments_delete",
    )
    def delete(self, request, comment_id):
        gm = GeneralMethods(request=request)
        with transaction.atomic():
            comment = (
                _scoped_comments(request)
                .select_for_update(of=("self",))
                .filter(pk=comment_id)
                .first()
            )
            if comment is None:
                return gm.not_found(COMMENT_NOT_FOUND)
            if comment.author_id != request.user.id:
                return gm.forbidden_response("Only the author can delete this comment.")
            comment.delete()
        logger.info("observe_comment_deleted", comment_id=str(comment_id))
        return gm.success_response({"id": str(comment_id), "deleted": True})


class ObserveCommentCountsView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=ObserveCommentCountsQuerySerializer,
        responses={200: ObserveCommentCountsResponseSerializer, **ERROR_RESPONSES},
        operation_id="observe_comments_counts",
    )
    def get(self, request):
        gm = GeneralMethods(request=request)
        query = request.validated_query_data
        project = _scoped_project(request, query["project_id"])
        if project is None:
            return gm.not_found(PROJECT_NOT_FOUND)
        target_ids = query["target_ids"]
        counts = dict.fromkeys(target_ids, 0)
        rows = (
            _scoped_comments(request)
            .filter(
                project=project,
                target_type=query["target_type"],
                target_id__in=target_ids,
            )
            .values("target_id")
            .annotate(n=Count("id"))
            .order_by()
        )
        for row in rows:
            counts[row["target_id"]] = row["n"]
        return gm.success_response({"counts": counts})
