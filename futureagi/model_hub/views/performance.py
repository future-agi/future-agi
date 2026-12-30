import csv

from django.http import HttpResponse
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.utils import get_request_organization
from model_hub.models import DatasetProperties
from model_hub.models.metric import Metric
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    PerformanceDetailsRequestSerializer,
    PerformanceDetailsResponseSerializer,
    PerformanceExportRequestSerializer,
    PerformanceOptionsResponseSerializer,
    PerformanceQueryRequestSerializer,
    PerformanceTagDistributionRequestSerializer,
)
from model_hub.serializers.dataset_properties import (
    DatasetPropertiesDetailsSerializer,
)
from model_hub.serializers.metric import MetricSerializerNameAndId
from model_hub.utils.workspace_scope import scoped_ai_model_queryset
from tfc.utils.api_contracts import validated_request
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods


# A model's performance was computed from its logged events, a store that is retired.
# The metrics, properties and tags are in Postgres and are still listed; the charts,
# rows and export check the request as before and answer that there are none.


def _get_scoped_model(request, model_id):
    return scoped_ai_model_queryset(request).filter(id=model_id).first()


def _model_has_metric(model, metric_id):
    return Metric.objects.filter(id=metric_id, model=model).exists()


PERFORMANCE_CHART_ROW_SCHEMA = openapi.Schema(
    type=openapi.TYPE_ARRAY,
    items=openapi.Schema(type=openapi.TYPE_STRING),
    description="Chart row, for example [timestamp, value].",
)
PERFORMANCE_CHART_SERIES_SCHEMA = openapi.Schema(
    type=openapi.TYPE_ARRAY,
    items=PERFORMANCE_CHART_ROW_SCHEMA,
)
PERFORMANCE_GRAPH_RESPONSE_SCHEMA = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    additional_properties=PERFORMANCE_CHART_SERIES_SCHEMA,
    description="Map of dataset or breakdown label to chart rows.",
)
PERFORMANCE_TAG_DISTRIBUTION_RESPONSE_SCHEMA = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    properties={
        "status": openapi.Schema(type=openapi.TYPE_BOOLEAN),
        "result": openapi.Schema(
            type=openapi.TYPE_OBJECT,
            properties={
                "good": PERFORMANCE_CHART_SERIES_SCHEMA,
                "bad": PERFORMANCE_CHART_SERIES_SCHEMA,
            },
            additional_properties=PERFORMANCE_CHART_SERIES_SCHEMA,
            description=(
                "Tag distribution chart data. `all` returns `good` and `bad`; "
                "single-tag views return the selected distribution series."
            ),
        ),
    },
    required=["status", "result"],
)


class PerformanceView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=PerformanceQueryRequestSerializer,
        responses={
            200: PERFORMANCE_GRAPH_RESPONSE_SCHEMA,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, id, *args, **kwargs):
        # The organization authentication resolved (always set outside
        # /accounts/), not the legacy User.organization FK.
        user_organization = getattr(request, "organization", None)
        if user_organization is None:
            return self._gm.forbidden_response("No organization for this request.")

        model = _get_scoped_model(request, id)
        if model is None:
            return self._gm.not_found(get_error_message("AI_MODEL_NOT_FOUND"))

        labels = [
            f"Dataset {index}"
            for index in range(1, len(request.validated_data["datasets"]) + 1)
        ]
        return Response(data={label: [] for label in labels}, status=status.HTTP_200_OK)


class PerformanceDetailsView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=PerformanceDetailsRequestSerializer,
        responses={
            200: PerformanceDetailsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, id, *args, **kwargs):
        # The organization authentication resolved (always set outside
        # /accounts/), not the legacy User.organization FK.
        organization = getattr(request, "organization", None)
        if organization is None:
            return self._gm.forbidden_response("No organization for this request.")

        model = _get_scoped_model(request, id)
        if model is None:
            return self._gm.not_found(get_error_message("AI_MODEL_NOT_FOUND"))

        query_data = request.validated_data
        if not _model_has_metric(model, query_data["dataset"]["metric_id"]):
            return self._gm.not_found("Metric not found")
        return Response(
            data={
                "result": [],
                "processing_count": 0,
                "count": 0,
                "is_next": False,
                "page": query_data["page"],
            },
            status=status.HTTP_200_OK,
        )


class PerformanceDetailsExport(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=PerformanceExportRequestSerializer,
        responses={
            200: openapi.Schema(
                type=openapi.TYPE_STRING,
                description="CSV export payload.",
            ),
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, id, *args, **kwargs):
        # The organization authentication resolved (always set outside
        # /accounts/), not the legacy User.organization FK.
        organization = getattr(request, "organization", None)
        if organization is None:
            return self._gm.forbidden_response("No organization for this request.")

        model = _get_scoped_model(request, id)
        if model is None:
            return self._gm.not_found(get_error_message("AI_MODEL_NOT_FOUND"))

        if not _model_has_metric(model, request.validated_data["dataset"]["metric_id"]):
            return self._gm.not_found("Metric not found")
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="data.csv"'
        csv.writer(response).writerow(
            ["Model Input", "Model Output", "Score", "Explanation", "Tags", "Date"]
        )
        return response


class GetPerformanceOptionsView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: PerformanceOptionsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, model_id, *args, **kwargs):
        user_organization = get_request_organization(self.request)
        search_query = request.query_params.get("search_query")
        metric_id = request.query_params.get("metric_id")

        model = _get_scoped_model(request, model_id)
        if model is None:
            return self._gm.not_found(get_error_message("AI_MODEL_NOT_FOUND"))

        metrics = Metric.objects.filter(
            model=model,
        )

        properties = DatasetProperties.objects.filter(
            organization=user_organization,
            model=model,
            deleted=False,
        )

        if search_query:
            metrics = metrics.filter(name__icontains=search_query)
            properties = properties.filter(name__icontains=search_query)

        properties = properties.distinct("name").order_by("name", "-id")

        for property in properties:
            # the below is becoming a list of lists, we need to flatten it
            values = DatasetProperties.objects.filter(
                name=property.name,
                organization=user_organization,
                model=model,
            ).values_list("values", flat=True)
            property.values = [item for sublist in values for item in sublist]

        tags = []

        if metric_id:
            metric = (
                Metric.objects.filter(id=metric_id, model=model).values("tags").first()
            )
            if metric and metric["tags"]:
                tags = metric["tags"]
                if search_query:
                    tags = [
                        tag
                        for tag in tags
                        if search_query.lower() in tag.split(":")[1].lower()
                    ]
            else:
                tags = []
        else:
            all_tags = Metric.objects.filter(model=model).values_list("tags", flat=True)
            tags = []
            for metric_tags in all_tags:
                tags.extend(metric_tags)
            tags = list(set(tags))  # Remove duplicates
            if search_query:
                tags = [
                    tag
                    for tag in tags
                    if search_query.lower() in tag.split(":")[1].lower()
                ]
        tags.sort()

        return self._gm.success_response(
            {
                "performance_metric": MetricSerializerNameAndId(
                    metrics, many=True
                ).data,
                "properties": DatasetPropertiesDetailsSerializer(
                    properties, many=True
                ).data,
                "meta_tags": [],
                "performance_tags": tags,
            }
        )


class GetPerformanceTagDistributionView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=PerformanceTagDistributionRequestSerializer,
        responses={
            200: PERFORMANCE_TAG_DISTRIBUTION_RESPONSE_SCHEMA,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, model_id, *args, **kwargs):
        model = _get_scoped_model(request, model_id)
        if model is None:
            return self._gm.not_found(get_error_message("AI_MODEL_NOT_FOUND"))

        if request.validated_data["graph_type"] == "all":
            return self._gm.success_response({"good": [], "bad": []})
        return self._gm.success_response([])
