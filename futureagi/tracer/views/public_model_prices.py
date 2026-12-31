"""Public, API-key custom model prices (``/tracer/public/v1/model-prices/``).

Reads need an ``observe:read`` (or full) key. Writes need a full key whose user
may write to the workspace, the same rule that gates every API-key write; they
go through ``model_hub.services.custom_model_prices.add_price``, the service the
app's ``custom_models/<id>/prices/`` route uses. As in the app,
organization-level models are read-only whenever the request resolves to a
workspace, including a key with no workspace bound that falls back to its
user's default workspace. History is append-only, so there is no price delete
(the app has none either). A new price applies to spans that start at or after
its ``effective_from``; stored span costs are never re-priced.
"""

import uuid

from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from model_hub.models.custom_models import effective_index
from model_hub.services.custom_model_prices import (
    PriceRefused,
    add_price,
)
from model_hub.utils.workspace_scope import request_workspace, request_workspace_filter
from model_hub.views.custom_model import (
    ORG_LEVEL_CUSTOM_MODEL_READ_ONLY_MESSAGE,
    _is_read_only_org_model,
)

try:
    from model_hub.services.custom_model_prices import (  # type: ignore[attr-defined]
        custom_models_for_request,
    )
except ImportError:
    from accounts.utils import get_request_organization
    from model_hub.models.custom_models import CustomAIModel
    from tfc.utils.base_viewset import reads_every_workspace_of

    def custom_models_for_request(request):
        """Fallback workspace-scoped queryset for custom models."""
        organization = get_request_organization(request)
        if organization is None:
            return CustomAIModel.no_workspace_objects.none()
        queryset = CustomAIModel.no_workspace_objects.filter(
            organization=organization,
        )
        if request_workspace(request) is None:
            if reads_every_workspace_of(request, organization):
                return queryset
            return queryset.filter(workspace__isnull=True)
        return queryset.filter(request_workspace_filter(request))


from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tracer.serializers.public_model_prices import (
    RATE_FIELDS,
    PublicModelPriceEntryResponseSerializer,
    PublicModelPriceListQuerySerializer,
    PublicModelPriceListResponseSerializer,
    PublicModelPriceResponseSerializer,
    PublicModelPriceWriteSerializer,
)
from tracer.views.public_query import PublicApiWriteScope, _PublicQueryView

NOT_FOUND = "Custom model"

_ERRORS = {
    401: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    429: ApiErrorResponseSerializer,
}


def _entry(price):
    row = {"id": str(price.id), "effective_from": price.effective_from}
    for public, stored in RATE_FIELDS:
        row[public] = getattr(price, stored)
    row["created_at"] = price.created_at
    return row


def _current(model, history, now):
    """The price in effect now: the latest ``effective_from`` <= now, else the
    earliest (``CustomAIModel.price_at``), computed on the prefetched history."""
    idx = effective_index([price.effective_from for price in history], now)
    return None if idx is None else history[idx]


def _record(model, now):
    history = list(model.price_history.all())
    current = _current(model, history, now)
    row = {
        "id": str(model.id),
        "model_name": model.user_model_id,
        "match_pattern": model.match_pattern,
        "match_priority": model.match_priority,
        "provider": model.provider,
        "created_at": model.created_at,
        "history": [_entry(price) for price in history],
    }
    if current is None:
        row["effective_from"] = model.created_at
        row["input_price_per_million"] = model.input_token_cost
        row["output_price_per_million"] = model.output_token_cost
        for public, _stored in RATE_FIELDS[2:]:
            row[public] = None
    else:
        row["effective_from"] = current.effective_from
        for public, stored in RATE_FIELDS:
            row[public] = getattr(current, stored)
    return row


def _models(request):
    return custom_models_for_request(request).prefetch_related("price_history")


class PublicModelPriceListView(_PublicQueryView):
    resource = "model_prices"

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAuthenticated(), PublicApiWriteScope()]
        return super().get_permissions()

    @validated_request(
        query_serializer=PublicModelPriceListQuerySerializer,
        responses={200: PublicModelPriceListResponseSerializer, **_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_model_prices_list",
        operation_summary="List the organization's custom model prices",
        operation_description=(
            "Each custom model with the price in effect now and its full "
            "effective-dated history. Prices are USD per 1M tokens, as stored."
        ),
    )
    def get(self, request):
        now = timezone.now()
        models = _models(request).order_by("created_at", "id")
        return Response({"data": [_record(model, now) for model in models]})

    @validated_request(
        request_serializer=PublicModelPriceWriteSerializer,
        responses={
            201: PublicModelPriceEntryResponseSerializer,
            400: ApiErrorResponseSerializer,
            **_ERRORS,
        },
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_model_prices_create",
        operation_summary="Add a price to a custom model's history",
        operation_description=(
            "Appends an effective-dated price (USD per 1M tokens) to an "
            "existing custom model, matched by exact name. History is "
            "append-only and stored span costs are never re-priced: the price "
            "applies to spans that start at or after `effective_from`."
        ),
    )
    def post(self, request):
        data = dict(request.validated_data)
        model = _models(request).filter(user_model_id=data["model_name"]).first()
        if model is None:
            return self._not_found(NOT_FOUND)
        # The rule of the app's own price route.
        if _is_read_only_org_model(model.workspace_id, request):
            return self._gm.forbidden_response(ORG_LEVEL_CUSTOM_MODEL_READ_ONLY_MESSAGE)
        values = {
            stored: data.get(public) for public, stored in RATE_FIELDS if public in data
        }
        values["effective_from"] = data.get("effective_from") or timezone.now()
        values["late_spans_only"] = data["late_spans_only"]
        try:
            price = add_price(model, values, created_by=request.user)
        except PriceRefused as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, str(exc), code="invalid_price"
            )
        return Response({"data": _entry(price)}, status=status.HTTP_201_CREATED)


class PublicModelPriceDetailView(_PublicQueryView):
    resource = "model_prices"

    @validated_request(
        query_serializer=PublicModelPriceListQuerySerializer,
        responses={200: PublicModelPriceResponseSerializer, **_ERRORS},
        reject_unknown_fields=True,
        operation_id="tracer_public_v1_model_prices_read",
        operation_summary="Get one custom model's price and history",
    )
    def get(self, request, model_id):
        try:
            model_id = uuid.UUID(str(model_id))
        except ValueError:
            return self._not_found(NOT_FOUND)
        model = _models(request).filter(id=model_id).first()
        if model is None:
            return self._not_found(NOT_FOUND)
        return Response({"data": _record(model, timezone.now())})
