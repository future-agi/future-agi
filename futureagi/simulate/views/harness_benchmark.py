"""API views for importing public benchmarks as locked, immutable releases."""

from __future__ import annotations

from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from accounts.authentication import viewer_denied
from simulate.serializers.harness_benchmark import (
    HarnessBenchmarkCatalogListSerializer,
    HarnessBenchmarkImportCreateSerializer,
    HarnessBenchmarkImportForbiddenSerializer,
    HarnessBenchmarkImportListQuerySerializer,
    HarnessBenchmarkImportListSerializer,
    HarnessBenchmarkImportSerializer,
    HarnessBenchmarkLockRequestSerializer,
    HarnessBenchmarkParityCheckRequestSerializer,
    HarnessBenchmarkParityFixRequestSerializer,
)
from simulate.services.harness_provider import (
    request_organization,
    request_workspace,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_ingress import public_base_url
from simulate.services.public_benchmarks import (
    apply_benchmark_parity_fix,
    create_benchmark_import,
    get_scoped_benchmark_import,
    list_benchmark_imports,
    list_importable_benchmarks,
    lock_benchmark_import,
    run_benchmark_parity_check,
    serialize_benchmark_import,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ApiTextErrorResponseSerializer


def _no_organization() -> Response:
    return Response(
        build_error_envelope(
            "Organization not found", status_code=status.HTTP_404_NOT_FOUND
        ),
        status=status.HTTP_404_NOT_FOUND,
    )


class HarnessBenchmarkViewSet(viewsets.ViewSet):
    """Catalog and 4-step import workflow for public benchmarks."""

    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            return Response(
                exc.as_dict(),
                status=exc.status_code,
                headers=exc.headers(),
            )
        return super().handle_exception(exc)

    @validated_request(
        responses={
            200: HarnessBenchmarkCatalogListSerializer,
            404: ApiTextErrorResponseSerializer,
        },
    )
    def list(self, request):
        """List public benchmarks plus private repo benchmarks scoped to caller's org."""
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        return Response({"results": list_importable_benchmarks(organization)})

    @viewer_denied("import a public benchmark")
    @validated_request(
        request_serializer=HarnessBenchmarkImportCreateSerializer,
        responses={
            201: HarnessBenchmarkImportSerializer,
            400: ApiTextErrorResponseSerializer,
            403: HarnessBenchmarkImportForbiddenSerializer,
            404: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["post"], url_path="imports")
    def create_import(self, request):
        """Create a configured public benchmark import (Steps 1–2)."""
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        data = request.validated_data
        benchmark_import = create_benchmark_import(
            organization,
            request_workspace(request),
            request.user,
            benchmark_id=data["benchmark_id"],
            upstream_revision=data.get("upstream_revision"),
            task_selection_mode=data.get("task_selection_mode", "all"),
            subset_size=data.get("subset_size"),
            selected_task_ids=data.get("selected_task_ids"),
            repeats=data.get("repeats"),
            runtime_config=data.get("runtime_config"),
            name=data.get("name"),
            supersedes_environment_id=data.get("supersedes_environment_id"),
        )
        return Response(
            serialize_benchmark_import(benchmark_import),
            status=status.HTTP_201_CREATED,
        )

    @validated_request(
        query_serializer=HarnessBenchmarkImportListQuerySerializer,
        responses={
            200: HarnessBenchmarkImportListSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
        },
        request_methods=["GET"],
        operation_id="simulate_api_harness-benchmarks_list_imports",
    )
    @create_import.mapping.get
    def list_imports(self, request):
        """List benchmark imports scoped strictly to the caller's org and workspace."""
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        params = request.validated_query_data
        imports = list_benchmark_imports(
            organization,
            request_workspace(request),
            benchmark_id=params.get("benchmark_id") or None,
            active=bool(params.get("active", False)),
        )
        return Response(
            {"results": [serialize_benchmark_import(row) for row in imports]}
        )

    @validated_request(
        responses={
            200: HarnessBenchmarkImportSerializer,
            404: ApiTextErrorResponseSerializer,
        },
    )
    @action(
        detail=False,
        methods=["get"],
        url_path=r"imports/(?P<import_id>[^/.]+)",
    )
    def retrieve_import(self, request, import_id=None):
        """Read one benchmark import within the caller's org and workspace."""
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        benchmark_import = get_scoped_benchmark_import(
            organization, request_workspace(request), import_id
        )
        return Response(serialize_benchmark_import(benchmark_import))

    @viewer_denied("run a benchmark parity check")
    @validated_request(
        request_serializer=HarnessBenchmarkParityCheckRequestSerializer,
        responses={
            202: HarnessBenchmarkImportSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(
        detail=False,
        methods=["post"],
        url_path=r"imports/(?P<import_id>[^/.]+)/parity-check",
    )
    def parity_check(self, request, import_id=None):
        """Dispatch E2B reference-trajectory parity check (Step 3)."""
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        benchmark_import = get_scoped_benchmark_import(
            organization, request_workspace(request), import_id
        )
        updated = run_benchmark_parity_check(
            benchmark_import,
            runtime_config=request.validated_data.get("runtime_config"),
            endpoint_base_url=public_base_url(request),
        )
        return Response(
            serialize_benchmark_import(updated),
            status=status.HTTP_202_ACCEPTED,
        )

    @viewer_denied("apply a benchmark parity fix")
    @validated_request(
        request_serializer=HarnessBenchmarkParityFixRequestSerializer,
        responses={
            202: HarnessBenchmarkImportSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(
        detail=False,
        methods=["post"],
        url_path=r"imports/(?P<import_id>[^/.]+)/parity-fix",
    )
    def parity_fix(self, request, import_id=None):
        """Apply an explicit runtime-limit/config fix and dispatch a fresh E2B parity check."""
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        benchmark_import = get_scoped_benchmark_import(
            organization, request_workspace(request), import_id
        )
        updated = apply_benchmark_parity_fix(
            benchmark_import,
            action=request.validated_data["action"],
            endpoint_base_url=public_base_url(request),
        )
        return Response(
            serialize_benchmark_import(updated),
            status=status.HTTP_202_ACCEPTED,
        )

    @viewer_denied("lock a benchmark release")
    @validated_request(
        request_serializer=HarnessBenchmarkLockRequestSerializer,
        responses={
            202: HarnessBenchmarkImportSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(
        detail=False,
        methods=["post"],
        url_path=r"imports/(?P<import_id>[^/.]+)/lock",
    )
    def lock(self, request, import_id=None):
        """Dispatch E2B release sealing for a parity-verified benchmark import (Step 4)."""
        organization = request_organization(request)
        if organization is None:
            return _no_organization()
        benchmark_import = get_scoped_benchmark_import(
            organization, request_workspace(request), import_id
        )
        locking = lock_benchmark_import(
            benchmark_import,
            user=request.user,
            name=request.validated_data.get("name"),
            endpoint_base_url=public_base_url(request),
        )
        return Response(
            serialize_benchmark_import(locking),
            status=status.HTTP_202_ACCEPTED,
        )
