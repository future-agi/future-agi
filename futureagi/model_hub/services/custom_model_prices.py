"""Effective-dated prices of a custom model (USD per 1M tokens).

One write path for the app's ``custom_models/<id>/prices/`` route and the
public ``model-prices`` route. History is append-only: a new price applies to
spans that start at or after its ``effective_from``; stored span costs are
never re-priced.
"""

from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.utils import get_request_organization
from model_hub.models.custom_models import CustomAIModel, CustomAIModelPrice
from model_hub.utils.workspace_scope import request_workspace, request_workspace_filter
from tfc.utils.base_viewset import without_workspace

# Clock skew allowed between a client's "now" and the server's for a new price.
PRICE_BACKDATE_SKEW = timedelta(minutes=5)

DUPLICATE_MESSAGE = "A price with this effective_from already exists."
BACKDATED_MESSAGE = (
    "effective_from is in the past. Stored span costs do not "
    "change; send late_spans_only=true to price only spans that "
    "arrive late with a start time in that window."
)


def custom_models_for_request(request):
    """The custom models the caller's organization and workspace can see.

    A request with no resolved workspace may read workspace-owned custom models
    only for an organization Admin or Owner (``without_workspace``).
    """
    organization = get_request_organization(request)
    if organization is None:
        return CustomAIModel.no_workspace_objects.none()
    queryset = CustomAIModel.no_workspace_objects.filter(
        organization=organization,
    )
    if request_workspace(request) is None:
        return without_workspace(queryset, request)
    return queryset.filter(request_workspace_filter(request))


class PriceRefused(Exception):
    """The price was not recorded; ``str(exc)`` is the message for the caller."""


def add_price(ai_model, data, *, created_by):
    """Append one price to ``ai_model``'s history from validated ``data``.

    ``data`` carries ``effective_from``, ``input_token_cost``,
    ``output_token_cost``, optional cache/reasoning rates and
    ``late_spans_only``. Raises :class:`PriceRefused` for a duplicate or an
    unflagged backdated ``effective_from``.
    """
    if ai_model.price_history.filter(effective_from=data["effective_from"]).exists():
        raise PriceRefused(DUPLICATE_MESSAGE)
    if data["effective_from"] < timezone.now() - PRICE_BACKDATE_SKEW and not data.get(
        "late_spans_only"
    ):
        raise PriceRefused(BACKDATED_MESSAGE)
    try:
        with transaction.atomic():
            now = timezone.now()
            if (
                data["effective_from"] > now
                and not ai_model.price_history.filter(effective_from__lte=now).exists()
            ):
                CustomAIModelPrice.objects.create(
                    custom_model=ai_model,
                    effective_from=ai_model.created_at,
                    input_token_cost=ai_model.input_token_cost,
                    output_token_cost=ai_model.output_token_cost,
                    created_by=ai_model.user,
                )
            price = CustomAIModelPrice.objects.create(
                custom_model=ai_model,
                effective_from=data["effective_from"],
                input_token_cost=data["input_token_cost"],
                output_token_cost=data["output_token_cost"],
                created_by=created_by,
                **{
                    field: data.get(field)
                    for field in CustomAIModelPrice.DETAIL_RATE_FIELDS
                },
            )
            # Legacy readers of the model's columns see the price
            # effective now; update() leaves the history untouched.
            current = ai_model.price_at(timezone.now())
            CustomAIModel.no_workspace_objects.filter(id=ai_model.id).update(
                input_token_cost=current.input_token_cost,
                output_token_cost=current.output_token_cost,
            )
    except IntegrityError:
        raise PriceRefused(DUPLICATE_MESSAGE) from None
    return price
