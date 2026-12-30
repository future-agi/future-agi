# views.py

import structlog
from django.http import Http404
from django.shortcuts import get_object_or_404
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework.exceptions import NotFound
from rest_framework.generics import CreateAPIView, ListAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from model_hub.models import OptimizeDataset
from model_hub.models.ai_model import AIModel
from model_hub.models.column_config import ColumnConfig
from model_hub.serializers.column_config import ColumnConfigSerializer
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    ModelHubEmptyRequestSerializer,
    OptimizeDatasetColumnConfigResponseSerializer,
    OptimizeDatasetColumnConfigUpdateRequestSerializer,
    OptimizeDatasetColumnConfigUpdateResponseSerializer,
    OptimizeDatasetCreateResponseSerializer,
    OptimizeDatasetDetailResponseSerializer,
    OptimizeDatasetKnowledgeBaseCreateResponseSerializer,
    OptimizeDatasetKnowledgeBaseDetailResponseSerializer,
    OptimizeDatasetKnowledgeBaseListResponseSerializer,
    OptimizeDatasetKnowledgeBaseRequestSerializer,
    OptimizeDatasetListQuerySerializer,
    OptimizeDatasetMutationRequestSerializer,
    OptimizeDatasetPageRequestSerializer,
    OptimizeDatasetPaginatedResponseSerializer,
    OptimizeDatasetTemplateResultsResponseSerializer,
)
from model_hub.serializers.optimize_dataset import (
    OptimizeDatasetKbSerializer,
    OptimizeDatasetSerializer,
)
from model_hub.utils.constant import optimize_table_columns
from model_hub.utils.optimize import (
    get_prompt_template_columns,
    get_right_answer_columns,
)
from model_hub.utils.workspace_scope import (
    request_organization,
    request_workspace,
    scoped_ai_model_queryset,
    scoped_column_config_for_identifier,
    scoped_optimize_dataset_queryset,
)
from tfc.temporal import temporal_activity
from tfc.utils.api_contracts import validated_request
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.pagination import ExtendedPageNumberPagination

logger = structlog.get_logger(__name__)

RAG_PROMPT_OPTIMIZATION_UNAVAILABLE = "RAG prompt optimization is not available."
EVENT_OPTIMIZATION_UNAVAILABLE = (
    "Optimization from a model's logged events is no longer available."
)


def _empty_page_response(page):
    return Response(
        {
            "results": [],
            "count": 0,
            "total_pages": 0,
            "current_page": page,
            "next": False,
            "previous": page > 1,
            "message": "success",
        }
    )


OPTIMIZE_DATASET_DYNAMIC_ROW_SCHEMA = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    properties={
        "id": openapi.Schema(type=openapi.TYPE_STRING),
        "input": openapi.Schema(type=openapi.TYPE_STRING),
        "output": openapi.Schema(type=openapi.TYPE_STRING),
        "right_answer": openapi.Schema(type=openapi.TYPE_STRING),
    },
    additional_properties=openapi.Schema(
        type=openapi.TYPE_NUMBER,
        description="Metric score column keyed by metric id and score variant.",
    ),
)
OPTIMIZE_DATASET_DYNAMIC_ROWS_RESPONSE_SCHEMA = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    properties={
        "results": openapi.Schema(
            type=openapi.TYPE_ARRAY,
            items=OPTIMIZE_DATASET_DYNAMIC_ROW_SCHEMA,
        ),
        "count": openapi.Schema(type=openapi.TYPE_INTEGER),
        "total_pages": openapi.Schema(type=openapi.TYPE_INTEGER),
        "current_page": openapi.Schema(type=openapi.TYPE_INTEGER),
        "next": openapi.Schema(type=openapi.TYPE_BOOLEAN),
        "previous": openapi.Schema(type=openapi.TYPE_BOOLEAN),
        "message": openapi.Schema(type=openapi.TYPE_STRING),
    },
    required=[
        "results",
        "count",
        "total_pages",
        "current_page",
        "next",
        "previous",
        "message",
    ],
)


def _validate_request(serializer_class, data):
    serializer = serializer_class(data=data)
    if not serializer.is_valid():
        return None, Response(serializer.errors, status=400)
    return serializer.validated_data, None


class OptimizedDatasetView(APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=OptimizeDatasetListQuerySerializer,
        responses={
            200: OptimizeDatasetPaginatedResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def get(self, request, model_id, *args, **kwarg):
        try:
            filters = request.validated_query_data["filters"]

            model = get_object_or_404(
                scoped_ai_model_queryset(request).only("id"),
                id=model_id,
            )

            filter_dict = {"model": model}
            for filter_item in filters:
                filter_key = filter_item["key"]
                filter_value = filter_item["value"]
                if filter_item["operator"] == "between":
                    filter_dict[f"{filter_key}__gte"] = filter_value[0]
                    filter_dict[f"{filter_key}__lte"] = filter_value[1]
                else:
                    filter_dict[filter_key] = filter_value[0]

            optimized_dataset_queryset = scoped_optimize_dataset_queryset(
                request
            ).filter(**filter_dict)

            paginator = ExtendedPageNumberPagination()
            paginator.page_size = 15
            result_page = paginator.paginate_queryset(
                optimized_dataset_queryset, request
            )

            serializer = OptimizeDatasetSerializer(result_page, many=True)
            return paginator.get_paginated_response(serializer.data)

        except (AIModel.DoesNotExist, Http404):
            raise NotFound("AI model not found.") from None
        except NotFound:
            raise
        except Exception as e:
            logger.error(e)
            return GeneralMethods().internal_server_error_response(str(e))

    @validated_request(
        request_serializer=OptimizeDatasetMutationRequestSerializer,
        responses={
            200: OptimizeDatasetCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, model_id, *args, **kwargs):
        """Refused: a run optimized the events a model had logged, and that store
        is retired. The runs made before stay readable."""
        data = request.validated_data
        if str(data.get("model")) != str(model_id):
            return self._gm.bad_request("Payload model must match the URL model.")
        if not scoped_ai_model_queryset(request).filter(id=model_id).exists():
            raise NotFound("AI model not found.")
        if data.get("optimize_type") in (
            OptimizeDataset.OptimizeType.RAG_TEMPLATE,
            "RAG_PROMPT_TEMPLATE",
        ):
            return self._gm.bad_request(RAG_PROMPT_OPTIMIZATION_UNAVAILABLE)
        return self._gm.bad_request(EVENT_OPTIMIZATION_UNAVAILABLE)


class OptimizeDetailView(APIView):
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: OptimizeDatasetDetailResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, model_id, optimization_id):
        model = get_object_or_404(scoped_ai_model_queryset(request), id=model_id)
        optimized_dataset = get_object_or_404(
            scoped_optimize_dataset_queryset(request).filter(model=model),
            id=optimization_id,
        )

        serializer = OptimizeDatasetSerializer(optimized_dataset)

        return Response(
            {
                "status": "Success",
                "data": serializer.data,
            },
            status=200,
        )


def _scoped_optimization(request, model_id, optimization_id):
    model = get_object_or_404(scoped_ai_model_queryset(request), id=model_id)
    return get_object_or_404(
        scoped_optimize_dataset_queryset(request).filter(model=model),
        id=optimization_id,
    )


# The per-row results of a run were kept with the model's logged events, a store that
# is retired: these views check the request as before and answer that there are none.


class RightAnswerResultsView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=OptimizeDatasetPageRequestSerializer,
        responses={
            200: OPTIMIZE_DATASET_DYNAMIC_ROWS_RESPONSE_SCHEMA,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, model_id, optimization_id):
        _scoped_optimization(request, model_id, optimization_id)
        return _empty_page_response(request.validated_data["page"])


class TemplateResultsView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=ModelHubEmptyRequestSerializer,
        responses={
            200: OptimizeDatasetTemplateResultsResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, model_id, optimization_id, *args, **kwarg):
        try:
            optimization = _scoped_optimization(request, model_id, optimization_id)
        except Http404:
            raise NotFound("Optimization not found.") from None
        return Response(
            {"k_prompts": optimization.optimized_k_prompts or [], "results": []},
            status=200,
        )


class TemplateExploreView(APIView):
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=OptimizeDatasetPageRequestSerializer,
        responses={
            200: OPTIMIZE_DATASET_DYNAMIC_ROWS_RESPONSE_SCHEMA,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, model_id, optimization_id):
        _scoped_optimization(request, model_id, optimization_id)
        return _empty_page_response(request.validated_data["page"])


class OptimizeDatasetColumnConfig(APIView):
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: OptimizeDatasetColumnConfigResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, model_id):
        get_object_or_404(scoped_ai_model_queryset(request), id=model_id)
        user_organization = request_organization(request)
        user_workspace = request_workspace(request)

        column_config = scoped_column_config_for_identifier(
            request,
            ColumnConfig.TableName.OPTIMIZE_DATASET,
            f"{model_id}",
        )
        if column_config is None:
            column_config = ColumnConfig.objects.create(
                table_name=ColumnConfig.TableName.OPTIMIZE_DATASET,
                organization=user_organization,
                workspace=user_workspace,
                identifier=f"{model_id}",
                columns=optimize_table_columns,
            )

        column_serializer = ColumnConfigSerializer(column_config)

        return Response(
            {"columns": column_serializer.data["columns"], "status": "Success"}
        )

    @validated_request(
        request_serializer=OptimizeDatasetColumnConfigUpdateRequestSerializer,
        responses={
            200: OptimizeDatasetColumnConfigUpdateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, model_id):
        payload = request.validated_data

        get_object_or_404(scoped_ai_model_queryset(request), id=model_id)
        user_organization = request_organization(request)
        user_workspace = request_workspace(request)

        column_config = scoped_column_config_for_identifier(
            request,
            ColumnConfig.TableName.OPTIMIZE_DATASET,
            f"{model_id}",
        )
        if column_config is None:
            column_config = ColumnConfig.objects.create(
                table_name=ColumnConfig.TableName.OPTIMIZE_DATASET,
                organization=user_organization,
                workspace=user_workspace,
                identifier=f"{model_id}",
                columns=[],
            )

        column_config.columns = payload["columns"]

        column_config.save()

        return Response({"message": "Columns updated", "status": "Success"})


class OptimizeDatasetRightColumnConfig(APIView):
    permission_classes = [IsAuthenticated]

    def merge_metric_cols(self, existing_cols, metrics):
        input_dict = []
        for col in existing_cols:
            input_dict.append(col["value"])

        for metric in metrics:
            if f"{str(metric.id)}-old" not in input_dict:
                # Add the new metric if it doesn't exist in the input array
                existing_cols.append(
                    {
                        "label": f"(Old) {metric.name}",
                        "value": f"{str(metric.id)}-old",
                        "enabled": True,
                    }
                )
            if f"{str(metric.id)}-new" not in input_dict:
                # Add the new metric if it doesn't exist in the input array
                existing_cols.append(
                    {
                        "label": f"(New) {metric.name}",
                        "value": f"{str(metric.id)}-new",
                        "enabled": True,
                    }
                )

        return existing_cols

    @swagger_auto_schema(
        responses={
            200: OptimizeDatasetColumnConfigResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(
        self,
        request,
        model_id,
        optimization_id,
    ):
        model = get_object_or_404(scoped_ai_model_queryset(request), id=model_id)
        user_organization = request_organization(request)
        user_workspace = request_workspace(request)

        optimization = get_object_or_404(
            scoped_optimize_dataset_queryset(request).filter(model=model),
            id=optimization_id,
        )

        metrics = optimization.metrics.all()

        identifier = f"{model_id}-{optimization_id}-right-answers-explore"
        column_config = scoped_column_config_for_identifier(
            request,
            ColumnConfig.TableName.OPTIMIZE_DATASET_RIGHT_ANSWER,
            identifier,
        )
        if column_config is None:
            columns = get_right_answer_columns(metrics)
            column_config = ColumnConfig.objects.create(
                table_name=ColumnConfig.TableName.OPTIMIZE_DATASET_RIGHT_ANSWER,
                organization=user_organization,
                workspace=user_workspace,
                identifier=identifier,
                columns=columns,
            )
        else:
            column_config.columns = self.merge_metric_cols(
                column_config.columns, metrics
            )

        column_serializer = ColumnConfigSerializer(column_config)

        return Response(
            {"columns": column_serializer.data["columns"], "status": "Success"}
        )

    @validated_request(
        request_serializer=OptimizeDatasetColumnConfigUpdateRequestSerializer,
        responses={
            200: OptimizeDatasetColumnConfigUpdateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(
        self,
        request,
        model_id,
        optimization_id,
    ):
        payload = request.validated_data

        model = get_object_or_404(scoped_ai_model_queryset(request), id=model_id)
        get_object_or_404(
            scoped_optimize_dataset_queryset(request).filter(model=model),
            id=optimization_id,
        )
        user_organization = request_organization(request)
        user_workspace = request_workspace(request)

        identifier = f"{model_id}-{optimization_id}-right-answers-explore"
        column_config = scoped_column_config_for_identifier(
            request,
            ColumnConfig.TableName.OPTIMIZE_DATASET_RIGHT_ANSWER,
            identifier,
        )
        if column_config is None:
            column_config = ColumnConfig.objects.create(
                table_name=ColumnConfig.TableName.OPTIMIZE_DATASET_RIGHT_ANSWER,
                organization=user_organization,
                workspace=user_workspace,
                identifier=identifier,
                columns=[],
            )

        column_config.columns = payload["columns"]

        column_config.save()

        return Response({"message": "Columns updated", "status": "Success"})


class OptimizeDatasetPromptExploreColumnConfig(APIView):
    permission_classes = [IsAuthenticated]

    def merge_metric_cols(self, existing_cols, metrics, k_prompts):
        input_dict = []
        for col in existing_cols:
            input_dict.append(col["value"])

        for metric in metrics:
            for idx in range(len(k_prompts)):
                if f"{str(metric.id)}-{idx}" not in input_dict:
                    # Add the new metric if it doesn't exist in the input array
                    existing_cols.append(
                        {
                            "label": f"(T{idx + 1}) {metric.name}",
                            "value": f"{str(metric.id)}-{idx}",
                            "enabled": True,
                        }
                    )
            if f"{str(metric.id)}-original" not in input_dict:
                # Add the new metric if it doesn't exist in the input array
                existing_cols.append(
                    {
                        "label": f"(Original) {metric.name}",
                        "value": f"{str(metric.id)}-original",
                        "enabled": True,
                    }
                )

        return existing_cols

    @swagger_auto_schema(
        responses={
            200: OptimizeDatasetColumnConfigResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(
        self,
        request,
        model_id,
        optimization_id,
    ):
        model = get_object_or_404(scoped_ai_model_queryset(request), id=model_id)
        user_organization = request_organization(request)
        user_workspace = request_workspace(request)

        optimization = get_object_or_404(
            scoped_optimize_dataset_queryset(request).filter(model=model),
            id=optimization_id,
        )

        metrics = optimization.metrics.all()

        k_prompts = optimization.optimized_k_prompts or []

        identifier = f"{model_id}-{optimization_id}-prompt-template-explore"
        column_config = scoped_column_config_for_identifier(
            request,
            ColumnConfig.TableName.OPTIMIZE_DATASET_PROMPT_TEMPLATE_EXPLORE,
            identifier,
        )
        if column_config is None:
            columns = get_prompt_template_columns(metrics, k_prompts)
            column_config = ColumnConfig.objects.create(
                table_name=ColumnConfig.TableName.OPTIMIZE_DATASET_PROMPT_TEMPLATE_EXPLORE,
                organization=user_organization,
                workspace=user_workspace,
                identifier=identifier,
                columns=columns,
            )
        else:
            column_config.columns = self.merge_metric_cols(
                column_config.columns, metrics, k_prompts
            )

        column_serializer = ColumnConfigSerializer(column_config)

        return Response(
            {"columns": column_serializer.data["columns"], "status": "Success"}
        )

    @validated_request(
        request_serializer=OptimizeDatasetColumnConfigUpdateRequestSerializer,
        responses={
            200: OptimizeDatasetColumnConfigUpdateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(
        self,
        request,
        model_id,
        optimization_id,
    ):
        payload = request.validated_data

        model = get_object_or_404(scoped_ai_model_queryset(request), id=model_id)
        get_object_or_404(
            scoped_optimize_dataset_queryset(request).filter(model=model),
            id=optimization_id,
        )
        user_organization = request_organization(request)
        user_workspace = request_workspace(request)

        identifier = f"{model_id}-{optimization_id}-prompt-template-explore"
        column_config = scoped_column_config_for_identifier(
            request,
            ColumnConfig.TableName.OPTIMIZE_DATASET_PROMPT_TEMPLATE_EXPLORE,
            identifier,
        )
        if column_config is None:
            column_config = ColumnConfig.objects.create(
                table_name=ColumnConfig.TableName.OPTIMIZE_DATASET_PROMPT_TEMPLATE_EXPLORE,
                organization=user_organization,
                workspace=user_workspace,
                identifier=identifier,
                columns=[],
            )

        column_config.columns = payload["columns"]

        column_config.save()

        return Response({"message": "Columns updated", "status": "Success"})


class OptimizedDatasetKbView(CreateAPIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @validated_request(
        request_serializer=OptimizeDatasetKnowledgeBaseRequestSerializer,
        responses={
            200: OptimizeDatasetKnowledgeBaseCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        return self.create(request, *args, **kwargs)

    def create(self, request, *args, **kwargs):
        return self._gm.bad_request(RAG_PROMPT_OPTIMIZATION_UNAVAILABLE)


@temporal_activity(time_limit=3600, queue="default")
def rag_prompt_optimzer(optim_id):
    optim_obj = OptimizeDataset.objects.filter(id=optim_id).get()
    optim_obj.mark_as_failed(RAG_PROMPT_OPTIMIZATION_UNAVAILABLE)


class OptimizeDatasetList(ListAPIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    serializer_class = OptimizeDatasetKbSerializer
    queryset = OptimizeDataset.no_workspace_objects.none()

    def get_queryset(self):
        return scoped_optimize_dataset_queryset(self.request).filter(
            optimize_type=OptimizeDataset.OptimizeType.RAG_TEMPLATE
        )

    @swagger_auto_schema(
        responses={
            200: OptimizeDatasetKnowledgeBaseListResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def list(self, request, *args, **kwargs):
        try:
            # Fetch all OptimizeDataset instances
            queryset = self.get_queryset()
            serializer = self.get_serializer(queryset, many=True)

            return self._gm.success_response(serializer.data)
        except Exception as e:
            logger.exception(f"Error in starting knowledge base optimizer: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Failed to Start knowledge base optimizer {get_error_message('FAILED_TO_START_KB_OPTIMIZER')}"
            )


class OptimizeDatasetGet(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: OptimizeDatasetKnowledgeBaseDetailResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        }
    )
    def get(self, request, optim_id, *args, **kwargs):
        try:
            optimize_dataset = get_object_or_404(
                scoped_optimize_dataset_queryset(request).filter(
                    optimize_type=OptimizeDataset.OptimizeType.RAG_TEMPLATE
                ),
                id=optim_id,
            )
            data = {
                "name": optimize_dataset.name,
                "prompt": optimize_dataset.prompt,
                "knowledge_base_filters": optimize_dataset.knowledge_base_filters,
                "knowledge_base_metrics": optimize_dataset.knowledge_base_metrics,
                "variables": optimize_dataset.variables,
                "status": optimize_dataset.status,
                "optimized_k_prompts": optimize_dataset.optimized_k_prompts,
            }

            return self._gm.success_response(data)
        except Http404:
            raise NotFound("Optimization not found.") from None
        except Exception as e:
            logger.exception(f"Error in starting knowledge base optimizer: {str(e)}")
            return self._gm.internal_server_error_response(
                f"Failed to Start knowledge base optimizer {get_error_message('FAILED_TO_START_KB_OPTIMIZER')}"
            )
