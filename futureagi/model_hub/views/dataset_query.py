"""Tenant-scoped filtered and grouped dataset list query."""

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.db_routing import DATABASE_FOR_DATASET_LIST
from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.dataset_query import (
    DatasetQueryParamsSerializer,
    DatasetQueryResponseSerializer,
)
from model_hub.services.dataset_query import DatasetQueryError, query_datasets
from tfc.routers import uses_db
from tfc.utils.api_contracts import validated_request


def _first_error_sentence(errors):
    if isinstance(errors, str):
        return str(errors)
    if isinstance(errors, list) and errors:
        return _first_error_sentence(errors[0])
    if isinstance(errors, dict):
        for field, detail in errors.items():
            message = _first_error_sentence(detail)
            if message:
                return f"{field}: {message}" if field != "non_field_errors" else message
    return "Invalid dataset query."


def _query_validation_error(errors):
    return Response(
        {"status": False, "result": _first_error_sentence(errors)}, status=400
    )


class DatasetQueryView(APIView):
    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "head", "options"]

    @uses_db(DATABASE_FOR_DATASET_LIST, feature_key="feature:dataset_list")
    @validated_request(
        query_serializer=DatasetQueryParamsSerializer,
        responses={200: DatasetQueryResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        validation_error_response=_query_validation_error,
    )
    def get(self, request):
        try:
            result = query_datasets(request, request.validated_query_data)
        except DatasetQueryError as exc:
            return Response({"status": False, "result": str(exc)}, status=400)
        return Response({"status": True, "result": result})
