from typing import Any

import structlog
from django.http import Http404
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import filters, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from accounts.permissions import RefusesMcpKey
from model_hub.models.kb import KnowledgeBase
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    KnowledgeBaseEmbeddingModelsResponseSerializer,
    KnowledgeBaseListResponseSerializer,
    KnowledgeBaseResponseSerializer,
)
from model_hub.serializers.kb import (
    KnowledgeBaseCreateSerializer,
    KnowledgeBaseDownloadQuerySerializer,
    KnowledgeBaseSerializer,
)
from model_hub.services.knowledge_base_scope import (
    filter_and_rank_knowledge_base_search,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination

logger = structlog.get_logger(__name__)


class KnowledgeBaseViewSet(BaseModelViewSetMixinWithUserOrg, viewsets.ModelViewSet):
    """
    ViewSet for handling KnowledgeBase operations.
    """

    queryset = KnowledgeBase.no_workspace_objects.all()
    permission_classes = [IsAuthenticated]
    pagination_class = ExtendedPageNumberPagination
    filter_backends = [filters.SearchFilter]
    search_fields = ["name"]
    _gm: GeneralMethods = GeneralMethods()

    def get_queryset(self):
        # Get base queryset with automatic filtering from mixin
        queryset = super().get_queryset()

        # Apply additional search filtering
        search = self.request.query_params.get("search", None)
        if search:
            queryset = filter_and_rank_knowledge_base_search(queryset, search)
        return queryset

    def get_serializer_class(self):
        if self.action == "create":
            return KnowledgeBaseCreateSerializer
        return KnowledgeBaseSerializer

    @validated_request(
        operation_description="Create a new knowledge base.",
        operation_summary="Create a new knowledge base.",
        request_serializer=KnowledgeBaseCreateSerializer,
        responses={201: KnowledgeBaseResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        serializer_context=lambda request: {"request": request},
    )
    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        from tfc.ee_gating import check_ee_feature

        # knowledge_base is oss_baseline (not a paid feature), so this is a
        # pass-through today; it stays as the enforcement hook if the
        # capability ever becomes plan-gated.
        org = getattr(request, "organization", None) or request.user.organization
        check_ee_feature("knowledge_base", org_id=str(org.id))

        try:
            serializer = request.validated_serializer
            self.perform_create(serializer)
            return self._gm.success_response(serializer.data, status=201)
        except Exception as e:
            logger.exception(f"Error in creating the knowledge base: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Failed to create knowledge base: {get_error_message('FAILED_TO_CREATE_KB')}"
            )

    @swagger_auto_schema(
        operation_description="List all knowledge bases.",
        operation_summary="List all knowledge bases.",
        responses={
            200: KnowledgeBaseListResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            response: Response = super().list(request, *args, **kwargs)
            return self._gm.success_response(response.data)
        except Exception as e:
            logger.exception(f"Error in fetching the knowledge bases: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Failed to list knowledge bases: {get_error_message('FAILED_TO_LIST_KB')}"
            )

    @swagger_auto_schema(
        operation_description="Retrieve a specific knowledge base.",
        operation_summary="Retrieve a specific knowledge base.",
        responses={200: KnowledgeBaseResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
    )
    def retrieve(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            instance = self.get_object()
            serializer = self.get_serializer(instance)
            return self._gm.success_response(serializer.data)
        except Http404:
            return self._gm.not_found(get_error_message("FAILED_TO_GET_KB"))
        except Exception as e:
            logger.exception(f"Error in fetching the knowledge base: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Failed to retrieve knowledge base: {get_error_message('FAILED_TO_GET_KB')}"
            )

    @validated_request(
        operation_description="Update a knowledge base.",
        operation_summary="Update a knowledge base.",
        request_serializer=KnowledgeBaseSerializer,
        responses={200: KnowledgeBaseResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            instance = self.get_object()
            serializer = self.get_serializer(instance, data=request.validated_data)
            serializer.is_valid(raise_exception=True)
            self.perform_update(serializer)
            return self._gm.success_response(serializer.data)
        except Http404:
            return self._gm.not_found(get_error_message("FAILED_TO_GET_KB"))
        except DRFValidationError as e:
            return self._gm.bad_request(e.detail)
        except Exception as e:
            logger.exception(f"Error in updating the knowledge base: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Failed to update knowledge base: {get_error_message('FAILED_TO_UPDATE_KB')}"
            )

    @validated_request(
        operation_description="Partially update a knowledge base.",
        operation_summary="Partially update a knowledge base.",
        request_serializer=KnowledgeBaseSerializer,
        responses={200: KnowledgeBaseResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
        partial_request_validation=True,
    )
    def partial_update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            instance = self.get_object()
            serializer = self.get_serializer(
                instance, data=request.validated_data, partial=True
            )
            serializer.is_valid(raise_exception=True)
            self.perform_update(serializer)
            return self._gm.success_response(serializer.data)
        except Http404:
            return self._gm.not_found(get_error_message("FAILED_TO_GET_KB"))
        except DRFValidationError as e:
            return self._gm.bad_request(e.detail)
        except Exception as e:
            logger.exception(
                f"Error in partially updating the knowledge base: {str(e)}"
            )
            return self._gm.internal_server_error_response(
                f"Failed to update knowledge base: {get_error_message('FAILED_TO_UPDATE_KB')}"
            )

    @swagger_auto_schema(
        operation_description="Soft delete a knowledge base.",
        operation_summary="Soft delete a knowledge base.",
        responses={204: "No content", **MODEL_HUB_ERROR_RESPONSES},
    )
    def destroy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        try:
            instance = self.get_object()
            instance.deleted = True
            instance.deleted_at = timezone.now()
            instance.save(update_fields=["deleted", "deleted_at", "updated_at"])
            return self._gm.success_response(
                "Knowledge base soft deleted successfully", status=204
            )
        except Http404:
            return self._gm.not_found(get_error_message("FAILED_TO_GET_KB"))
        except Exception as e:
            logger.exception(f"Error in deleting the knowledge base: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Failed to soft delete knowledge base: {get_error_message('FAILED_TO_DELETE_KB')}"
            )

    @swagger_auto_schema(
        operation_description="Get all supported embedding models.",
        operation_summary="Get supported embedding models.",
        responses={
            200: KnowledgeBaseEmbeddingModelsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    @action(detail=False, methods=["get"])
    def supported_embedding_models(self, request):
        try:
            embedding_models = [
                {"value": choice[0], "label": choice[1]}
                for choice in KnowledgeBase.EmbeddingModelChoices.choices
            ]
            return self._gm.success_response(embedding_models)
        except Exception as e:
            logger.exception(f"Error in fetching the embeddings model: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Failed to retrieve supported embedding models: {get_error_message('FAILED_TO_GET_EMBEDDINGS_MODEL')}"
            )

    @validated_request(
        query_serializer=KnowledgeBaseDownloadQuerySerializer,
        reject_unknown_fields=True,
        operation_description=(
            "Download an active file from the knowledge-base file collection. "
            "Requires current organization and workspace read access. Returns "
            "an attachment, never a public storage URL. Unauthorized scope is "
            "403; a missing or deleted file is 404."
        ),
        operation_summary="Download a KB file.",
        responses={
            200: openapi.Response(
                "File attachment",
                schema=openapi.Schema(type=openapi.TYPE_FILE),
            ),
            **MODEL_HUB_ERROR_RESPONSES,
        },
    )
    # Streams a stored file; a collection can be a scenario source document.
    @action(
        detail=True,
        methods=["get"],
        url_path="download-file",
        permission_classes=[IsAuthenticated, RefusesMcpKey],
    )
    def download_file(self, request: Request, pk: str | None = None):
        from model_hub.utils.kb_download import download_knowledge_base_file

        return download_knowledge_base_file(
            request, pk, request.validated_query_data["file_id"]
        )
