"""Public, API-key route that adds a project's traces or spans to a dataset.

``POST /tracer/public/v1/projects/<project_id>/datasets/<dataset_id>/items/``
adds one row per trace (from its root span) or per span, once: an id already
added to the dataset comes back ``unchanged`` and adds no second row, and an
id that is not the project's comes back ``not_found``. It authenticates and
is write-scoped exactly like the public trace bulk delete, and it spends the
same rate budget (``PublicTraceDeleteThrottle``) on purpose: public writes
share one per-key and per-organization window.
"""

from __future__ import annotations

import functools

from django.db import transaction
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

import tracer.views.dataset as _dataset_views
from model_hub.models.develop_dataset import Dataset
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tracer.serializers.public_dataset_items import (
    MAX_ITEMS,
    PublicDatasetItemsRequestSerializer,
    PublicDatasetItemsResponseSerializer,
)
from tracer.services.dataset_export_scope import (
    workspace_scope_q as _workspace_scope_q,
)
from tracer.services.public_dataset_items import (
    PUBLIC_MESSAGES,
    DatasetUnavailable,
    TooManySpans,
    add_dataset_items,
)
from tracer.tasks.dataset import RowsRefusedBySchema
from tracer.views.public_query import (
    PublicApiWriteScope,
    PublicTraceDeleteThrottle,
    _PublicQueryView,
)

_BULK_VALIDATION_MESSAGES = getattr(_dataset_views, "_BULK_VALIDATION_MESSAGES", ())

_ERRORS = {
    400: ApiErrorResponseSerializer,
    401: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    413: ApiErrorResponseSerializer,
    429: ApiErrorResponseSerializer,
    500: ApiErrorResponseSerializer,
    503: ApiErrorResponseSerializer,
}


def _dataset(request, project, dataset_id):
    """The live dataset in the caller's scope and in the project's workspace."""
    dataset = Dataset.no_workspace_objects.filter(
        _workspace_scope_q(
            "workspace", getattr(request, "workspace", None), project.organization
        ),
        id=dataset_id,
        organization_id=project.organization_id,
        deleted=False,
    ).first()
    if dataset is None:
        return None
    if (
        dataset.workspace_id
        and project.workspace_id
        and dataset.workspace_id != project.workspace_id
    ):
        return None
    return dataset


def _too_many_ids(request) -> bool:
    data = request.data
    if not hasattr(data, "get"):
        return False
    return any(
        isinstance(data.get(key), list) and len(data[key]) > MAX_ITEMS
        for key in ("trace_ids", "span_ids")
    )


def _scope_before_validation(handler):
    """Resolve the project and the dataset before the body is validated.

    A project or dataset outside the caller's organization or workspace, or a
    missing one, answers 404 whatever the body says. More than ``MAX_ITEMS``
    ids then answer 413. Wraps the validated handler, so it keeps that
    handler's API documentation.
    """

    @functools.wraps(handler)
    def wrapper(self, request, project_id, dataset_id, *args, **kwargs):
        project = self._project(request, project_id)
        if project is None:
            return self._not_found()
        dataset = _dataset(request, project, dataset_id)
        if dataset is None:
            return self._not_found("Dataset")
        if _too_many_ids(request):
            return self._gm.custom_error_response(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                f"Send at most {MAX_ITEMS} ids per request.",
                code="payload_too_large",
            )
        request.public_project = project
        request.public_dataset = dataset
        return handler(self, request, project_id, dataset_id, *args, **kwargs)

    return wrapper


class PublicDatasetItemsView(_PublicQueryView):
    """Add a project's traces or spans to one of its workspace's datasets."""

    resource = "dataset_items"
    permission_classes = [IsAuthenticated, PublicApiWriteScope]
    # Shared with the trace deletes on purpose: one budget for public writes.
    throttle_classes = [PublicTraceDeleteThrottle]

    @classmethod
    def as_view(cls, **initkwargs):
        # Each chunk commits in its own transaction, so the dataset lock is
        # held for one chunk at a time even where ATOMIC_REQUESTS is on.
        return transaction.non_atomic_requests(super().as_view(**initkwargs))

    @_scope_before_validation
    @validated_request(
        request_serializer=PublicDatasetItemsRequestSerializer,
        responses={
            200: PublicDatasetItemsResponseSerializer,
            207: PublicDatasetItemsResponseSerializer,
            **_ERRORS,
        },
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_dataset_items_create",
        operation_summary="Add up to 1,000 traces or spans of a project to a dataset",
        operation_description=(
            "Adds one row per trace (from its root span) or per span to the "
            "dataset, synchronously. Send `trace_ids` or `span_ids`, not both. "
            "Idempotent: an id this route or a bounded import already added to "
            "this dataset comes back in `unchanged` and adds no second row, so "
            "a retry is safe. Ids that are not the project's come back in "
            "`not_found`. Spans are written in parts of up to 200, each "
            "committed on its own: if a later part cannot be written, the "
            "answer is a 207 whose `failed` lists the ids to send again (ids in "
            "`added` are done). A 503 means nothing was added; retry. A 400 "
            "with code `schema_mismatch` names a row that a dataset set to "
            "reject mismatching rows refuses; nothing was added. Rows "
            "added by the older background import or by hand carry no import "
            "receipt, so their traces or spans can be added again; a row a "
            "user deleted keeps its receipt, so adding it again reports "
            "`unchanged`. `mapping` names the span field each existing column "
            "takes; omitted, a column named after a span field (such as "
            "`input`) takes that field."
        ),
    )
    def post(self, request, project_id, dataset_id):
        project = request.public_project
        dataset = request.public_dataset
        data = request.validated_data
        kind = "trace" if "trace_ids" in data else "span"
        try:
            result = add_dataset_items(
                project=project,
                dataset=dataset,
                workspace=getattr(request, "workspace", None),
                kind=kind,
                ids=data["trace_ids"] if kind == "trace" else data["span_ids"],
                mapping=[dict(item) for item in data.get("mapping") or []],
                actor=request.user if request.user.is_authenticated else None,
                api_key=getattr(request, "org_api_key", None),
            )
        except DatasetUnavailable:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "The dataset is temporarily unavailable. Please retry.",
                code="service_unavailable",
            )
        except TooManySpans:
            return self._gm.custom_error_response(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                f"These traces hold more than {MAX_ITEMS} root spans. "
                "Send fewer traces per request.",
                code="payload_too_large",
            )
        except RowsRefusedBySchema as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, str(exc), code="schema_mismatch"
            )
        except ValueError as exc:
            message = exc.args[0] if len(exc.args) == 1 else None
            if isinstance(message, str) and (
                message in _BULK_VALIDATION_MESSAGES or message in PUBLIC_MESSAGES
            ):
                return self._gm.bad_request(message)
            return self._error(exc)
        except Exception as exc:  # noqa: BLE001 - mapped to sanitized envelopes
            return self._error(exc)
        if "failed" in result:
            # Some ids are in, the rest could not be written: say which, so a
            # retry sends only the failed ids.
            return Response(result, status=status.HTTP_207_MULTI_STATUS)
        return Response(result)
