from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import viewer_denied
from agentcc.permissions import RefusesSupportWritesMixin
from simulate.serializers.harness_quality_review import (
    HarnessScenarioQualityReviewBulkResultSerializer,
    HarnessScenarioQualityReviewBulkSerializer,
    HarnessScenarioQualityReviewResultSerializer,
    HarnessScenarioQualityReviewWriteSerializer,
)
from simulate.services import harness_quality_review as quality_review_services
from simulate.services.hosted_harness import HostedHarnessError
from simulate.views.scoping import scoped_harness_environment
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope


class _HarnessQualityReviewBaseView(RefusesSupportWritesMixin, APIView):
    permission_classes = [IsAuthenticated]

    def _not_found(self) -> Response:
        return Response(
            build_error_envelope(
                "Environment not found", status_code=status.HTTP_404_NOT_FOUND
            ),
            status=status.HTTP_404_NOT_FOUND,
        )

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            return Response(
                exc.as_dict(), status=exc.status_code, headers=exc.headers()
            )
        return super().handle_exception(exc)


class HarnessScenarioQualityReviewView(_HarnessQualityReviewBaseView):
    """Set human spot-check quality review status for one scenario."""

    @viewer_denied("review a scenario")
    @validated_request(
        request_serializer=HarnessScenarioQualityReviewWriteSerializer,
        responses={200: HarnessScenarioQualityReviewResultSerializer},
        request_methods=["PUT"],
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_scenario_quality_review_update",
    )
    def put(self, request, environment_id=None, scenario_key=None):
        environment = scoped_harness_environment(request, environment_id)
        if environment is None:
            return self._not_found()
        result = quality_review_services.set_quality_review(
            environment=environment,
            scenario_key=scenario_key,
            status=request.validated_data["status"],
            note=request.validated_data.get("note"),
            user=request.user,
        )
        return Response(HarnessScenarioQualityReviewResultSerializer(result).data)


class HarnessScenarioQualityReviewBulkView(_HarnessQualityReviewBaseView):
    """Set human spot-check quality review status for up to 50 scenarios at once."""

    @viewer_denied("review scenarios")
    @validated_request(
        request_serializer=HarnessScenarioQualityReviewBulkSerializer,
        responses={200: HarnessScenarioQualityReviewBulkResultSerializer},
        request_methods=["POST"],
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_scenario_quality_review_bulk",
    )
    def post(self, request, environment_id=None):
        environment = scoped_harness_environment(request, environment_id)
        if environment is None:
            return self._not_found()
        reviews = quality_review_services.bulk_set_quality_review(
            environment=environment,
            scenario_keys=request.validated_data["scenario_keys"],
            status=request.validated_data["status"],
            note=request.validated_data.get("note"),
            user=request.user,
        )
        return Response(
            HarnessScenarioQualityReviewBulkResultSerializer({"reviews": reviews}).data
        )
