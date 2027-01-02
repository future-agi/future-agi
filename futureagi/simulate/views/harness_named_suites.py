from uuid import UUID

from rest_framework import status, viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.authentication import viewer_denied
from agentcc.permissions import RefusesSupportWritesMixin
from simulate.selectors import harness_named_suites as suite_selectors
from simulate.serializers.harness_named_suites import (
    HarnessNamedSuiteCreateSerializer,
    HarnessNamedSuiteListResponseSerializer,
    HarnessNamedSuiteSerializer,
    HarnessNamedSuiteUpdateSerializer,
)
from simulate.services import harness_named_suites as suite_services
from simulate.services.hosted_harness import HostedHarnessError
from simulate.views.scoping import scoped_harness_environment
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope


class HarnessNamedSuiteViewSet(RefusesSupportWritesMixin, viewsets.ViewSet):
    """Versioned named scenario suites pinned at per-scenario revisions."""

    permission_classes = [IsAuthenticated]
    lookup_url_kwarg = "suite_id"
    lookup_value_regex = r"[^/.]+"

    def _parse_suite_id(self, suite_id):
        try:
            return UUID(str(suite_id))
        except ValueError:
            return None

    def _not_found(self, message: str = "Environment not found") -> Response:
        return Response(
            build_error_envelope(message, status_code=status.HTTP_404_NOT_FOUND),
            status=status.HTTP_404_NOT_FOUND,
        )

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            return Response(
                exc.as_dict(), status=exc.status_code, headers=exc.headers()
            )
        return super().handle_exception(exc)

    @validated_request(
        responses={200: HarnessNamedSuiteListResponseSerializer},
        operation_id="simulate_api_harness-environments_named_suites_list",
    )
    def list(self, request, environment_id=None):
        """Every active named suite in the environment."""
        environment = scoped_harness_environment(request, environment_id)
        if environment is None:
            return self._not_found()
        suites = suite_selectors.list_named_suites(environment=environment)
        return Response(
            HarnessNamedSuiteListResponseSerializer({"suites": suites}).data
        )

    @viewer_denied("create a named suite")
    @validated_request(
        request_serializer=HarnessNamedSuiteCreateSerializer,
        responses={201: HarnessNamedSuiteSerializer},
        request_methods=["POST"],
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_named_suites_create",
    )
    def create(self, request, environment_id=None):
        """Create a versioned named suite pinned at each scenario's current revision."""
        environment = scoped_harness_environment(request, environment_id)
        if environment is None:
            return self._not_found()
        suite = suite_services.create_named_suite(
            environment=environment,
            name=request.validated_data["name"],
            description=request.validated_data.get("description", ""),
            scenario_keys=request.validated_data.get("scenario_keys", ()),
            user=request.user,
        )
        return Response(
            HarnessNamedSuiteSerializer(suite).data,
            status=status.HTTP_201_CREATED,
        )

    @validated_request(
        responses={200: HarnessNamedSuiteSerializer},
        operation_id="simulate_api_harness-environments_named_suites_read",
    )
    def retrieve(self, request, environment_id=None, suite_id=None):
        """One active named suite with pinned per-scenario revisions."""
        environment = scoped_harness_environment(request, environment_id)
        if environment is None:
            return self._not_found()
        parsed_suite_id = self._parse_suite_id(suite_id)
        if parsed_suite_id is None:
            return self._not_found("Named suite not found")
        suite = suite_selectors.get_named_suite(
            environment=environment,
            suite_id=parsed_suite_id,
        )
        if suite is None:
            return self._not_found("Named suite not found")
        return Response(HarnessNamedSuiteSerializer(suite).data)

    @viewer_denied("update a named suite")
    @validated_request(
        request_serializer=HarnessNamedSuiteUpdateSerializer,
        responses={200: HarnessNamedSuiteSerializer},
        request_methods=["PATCH"],
        reject_unknown_fields=True,
        operation_id="simulate_api_harness-environments_named_suites_partial_update",
    )
    def partial_update(self, request, environment_id=None, suite_id=None):
        """Update suite metadata, add/remove members, or re-pin members to latest revision."""
        environment = scoped_harness_environment(request, environment_id)
        if environment is None:
            return self._not_found()
        parsed_suite_id = self._parse_suite_id(suite_id)
        if parsed_suite_id is None:
            return self._not_found("Named suite not found")
        validated = request.validated_data
        suite = suite_services.update_named_suite(
            environment=environment,
            suite_id=parsed_suite_id,
            name=validated.get("name"),
            description=validated.get("description"),
            add_keys=validated.get("add_keys", ()),
            remove_keys=validated.get("remove_keys", ()),
            pin_latest_keys=validated.get("pin_latest_keys", ()),
        )
        return Response(HarnessNamedSuiteSerializer(suite).data)

    @viewer_denied("delete a named suite")
    @validated_request(
        responses={204: "Deleted"},
        operation_id="simulate_api_harness-environments_named_suites_delete",
    )
    def destroy(self, request, environment_id=None, suite_id=None):
        """Soft-delete a named suite."""
        environment = scoped_harness_environment(request, environment_id)
        if environment is None:
            return self._not_found()
        parsed_suite_id = self._parse_suite_id(suite_id)
        if parsed_suite_id is None:
            return self._not_found("Named suite not found")
        suite_services.delete_named_suite(
            environment=environment,
            suite_id=parsed_suite_id,
        )
        return Response(status=status.HTTP_204_NO_CONTENT)
