"""Public, API-key score configs (``/tracer/public/v1/score-configs/``).

A score config is an annotation label. Reads need an ``observe:read`` (or full)
key. A write needs a full key whose user may write to the workspace, the rule
that gates every API-key write; it creates the label through
``AnnotationsLabelsSerializer`` and ``model_hub.services.annotation_labels``,
the serializer and save path the app's ``annotations-labels/`` route uses, so
names, types, settings and ranges are checked by the app's own rules. The app
audits nothing on label creation and neither does this route. Labels are
organization-wide (a label may name one project), so the route is not under a
project. There is no update or delete. The list's continuation token is the
shared signed list cursor, bound to the caller, the key, the type filter and the
page size, and carrying the last row's ``(created_at, id)``.
"""

from datetime import UTC, datetime

from django.db.models import Q

try:
    from model_hub.services.annotation_labels import (
        LabelRefused,
        labels_for_request,
        save_new_label,
    )
except ImportError:
    from django.core.exceptions import ValidationError as _DjangoValidationError
    from rest_framework import serializers as _drf_serializers

    from accounts.utils import get_request_organization as _get_org
    from model_hub.models.develop_annotations import AnnotationsLabels
    from model_hub.utils.workspace_scope import request_workspace_filter

    class LabelRefused(Exception):  # type: ignore[no-redef]
        """The label was not created; ``str(exc)`` is the message for the caller."""

    def save_new_label(serializer, organization):
        try:
            return serializer.save(organization=organization)
        except _drf_serializers.ValidationError as exc:
            raise LabelRefused(
                f"Annotation label creation failed: {exc.detail}"
            ) from exc
        except _DjangoValidationError as exc:
            detail = exc.message_dict if hasattr(exc, "message_dict") else exc.messages
            raise LabelRefused(f"Annotation label creation failed: {detail}") from exc

    def labels_for_request(request):
        return AnnotationsLabels.no_workspace_objects.filter(
            organization=_get_org(request),
            deleted=False,
        ).filter(request_workspace_filter(request))


from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.utils import get_request_organization
from model_hub.serializers.develop_annotations import AnnotationsLabelsSerializer
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tracer.serializers.public_score_configs import (
    PublicScoreConfigDetailQuerySerializer,
    PublicScoreConfigListQuerySerializer,
    PublicScoreConfigListResponseSerializer,
    PublicScoreConfigResponseSerializer,
    PublicScoreConfigWriteSerializer,
)
from tracer.services.clickhouse.list_cursor import (
    ListCursorError,
    cursor_scope_for_request,
    decode_list_cursor,
    encode_list_cursor,
)
from tracer.services.public_query.scores import _keyset
from tracer.views.public_query import PublicApiWriteScope, _PublicQueryView

NOT_FOUND = "Score config"
CURSOR_RESOURCE = "public_score_configs"
# Labels have no time window; the signed cursor needs one, so it is all time.
CURSOR_WINDOW = (datetime(1970, 1, 1, tzinfo=UTC), datetime(9999, 1, 1, tzinfo=UTC))

_ERRORS = {
    400: ApiErrorResponseSerializer,
    401: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    429: ApiErrorResponseSerializer,
}


def _record(label):
    return {
        "id": str(label.id),
        "name": label.name,
        "type": label.type,
        "description": label.description,
        "settings": label.settings,
        "allow_notes": label.allow_notes,
        "project_id": str(label.project_id) if label.project_id else None,
        "created_at": label.created_at,
    }


def _cursor_scope(request):
    """The caller and key a cursor is bound to; labels are not under a project."""
    scope = cursor_scope_for_request(request, project_ids=[])
    api_key = getattr(request, "org_api_key", None)
    scope["api_key_id"] = str(api_key.pk) if api_key is not None else None
    return scope


class PublicScoreConfigListView(_PublicQueryView):
    resource = "score_configs"

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAuthenticated(), PublicApiWriteScope()]
        return super().get_permissions()

    @validated_request(
        query_serializer=PublicScoreConfigListQuerySerializer,
        responses={200: PublicScoreConfigListResponseSerializer, **_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_score_configs_list",
        operation_summary="List the organization's score configs",
        operation_description=(
            "The annotation labels the scores refer to, oldest first, with "
            "their settings as stored. Page with `limit` and `next_cursor`."
        ),
    )
    def get(self, request):
        data = request.validated_query_data
        limit = data["limit"]
        binding = {
            "resource": CURSOR_RESOURCE,
            "scope": _cursor_scope(request),
            "query": {"type": data.get("type")},
            "page_size": limit,
        }
        labels = labels_for_request(request)
        if data.get("type"):
            labels = labels.filter(type=data["type"])
        seen_rows = 0
        if data.get("cursor"):
            try:
                state = decode_list_cursor(data["cursor"], **binding)
                created_at, label_id = _keyset(tuple(state.order))
            except ListCursorError as exc:
                return self._error(exc)
            seen_rows = state.seen_rows
            labels = labels.filter(
                Q(created_at__gt=created_at) | Q(created_at=created_at, id__gt=label_id)
            )
        rows = list(labels.order_by("created_at", "id")[: limit + 1])
        has_more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = None
        if has_more:
            last = rows[-1]
            next_cursor = encode_list_cursor(
                **binding,
                window_start=CURSOR_WINDOW[0],
                window_end=CURSOR_WINDOW[1],
                order=(last.created_at, str(last.id)),
                seen_rows=seen_rows + len(rows),
            )
        return Response(
            {
                "data": [_record(label) for label in rows],
                "next_cursor": next_cursor,
                "has_more": has_more,
            }
        )

    @validated_request(
        request_serializer=PublicScoreConfigWriteSerializer,
        responses={201: PublicScoreConfigResponseSerializer, **_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_score_configs_create",
        operation_summary="Create a score config",
        operation_description=(
            "Creates an annotation label with the checks the app applies: "
            "a unique name for the type and project, and the type's settings "
            "(categories, min/max, stars, text limits)."
        ),
    )
    def post(self, request):
        data = dict(request.validated_data)
        project_id = data.get("project")
        if project_id is not None:
            if not self._visible_projects(request).filter(id=project_id).exists():
                return self._not_found("Project")
            data["project"] = str(project_id)
        serializer = AnnotationsLabelsSerializer(
            data=data, context={"request": request}
        )
        try:
            valid = serializer.is_valid()
        except NotFound:
            # A project the caller cannot see, in another organization or
            # workspace: the route's own not-found answer, as for a label.
            return self._not_found("Project")
        if not valid:
            project_errors = serializer.errors.get("project")
            if isinstance(project_errors, list) and any(
                getattr(err, "code", None) == "does_not_exist"
                for err in project_errors
            ):
                return self._not_found("Project")
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                f"Annotation label creation failed: {serializer.errors}",
                code="invalid_score_config",
            )
        try:
            label = save_new_label(serializer, get_request_organization(request))
        except LabelRefused as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, str(exc), code="invalid_score_config"
            )
        return Response({"data": _record(label)}, status=status.HTTP_201_CREATED)


class PublicScoreConfigDetailView(_PublicQueryView):
    resource = "score_configs"

    @validated_request(
        query_serializer=PublicScoreConfigDetailQuerySerializer,
        responses={200: PublicScoreConfigResponseSerializer, **_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_score_configs_read",
        operation_summary="Get one score config",
    )
    def get(self, request, label_id):
        label = labels_for_request(request).filter(id=label_id).first()
        if label is None:
            return self._not_found(NOT_FOUND)
        return Response({"data": _record(label)})
