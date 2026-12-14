"""Authenticated preview, create and scoped re-run of expression columns."""

from django.http import Http404
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

try:
    from accounts.authentication import workspace_read_only_when
except ImportError:
    from model_hub._compat.ext_symbols import workspace_read_only_when
from model_hub.serializers.expression_columns import (
    ExpressionColumnErrorSerializer,
    ExpressionColumnRequestSerializer,
    ExpressionColumnResponseSerializer,
)
from model_hub.services.expression_columns import materialize
from model_hub.services.expression_language import ExpressionError
from tfc.utils.api_contracts import validated_request


def failure(message, status=400):
    return Response({"status": False, "result": message}, status=status)


def is_expression_preview(request):
    # Use the handler's strict schema, never the truthiness of raw dry_run input.
    serializer = ExpressionColumnRequestSerializer(data=request.data)
    return serializer.is_valid() and serializer.validated_data["dry_run"] is True


class ExpressionColumnView(APIView):
    permission_classes = [IsAuthenticated]

    @workspace_read_only_when(is_expression_preview)
    @validated_request(
        request_serializer=ExpressionColumnRequestSerializer,
        reject_unknown_fields=True,
        validation_error_response=lambda _: failure(
            "Invalid expression column request."
        ),
        responses={
            200: ExpressionColumnResponseSerializer,
            400: ExpressionColumnErrorSerializer,
            403: ExpressionColumnErrorSerializer,
            404: ExpressionColumnErrorSerializer,
        },
    )
    def post(self, request, dataset_id):
        try:
            result = materialize(request, dataset_id, request.validated_data)
        except ExpressionError as exc:
            return failure(str(exc))
        except PermissionDenied as exc:
            return failure(str(exc.detail), 403)
        except Http404 as exc:
            message = "Expression column not found"
            return failure(message if str(exc) == message else "Dataset not found", 404)
        return Response({"status": True, "result": result})
