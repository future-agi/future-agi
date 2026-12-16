"""Version evaluations API: an external agent version on an immutable dataset version."""

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.key_scopes import SCOPE_EVALUATIONS_RUN, RequiresOptInKeyScope
from accounts.utils import resolve_org_role
from model_hub.models.version_evaluations import AgentEndpointOrigin
from model_hub.serializers.version_evaluations import (
    VersionEvaluationCreatedSerializer,
    VersionEvaluationCreateSerializer,
    VersionEvaluationEndpointOriginSerializer,
    VersionEvaluationErrorSerializer,
    VersionEvaluationSerializer,
    VersionEvaluationVerdictPageSerializer,
    VersionEvaluationVerdictsQuerySerializer,
)
from model_hub.services import version_evaluations as service
from model_hub.services.version_evaluation_origin import OriginRefused, normalize_origin
from model_hub.utils.json_parser import BoundedJSONParser
from model_hub.utils.workspace_scope import scoped_dataset_queryset
from tfc.constants.roles import OrganizationRoles
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import EmptyRequestSerializer

ERRORS = dict.fromkeys((400, 403, 404, 409), VersionEvaluationErrorSerializer)
PERMISSIONS = [IsAuthenticated, RequiresOptInKeyScope(SCOPE_EVALUATIONS_RUN)]


def _fail(code, status):
    return Response(
        build_error_envelope(
            code, status_code=status, code=code, extra={"error": {"code": code}}
        ),
        status=status,
    )


def _scope(request):
    organization = getattr(request, "organization", None)
    workspace = getattr(request, "workspace", None)
    if organization is None or workspace is None:
        return None
    return organization, workspace


def _writer(request):
    scope = _scope(request)
    if scope is None or not request.user.can_write_to_workspace(scope[1]):
        return None
    return scope


class _Base(APIView):
    permission_classes = PERMISSIONS
    parser_classes = [BoundedJSONParser]


class VersionEvaluationCreateView(_Base):
    @validated_request(
        request_serializer=VersionEvaluationCreateSerializer,
        responses={202: VersionEvaluationCreatedSerializer, **ERRORS},
        reject_unknown_fields=True,
        operation_id="version_evaluations_create",
        operation_description=(
            "Queue an evaluation of an external agent version on an immutable "
            "dataset version. Idempotent per (organization, evaluationId): the same "
            "body returns the same evaluation, a different body gives 409. Needs an "
            "API key that explicitly holds the evaluations:run scope. Answers carry "
            "ids, statuses, counts, verdicts, scores and digests only."
        ),
    )
    @primary_required
    def post(self, request):
        scope = _writer(request)
        if scope is None:
            return _fail(service.NOT_FOUND, 404)
        organization, workspace = scope
        try:
            evaluation, created = service.create_evaluation(
                organization=organization,
                workspace=workspace,
                user=request.user,
                datasets=scoped_dataset_queryset(request),
                body=request.validated_data,
            )
        except service.VersionEvaluationError as exc:
            return _fail(exc.code, exc.status)
        if created:
            from django.db import transaction

            from model_hub.tasks.version_evaluations import run_version_evaluation

            transaction.on_commit(
                lambda: run_version_evaluation.delay(str(evaluation.id))
            )
        return Response(
            {
                "evaluationId": evaluation.evaluation_id,
                "status": evaluation.status,
                "evaluatorDigest": evaluation.evaluator_digest,
            },
            status=202,
        )


class VersionEvaluationDetailView(_Base):
    @validated_request(
        responses={200: VersionEvaluationSerializer, **ERRORS},
        operation_id="version_evaluations_get",
        operation_description="Read an evaluation: status, exact request echo and counts.",
    )
    def get(self, request, evaluation_id):
        scope = _scope(request)
        if scope is None:
            return _fail(service.NOT_FOUND, 404)
        try:
            evaluation = service.get_evaluation(
                organization=scope[0], workspace=scope[1], evaluation_id=evaluation_id
            )
        except service.VersionEvaluationError as exc:
            return _fail(exc.code, exc.status)
        return Response(service.present(evaluation))


class VersionEvaluationVerdictsView(_Base):
    @validated_request(
        query_serializer=VersionEvaluationVerdictsQuerySerializer,
        responses={200: VersionEvaluationVerdictPageSerializer, **ERRORS},
        operation_id="version_evaluations_verdicts",
        operation_description="One verdict per case, once the evaluation is terminal (409 not_terminal before).",
    )
    def get(self, request, evaluation_id):
        scope = _scope(request)
        if scope is None:
            return _fail(service.NOT_FOUND, 404)
        try:
            evaluation = service.get_evaluation(
                organization=scope[0], workspace=scope[1], evaluation_id=evaluation_id
            )
            page, following = service.verdict_page(
                evaluation, request.query_params.get("cursor")
            )
        except service.VersionEvaluationError as exc:
            return _fail(exc.code, exc.status)
        return Response({"verdicts": page, "next": following})


class VersionEvaluationCancelView(_Base):
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: VersionEvaluationSerializer, **ERRORS},
        operation_id="version_evaluations_cancel",
        operation_description=(
            "Stop the run, delete the run credential and finish every unfinished "
            "case as error."
        ),
    )
    @primary_required
    def post(self, request, evaluation_id):
        scope = _writer(request)
        if scope is None:
            return _fail(service.NOT_FOUND, 404)
        try:
            evaluation = service.cancel(
                organization=scope[0], workspace=scope[1], evaluation_id=evaluation_id
            )
        except service.VersionEvaluationError as exc:
            return _fail(exc.code, exc.status)
        return Response(service.present(evaluation))


class EndpointOriginView(_Base):
    def _admin(self, request):
        organization = getattr(request, "organization", None)
        if organization is None:
            return None
        role = resolve_org_role(request.user, organization)
        if role in (OrganizationRoles.OWNER, OrganizationRoles.ADMIN):
            return organization
        return None

    @validated_request(
        responses={200: VersionEvaluationEndpointOriginSerializer, **ERRORS},
        operation_id="version_evaluations_endpoint_origin_get",
        operation_description="The organization's registered agent-invoke origin (owner or admin).",
    )
    def get(self, request):
        organization = self._admin(request)
        if organization is None:
            return _fail(service.SCOPE, 403)
        return Response({"origin": service.get_origin(organization)})

    @validated_request(
        request_serializer=VersionEvaluationEndpointOriginSerializer,
        responses={200: VersionEvaluationEndpointOriginSerializer, **ERRORS},
        reject_unknown_fields=True,
        operation_id="version_evaluations_endpoint_origin_put",
        operation_description=(
            "Register the organization's one agent-invoke base origin (https "
            "scheme, host and port). Owner or admin only. Private, loopback and "
            "link-local origins are refused."
        ),
    )
    @primary_required
    def put(self, request):
        organization = self._admin(request)
        if organization is None:
            return _fail(service.SCOPE, 403)
        try:
            origin = normalize_origin(request.validated_data["origin"])
        except OriginRefused:
            return _fail(service.ENDPOINT_ORIGIN, 400)
        AgentEndpointOrigin.objects.update_or_create(
            organization=organization,
            defaults={"origin": origin, "updated_by": request.user},
        )
        return Response({"origin": origin})
