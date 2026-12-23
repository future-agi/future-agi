"""Environment releases, adaptations, designs and our hosted agents (`environment-releases.md`
§6.4, §7.6, §7.9).

Organization-scoped like the other harness routes: an organization sees system releases and its
own, never another organization's. A customer's agent is composed with a release only through
adaptation; our own hosted agent through the binding the platform builds for it.
"""

from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.authentication import viewer_denied
from simulate.constants.harness_environment import FIT_PROGRESS_ID_CHARS
from simulate.models import HostedHarnessJob
from simulate.serializers.harness_job import HarnessJobReadSerializer
from simulate.serializers.harness_release import (
    HarnessAdaptationApprovedSerializer,
    HarnessAdaptationDesignSerializer,
    HarnessCatalogueAddLinkRequestSerializer,
    HarnessCatalogueAddLinkResponseSerializer,
    HarnessCatalogueInterestRequestSerializer,
    HarnessCatalogueInterestResponseSerializer,
    HarnessCatalogueListResponseSerializer,
    HarnessCatalogueQuerySerializer,
    HarnessDesignContinueRequestSerializer,
    HarnessDesignDocumentResponseSerializer,
    HarnessDesignRequestSerializer,
    HarnessHostedAgentRequestSerializer,
    HarnessHostedAgentResponseSerializer,
    HarnessReleaseAgentRequestSerializer,
    HarnessReleaseCustomizeRequestSerializer,
    HarnessReleaseFitProgressSerializer,
    HarnessReleaseFitRequestSerializer,
    HarnessReleaseFitResponseSerializer,
    HarnessReleaseListResponseSerializer,
)
from simulate.services.harness_catalogue import (
    add_open_environment_link,
    list_catalogue,
    record_catalogue_interest,
)
from simulate.services.harness_fit import (
    FitProgress,
    adaptation_design,
    fit_progress,
    release_fit,
)
from simulate.services.harness_provider import (
    HostedHarnessProvider,
    _scoped_job,
    request_organization,
    request_workspace,
    scope_jobs,
)
from simulate.services.harness_releases import (
    adaptation_of,
    approve_adaptation,
    connect_target,
    create_hosted_agent_composition,
    list_releases,
    organization_agent_version,
    refuse_pending_connect,
    visible_suite,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.views.harness_environment import _uuid_or_none
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import (
    ApiTextErrorResponseSerializer,
    EmptyRequestSerializer,
)


def _adaptation(request, pk) -> HostedHarnessJob | None:
    """An adaptation under the caller's organization and workspace, as any job is found."""
    identifier = _uuid_or_none(pk)
    organization = request_organization(request)
    if identifier is None or organization is None:
        return None
    job = scope_jobs(
        HostedHarnessJob.no_workspace_objects.filter(
            id=identifier, organization=organization, deleted=False
        ),
        request,
    ).first()
    return job if job is not None and adaptation_of(job) is not None else None


def _adaptation_not_found() -> Response:
    return Response(
        build_error_envelope(
            "adaptation not found", status_code=status.HTTP_404_NOT_FOUND
        ),
        status=status.HTTP_404_NOT_FOUND,
    )


def _no_organization() -> Response:
    return Response(
        build_error_envelope(
            "Organization not found", status_code=status.HTTP_404_NOT_FOUND
        ),
        status=status.HTTP_404_NOT_FOUND,
    )


class HarnessReleaseViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(responses={200: HarnessReleaseListResponseSerializer})
    def list(self, request):
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        return Response(
            {"results": list_releases(organization, request_workspace(request))}
        )

    @validated_request(
        query_serializer=HarnessCatalogueQuerySerializer,
        responses={
            200: HarnessCatalogueListResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
        },
    )
    @action(detail=False, methods=["get"])
    def catalogue(self, request):
        """List the unified environment catalogue with 7 facets, search, and sort."""
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        params = request.validated_query_data
        return Response(
            list_catalogue(
                organization,
                request_workspace(request),
                request.user,
                q=params.get("q", ""),
                agent_type=params.get("agent_type", ""),
                task_type=params.get("task_type", ""),
                category=params.get("category", ""),
                support=params.get("support", ""),
                split=params.get("split", ""),
                source=params.get("source", ""),
                release=params.get("release", ""),
                sort=params.get("sort", "most_used"),
            )
        )

    @viewer_denied("add an open environment")
    @validated_request(
        request_serializer=HarnessCatalogueAddLinkRequestSerializer,
        responses={
            200: HarnessCatalogueAddLinkResponseSerializer,
            201: HarnessCatalogueAddLinkResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"], url_path="catalogue/open-environments")
    def open_environments(self, request):
        """Add an OpenReward or GitHub environment link to this workspace's catalogue."""
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        try:
            entry, created = add_open_environment_link(
                organization,
                request_workspace(request),
                request.user,
                request.validated_data["url"],
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        return Response(
            {"entry": entry, "created": created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @viewer_denied("request support for a catalogue environment")
    @validated_request(
        request_serializer=HarnessCatalogueInterestRequestSerializer,
        responses={
            200: HarnessCatalogueInterestResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"], url_path="catalogue/interest")
    def interest(self, request):
        """Record demand for a catalogue environment."""
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        try:
            result = record_catalogue_interest(
                organization,
                request_workspace(request),
                request.user,
                request.validated_data["entry_key"],
            )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        return Response(result, status=status.HTTP_200_OK)

    @viewer_denied("check how an agent fits an environment")
    @validated_request(
        request_serializer=HarnessReleaseFitRequestSerializer,
        responses={200: HarnessReleaseFitResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"])
    def fit(self, request):
        """How a connected agent fits a release suite: its tools paired with the world's and
        the cases that pairing can measure. Nothing is built."""
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        data = request.validated_data
        workspace = request_workspace(request)
        progress = FitProgress.for_request(
            organization,
            data.get("progress_id") or None,
            workspace=workspace,
        )
        try:
            from simulate.services.ready_agent_reading import (
                ensure_ready_agent_contract,
            )

            suite = visible_suite(
                organization, data["suite_id"], request_workspace(request)
            )
            version = organization_agent_version(
                organization,
                workspace,
                data["agent_version_id"],
                for_adaptation=True,
            )
            ensure_ready_agent_contract(version, retry=data.get("retry_reading", False))
            return Response(
                release_fit(
                    suite,
                    version,
                    data.get("pairing"),
                    progress=progress,
                )
            )
        except HostedHarnessError as exc:
            progress.failed(exc.message)
            return Response(exc.as_dict(), status=exc.status_code)

    @validated_request(
        responses={200: HarnessReleaseFitProgressSerializer},
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=rf"fit/progress/(?P<progress_id>{FIT_PROGRESS_ID_CHARS})",
    )
    def fit_progress(self, request, progress_id=None):
        """Where a fit asked with this `progress_id` has got, step by step, while it runs: the
        step under way, how many are finished, and the step that failed and why. Every step is
        pending until the fit starts."""
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        return Response(
            fit_progress(organization, progress_id) or FitProgress.silent().state()
        )

    @viewer_denied("customize a ready environment")
    @validated_request(
        request_serializer=HarnessReleaseCustomizeRequestSerializer,
        responses={
            202: HarnessJobReadSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"])
    def customize(self, request):
        """Build a private copy of a ready environment with the person's change. The builder
        starts from the ready world; the copy is sealed as this organization's own release and
        the original stays as it was. The job is followed like any harness job."""
        return HostedHarnessProvider().create_customization(request)

    @viewer_denied("continue a copy")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            202: HarnessJobReadSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
        },
    )
    @action(
        detail=False,
        methods=["post"],
        url_path=r"customize/(?P<job_id>[^/.]+)/continue",
    )
    def continue_customization(self, request, job_id=None):
        """Continue a copy whose design paused on an unanswered question: it starts again from
        the workspace it paused in and asks that question again."""
        return HostedHarnessProvider().continue_customization(request, job_id)


class HarnessAdaptationViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

    @viewer_denied("adapt an agent")
    @validated_request(
        request_serializer=HarnessReleaseAgentRequestSerializer,
        responses={202: HarnessJobReadSerializer, 404: ApiTextErrorResponseSerializer},
        reject_unknown_fields=True,
    )
    def create(self, request):
        """Adapt an agent to a release suite. The job is followed like any harness job."""
        return HostedHarnessProvider().create_adaptation(request)

    @validated_request(
        responses={
            200: HarnessAdaptationDesignSerializer,
            404: ApiTextErrorResponseSerializer,
        },
    )
    @action(detail=True, methods=["get"])
    def design(self, request, pk=None):
        """Review the design: what the adaptation takes from the ready world, before it's built."""
        job = _adaptation(request, pk)
        if job is None:
            return _adaptation_not_found()
        try:
            from simulate.services.harness_failure_attribution import viewer_audience

            return Response(adaptation_design(job, audience=viewer_audience(request)))
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)

    @viewer_denied("approve an adaptation")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            202: HarnessAdaptationApprovedSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
        },
    )
    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        """Approve and build: the design is taken once the mapping has been checked on every case."""
        job = _adaptation(request, pk)
        if job is None:
            return _adaptation_not_found()
        try:
            job = approve_adaptation(job)
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        return Response({"id": str(job.id)}, status=status.HTTP_202_ACCEPTED)


class HarnessHostedAgentViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

    @viewer_denied("create an environment")
    @validated_request(
        request_serializer=HarnessHostedAgentRequestSerializer,
        responses={
            201: HarnessHostedAgentResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def create(self, request):
        """Compose our own agent with a release suite; it answers the composed environment."""
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        workspace = request_workspace(request)
        data = request.validated_data
        try:
            target = None
            if data.get("environment_id"):
                target = _scoped_job(request, data["environment_id"])
                suite = connect_target(target, data.get("suite_id"))
                refuse_pending_connect(target)
            else:
                suite = visible_suite(organization, data["suite_id"], workspace)
            job = create_hosted_agent_composition(
                organization,
                workspace,
                suite=suite,
                name=data["name"],
                instructions=data["instructions"],
                model=data["model"],
                idempotency_key=data["idempotency_key"],
                parallelism=data.get("parallelism"),
                onto=target.id if target is not None else None,
            )
            run_test = job.run_test
            if run_test is None or run_test.agent_version_id is None:
                raise HostedHarnessError(
                    "composition_invalid",
                    "the composition has no linked agent version",
                    status_code=409,
                )
        except HostedHarnessError as exc:
            return Response(exc.as_dict(), status=exc.status_code)
        return Response(
            {"id": str(job.id), "agent_version_id": str(run_test.agent_version_id)},
            status=status.HTTP_201_CREATED,
        )


class HarnessDesignViewSet(viewsets.ViewSet):
    """Environment designs: the harness designs an environment from requirements (and a root
    template and documents) and seals it as the organization's own release. The job is followed
    like any harness job."""

    permission_classes = [IsAuthenticated]

    @viewer_denied("create environment design")
    @validated_request(
        request_serializer=HarnessDesignRequestSerializer,
        responses={
            202: HarnessJobReadSerializer,
            404: ApiTextErrorResponseSerializer,
            422: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def create(self, request):
        return HostedHarnessProvider().create_design(request)

    @viewer_denied("continue environment design")
    @validated_request(
        request_serializer=HarnessDesignContinueRequestSerializer,
        responses={
            202: HarnessJobReadSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="continue")
    def continue_design(self, request, pk=None):
        """Continue a design that stopped at an unanswered question, as a new design job."""
        return HostedHarnessProvider().continue_design(request, pk)

    @viewer_denied("upload environment design documents")
    @action(
        detail=False,
        methods=["post"],
        url_path="documents",
        parser_classes=[MultiPartParser],
    )
    @swagger_auto_schema(
        manual_parameters=[
            openapi.Parameter(
                "file",
                openapi.IN_FORM,
                type=openapi.TYPE_FILE,
                required=True,
                description="One document: PDF, DOCX, XLSX, CSV, TSV, JSON, JSONL, TXT, MD, PNG, JPG, JPEG, WAV, MP3 or M4A.",
            ),
        ],
        responses={
            201: HarnessDesignDocumentResponseSerializer,
            413: ApiTextErrorResponseSerializer,
            415: ApiTextErrorResponseSerializer,
        },
    )
    def documents(self, request):
        return HostedHarnessProvider().upload_design_document(request)
