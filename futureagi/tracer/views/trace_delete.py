"""Delete traces from the Observe UI: one from the trace drawer, or the rows
picked in the trace list.

``POST /tracer/project/<project_id>/traces/delete/`` runs the public API
delete's core (``tracer.services.trace_delete``) for a signed-in person: the
same soft delete and erased spans, the same span cap, the same audit
action with the person as actor. A project outside the caller's scope is not
found before the role or the body is checked; a Viewer is refused; the body
must confirm the number of distinct ids; more than 1,000 ids are refused
before anything is deleted.
"""

import uuid
from typing import Any

from django.http import Http404
from rest_framework import status
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.key_scopes import RequiresKeyScope
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.serializers.public_query import MAX_DELETE_IDS
from tracer.serializers.trace_delete import (
    TraceUiDeleteRequestSerializer,
    TraceUiDeleteResponseSerializer,
)
from tracer.services.trace_delete import (
    SOURCE_OBSERVE_UI,
    DeleteTooLarge,
    DeleteUnavailable,
    can_delete_traces,
    delete_traces,
)
from tracer.utils.workspace_scope import project_queryset_for_request
from tracer.views.public_query import PublicTraceDeleteThrottle

TRACE_DELETE_ROLE_MESSAGE = (
    "Viewers can't delete traces. A Member or Admin of this workspace, or an "
    "organization Owner or Admin, can."
)

ERROR_RESPONSES = dict.fromkeys(
    (400, 401, 403, 404, 413, 429, 503), ApiErrorResponseSerializer
)


def _canonical(value) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


class CanDeleteProjectTraces(BasePermission):
    """The project must be in the caller's scope (else 404, before the role
    or the body is looked at, so neither a 403 nor a 400 reveals a project
    outside it), and the caller must be allowed to delete its traces.

    Stricter than the public API delete on purpose: Viewer is read-only by
    role, so a Viewer of the project's workspace (or, for a project with no
    workspace, an organization Viewer) is refused here (``can_delete_traces``).
    """

    message = TRACE_DELETE_ROLE_MESSAGE

    def has_permission(self, request, view):
        project = (
            project_queryset_for_request(request)
            .filter(pk=view.kwargs.get("project_id"))
            .select_related("organization", "workspace")
            .first()
        )
        if project is None:
            raise Http404
        view.project = project
        return can_delete_traces(request.user, project)


class ProjectTraceDeleteView(APIView):
    project: Any
    # RequiresKeyScope() admits session callers and full keys only: a
    # read-only (observe:read) key is refused with 403.
    permission_classes = [
        IsAuthenticated,
        CanDeleteProjectTraces,
        RequiresKeyScope(),
    ]
    # The public delete's budget, per organization and per person.
    throttle_classes = [PublicTraceDeleteThrottle]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=TraceUiDeleteRequestSerializer,
        responses={
            200: TraceUiDeleteResponseSerializer,
            207: TraceUiDeleteResponseSerializer,
            **ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        operation_id="tracer_project_traces_delete",
        operation_summary="Delete up to 1,000 traces of a project",
        operation_description=(
            "Deletes the project's traces and erases their spans, including "
            "traces recorded only by the collector. `confirm_count` must equal "
            "the number of distinct ids. Ids that are not live traces of the "
            "project come back in `not_found`; nothing outside the project is "
            "deleted."
        ),
    )
    def post(self, request, project_id):
        project = self.project
        data = request.validated_data
        requested = list(dict.fromkeys(data["trace_ids"]))
        if len(requested) > MAX_DELETE_IDS:
            return self._gm.custom_error_response(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                f"Delete at most {MAX_DELETE_IDS:,} traces at a time.",
                code="payload_too_large",
            )
        if data["confirm_count"] != len(requested):
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                "The confirmed number of traces does not match the traces "
                "selected. Nothing was deleted.",
                code="confirm_count_mismatch",
            )
        canonical = {raw: _canonical(raw) for raw in requested}
        valid = list(dict.fromkeys(v for v in canonical.values() if v))
        try:
            deleted, failed = delete_traces(
                project, valid, actor=request.user, source=SOURCE_OBSERVE_UI
            )
        except DeleteTooLarge:
            return self._gm.custom_error_response(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                "These traces hold too many spans for one request. "
                "Delete fewer traces at a time.",
                code="payload_too_large",
            )
        except DeleteUnavailable:
            return self._unavailable()
        if failed and not deleted:
            return self._unavailable()
        done = set(deleted) | set(failed)
        body = {
            "deleted_count": len(deleted),
            "deleted": deleted,
            "not_found": [raw for raw, v in canonical.items() if v not in done],
        }
        if failed:
            # Some traces are gone and the spans of the rest could not be erased
            # from TrajectDB: say which, so a retry sends only the failed ids.
            body["failed"] = failed
            return Response(body, status=status.HTTP_207_MULTI_STATUS)
        return Response(body)

    def _unavailable(self):
        return self._gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Observe data is temporarily unavailable. Nothing was deleted. "
            "Please retry.",
            code="service_unavailable",
        )
