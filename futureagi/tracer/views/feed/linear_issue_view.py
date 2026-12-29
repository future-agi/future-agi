"""
Linear integration endpoints for Error Feed.

POST /tracer/feed/issues/{cluster_id}/create-linear-issue/
GET  /tracer/feed/integrations/linear/teams/
"""

import uuid as _uuid
from typing import Any

import structlog
from django.conf import settings
from django.core.cache import cache
from django.db.models import F, Q
from django.utils import timezone
from django_redis.exceptions import ConnectionInterrupted
from redis.exceptions import RedisError
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.permissions import RefusesSupportSession
from integrations.models.integration_connection import IntegrationPlatform
from integrations.services.credentials import CredentialManager
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.trace_error_analysis import TraceErrorGroup
from tracer.queries.feed import eval_issue_rows_q, priority_to_severity, trace_judge
from tracer.services.feed_recording_gate import (
    RecordingLookupUnavailable,
    TraceEvidenceUnavailable,
    strict_text,
    traces_require_strict,
)
from tracer.services.grouping.human_edits import (
    GroupingHumanEditUnavailable,
    edit_grouping_issue,
    is_grouping_issue,
)
from tracer.services.simulation_recordings import (
    request_organization,
    request_recording_memo,
)
from tracer.views.feed._permissions import (
    ErrorFeedLicenseRequired,
    resolve_requested_project_ids,
)

logger = structlog.get_logger(__name__)

_LINEAR_LINK_CLAIM_TTL_SECONDS = 45
_LINK_CLAIM_CACHE_ERRORS = (ConnectionInterrupted, RedisError, OSError)

ERROR_RESPONSES = {
    400: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    500: ApiErrorResponseSerializer,
}


class CreateLinearIssueSerializer(serializers.Serializer):
    team_id = serializers.CharField()
    trace_id = serializers.UUIDField(required=False, allow_null=True)
    title = serializers.CharField(required=False, allow_blank=True)
    description = serializers.CharField(required=False, allow_blank=True)
    priority = serializers.IntegerField(required=False, default=0)


class CreateLinearIssueResultSerializer(serializers.Serializer):
    already_linked = serializers.BooleanField(required=False)
    issue_id = serializers.CharField(required=False, allow_null=True)
    issue_url = serializers.CharField(required=False, allow_null=True)
    issue_title = serializers.CharField(required=False, allow_null=True)


class CreateLinearIssueResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = CreateLinearIssueResultSerializer()


class LinearTeamSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    key = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class LinearTeamsResultSerializer(serializers.Serializer):
    connected = serializers.BooleanField()
    teams = LinearTeamSerializer(many=True)


class LinearTeamsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = LinearTeamsResultSerializer()


def _cluster_url(cluster_id: str) -> str:
    """Absolute URL to the cluster's detail page in the Future AGI app."""
    app_url = getattr(settings, "APP_BASE_URL", "")
    if not app_url:
        return ""
    return f"{app_url}/dashboard/error-feed/{cluster_id}"


def _build_issue_description(
    cluster: TraceErrorGroup,
    trace_id: str | _uuid.UUID | None,
    *,
    organization: Any = None,
    memo: dict[Any, Any] | None = None,
) -> str:
    """Build the Linear issue description.

    The cluster-level RCA (synthesis + fix + confidence + evidence), when one
    has run, is included in full — the assignee should be able to act from
    the ticket without opening the app. Per-trace deep analysis (when a trace
    is supplied) follows. No noisy stats; those live on the cluster page.

    Cluster RCA text (synthesis/fix) follows the Error Feed RCA rule and is
    always served without URLs. Sampled-trace evaluator reasoning follows the
    trace recording rules: wherever the trace is withheld, missing from the
    store, or ``organization`` is ``None``, it is served strict with no URLs.
    Raises ``TraceEvidenceUnavailable`` or ``RecordingLookupUnavailable`` if a
    required recording verdict cannot be reached.
    """
    parts: list[str] = []

    cluster_url = _cluster_url(cluster.cluster_id)
    if cluster_url:
        parts.append(
            f"**[View in Future AGI]({cluster_url})** — `{cluster.cluster_id}`"
        )
    else:
        parts.append(f"**Cluster**: `{cluster.cluster_id}`")

    context_bits = [f"Severity: **{priority_to_severity(cluster.priority)}**"]
    if cluster.unique_traces:
        context_bits.append(f"{cluster.unique_traces} traces")
    if cluster.issue_group:
        context_bits.append(f"`{cluster.issue_group}`")
    parts.append(" · ".join(context_bits))

    if cluster.rca_synthesis:
        # Runs persisted before the alias fix stored LLM-facing labels
        # (T01, ...) — meaningless outside the run, so only ship real UUIDs.
        evidence_ids = []
        for t in cluster.rca_evidence_trace_ids or []:
            try:
                _uuid.UUID(str(t))
                evidence_ids.append(str(t))
            except ValueError:
                continue

        synthesis = (strict_text(cluster.rca_synthesis) or "").strip()
        fix = (strict_text(cluster.rca_fix) or "").strip() if cluster.rca_fix else None
        if synthesis or fix:
            if synthesis:
                parts.append("## Root cause analysis")
                parts.append(synthesis)
            if fix:
                parts.append("## Recommended fix")
                parts.append(fix)
            meta_bits: list[str] = []
            if cluster.rca_confidence:
                meta_bits.append(f"Confidence: **{cluster.rca_confidence}**")
            if evidence_ids:
                ids = ", ".join(f"`{t}`" for t in evidence_ids[:5])
                meta_bits.append(f"Evidence traces: {ids}")
            if meta_bits:
                parts.append(" · ".join(meta_bits))

    if trace_id is None:
        return "\n\n".join(parts)

    # Eval clusters have no deep analysis; the evaluator's reasoning for the
    # sampled trace is the per-trace context worth shipping instead. Only the
    # issue's own project's eval rows are read: the same trace id can carry
    # eval rows from another organization. An eval issue quotes its own eval.
    try:
        judge_reason, judge_score = trace_judge(
            str(trace_id), cluster.project_id, rows_q=eval_issue_rows_q(cluster)
        )
    except Exception:
        logger.warning("trace_judge_failed", exc_info=True)
        judge_reason, judge_score = None, None
    if judge_reason:
        judge_strict = traces_require_strict(
            organization, [(cluster.project_id, str(trace_id))], memo=memo
        )
        if judge_strict:
            judge_reason = (strict_text(judge_reason) or "").strip()
    if judge_reason:
        score_sfx = f" ({judge_score:.2f}/1.00)" if judge_score is not None else ""
        parts.append(f"## Evaluator reasoning — sampled trace{score_sfx}")
        parts.append(judge_reason)

    return "\n\n".join(parts)


def _linear_request_organization(request):
    """Return the organization this request may use Linear in, or None.

    Only the organization and workspace that authentication resolved for
    this request (after confirming an active membership) are used. The
    user's stored organization is never consulted: it can still name an
    organization the user has switched away from or no longer belongs to.
    Returns None when no organization was resolved or when the resolved
    workspace is outside it. A request with no resolved workspace may use
    the organization only when the user is an Admin or Owner of it.
    """
    organization = getattr(request, "organization", None)
    if organization is None:
        return None
    workspace = getattr(request, "workspace", None)
    if workspace is not None:
        if str(workspace.organization_id) != str(organization.id):
            return None
        return organization
    has_global_access = getattr(request.user, "has_global_workspace_access", None)
    if has_global_access is None or not has_global_access(organization):
        return None
    return organization


def _linear_connection_in_scope(organization, workspace):
    """Return the newest usable Linear connection in this scope, or None.

    ``workspace`` None spans the organization; callers pass None only for a
    request whose user is an Admin or Owner of the organization.
    """
    from integrations.models.integration_connection import (
        ConnectionStatus,
        IntegrationConnection,
    )

    scope = Q(organization=organization)
    if workspace is not None:
        if getattr(workspace, "is_default", False):
            # Same rule as the default model manager: the default workspace
            # also sees rows saved under its organization's default workspace.
            scope &= Q(workspace=workspace) | Q(
                workspace__is_default=True,
                workspace__organization_id=organization.id,
            )
        else:
            scope &= Q(workspace=workspace)

    qs = IntegrationConnection.objects.filter(
        scope,
        platform=IntegrationPlatform.LINEAR,
        deleted=False,
    ).exclude(status=ConnectionStatus.ERROR)
    if workspace is None:
        return qs.order_by(
            F("workspace__is_default").desc(nulls_last=True), "-created_at"
        ).first()
    return qs.order_by("-created_at").first()


def _linear_connection_for_request(request):
    """Return the request scope's usable Linear connection, or None."""
    organization = _linear_request_organization(request)
    if organization is None:
        return None
    return _linear_connection_in_scope(
        organization, getattr(request, "workspace", None)
    )


def _linear_connection_for_cluster(request, cluster):
    """Return the Linear connection of the cluster's own workspace, or None.

    An issue goes only to the Linear account connected in the workspace that
    owns the cluster's project, whichever workspace the request resolved.
    Returns None when the request may not use the organization, when the
    project is outside it, or when the project has no workspace.
    """
    organization = _linear_request_organization(request)
    if organization is None:
        return None
    project = cluster.project
    workspace = project.workspace
    if (
        workspace is None
        or str(project.organization_id) != str(organization.id)
        or str(workspace.organization_id) != str(organization.id)
    ):
        return None
    return _linear_connection_in_scope(organization, workspace)


def _link_claim_key(cluster_pk) -> str:
    return f"linear-link:{cluster_pk}"


def _already_linked_response(gm: GeneralMethods, cluster: TraceErrorGroup):
    return gm.success_response(
        {
            "already_linked": True,
            "issue_url": cluster.external_issue_url,
            "issue_id": cluster.external_issue_id,
        }
    )


def _refresh_already_linked_response(gm: GeneralMethods, cluster: TraceErrorGroup):
    cluster.refresh_from_db(fields=["external_issue_url", "external_issue_id"])
    if cluster.external_issue_url:
        return _already_linked_response(gm, cluster)
    return None


def _release_link_claim(claim_key: str, claim_token: str, cluster_id: str) -> None:
    try:
        if cache.get(claim_key) == claim_token:
            cache.delete(claim_key)
    except _LINK_CLAIM_CACHE_ERRORS as exc:
        logger.warning(
            "linear_issue_claim_release_failed",
            cluster_id=cluster_id,
            error_type=type(exc).__name__,
        )


class CreateLinearIssueView(ErrorFeedLicenseRequired, APIView):
    """POST /tracer/feed/issues/{cluster_id}/create-linear-issue/"""

    # A support session signs in as the user but may not act in the
    # organization's connected Linear account.
    permission_classes = [IsAuthenticated, RefusesSupportSession]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=CreateLinearIssueSerializer,
        responses={200: CreateLinearIssueResponseSerializer, **ERROR_RESPONSES},
    )
    def post(self, request, cluster_id: str):
        project_ids = resolve_requested_project_ids(request, None)
        if project_ids is None:
            return self._gm.forbidden_response("Access denied")

        # Find the cluster
        cluster = TraceErrorGroup.objects.filter(
            cluster_id=cluster_id,
            project_id__in=project_ids,
            target_type="error_feed",
        ).first()
        if cluster is None:
            return self._gm.not_found(f"Cluster {cluster_id} not found")

        # Already linked?
        if cluster.external_issue_url:
            return _already_linked_response(self._gm, cluster)

        # Find the active Linear connection of the cluster's own workspace
        connection = _linear_connection_for_cluster(request, cluster)
        if connection is None:
            return self._gm.bad_request(
                "No active Linear integration found. "
                "Connect Linear in Settings > Integrations first."
            )

        credentials = CredentialManager.decrypt(connection.encrypted_credentials)

        # Build default title/description from cluster if not provided
        title = request.validated_data.get("title") or ""
        if not title:
            title = f"[{cluster.cluster_id}] {cluster.title or cluster.error_type}"

        description = request.validated_data.get("description") or ""
        if not description:
            try:
                description = _build_issue_description(
                    cluster,
                    request.validated_data.get("trace_id"),
                    organization=request_organization(request),
                    memo=request_recording_memo(request),
                )
            except (RecordingLookupUnavailable, TraceEvidenceUnavailable) as exc:
                logger.warning(
                    "linear_issue_recordings_unavailable",
                    cluster_id=cluster_id,
                    error_type=type(exc.__cause__ or exc).__name__,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Issue description is temporarily unavailable. Please retry.",
                    code="service_unavailable",
                )

        claim_key = _link_claim_key(cluster.pk)
        claim_token = _uuid.uuid4().hex
        try:
            claimed = cache.add(
                claim_key,
                claim_token,
                timeout=_LINEAR_LINK_CLAIM_TTL_SECONDS,
            )
        except _LINK_CLAIM_CACHE_ERRORS as exc:
            logger.warning(
                "linear_issue_claim_unavailable",
                cluster_id=cluster_id,
                error_type=type(exc).__name__,
            )
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Linear issue creation is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        if not claimed:
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT,
                "A Linear issue is already being created for this issue.",
                code="conflict",
            )

        try:
            already_linked = _refresh_already_linked_response(self._gm, cluster)
            if already_linked is not None:
                return already_linked

            f6_owned = is_grouping_issue(cluster.pk)
            if f6_owned:
                # Protect the issue before the remote request. No database lock is
                # held across Linear I/O; a failed request can be retried without
                # allowing an automatic merge/split to retire this user-owned issue.
                try:
                    edit_grouping_issue(
                        cluster.pk,
                        _require_unlinked_issue,
                        protect_on_intent=True,
                    )
                except GroupingHumanEditUnavailable:
                    already_linked = _refresh_already_linked_response(self._gm, cluster)
                    if already_linked is not None:
                        return already_linked
                    return self._gm.not_found(f"Cluster {cluster_id} not found")

            try:
                from integrations.services.linear_service import LinearService

                service = LinearService()
                issue = service.create_issue(
                    credentials=credentials,
                    team_id=request.validated_data["team_id"],
                    title=title[:200],
                    description=description,
                    priority=request.validated_data.get("priority", 0),
                )
            except Exception:
                logger.exception("linear_create_issue_failed", cluster_id=cluster_id)
                return self._gm.bad_request("Failed to create Linear issue")

            # Store the link through the same F6 scope/issue fence as Feed PATCH.
            if f6_owned:
                try:
                    edit_grouping_issue(
                        cluster.pk,
                        lambda current: _set_linear_issue_link(current, issue),
                    )
                except GroupingHumanEditUnavailable:
                    already_linked = _refresh_already_linked_response(self._gm, cluster)
                    logger.error(
                        "linear_issue_link_conflict",
                        cluster_id=cluster_id,
                        orphan_issue_id=issue["identifier"],
                        orphan_issue_url=issue["url"],
                    )
                    if already_linked is not None:
                        return already_linked
                    return self._gm.bad_request("Failed to link Linear issue")
            else:
                updated = TraceErrorGroup.objects.filter(
                    Q(external_issue_url__isnull=True) | Q(external_issue_url=""),
                    pk=cluster.pk,
                ).update(
                    external_issue_url=issue["url"],
                    external_issue_id=issue["identifier"],
                    updated_at=timezone.now(),
                )
                if updated == 0:
                    already_linked = _refresh_already_linked_response(self._gm, cluster)
                    logger.error(
                        "linear_issue_link_conflict",
                        cluster_id=cluster_id,
                        orphan_issue_id=issue["identifier"],
                        orphan_issue_url=issue["url"],
                    )
                    if already_linked is not None:
                        return already_linked
                    return self._gm.bad_request("Failed to link Linear issue")

            logger.info(
                "linear_issue_created",
                cluster_id=cluster_id,
                issue_id=issue["identifier"],
                issue_url=issue["url"],
            )

            return self._gm.success_response(
                {
                    "issue_id": issue["identifier"],
                    "issue_url": issue["url"],
                    "issue_title": issue["title"],
                }
            )
        finally:
            _release_link_claim(claim_key, claim_token, cluster_id)


def _require_unlinked_issue(cluster: TraceErrorGroup) -> list[str]:
    if cluster.external_issue_url:
        raise GroupingHumanEditUnavailable("issue was linked concurrently")
    return []


def _set_linear_issue_link(cluster: TraceErrorGroup, issue: dict) -> list[str]:
    if cluster.external_issue_url and cluster.external_issue_url != issue["url"]:
        raise GroupingHumanEditUnavailable("issue was linked concurrently")
    if (
        cluster.external_issue_url == issue["url"]
        and cluster.external_issue_id == issue["identifier"]
    ):
        return []
    cluster.external_issue_url = issue["url"]
    cluster.external_issue_id = issue["identifier"]
    return ["external_issue_url", "external_issue_id"]


class LinearTeamsView(ErrorFeedLicenseRequired, APIView):
    """GET /tracer/feed/integrations/linear/teams/

    Returns the list of Linear teams for the team picker dropdown.
    Requires an active Linear integration for the user's org.
    """

    # The integration is the one connected for the request's organization and
    # workspace (``_linear_connection_for_request``), never the profile org's.
    # A support session may not read it.
    permission_classes = [IsAuthenticated, RefusesSupportSession]
    _gm = GeneralMethods()

    @validated_request(
        responses={200: LinearTeamsResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        cluster_id = (request.query_params.get("cluster_id") or "").strip()
        if cluster_id:
            project_ids = resolve_requested_project_ids(request, None)
            if project_ids is None:
                return self._gm.forbidden_response("Access denied")
            cluster = (
                TraceErrorGroup.objects.filter(
                    cluster_id=cluster_id,
                    project_id__in=project_ids,
                    target_type="error_feed",
                )
                .select_related("project__workspace")
                .first()
            )
            connection = (
                _linear_connection_for_cluster(request, cluster)
                if cluster is not None
                else None
            )
        else:
            connection = _linear_connection_for_request(request)
        if connection is None:
            return self._gm.success_response(
                {
                    "connected": False,
                    "teams": [],
                }
            )

        credentials = CredentialManager.decrypt(connection.encrypted_credentials)

        try:
            from integrations.services.linear_service import LinearService

            service = LinearService()
            teams = service.get_teams(credentials)
        except Exception:
            logger.exception("linear_get_teams_failed")
            return self._gm.bad_request("Failed to fetch Linear teams")

        return self._gm.success_response(
            {
                "connected": True,
                "teams": teams,
            }
        )
