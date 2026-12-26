"""Read-only impact preview; adoption and re-scoring remain separate actions."""

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.serializers.contracts import MODEL_HUB_ERROR_RESPONSES
from model_hub.serializers.eval_version_impact import (
    EvalVersionImpactQuerySerializer,
    EvalVersionImpactResponseSerializer,
)
from model_hub.services.eval_version_impact import version_impact
from model_hub.services.results_catalog import ResultsReadError
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope


class EvalVersionImpactView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        query_serializer=EvalVersionImpactQuerySerializer,
        responses={
            200: EvalVersionImpactResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
        strict_response_validation=True,
        operation_id="eval_template_version_preview",
        operation_description=(
            "Read-only impact against immutable stored scores, or sampled "
            "evaluation of up to 20 stored outputs when sample_size or "
            "run_sample is requested. Never mutates stored runs or pins."
        ),
    )
    @primary_required
    def get(self, request, template_id, version):
        try:
            result = version_impact(
                request,
                template_id,
                version,
                request.validated_query_data["run_id"],
                request.validated_query_data.get("metric_id"),
                sample_size=request.validated_query_data.get("sample_size"),
                run_sample=request.validated_query_data.get("run_sample", False),
            )
        except ResultsReadError as exc:
            return Response(
                build_error_envelope(str(exc), status_code=exc.status),
                status=exc.status,
            )
        return Response({"status": True, "result": result})
