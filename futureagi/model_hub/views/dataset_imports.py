"""Authenticated dataset import jobs and credential-free source management."""

from django.db import transaction
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.models.dataset_imports import DatasetImportSource
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    ModelHubErrorResponseSerializer,
)
from model_hub.serializers.dataset_imports import (
    DatasetImportJobResponseSerializer,
    DatasetImportPreviewResponseSerializer,
    DatasetImportSourceDeleteResponseSerializer,
    DatasetImportSourceListResponseSerializer,
    DatasetImportSourceResponseSerializer,
    EmptySerializer,
    ImportRequestSerializer,
    PageSerializer,
    RefreshSerializer,
    SourceCreateSerializer,
    SourcePatchSerializer,
)
from model_hub.services import dataset_imports as imports
from model_hub.services.dataset_share import respond_to_refusal
from model_hub.services.row_generation import GenerationOutputError
from tfc.utils.api_contracts import validated_request


def success(result, status=200):
    return Response({"status": True, "result": result}, status=status)


class DatasetImportsView(APIView):
    permission_classes = [IsAuthenticated]

    @respond_to_refusal
    @validated_request(
        operation_id="dataset_imports_create",
        request_serializer=ImportRequestSerializer,
        responses={
            200: DatasetImportPreviewResponseSerializer,
            202: DatasetImportJobResponseSerializer,
            # A preview past the per-user preview limit.
            429: ModelHubErrorResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        data = request.validated_data
        if data["op"] == "commit":
            return success(imports.commit_preview(request, data), 202)
        if not data["estimate_only"]:
            # Counted before any model call or stored row; estimates store nothing.
            imports.limit_previews(request.user)
        try:
            return success(imports.prepare_preview(request, data))
        except GenerationOutputError as exc:
            raise ValidationError(str(exc)) from None


class DatasetImportJobView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        operation_id="dataset_imports_job",
        query_serializer=EmptySerializer,
        responses={
            200: DatasetImportJobResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def get(self, request, job_id):
        from rest_framework.exceptions import NotFound

        job = imports.jobs_for(request).filter(id=job_id).first()
        if job is None:
            raise NotFound("Job not found")
        imports.authorize_source(request, job.dataset, job.config["source"])
        return success(imports.describe_job(job))


class DatasetImportSourcesView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        operation_id="dataset_import_sources_list",
        query_serializer=PageSerializer,
        responses={
            200: DatasetImportSourceListResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def get(self, request, dataset_id):
        dataset, sources = imports.source_for(request, dataset_id)
        query = request.validated_query_data
        start = query["page"] * query["page_size"]
        page = list(
            sources.order_by("created_at", "id")[start : start + query["page_size"]]
        )
        for source in page:
            imports.authorize_source(request, dataset, source.config["source"])
        return success(
            {
                "sources": [imports.describe_source(source) for source in page],
                "total": sources.count(),
                **query,
            }
        )

    @validated_request(
        operation_id="dataset_import_sources_create",
        request_serializer=SourceCreateSerializer,
        responses={
            201: DatasetImportSourceResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, dataset_id):
        data = request.validated_data
        config = data["import"]
        if str(config["target"]["dataset_id"]) != str(dataset_id):
            raise ValidationError("Saved source target must match this dataset.")
        with transaction.atomic():
            dataset = imports.dataset_for(request, dataset_id, lock=True)
            imports.authorize_source(request, dataset, config["source"])
            source = DatasetImportSource.objects.create(
                dataset=dataset,
                config=imports.plain(config),
                **{key: value for key, value in data.items() if key != "import"},
            )
        return success(imports.describe_source(source), 201)


class DatasetImportSourceView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        operation_id="dataset_import_source_update",
        request_serializer=SourcePatchSerializer,
        responses={
            200: DatasetImportSourceResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def patch(self, request, dataset_id, source_id):
        with transaction.atomic():
            imports.dataset_for(request, dataset_id, lock=True)
            _, source = imports.source_for(request, dataset_id, source_id)
            for key, value in request.validated_data.items():
                setattr(source, key, value)
            source.save()
        return success(imports.describe_source(source))

    @validated_request(
        operation_id="dataset_import_source_delete",
        request_serializer=EmptySerializer,
        responses={
            200: DatasetImportSourceDeleteResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def delete(self, request, dataset_id, source_id):
        with transaction.atomic():
            imports.dataset_for(request, dataset_id, lock=True)
            _, source = imports.source_for(request, dataset_id, source_id)
            source.delete()
        return success({"deleted": True})


class DatasetImportSourceRefreshView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        operation_id="dataset_import_source_refresh",
        request_serializer=RefreshSerializer,
        responses={
            202: DatasetImportJobResponseSerializer,
            # A refresh past the per-user preview limit.
            429: ModelHubErrorResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, dataset_id, source_id):
        try:
            return success(
                imports.refresh_source(
                    request,
                    dataset_id,
                    source_id,
                    request.validated_data["idempotency_key"],
                ),
                202,
            )
        except GenerationOutputError as exc:
            raise ValidationError(str(exc)) from None
