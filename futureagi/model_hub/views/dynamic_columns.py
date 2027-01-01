import inspect
import json
import re
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from functools import partial, wraps
from typing import Any

import numpy as np
import structlog
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from agentic_eval.core.embeddings.embedding_manager import (
    model_manager,
)
from agentic_eval.core.embeddings.serving_client import (
    HUB_MODEL_ID_MESSAGE,
    HUB_MODEL_PROVIDERS,
    SERVING_UNAVAILABLE_MESSAGE,
    is_hub_model_id,
    require_serving,
    serving_available,
)
from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from agentic_eval.core_evals.fi_utils.custom_code_pause import (
    PAUSED_MESSAGE,
    custom_code_paused,
)
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from model_hub.models.api_key import ApiKey
from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    Dataset,
    Row,
)
from model_hub.models.openai_tools import Tools
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    AddApiColumnRequestSerializer,
    ClassifyColumnRequestSerializer,
    ConditionalColumnRequestSerializer,
    ExtractEntitiesRequestSerializer,
    ExtractJsonColumnRequestSerializer,
    OperationConfigResponseSerializer,
    PreviewDatasetOperationRequestSerializer,
    PythonCodeColumnRequestSerializer,
    RerunOperationRequestSerializer,
    RerunOperationResponseSerializer,
    VectorDBColumnRequestSerializer,
)
from model_hub.serializers.develop_dataset_contracts import (
    DynamicColumnCreateResponseSerializer,
    DynamicColumnMessageResponseSerializer,
    PreviewDatasetOperationResponseSerializer,
)
from model_hub.services import column_code
from model_hub.services.gateway_provider_keys import lookup_gateway_vendor_key
from model_hub.services.rerun_cells import (
    give_every_rerun_row_a_cell,
    prepare_source_rerun_cells,
)
from model_hub.throttles import CodeColumnThrottle, PlatformFeatureLimited
from model_hub.utils.api_column_errors import (
    UNEXPECTED_API_CALL_ERROR,
    ApiColumnCellError,
    classify_api_call_error,
    handled_api_column_error,
)
from model_hub.utils.api_column_request import (
    SECRET_NOT_FOUND_MESSAGE,
    VECTOR_DB_UNAVAILABLE_MESSAGE,
    VECTOR_DB_URL_SUB_TYPES,
    ApiColumnError,
    api_config_error,
    check_client_address,
    check_weaviate_address,
    conditional_api_config_error,
    dataset_for_cell,
    redirect_message,
    resolve_secret_value,
    response_text,
    sanitize_operation_metadata,
    scoped_secrets,
    send_api_request,
    vector_db_config_error,
)
from model_hub.utils.column_concurrency import bounded_concurrency
from model_hub.utils.json_path_resolver import parse_json_safely, resolve_json_path
from model_hub.utils.prompt_config import resolve_prompt_template_format
from model_hub.utils.utils import (
    contains_sql,
    remove_empty_text_from_messages,
)
from model_hub.utils.workspace_scope import request_organization
from model_hub.views.run_prompt import (
    LiteralSpeechMediaError,
    TemplateRenderError,
    populate_placeholders,
)
from model_hub.views.utils.disabled_code import (
    CODE_EXECUTION_DISABLED_TYPE,
    CONDITIONAL_OPERATION,
    EXECUTE_CODE_OPERATION,
    code_execution_disabled_message,
    code_refusal_applies,
    conditional_config_uses_code,
    custom_code_columns_enabled,
    operation_uses_code,
)

# Define a Celery task for running the evaluation
# Define a Celery task for running the evaluation
from tfc.telemetry import wrap_for_thread
from tfc.temporal import temporal_activity
from tfc.temporal.drop_in.decorator import _max_attempts
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import no_workspace_q
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

# =============================================================================
# Constants for batch processing
# =============================================================================
BATCH_SIZE = 500  # Number of cells to process in each batch for bulk operations
# The queue takes at most 2 MB of input per job, which is about 50,000 row ids.
# A larger selection is shared out over several jobs.
ROWS_PER_JOB = 20_000
# Longer than a column job with its retries: a cell that is Running for more
# than this belongs to no job.
RUNNING_CELL_LIFETIME = timedelta(hours=6)


def _invalid_embedding_config(embedding_config) -> bool:
    if embedding_config is None:
        return False
    if not isinstance(embedding_config, dict):
        return True
    provider = embedding_config.get("type")
    if provider is not None and not isinstance(provider, str):
        return True
    return provider in HUB_MODEL_PROVIDERS and not is_hub_model_id(
        embedding_config.get("model", "all-mpnet-base-v2")
    )


def _request_organization(request):
    return request_organization(request)


def _request_organization_id(request):
    organization = _request_organization(request)
    return getattr(organization, "id", organization)


def _request_workspace(request):
    return getattr(request, "workspace", None)


def _request_workspace_filter(
    request, field_name="workspace", *, organization_lookup="organization"
):
    organization = _request_organization(request)
    if organization is None or not hasattr(request, "workspace"):
        return Q(pk__in=[])

    workspace = _request_workspace(request)
    if not workspace:
        # Every workspace for an organization Admin or Owner, else none.
        return no_workspace_q(
            request,
            organization=organization,
            organization_lookup=organization_lookup,
        )

    if workspace.organization_id != organization.pk:
        return Q(pk__in=[])

    if getattr(workspace, "is_default", False):
        return (
            Q(**{field_name: workspace})
            | Q(
                **{
                    f"{field_name}__is_default": True,
                    f"{field_name}__organization_id": workspace.organization_id,
                }
            )
            | Q(**{f"{field_name}__isnull": True})
        )

    return Q(**{field_name: workspace})


def _request_dataset_queryset(request):
    organization_id = _request_organization_id(request)
    if organization_id is None:
        return Dataset.no_workspace_objects.none()
    return Dataset.no_workspace_objects.filter(organization_id=organization_id).filter(
        _request_workspace_filter(request)
    )


def _request_column_queryset(request):
    organization_id = _request_organization_id(request)
    if organization_id is None:
        return Column.objects.none()
    return Column.objects.filter(dataset__organization_id=organization_id).filter(
        _request_workspace_filter(
            request,
            field_name="dataset__workspace",
            organization_lookup="dataset__organization",
        )
    )


def _request_dataset(request, dataset_id):
    return _request_dataset_queryset(request).filter(id=dataset_id).first()


def _dataset_column(dataset, column_id):
    """Return a non-deleted column belonging to ``dataset``, else None."""
    if dataset is None or not column_id:
        return None
    try:
        parsed_id = uuid.UUID(str(column_id))
    except (ValueError, TypeError, AttributeError):
        return None
    return Column.objects.filter(id=parsed_id, dataset=dataset, deleted=False).first()


def _conditional_branch_column_ids_valid(config, dataset) -> bool:
    """Return False if any conditional branch names a column outside ``dataset``."""
    if not isinstance(config, list):
        return True
    for branch in config:
        if not isinstance(branch, dict):
            continue
        node_config = branch.get("branch_node_config")
        if not isinstance(node_config, dict):
            continue
        branch_cfg = node_config.get("config")
        if not isinstance(branch_cfg, dict):
            continue
        branch_col_id = branch_cfg.get("column_id")
        if branch_col_id and _dataset_column(dataset, branch_col_id) is None:
            return False
    return True


def _code_refusal(operation_type, conditional_config=None):
    """Why this deployment can't run the custom code of an operation, or None."""
    if code_refusal_applies(operation_type, conditional_config):
        return code_execution_disabled_message()
    if operation_uses_code(operation_type, conditional_config) and custom_code_paused():
        return PAUSED_MESSAGE
    return None


def _queue_column_job(job, *args, row_ids=None):
    """Queue a column job for the whole column, or for exactly ``row_ids``."""
    if row_ids is None:
        job.delay(*args)
        return
    for start in range(0, len(row_ids), ROWS_PER_JOB):
        job.delay(*args, row_ids=row_ids[start : start + ROWS_PER_JOB])


def _cells_of_run(column_id, row_ids):
    """The live cells a column job may change: all, or those of its rows."""
    cells = Cell.objects.filter(column_id=column_id, deleted=False)
    return cells if row_ids is None else cells.filter(row_id__in=row_ids)


def _status_after_run(column_id, job_failed):
    """How the column stands after a job that covered only some of its rows.

    The rows outside the run keep their results, so they count too.
    """
    cells = Cell.objects.filter(column_id=column_id, deleted=False, row__deleted=False)
    # Another run of this column is still busy. An older release can have left
    # cells Running for good, so only recent ones count.
    if cells.filter(
        status=CellStatus.RUNNING.value,
        updated_at__gte=timezone.now() - RUNNING_CELL_LIFETIME,
    ).exists():
        return StatusType.RUNNING
    # Of the jobs that finish, only these two kinds report failed cells in the
    # column's status; the others end Completed.
    counts_failures = Column.objects.filter(
        id=column_id,
        source__in=(SourceChoices.API_CALL.value, SourceChoices.VECTOR_DB.value),
    ).exists()
    if not job_failed and not (
        counts_failures and cells.filter(status=CellStatus.ERROR.value).exists()
    ):
        return StatusType.COMPLETED
    if cells.filter(status=CellStatus.PASS.value).exists():
        return StatusType.PARTIAL_COMPLETED
    return StatusType.FAILED


def _settle_column_run(column_id, row_ids, error=None):
    """Leave no cell of a finished job Running, and set the column's status."""
    unfinished = _cells_of_run(column_id, row_ids).filter(
        status=CellStatus.RUNNING.value
    )
    if error is None:
        # The job had nothing to compute from: the row has no source cell.
        unfinished.update(status=CellStatus.PASS.value)
        if row_ids is None:
            return  # The job itself set the status of the whole column.
    else:
        # Only the refusals of custom code are sentences for the reader.
        is_refusal = (
            isinstance(error, column_code.ColumnCodeSetupError)
            or getattr(error, "type", None) == CODE_EXECUTION_DISABLED_TYPE
        )
        reason = str(error) if is_refusal else column_code.STOPPED_REASON
        unfinished.update(
            status=CellStatus.ERROR.value,
            value_infos=json.dumps({"reason": reason}),
        )
    column = Column.objects.filter(id=column_id)
    with transaction.atomic():
        # Two jobs of one column that end together each see the other's cells
        # as they are, so the last one never leaves the column Running.
        column.select_for_update().first()
        status = _status_after_run(column_id, job_failed=error is not None)
        column.update(status=status.value)


def _settles_its_cells(job):
    """Every column job ends the same way, also when it fails.

    Its own cells don't stay Running, and the cells and the status of the rest
    of the column stay true.
    """
    signature = inspect.signature(job)

    @wraps(job)
    def run(*args, **kwargs):
        from tfc.logging.temporal.context import try_activity_info

        call = signature.bind(*args, **kwargs)
        call.apply_defaults()
        column_id = call.arguments["new_column_id"]
        row_ids = call.arguments["row_ids"]
        activity = try_activity_info()
        if row_ids is not None and activity is not None and activity.attempt > 1:
            # A retry repeats no call for a row that already has its answer.
            row_ids = [
                str(row_id)
                for row_id in _cells_of_run(column_id, row_ids)
                .filter(status=CellStatus.RUNNING.value)
                .values_list("row_id", flat=True)
            ]
            call.arguments["row_ids"] = row_ids
        try:
            job(*call.args, **call.kwargs)
        except Exception as error:
            will_retry = (
                activity is not None
                and activity.attempt < _max_attempts(job.__name__)
                and not getattr(error, "non_retryable", False)
            )
            if not will_retry:
                try:
                    _settle_column_run(column_id, row_ids, error=error)
                except Exception:
                    # The database can be why the job failed: raise that error.
                    logger.exception("column_run_not_settled", column_id=str(column_id))
            raise
        _settle_column_run(column_id, row_ids)

    return run


class AddVectorDBColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    organization_id = None

    def _get_api_key_for_provider(self, organization_id, workspace_id, provider):
        """The workspace's saved key for a provider, else its AI Gateway key."""
        api_key_entry = ApiKey.objects.filter(
            organization_id=organization_id,
            workspace_id=workspace_id,
            provider=provider,
        ).first()
        if api_key_entry:
            return api_key_entry.actual_key
        gateway_key = lookup_gateway_vendor_key(
            organization_id, provider, workspace_id=workspace_id
        )
        if not gateway_key:
            raise ValueError(
                f"API key not configured for {provider}. Please add your API key in settings."
            )
        return gateway_key

    @staticmethod
    def _secret_key(secret_id, dataset):
        """The stored key, looked up only among the secrets ``dataset`` may use;
        a secret owned elsewhere reads as missing."""
        return scoped_secrets(dataset).get(id=secret_id).actual_key

    def _query_vector_db(
        self, text_input, config, organization_id, workspace_id=None, dataset=None
    ):
        """Query vector database using text input. Qdrant and Weaviate
        columns are refused here, before any embedding or client call."""
        if config.get("sub_type") in VECTOR_DB_URL_SUB_TYPES:
            raise ValueError(VECTOR_DB_UNAVAILABLE_MESSAGE)
        require_serving()
        # 1. Set up the embedding model based on config
        embedding_config = config.get("embedding_config") or {}
        embedding_type = embedding_config.get("type", "")
        if embedding_type == "openai":
            api_key = self._get_api_key_for_provider(
                organization_id, workspace_id, "openai"
            )
            embedding_vector = model_manager.get_embeddings(
                text_input,
                "openai",
                embedding_config.get("model", "text-embedding-3-small"),
                model_params={"api_key": api_key},
            )
        elif embedding_type == "huggingface":
            api_key = self._get_api_key_for_provider(
                organization_id, workspace_id, "huggingface"
            )
            embedding_vector = model_manager.get_embeddings(
                text_input,
                "huggingface",
                embedding_config.get("model", "all-mpnet-base-v2"),
                model_params={"api_key": api_key},
            )
        elif embedding_type == "sentence_transformers":
            api_key = self._get_api_key_for_provider(
                organization_id, workspace_id, "huggingface"
            )
            embedding_vector = model_manager.get_embeddings(
                text_input,
                "sentence_transformers",
                embedding_config.get("model", "all-mpnet-base-v2"),
                model_params={"api_key": api_key},
            )
        else:
            raise ValueError(f"Unsupported embedding type: {embedding_type}")

        if isinstance(embedding_vector, str):
            embedding_vector = [embedding_vector]

        # Ensure the vector has 512 dimensions
        if isinstance(embedding_vector, list) or hasattr(embedding_vector, "tolist"):
            embedding_vector = np.array(
                embedding_vector
            )  # Convert to numpy array for processing
            embedding_vector = embedding_vector[
                : config.get("vector_length", 512)
            ]  # Truncate to 512 dimensions
            embedding_vector = (
                embedding_vector.tolist()
            )  # Convert back to list for Weaviat

        # 3. Initialize vector store based on type
        sub_type = config.get("sub_type")

        if sub_type == "pinecone":
            return self._query_pinecone(embedding_vector, config, dataset)

        elif sub_type == "qdrant":
            return self._query_qdrant(embedding_vector, config, dataset)

        elif sub_type == "weaviate":
            return self._query_weaviate(
                embedding_vector,
                text_input,
                config,
                organization_id,
                workspace_id,
                dataset=dataset,
            )

        else:
            raise ValueError(f"Unsupported vector database type: {sub_type}")

    def _query_pinecone(self, query, config, dataset=None):
        """
                {
            "indexName": "apicall2",
            "namespace": "garvit",
            "topK": 2,
            "queryKey": "vector",
            "embeddingConfig": {
                "model": "text-embedding-3-small",
                "type": "openai"
            },
            "key": "text",
            "concurrency": 2,
            "vectorLength": 512
        }

        """
        from tfc.utils.lazy_extras import load_extra

        Pinecone = load_extra("pinecone", "vectordb").Pinecone

        pc = Pinecone(api_key=self._secret_key(config["api_key"], dataset))
        index = pc.Index(config["index_name"])
        query_object = {}

        # Validate that query is not None or empty
        if not query or (isinstance(query, list) and len(query) == 0):
            raise ValueError("Query vector is empty or None")

        # Ensure query is a list of numbers
        if not isinstance(query, list):
            raise ValueError(f"Query must be a list, got {type(query)}")

        # Validate that all elements are numbers
        if not all(isinstance(x, int | float) for x in query):
            raise ValueError("All elements in query vector must be numbers")

        query_object["vector"] = query
        query_object["top_k"] = config["top_k"]
        query_object["namespace"] = config.get("namespace", "default")
        # Add include_metadata=True to get metadata
        query_object["include_metadata"] = True
        # Add include_values=True if you want vector values
        query_object["include_values"] = True

        results = index.query(**query_object)
        if not results["matches"]:
            return "No matches found"

        metadata_list = []
        for result in results["matches"]:
            metadata = result.get("metadata", {})
            if config.get("key"):
                metadata = metadata.get(config["key"])
            metadata_list.append(metadata)

        return metadata_list

    def _query_qdrant(self, query, config, dataset=None):
        """Query Qdrant vector database

                {
            "subType": "qdrant",
            "newColumnName": "valuss",
            "columnId": "dddb8ffb-1de1-4b98-a489-de6dd33eb884",
            "apiKey": "your-qdrant-api-key",
            "topK": 2,
            "embeddingConfig": {
                "model": "text-embedding-3-small",
                "type": "openai"
            },
            "concurrency": 2,
            "url": "https://0763e883-fc79-4636-a8e3-cdeb47f024be.us-east-1-0.aws.cloud.qdrant.io:6333",
            "collectionName": "mid",
            "key": "name",
            "vectorLength": 512
        }

                Args:
                    query: Vector to search for
                    config: Dictionary containing:
                        - api_key: Qdrant API key
                        - url: Qdrant instance URL (including port)
                        - collection_name: Name of collection to search
                        - top_k: Number of results to return (default: 1)
                        - query_key: Key for vector query (default: 'vector')

                Returns:
                    Dictionary containing search results and metadata
        """
        try:
            # Validate required config parameters
            required_params = ["api_key", "url", "collection_name"]
            missing_params = [p for p in required_params if not config.get(p)]
            if missing_params:
                raise ValueError(
                    f"Missing required parameters: {', '.join(missing_params)}"
                )

            # Initialize Qdrant client
            from tfc.utils.lazy_extras import load_extra

            QdrantClient = load_extra("qdrant_client", "vectordb").QdrantClient

            # The client resolves the host again when it connects, so this
            # narrows but does not fully close a DNS change in between.
            qdrant_url = check_client_address(config["url"])
            client = QdrantClient(
                url=qdrant_url,
                api_key=self._secret_key(config["api_key"], dataset),
            )
            # query=[0.2, 0.1, 0.9, 0.7]

            # Build search query
            query_object = {
                "collection_name": config["collection_name"],
                "query_vector": query,  # Qdrant expects 'query_vector' instead of 'vector'
                "limit": config.get("top_k", 5),  # Default to 1 if not specified
                "with_payload": True,  # Always get metadata
                "with_vectors": False,  # Don't return vectors by default for efficiency
            }

            # Execute search
            results = client.search(**query_object)

            if not results:
                return "No matches found"

            metadata_list = []
            for result in results:
                metadata = result.payload
                if config.get("key"):
                    metadata = metadata.get(config.get("key"))
                metadata_list.append(metadata)
            return metadata_list

        except ApiColumnError:
            raise
        except Exception as e:
            raise ValueError(f"Failed to query Qdrant: {e}") from e

    def get_client(
        self,
        config,
        organization_id,
        workspace_id=None,
        use_hybrid=False,
        dataset=None,
    ):
        from tfc.utils.lazy_extras import load_extra

        weaviate = load_extra("weaviate", "vectordb")
        AuthApiKey = weaviate.AuthApiKey

        embedding_config = config.get("embedding_config") or {}
        embedding_type = embedding_config.get("type", "")
        key = None
        if embedding_type:
            key = self._get_api_key_for_provider(
                organization_id, workspace_id, embedding_type
            )

        auth = AuthApiKey(api_key=self._secret_key(config["api_key"], dataset))
        connect_kwargs = {"auth_client_secret": auth}
        if key and use_hybrid:
            connect_kwargs["additional_headers"] = {"X-OpenAI-Api-Key": key}

        # The client resolves both its hosts again when it connects, so this
        # narrows but does not fully close a DNS change in between.
        cluster_url = check_weaviate_address(config["url"])
        return weaviate.connect_to_wcs(
            cluster_url=cluster_url,
            auth_credentials=auth,
            # additional_headers=additional_headers or None
        )

    def _query_weaviate(
        self,
        query,
        text_input,
        config,
        organization_id,
        workspace_id=None,
        dataset=None,
    ):
        try:
            client = self.get_client(
                config,
                organization_id,
                workspace_id,
                config.get("search_type") == "hybrid",
                dataset=dataset,
            )

            search_type = config.get("search_type", "semantic_search")
            limit = config.get("top_k", 5)
            class_name = config["collection_name"]
            return_field = config.get("key")

            if search_type == "hybrid" and text_input:
                resp = (
                    client.query.get(class_name, [return_field])
                    .with_hybrid(query=text_input, alpha=0.5)
                    .with_limit(limit)
                    .do()
                )
            else:
                if not query:
                    raise ValueError("Vector query is required for semantic search")
                resp = (
                    client.query.get(class_name, [return_field])
                    .with_near_vector(
                        {"vector": query, "certainty": config.get("certainty", 0.0)}
                    )
                    .with_limit(limit)
                    .do()
                )

            data = resp.get("data", {})
            hits = data.get("Get", {}).get(class_name, [])
            if not hits:
                err = resp.get("errors", [{}])[0].get("message", "No results")
                return err

            results = [
                (
                    m.get(return_field)
                    if return_field
                    else {k: v for k, v in m.items() if k not in ("id", "_additional")}
                )
                for m in hits
            ]
            return results

        except ApiColumnError:
            raise
        except Exception as e:
            raise ValueError(f"Failed to query Weaviate: {e}") from e

    def _process_row(self, row, column, config, organization_id, workspace_id=None):
        try:
            input_cell = Cell.objects.get(row=row, column=column)
            query = input_cell.value
            result_info = self._query_vector_db(
                query, config, organization_id, workspace_id, dataset=row.dataset
            )
            return result_info, {}
        except Exception as e:
            # One structured call: a positional arg with no %s in the event
            # made the logger itself raise and replace this row's reason.
            logger.exception("vector_db_row_failed", error=str(e))
            return str(e), {"reason": str(e)}

    @validated_request(
        request_serializer=VectorDBColumnRequestSerializer,
        responses={
            200: DynamicColumnCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            config = request.validated_data
            organization_id = _request_organization_id(request)
            self.organization_id = organization_id
            column_id = config.get("column_id")
            new_column_name = config.get("new_column_name", "Vector DB Result")
            concurrency = config.get("concurrency", 5)

            if not all([column_id, config.get("sub_type"), config.get("api_key")]):
                return self._gm.bad_request(
                    get_error_message("MISSING_COLUMN_ID_SUB_TYPE_AND_API_KEY")
                )

            if _invalid_embedding_config(config.get("embedding_config")):
                return self._gm.bad_request(HUB_MODEL_ID_MESSAGE)

            address_error = vector_db_config_error(config)
            if address_error:
                return self._gm.bad_request(address_error)

            if not serving_available():
                return self._gm.bad_request(SERVING_UNAVAILABLE_MESSAGE)

            dataset = _request_dataset(request, dataset_id)
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            input_column = (
                Column.objects.filter(id=column_id, dataset=dataset, deleted=False)
                .select_related("dataset")
                .first()
            )
            if not input_column:
                return self._gm.not_found(get_error_message("COLUMN_NOT_FOUND"))

            if Column.objects.filter(
                name=new_column_name, dataset=dataset, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            scoped_secret = _resolve_scoped_vector_db_secret(
                dataset, config.get("api_key")
            )
            if not scoped_secret:
                return self._gm.bad_request("Invalid vector database secret reference.")

            new_column = Column.objects.create(
                name=new_column_name,
                data_type=DataTypeChoices.ARRAY.value,
                source=SourceChoices.VECTOR_DB.value,
                dataset=dataset,
                metadata={
                    "sub_type": config["sub_type"],
                    "collection_name": config.get("collection_name"),
                    "url": config.get("url"),
                    "search_type": config.get("search_type"),
                    "key": config.get("key"),
                    "limit": config.get("limit", 1),
                    "index_name": config.get("index_name"),
                    "top_k": config.get("top_k", 1),
                    "namespace": config.get("namespace"),
                    "api_key": str(scoped_secret.id),
                    "embedding_config": config.get("embedding_config"),
                    "column_id": str(column_id),
                    "concurrency": concurrency,
                    "query_key": config.get("query_key"),
                    "vector_length": config.get("vector_length"),
                },
            )

            column_order = dataset.column_order or []
            column_order.append(str(new_column.id))

            column_config = dataset.column_config or {}
            column_config[str(new_column.id)] = {"is_visible": True, "is_frozen": None}

            dataset.column_order = column_order
            dataset.column_config = column_config
            dataset.save(update_fields=["column_order", "column_config"])

            # Ensure config is JSON serializable (validated_data may contain UUIDs)
            serializable_config = json.loads(json.dumps(config, default=str))
            Column.objects.filter(id=new_column.id).update(
                status=StatusType.RUNNING.value
            )

            add_vector_db_column_async.delay(
                serializable_config,
                dataset.id,
                concurrency,
                str(input_column.id),
                organization_id,
                new_column.id,
                str(_request_workspace(request).id)
                if _request_workspace(request)
                else None,
            )

            return self._gm.success_response(
                {
                    "message": "Vector DB column created successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except Exception as e:
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                pass
            logger.exception(f"Error in creating vector db column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_VECTOR_DB_COLUMN")
            )


class ExtractJsonColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _process_cell(self, cell, json_key):
        """Process a single cell and extract JSON value.

        Raises exceptions on error to let the async task handle error status.
        """
        from model_hub.services.extract_json_cell import extract_json_value

        return extract_json_value(cell.value, json_key)

    @validated_request(
        request_serializer=ExtractJsonColumnRequestSerializer,
        responses={
            200: DynamicColumnCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            data = request.validated_data
            column_id = data.get("column_id")
            json_key = data.get("json_key")
            new_column_name = data.get("new_column_name")
            concurrency = data.get("concurrency", 5)  # Default to 5 concurrent workers

            if not all([column_id, json_key]):
                return self._gm.bad_request(
                    get_error_message("MISSING_COLUMN_ID_AND_JSON_KEY")
                )

            # Validate max_workers
            try:
                concurrency = int(concurrency)
                if concurrency < 1:
                    return self._gm.bad_request(
                        get_error_message("CONCURRENCY_NOT_POSITIVE")
                    )
            except ValueError:
                return self._gm.bad_request(get_error_message("CONCURRENCY_INVALID"))

            dataset = _request_dataset(request, dataset_id)
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            if Column.objects.filter(
                name=new_column_name, dataset=dataset, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            # Get source column with related dataset (optimization: select_related)
            source_column = (
                Column.objects.select_related("dataset")
                .filter(id=column_id, dataset=dataset, deleted=False)
                .first()
            )
            if not source_column:
                return self._gm.not_found(get_error_message("COLUMN_NOT_FOUND"))

            # Use transaction for atomic column creation and dataset update
            with transaction.atomic():
                # Create new column
                new_column = Column.objects.create(
                    name=new_column_name or f"{source_column.name}_{json_key}",
                    data_type=DataTypeChoices.TEXT.value,
                    source=SourceChoices.EXTRACTED_JSON.value,
                    dataset=dataset,
                    metadata={
                        "column_id": str(source_column.id),
                        "json_key": json_key,
                        "concurrency": concurrency,
                    },
                )

                # Update dataset's column order and config
                column_order = dataset.column_order or []
                column_order.append(str(new_column.id))

                column_config = dataset.column_config or {}
                column_config[str(new_column.id)] = {
                    "is_visible": True,
                    "is_frozen": None,
                }

                dataset.column_order = column_order
                dataset.column_config = column_config
                dataset.save(update_fields=["column_order", "column_config"])
            Column.objects.filter(id=new_column.id).update(
                status=StatusType.RUNNING.value
            )
            extract_json_async.delay(
                column_id, json_key, concurrency, dataset.id, new_column.id
            )

            return self._gm.success_response(
                {
                    "message": "New column created successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except Exception as e:
            # If an error occurs, clean up the partially created column
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                pass
            logger.exception(f"Error in creation of json column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_JSON_COLUMN")
            )


class ClassifyColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _classify_cell(self, cell, labels, model):
        """Classify a single cell's content into one of the given labels"""
        try:
            close_old_connections()
            if not cell.value:
                return None, None

            prompt = (
                f"Classify the following text into exactly one of these labels: {', '.join(labels)}.\n\n"
                f"Text: {cell.value}\n\n"
                f"Strictly return only the label, nothing else."
            )

            run_prompt = RunPrompt(
                model=model,
                organization_id=cell.column.dataset.organization.id,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,  # Lower temperature for more consistent results
                frequency_penalty=0.0,  # Default frequency penalty
                presence_penalty=0.0,  # Default presence penalty
                max_tokens=4000,  # Default max tokens
                top_p=1.0,  # Default top_p
                response_format={},  # Default response format
                tool_choice=None,  # Default tool choice
                tools=[],  # Default tools
                output_format="string",  # Default output format
                workspace_id=(
                    cell.column.dataset.workspace.id
                    if cell.column.dataset.workspace
                    else None
                ),
            )

            classification, value_infos = run_prompt.litellm_response()
            # Clean up response and verify it's in labels
            classification = classification.strip().lower()
            return (
                (
                    classification
                    if classification in [label.lower() for label in labels]
                    else None
                ),
                value_infos,
            )

        except Exception as e:
            logger.exception(f"Error classifying cell: {str(e)}")
            return str(e), {"reason": str(e)}
        finally:
            close_old_connections()

    @validated_request(
        request_serializer=ClassifyColumnRequestSerializer,
        responses={
            200: DynamicColumnCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            data = request.validated_data
            column_id = data.get("column_id")
            labels = data.get("labels", [])
            model = data.get("language_model_id", "gpt-4o")
            concurrency = data.get("concurrency", 5)
            new_column_name = data.get("new_column_name")

            # Validation
            if not column_id or not labels:
                return self._gm.bad_request(
                    get_error_message("MISSING_COLUMN_ID_AND_LABELS")
                )

            if not isinstance(labels, list) or len(labels) < 2:
                return self._gm.bad_request(get_error_message("LABELS_LIST_NOT_VALID"))

            dataset = _request_dataset(request, dataset_id)
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            # Get source column with related dataset (optimization: select_related)
            source_column = (
                Column.objects.select_related("dataset")
                .filter(id=column_id, dataset=dataset, deleted=False)
                .first()
            )
            if not source_column:
                return self._gm.not_found(get_error_message("COLUMN_NOT_FOUND"))

            if Column.objects.filter(
                name=new_column_name, dataset=dataset, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            # Use transaction for atomic column creation and dataset update
            with transaction.atomic():
                # Create new column
                new_column = Column.objects.create(
                    name=new_column_name or f"{source_column.name}_classification",
                    data_type=DataTypeChoices.TEXT.value,
                    source=SourceChoices.CLASSIFICATION.value,
                    dataset=dataset,
                    metadata={
                        "labels": labels,
                        "language_model_id": model,
                        "column_id": str(column_id),
                        "concurrency": concurrency,
                    },
                )

                # Update dataset's column order and config
                column_order = dataset.column_order or []
                column_order.append(str(new_column.id))

                column_config = dataset.column_config or {}
                column_config[str(new_column.id)] = {
                    "is_visible": True,
                    "is_frozen": None,
                }

                dataset.column_order = column_order
                dataset.column_config = column_config
                dataset.save(update_fields=["column_order", "column_config"])

            Column.objects.filter(id=new_column.id).update(
                status=StatusType.RUNNING.value
            )
            classify_column_async.delay(
                column_id, labels, model, concurrency, dataset.id, new_column.id
            )

            return self._gm.success_response(
                {
                    "message": "Classification column created successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except Exception as e:
            # Cleanup on error
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                pass
            logger.exception(f"Error in creating the classification column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_CLASSIFY_COLUMN")
            )


class ExtractEntitiesView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _extract_entities(self, cell, instruction, model):
        """Extract entities from a single cell's content based on instruction"""
        try:
            close_old_connections()
            if not cell.value:
                return None, None

            prompt = f"""
            You are an AI assistant tasked with extracting entities from a given text based on a specific instruction. Your goal is to accurately identify and list the entities that match the given criteria. Follow these steps carefully:

1. First, you will be given an instruction for entity extraction. This instruction will guide what kind of entities you need to identify. Pay close attention to it:

<instruction>
{instruction}
</instruction>

2. Next, you will be presented with a text to analyze. Read through this text carefully, keeping the extraction instruction in mind:

<text>
{cell.value}
</text>

3. Extract the entities from the text according to the given instruction. Be thorough and accurate in your extraction.

4. Format your response as a JSON array of strings. Each entity you extract should be a separate string within this array.

5. Your output should strictly adhere to this format:
['entity1', 'entity2', 'entity3', ...]

6. Do not include any explanations, comments, or additional information. Your response should consist solely of the JSON array.

7. If no entities are found that match the instruction, return an empty array: []

8. Before finalizing your response, double-check the following:
   - Have you extracted all relevant entities according to the instruction?
   - Is your output formatted correctly as a JSON array of strings?
   - Have you removed any explanations or additional text?


9. Output your final response, ensuring it meets all the above requirements.

Remember, accuracy and adherence to the specified format are crucial. Your task is complete once you have provided the correctly formatted JSON array of extracted entities.

            """

            run_prompt = RunPrompt(
                model=model,
                organization_id=cell.column.dataset.organization.id,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,
                frequency_penalty=0.0,
                presence_penalty=0.0,
                max_tokens=4000,
                top_p=1.0,
                response_format={},
                tool_choice=None,
                tools=[],
                output_format="array",
                workspace_id=(
                    cell.column.dataset.workspace.id
                    if cell.column.dataset.workspace
                    else None
                ),
            )

            entities, value_infos = run_prompt.litellm_response()

            # Ensure the response is a valid array
            if isinstance(entities, list):
                return json.dumps(entities), value_infos
            elif isinstance(entities, dict) and "entities" in entities:
                return json.dumps(entities["entities"]), value_infos
            else:
                return None, None

        except Exception as e:
            logger.exception(f"Error extracting entities: {str(e)}")
            return str(e), {"reason": str(e)}
        finally:
            close_old_connections()

    @validated_request(
        request_serializer=ExtractEntitiesRequestSerializer,
        responses={
            200: DynamicColumnMessageResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            data = request.validated_data
            column_id = data.get("column_id")
            instruction = data.get("instruction")
            model = data.get("language_model_id", "gpt-4o")
            concurrency = data.get("concurrency", 5)
            new_column_name = data.get("new_column_name")

            # Validation
            if not all([column_id, instruction]):
                return self._gm.bad_request(
                    get_error_message("MISSING_COLUMN_ID_AND_INSTRUCTIONS")
                )

            dataset = _request_dataset(request, dataset_id)
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            # Get source column
            source_column = Column.objects.filter(
                id=column_id, dataset=dataset, deleted=False
            ).first()
            if not source_column:
                return self._gm.not_found(get_error_message("COLUMN_NOT_FOUND"))

            if Column.objects.filter(
                name=new_column_name, dataset=dataset, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            # Create new column
            new_column = Column.objects.create(
                name=new_column_name or f"{source_column.name}_entities",
                data_type=DataTypeChoices.ARRAY.value,
                source=SourceChoices.EXTRACTED_ENTITIES.value,
                dataset=dataset,
                metadata={
                    "instruction": instruction,
                    "language_model_id": model,
                    "column_id": str(column_id),
                    "concurrency": concurrency,
                },
            )

            # Update dataset's column order and config
            column_order = dataset.column_order or []
            column_order.append(str(new_column.id))

            column_config = dataset.column_config or {}
            column_config[str(new_column.id)] = {"is_visible": True, "is_frozen": None}

            dataset.column_order = column_order
            dataset.column_config = column_config
            dataset.save()
            Column.objects.filter(id=new_column.id).update(
                status=StatusType.RUNNING.value
            )

            extract_async.delay(
                column_id, instruction, model, concurrency, dataset.id, new_column.id
            )

            return self._gm.success_response(
                {
                    "message": "Entity extraction completed successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except Exception as e:
            # Cleanup on error
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                pass
            logger.exception(f"Error in extracting the entities: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_EXTRACT_ENTITY")
            )


class AddApiColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @staticmethod
    def _resolve_cell_value(variable_id, row):
        """Resolve a column reference (UUID, optionally followed by a JSON path) to its value."""
        variable_id = variable_id.strip()
        base_col_id = variable_id
        json_path = None
        if len(variable_id) > 36 and variable_id[36] in (".", "["):
            base_col_id = variable_id[:36]
            json_path = variable_id[37:] if variable_id[36] == "." else variable_id[36:]

        cell = Cell.objects.get(column__id=base_col_id, row=row)
        if json_path and cell.value is not None:
            parsed, is_valid = parse_json_safely(cell.value)
            if is_valid:
                return resolve_json_path(parsed, json_path)
        return cell.value

    def _replace_variables(self, value, row):
        """Replace variables in a string with actual cell values"""
        if isinstance(value, str) and re.search(r"\{{.*?\}}", value):
            matches = re.findall(r"\{{(.*?)\}}", value)
            for match in matches:
                try:
                    cell_value = self._resolve_cell_value(match, row)
                    value = value.replace(
                        f"{{{{{match}}}}}",
                        str(cell_value) if cell_value is not None else "",
                    )
                except Exception as e:
                    logger.error(f"Error replacing variable: {str(e)}")
        return value

    def _make_api_call(self, cell, config, dataset=None, raise_errors=False):
        """Make API call for a single cell and return the result.

        Secrets resolve only within ``dataset`` (the cell's dataset when not
        given), and the request goes only to a checked public address. With
        ``raise_errors``, a refused address, an unresolved host or a missing
        secret raises ``ApiColumnError`` so the caller can mark the cell as an
        error; otherwise its message is returned as the value.
        """

        def secret_value(secret_id):
            scope = dataset if dataset is not None else dataset_for_cell(cell)
            return resolve_secret_value(secret_id, scope)

        # Set once the request returns, so a later failure reads as a bad response.
        response = None
        try:
            # Process parameters
            processed_params = {}
            raw_params = config.get("params") or {}
            if isinstance(raw_params, dict):
                for param_name, param_config in raw_params.items():
                    if not isinstance(param_config, dict):
                        processed_params[param_name] = (
                            self._replace_variables(param_config, cell.row)
                            if isinstance(param_config, str)
                            and "{{" in param_config
                            and cell
                            and cell.row
                            else param_config
                        )
                        continue
                    param_type = param_config.get("type")
                    param_val = param_config.get("value")
                    if param_type == "PlainText":
                        processed_params[param_name] = param_val
                    elif param_type == "Secret":
                        processed_params[param_name] = secret_value(param_val)
                    elif param_type == "Variable":
                        try:
                            if isinstance(param_val, str) and "{{" in param_val:
                                processed_params[param_name] = self._replace_variables(
                                    param_val, cell.row
                                )
                            else:
                                processed_params[param_name] = (
                                    self._resolve_cell_value(param_val, cell.row) or ""
                                )
                        except Exception as e:
                            logger.error(f"Error replacing variable: {str(e)}")

            # Process headers
            processed_headers = {}
            raw_headers = config.get("headers") or {}
            if isinstance(raw_headers, dict):
                for header_name, header_config in raw_headers.items():
                    if not isinstance(header_config, dict):
                        processed_headers[header_name] = (
                            self._replace_variables(header_config, cell.row)
                            if isinstance(header_config, str)
                            and "{{" in header_config
                            and cell
                            and cell.row
                            else header_config
                        )
                        continue
                    header_type = header_config.get("type")
                    header_val = header_config.get("value")
                    if header_type == "PlainText":
                        processed_headers[header_name] = header_val
                    elif header_type == "Secret":
                        processed_headers[header_name] = secret_value(header_val)
                    elif header_type == "Variable":
                        try:
                            if isinstance(header_val, str) and "{{" in header_val:
                                processed_headers[header_name] = (
                                    self._replace_variables(header_val, cell.row)
                                )
                            else:
                                processed_headers[header_name] = (
                                    self._resolve_cell_value(header_val, cell.row)
                                )
                        except Exception as e:
                            logger.error(f"Error replacing variable: {str(e)}")

            # Process body if it exists
            body = {}
            if "body" in config:
                raw_body = config["body"]
                if isinstance(raw_body, str):
                    if cell and cell.row:
                        raw_body = self._replace_variables(raw_body, cell.row)
                    try:
                        body = json.loads(raw_body)
                    except (json.JSONDecodeError, ValueError, TypeError):
                        body = raw_body
                else:
                    for key, values in raw_body.items():
                        if not cell:
                            body[key] = values
                        else:
                            body[key] = self._replace_variables(values, cell.row)

            # Process URL — apply variable substitution if a cell/row is available
            url = config["url"]
            if cell and cell.row:
                url = self._replace_variables(url, cell.row)

            # Make the API call (checked address, redirects not followed)
            response = send_api_request(
                method=config["method"],
                url=url,
                params=processed_params,
                headers=processed_headers,
                body=body,
            )
            if 300 <= response.status_code < 400:
                return redirect_message(response.status_code), {
                    "response_status": response.status_code
                }
            if response.status_code >= 400:
                reason = (getattr(response, "reason", None) or "").strip()
                detail = f" ({reason})" if reason else ""
                message = (
                    f"API request failed with status {response.status_code}{detail}."
                )
                if raise_errors:
                    raise ApiColumnError(message)
                http_error = ApiColumnCellError(
                    "http_error", message, response.status_code
                )
                logger.warning(
                    "api_column_call_failed",
                    reason=http_error.code,
                    error_type="HTTPError",
                    status_code=http_error.status_code,
                )
                return http_error.message, http_error.value_infos()
            text = response_text(response)

            # Process response based on output_type
            if config["output_type"] == "string":
                return str(text), {"response_status": response.status_code}
            elif config["output_type"] == "object":
                return json.loads(text), {"response_status": response.status_code}
            elif config["output_type"] == "array":
                return json.dumps(json.loads(text)), {
                    "response_status": response.status_code
                }
            elif config["output_type"] == "number":
                return str(text), {"response_status": response.status_code}
            else:
                return text, {"response_status": response.status_code}

        except ApiColumnError as e:
            if raise_errors:
                raise
            error = handled_api_column_error(e)
            return error.message, error.value_infos()
        except Exception as exc:
            # A handled per-cell failure: never log or return str(exc), whose
            # text can hold the request URL with resolved Secret params.
            classified = classify_api_call_error(
                exc, after_response=response is not None
            )
            if classified is None:
                logger.exception(
                    "api_column_call_unexpected_error", error_type=type(exc).__name__
                )
                classified = UNEXPECTED_API_CALL_ERROR
            else:
                logger.warning(
                    "api_column_call_failed",
                    reason=classified.code,
                    error_type=type(exc).__name__,
                    status_code=classified.status_code,
                )
            return classified.message, classified.value_infos()

    @validated_request(
        request_serializer=AddApiColumnRequestSerializer,
        responses={
            200: DynamicColumnCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            data = request.validated_data
            column_name = data.get("column_name")
            config = data.get("config")  # URL, method, params, headers, body
            concurrency = data.get("concurrency", 5)

            if not all([column_name, config]):
                return self._gm.bad_request(
                    get_error_message("MISSING_COLUMN_NAME_AND_CONFIG")
                )

            # Validate config
            required_fields = ["url", "method", "output_type"]
            if not all(field in config for field in required_fields):
                return self._gm.bad_request(
                    f"Config must include: {', '.join(required_fields)}"
                )

            dataset = _request_dataset(request, dataset_id)
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            config_error = api_config_error(config, dataset)
            if config_error:
                return self._gm.bad_request(config_error)

            if Column.objects.filter(
                name=column_name, dataset=dataset, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            # Create new column
            new_column = Column.objects.create(
                name=column_name,
                data_type=DataTypeChoices.TEXT.value,  # You might want to make this configurable
                source=SourceChoices.API_CALL.value,
                dataset=dataset,
                metadata={
                    "url": config["url"],
                    "method": config["method"],
                    "output_type": config["output_type"],
                    "params": config.get("params", {}),
                    "headers": config.get("headers", {}),
                    "body": config.get("body", {}),
                    "concurrency": concurrency,
                },
            )

            # Update dataset's column order and config
            column_order = dataset.column_order or []
            column_order.append(str(new_column.id))

            column_config = dataset.column_config or {}
            column_config[str(new_column.id)] = {"is_visible": True, "is_frozen": None}

            dataset.column_order = column_order
            dataset.column_config = column_config
            dataset.save(update_fields=["column_order", "column_config"])
            Column.objects.filter(id=new_column.id).update(
                status=StatusType.RUNNING.value
            )
            add_api_column_async.delay(config, dataset.id, concurrency, new_column.id)

            return self._gm.success_response(
                {
                    "message": "API column created successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except Exception as e:
            # Clean up on error
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                pass
            logger.exception(f"Error in creating the api column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_API_COLUMN")
            )


class ExecutePythonCodeView(PlatformFeatureLimited, APIView):
    platform_throttle = CodeColumnThrottle
    always_runs_code = True
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _execute_python_code(self, row, code):
        """Execute restricted Python code for a single row

        WARNING: This executes user-provided code. Use with caution and only
        for trusted users. Consider implementing proper sandboxing.
        """
        try:
            if not custom_code_columns_enabled():
                return None, {"reason": code_execution_disabled_message()}
            if custom_code_paused():
                return None, {"reason": PAUSED_MESSAGE}
            if contains_sql(code):
                return "Raw SQL queries are not allowed in Python code.", {
                    "reason": "Raw SQL queries are not allowed in Python code."
                }

            # Additional security checks - use word boundaries to avoid false positives
            # (e.g., "diagnosis" contains "os" but is not dangerous)
            dangerous_patterns = [
                r"\bimport\s+os\b",
                r"\bfrom\s+os\b",
                r"\bimport\s+sys\b",
                r"\bfrom\s+sys\b",
                r"\bimport\s+subprocess\b",
                r"\bfrom\s+subprocess\b",
                r"\beval\s*\(",
                r"\bexec\s*\(",
                r"__import__\s*\(",
                r"\bopen\s*\(",
                r"\bcompile\s*\(",
                r"\bglobals\s*\(",
                r"\blocals\s*\(",
                r"\bgetattr\s*\(",
                r"\bsetattr\s*\(",
                r"\bdelattr\s*\(",
            ]
            for pattern in dangerous_patterns:
                if re.search(pattern, code):
                    return f"Dangerous pattern '{pattern}' detected in code.", {
                        "reason": "Code contains potentially dangerous pattern for security reasons."
                    }

            # Fetch cells for the row with column names
            cells = Cell.objects.filter(row=row, deleted=False).select_related("column")

            # Create kwargs from cell data
            kwargs = {cell.column.name: cell.value for cell in cells}

            # Run user code in the sandbox; main(**kwargs) receives row values.
            from agentic_eval.core_evals.fi_utils.sandbox import (
                execute_sandboxed_python,
            )

            sandbox_result = execute_sandboxed_python(
                code=code,
                input_data=kwargs,
                timeout=30,
                raw_result=True,
            )

            if (
                not isinstance(sandbox_result, dict)
                or sandbox_result.get("status") != "success"
            ):
                reason = (
                    sandbox_result.get("data")
                    if isinstance(sandbox_result, dict)
                    else "Sandboxed execution failed."
                )
                return str(reason), {"reason": str(reason)}

            result = sandbox_result.get("data")

            return str(result), None

        except Exception as e:
            traceback.format_exc()
            return str(e), {"reason": str(e)}

    @validated_request(
        request_serializer=PythonCodeColumnRequestSerializer,
        responses={
            200: DynamicColumnCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            data = request.validated_data
            code = data.get("code")
            new_column_name = data.get("new_column_name")
            concurrency = data.get("concurrency", 5)

            # Validation
            if not all([code]):
                return self._gm.bad_request(get_error_message("CODE_MISSING"))

            dataset = _request_dataset(request, dataset_id)
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            if code_refusal_applies("execute_code"):
                return self._gm.bad_request(code_execution_disabled_message())
            if custom_code_paused():
                return self._gm.bad_request(PAUSED_MESSAGE)

            if Column.objects.filter(
                name=new_column_name, dataset=dataset, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            # Create new column
            new_column = Column.objects.create(
                name=new_column_name if new_column_name else "Python Code Output",
                data_type=DataTypeChoices.TEXT.value,
                source=SourceChoices.PYTHON_CODE.value,
                dataset=dataset,
                metadata={"code": code, "concurrency": concurrency},
            )

            # Update dataset's column order and config
            column_order = dataset.column_order or []
            column_order.append(str(new_column.id))

            column_config = dataset.column_config or {}
            column_config[str(new_column.id)] = {"is_visible": True, "is_frozen": None}

            dataset.column_order = column_order
            dataset.column_config = column_config
            dataset.save(update_fields=["column_order", "column_config"])
            Column.objects.filter(id=new_column.id).update(
                status=StatusType.RUNNING.value
            )
            execute_python_code_async.delay(
                code, dataset.id, concurrency, new_column.id
            )

            return self._gm.success_response(
                {
                    "message": "Python code execution completed successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except Exception as e:
            # Cleanup on error
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                pass
            logger.exception(f"Error in execution of code: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_EXECUTE_CODE")
            )


def _resolve_branch_tools(tools, dataset):
    """Turn tool id references into OpenAI tool definitions.

    Inline function definitions pass through. Every referenced tool must exist
    in the dataset's organization and workspace scope, otherwise ValueError.
    """
    if not tools:
        return []

    error_message = "One or more tools are unavailable for this workspace."
    # ("inline", definition) or ("id", UUID), in the order the tools were chosen.
    entries: list[tuple[str, Any]] = []
    for tool in tools:
        if (
            isinstance(tool, dict)
            and tool.get("type") == "function"
            and isinstance(tool.get("function"), dict)
        ):
            entries.append(("inline", tool))
            continue
        tool_id = tool.get("id") if isinstance(tool, dict) else tool
        if not tool_id:
            raise ValueError(error_message)
        try:
            entries.append(("id", uuid.UUID(str(tool_id))))
        except ValueError:
            raise ValueError(error_message) from None

    requested_ids = {value for kind, value in entries if kind == "id"}
    found = {}
    if requested_ids:
        workspace = dataset.workspace
        queryset = Tools.objects.filter(
            id__in=requested_ids,
            organization=dataset.organization,
            deleted=False,
        )
        # The same scope run prompt applies: tools with no workspace belong to
        # the organization's default workspace, and so does a dataset with none.
        default_scope = Q(
            workspace__is_default=True,
            workspace__organization_id=dataset.organization_id,
        ) | Q(workspace__isnull=True)
        if workspace is None:
            scope = default_scope
        elif getattr(workspace, "is_default", False):
            scope = Q(workspace=workspace) | default_scope
        else:
            scope = Q(workspace=workspace)
        queryset = queryset.filter(scope)
        found = {tool.id: tool for tool in queryset}
        if set(found) != requested_ids:
            raise ValueError(error_message)

    return [
        value if kind == "inline" else found[value].as_openai_tool()
        for kind, value in entries
    ]


class ConditionalColumnView(PlatformFeatureLimited, APIView):
    platform_throttle = CodeColumnThrottle
    conditional_code_check = True
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _evaluate_condition(self, condition, row, org_id=None):
        """Evaluate a condition for a given row"""
        try:
            # Replace variables in condition with actual values
            if isinstance(condition, str) and re.search(r"\{{.*?\}}", condition):
                matches = re.findall(r"\{{(.*?)\}}", condition)
                for match in matches:
                    try:
                        resolved_value = AddApiColumnView._resolve_cell_value(
                            match, row
                        )
                        condition = condition.replace(
                            f"{{{{{match}}}}}",
                            str(resolved_value) if resolved_value is not None else "",
                        )
                    except Exception as e:
                        logger.error(f"Error replacing variable in condition: {str(e)}")
                        return False

            prompt = f"""
            You are an AI expert that has to evaluate if the given condition according to provided information is True or False . You will be given condition just strictly return True or False according to the condition.
            condition: {condition}
            """
            try:
                run_prompt = RunPrompt(
                    model="gpt-4o-mini",
                    organization_id=row.dataset.organization.id,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.3,  # Lower temperature for more consistent results
                    frequency_penalty=0.0,  # Default frequency penalty
                    presence_penalty=0.0,  # Default presence penalty
                    max_tokens=4000,  # Default max tokens
                    top_p=1.0,  # Default top_p
                    response_format={},  # Default response format
                    tool_choice=None,  # Default tool choice
                    tools=[],  # Default tools
                    output_format="string",  # Default output format
                    workspace_id=(
                        row.dataset.workspace.id if row.dataset.workspace else None
                    ),
                )

            except Exception:
                run_prompt = RunPrompt(
                    model="gpt-4o-mini",
                    organization_id=org_id,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.3,  # Lower temperature for more consistent results
                    frequency_penalty=0.0,  # Default frequency penalty
                    presence_penalty=0.0,  # Default presence penalty
                    max_tokens=4000,  # Default max tokens
                    top_p=1.0,  # Default top_p
                    response_format={},  # Default response format
                    tool_choice=None,  # Default tool choice
                    tools=[],  # Default tools
                    output_format="string",  # Default output format
                    workspace_id=(
                        row.dataset.workspace.id if row.dataset.workspace else None
                    ),
                )

            condition_status, value_infos = run_prompt.litellm_response()

            # Case-insensitive comparison for LLM response
            condition_status = (
                str(condition_status).strip().lower() == "true"
                if condition_status
                else False
            )
            return condition_status

        except Exception as e:
            logger.error(f"Error evaluating condition: {str(e)}")
            logger.error("traceback : ", traceback.format_exc())
            return False

    def _process_branch(self, row, branch_config, org_id=None, column_id=None):
        """Process a single branch configuration"""
        try:
            node_config = branch_config.get("branch_node_config", {})
            output_type = node_config.get("type")
            config = node_config.get("config", {})

            logger.debug(
                "conditional_branch_processing",
                dataset_id=str(row.dataset_id),
                row_id=str(row.id),
                column_id=column_id,
            )

            # Get source column if specified
            source_column = None
            if config.get("column_id"):
                source_column = _dataset_column(row.dataset, config["column_id"])
                if source_column is None:
                    return None, {"reason": get_error_message("COLUMN_NOT_FOUND")}

            if output_type == "static_value":
                return config.get("value"), None

            elif output_type == "column_value":
                if not source_column:
                    return None, None
                cell = Cell.objects.get(
                    column=source_column,
                    row=row,
                    dataset_id=row.dataset_id,
                    deleted=False,
                )
                return cell.value, None

            elif output_type == "classification":
                if not source_column:
                    return None, None
                classifier = ClassifyColumnView()
                return classifier._classify_cell(
                    cell=Cell.objects.get(column=source_column, row=row),
                    labels=config.get("labels", []),
                    model=config.get("language_model_id"),
                )

            elif output_type == "extract_entities":
                if not source_column:
                    return None, None
                extractor = ExtractEntitiesView()
                return extractor._extract_entities(
                    cell=Cell.objects.get(column=source_column, row=row),
                    instruction=config.get("instruction"),
                    model=config.get("language_model_id"),
                )

            elif output_type == "extract_json":
                if not source_column:
                    return None, None
                json_extractor = ExtractJsonColumnView()
                result = json_extractor._process_cell(
                    cell=Cell.objects.get(column=source_column, row=row),
                    json_key=config.get("json_key"),
                )
                return result, None

            elif output_type == "extract_code":
                executor = ExecutePythonCodeView()
                return executor._execute_python_code(row, config.get("code"))

            elif output_type == "api_call":
                executor = AddApiColumnView()
                if not source_column:
                    return executor._make_api_call(
                        cell=None, config=config.get("config"), dataset=row.dataset
                    )
                return executor._make_api_call(
                    cell=Cell.objects.get(column=source_column, row=row),
                    config=config.get("config"),
                    dataset=row.dataset,
                )

            elif output_type == "run_prompt":
                messages = populate_placeholders(
                    config.get("messages"),
                    dataset_id=row.dataset.id,
                    row_id=row.id,
                    col_id=column_id,
                    model_name=config.get("model"),
                    template_format=resolve_prompt_template_format(config),
                    output_format=config.get("output_format"),
                )
                messages = remove_empty_text_from_messages(messages)
                try:
                    resolved_tools = _resolve_branch_tools(
                        config.get("tools"), row.dataset
                    )
                except ValueError as e:
                    return None, {"reason": str(e)}
                executor = RunPrompt(
                    model=config.get("model"),
                    organization_id=org_id,
                    messages=messages,
                    temperature=config.get(
                        "temperature"
                    ),  # Lower temperature for more consistent results
                    frequency_penalty=config.get(
                        "frequency_penalty"
                    ),  # Default frequency penalty
                    presence_penalty=config.get(
                        "presence_penalty"
                    ),  # Default presence penalty
                    max_tokens=config.get("max_tokens"),  # Default max tokens
                    top_p=config.get("top_p"),  # Default top_p
                    response_format=config.get(
                        "response_format"
                    ),  # Default response format
                    tool_choice=config.get("tool_choice"),  # Default tool choice
                    tools=resolved_tools,
                    output_format=config.get("output_format"),  # Default output format
                    workspace_id=(
                        row.dataset.workspace.id if row.dataset.workspace else None
                    ),
                )
                return executor.litellm_response()

            elif output_type == "retrieval":
                executor = AddVectorDBColumnView()
                return executor._process_row(row, source_column, config, org_id)

            else:
                return None, None

        except TemplateRenderError:
            raise
        except LiteralSpeechMediaError as e:
            # The row's error, not an empty result.
            return str(e), {"reason": str(e)}
        except Exception as e:
            traceback.print_exc()
            logger.error(f"Error processing branch: {str(e)}")
            return None, None

    def _process_row(self, row, config, org_id=None, column_id=None):
        """Process a single row through all conditions"""
        try:
            final_value = None
            final_value_infos = None

            # Track if any condition has been met
            condition_met = False

            logger.debug(
                "conditional_row_processing",
                dataset_id=str(row.dataset_id),
                row_id=str(row.id),
                column_id=column_id,
            )

            for branch in config:
                if not isinstance(branch, dict):
                    logger.error(f"Invalid branch format: {branch}")
                    continue

                branch_type = branch.get("branch_type", "").lower()
                condition = branch.get("condition", "")

                should_execute = False

                if branch_type == "if":
                    condition_met = self._evaluate_condition(condition, row, org_id)
                    should_execute = condition_met

                elif branch_type == "elif":
                    if (
                        not condition_met
                    ):  # Only check elif if no previous condition was true
                        condition_met = self._evaluate_condition(condition, row, org_id)
                        should_execute = condition_met

                elif branch_type == "else":
                    should_execute = not condition_met

                if should_execute:
                    value, value_infos = self._process_branch(
                        row, branch, org_id=org_id, column_id=column_id
                    )
                    if value is not None:
                        final_value = value
                        final_value_infos = value_infos
                        break  # Exit after first matching condition

            return final_value, final_value_infos

        except TemplateRenderError as error:
            return None, {"reason": str(error)}
        except Exception as e:
            logger.error("traceback : ", traceback.format_exc())
            logger.error(f"Error processing row: {str(e)}")
            return str(e), {"reason": str(e)}

    @validated_request(
        request_serializer=ConditionalColumnRequestSerializer,
        responses={
            200: DynamicColumnCreateResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, dataset_id, *args, **kwargs):
        try:
            data = request.validated_data
            config = data.get("config", [])
            new_column_name = data.get("new_column_name")
            concurrency = data.get("concurrency", 5)
            self.organization_id = _request_organization_id(request)

            if not config:
                return self._gm.bad_request(get_error_message("CONFIG_MISSING"))
            if not new_column_name:
                return self._gm.bad_request(
                    get_error_message("NEW_COLUMN_NAME_MISSING")
                )

            dataset = _request_dataset(request, dataset_id)
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            if code_refusal_applies("conditional", config):
                return self._gm.bad_request(code_execution_disabled_message())
            if operation_uses_code("conditional", config) and custom_code_paused():
                return self._gm.bad_request(PAUSED_MESSAGE)

            config_error = conditional_api_config_error(config, dataset)
            if config_error:
                return self._gm.bad_request(config_error)

            if not _conditional_branch_column_ids_valid(config, dataset):
                return self._gm.not_found(get_error_message("COLUMN_NOT_FOUND"))

            if Column.objects.filter(
                name=new_column_name, dataset=dataset, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

            # Create new column
            new_column = Column.objects.create(
                name=new_column_name,
                data_type=DataTypeChoices.TEXT.value,
                source=SourceChoices.CONDITIONAL.value,
                dataset=dataset,
                metadata={"config": config, "concurrency": concurrency},
            )

            # Update dataset configuration
            column_order = dataset.column_order or []
            column_order.append(str(new_column.id))

            column_config = dataset.column_config or {}
            column_config[str(new_column.id)] = {"is_visible": True, "is_frozen": None}

            dataset.column_order = column_order
            dataset.column_config = column_config
            dataset.save(update_fields=["column_order", "column_config"])
            Column.objects.filter(id=new_column.id).update(
                status=StatusType.RUNNING.value
            )

            conditional_column_async.delay(
                config, dataset.id, concurrency, new_column.id
            )

            return self._gm.success_response(
                {
                    "message": "Conditional column created successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except Exception as e:
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                pass
            logger.exception(f"Error in creating the conditional column: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CRETE_CONDITIONAL_COLUMN")
            )


def _resolve_scoped_vector_db_secret(dataset, secret_ref):
    """Return the dataset-scoped SecretModel matching ``secret_ref``, or None."""
    if not secret_ref:
        return None
    try:
        uuid.UUID(str(secret_ref))
    except (ValueError, TypeError, AttributeError):
        return None
    return scoped_secrets(dataset).filter(id=secret_ref).first()


class GetOperationConfigView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={200: OperationConfigResponseSerializer, **MODEL_HUB_ERROR_RESPONSES}
    )
    def get(self, request, column_id, *args, **kwargs):
        """Get the configuration for all operations in a dataset"""
        try:
            # Get column that has operation metadata
            operation_column = (
                _request_column_queryset(request)
                .filter(
                    id=column_id,
                    deleted=False,
                    metadata__isnull=False,
                )
                .first()
            )

            if not operation_column:
                return self._gm.bad_request(get_error_message("COLUMN_NOT_FOUND"))

            result = {
                "column_id": str(operation_column.id),
                "metadata": sanitize_operation_metadata(operation_column),
            }
            # Only these two kinds can hold custom code; for them the source and
            # the operation have the same rule as in a rerun.
            if operation_column.source == SourceChoices.PYTHON_CODE.value:
                refusal = _code_refusal(EXECUTE_CODE_OPERATION)
            elif operation_column.source == SourceChoices.CONDITIONAL.value:
                refusal = _code_refusal(
                    CONDITIONAL_OPERATION,
                    (operation_column.metadata or {}).get("config"),
                )
            else:
                refusal = None
            if refusal:
                result["rerun_refusal"] = refusal
            return self._gm.success_response(result)

        except Exception as e:
            logger.exception(f"Error in getting operation configurations: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_OPERATION_CONFIGURATIONS")
            )


class RerunOperationView(PlatformFeatureLimited, APIView):
    platform_throttle = CodeColumnThrottle
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    operation_type_to_source = {
        "classify": SourceChoices.CLASSIFICATION.value,
        "extract_entities": SourceChoices.EXTRACTED_ENTITIES.value,
        "extract_json": SourceChoices.EXTRACTED_JSON.value,
        "execute_code": SourceChoices.PYTHON_CODE.value,
        "conditional": SourceChoices.CONDITIONAL.value,
        "vector_db": SourceChoices.VECTOR_DB.value,
        "api_call": SourceChoices.API_CALL.value,
    }
    valid_operation_types = set(operation_type_to_source)

    @validated_request(
        request_serializer=RerunOperationRequestSerializer,
        responses={200: RerunOperationResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    def post(self, request, column_id, *args, **kwargs):
        """Rerun a specific operation with its stored configuration"""
        try:
            data = request.validated_data
            operation_type = data.get("operation_type")
            metadata = data.get("config")
            scope = data.get("scope") or "all"
            if metadata is None:
                metadata = {}
            elif not isinstance(metadata, dict):
                return self._gm.bad_request("config must be a JSON object.")

            if not operation_type:
                return self._gm.bad_request(get_error_message("MISSING_OPERATION_TYPE"))

            if operation_type not in self.valid_operation_types:
                return self._gm.bad_request(f"Invalid operation type: {operation_type}")

            # Get the column with its metadata
            column = (
                _request_column_queryset(request)
                .filter(
                    id=column_id,
                    deleted=False,
                )
                .first()
            )
            if not column:
                return self._gm.not_found(get_error_message("COLUMN_NOT_FOUND"))

            expected_source = self.operation_type_to_source[operation_type]
            if column.source not in self.operation_type_to_source.values():
                return self._gm.bad_request(
                    "Cannot rerun an operation on a column that was not created by "
                    "a dynamic operation."
                )
            if column.source != expected_source:
                return self._gm.bad_request(
                    f"Cannot rerun operation '{operation_type}' on a column created "
                    f"by '{column.source}'."
                )

            effective_metadata = dict(column.metadata or {})

            # Update column metadata with new configuration
            if metadata:
                # Merge new config with existing metadata, preserving structure
                # Update metadata based on operation type
                if operation_type == "classify":
                    effective_metadata.update(
                        {
                            "labels": metadata.get(
                                "labels", effective_metadata.get("labels")
                            ),
                            "language_model_id": metadata.get(
                                "language_model_id",
                                effective_metadata.get("language_model_id", "gpt-4o"),
                            ),
                            "column_id": metadata.get(
                                "column_id", effective_metadata.get("column_id")
                            ),
                            "concurrency": metadata.get(
                                "concurrency", effective_metadata.get("concurrency", 5)
                            ),
                        }
                    )
                elif operation_type == "extract_entities":
                    effective_metadata.update(
                        {
                            "instruction": metadata.get(
                                "instruction", effective_metadata.get("instruction")
                            ),
                            "language_model_id": metadata.get(
                                "language_model_id",
                                effective_metadata.get("language_model_id", "gpt-4o"),
                            ),
                            "column_id": metadata.get(
                                "column_id", effective_metadata.get("column_id")
                            ),
                            "concurrency": metadata.get(
                                "concurrency", effective_metadata.get("concurrency", 5)
                            ),
                        }
                    )
                elif operation_type == "extract_json":
                    effective_metadata.update(
                        {
                            "column_id": metadata.get(
                                "column_id", effective_metadata.get("column_id")
                            ),
                            "json_key": metadata.get(
                                "json_key", effective_metadata.get("json_key")
                            ),
                            "concurrency": metadata.get(
                                "concurrency", effective_metadata.get("concurrency", 5)
                            ),
                        }
                    )
                elif operation_type == "execute_code":
                    effective_metadata.update(
                        {
                            "code": metadata.get(
                                "code", effective_metadata.get("code")
                            ),
                            "concurrency": metadata.get(
                                "concurrency", effective_metadata.get("concurrency", 5)
                            ),
                        }
                    )
                elif operation_type == "conditional":
                    effective_metadata.update(
                        {
                            "config": metadata.get(
                                "config", effective_metadata.get("config")
                            ),
                            "concurrency": metadata.get(
                                "concurrency", effective_metadata.get("concurrency", 5)
                            ),
                        }
                    )
                elif operation_type == "vector_db":
                    effective_metadata.update(
                        {
                            "sub_type": metadata.get(
                                "sub_type", effective_metadata.get("sub_type")
                            ),
                            "collection_name": metadata.get(
                                "collection_name",
                                effective_metadata.get("collection_name"),
                            ),
                            "url": metadata.get("url", effective_metadata.get("url")),
                            "search_type": metadata.get(
                                "search_type", effective_metadata.get("search_type")
                            ),
                            "key": metadata.get("key", effective_metadata.get("key")),
                            "limit": metadata.get(
                                "limit", effective_metadata.get("limit", 1)
                            ),
                            "index_name": metadata.get(
                                "index_name", effective_metadata.get("index_name")
                            ),
                            "top_k": metadata.get(
                                "top_k", effective_metadata.get("top_k", 1)
                            ),
                            "namespace": metadata.get(
                                "namespace", effective_metadata.get("namespace")
                            ),
                            "api_key": metadata.get("api_key")
                            or effective_metadata.get("api_key"),
                            "embedding_config": (
                                metadata["embedding_config"]
                                if metadata.get("embedding_config") is not None
                                else effective_metadata.get("embedding_config")
                            ),
                            "column_id": metadata.get(
                                "column_id", effective_metadata.get("column_id")
                            ),
                            "concurrency": metadata.get(
                                "concurrency", effective_metadata.get("concurrency", 5)
                            ),
                            "query_key": metadata.get(
                                "query_key", effective_metadata.get("query_key")
                            ),
                            "vector_length": metadata.get(
                                "vector_length", effective_metadata.get("vector_length")
                            ),
                        }
                    )
                elif operation_type == "api_call":
                    api_config = metadata.get("config") or metadata
                    effective_metadata.update(
                        {
                            "url": api_config.get("url", effective_metadata.get("url")),
                            "method": api_config.get(
                                "method", effective_metadata.get("method")
                            ),
                            "output_type": api_config.get(
                                "output_type",
                                effective_metadata.get("output_type"),
                            ),
                            "params": api_config.get(
                                "params", effective_metadata.get("params", {})
                            ),
                            "headers": api_config.get(
                                "headers", effective_metadata.get("headers", {})
                            ),
                            "body": api_config.get(
                                "body", effective_metadata.get("body", {})
                            ),
                            "concurrency": metadata.get(
                                "concurrency", effective_metadata.get("concurrency", 5)
                            ),
                        }
                    )

            if operation_type == "vector_db":
                # Stored columns can keep the provider in a nested config.
                provider_config = (
                    effective_metadata
                    if effective_metadata.get("sub_type")
                    else effective_metadata.get("vector_db_config")
                )
                provider_error = vector_db_config_error(provider_config)
                if provider_error:
                    return self._gm.bad_request(provider_error)
                effective_api_key = effective_metadata.get("api_key")
                if effective_api_key:
                    scoped_secret = _resolve_scoped_vector_db_secret(
                        column.dataset, effective_api_key
                    )
                    if not scoped_secret:
                        return self._gm.bad_request(
                            "Invalid vector database secret reference."
                        )
                    effective_metadata["api_key"] = str(scoped_secret.id)

            config_error = self._rerun_config_error(operation_type, effective_metadata)
            if config_error:
                return self._gm.bad_request(get_error_message(config_error))
            if operation_type in {
                "classify",
                "extract_entities",
                "extract_json",
                "vector_db",
            }:
                if (
                    _dataset_column(column.dataset, effective_metadata.get("column_id"))
                    is None
                ):
                    return self._gm.not_found(get_error_message("COLUMN_NOT_FOUND"))
            if operation_type == "conditional":
                if not _conditional_branch_column_ids_valid(
                    effective_metadata.get("config"), column.dataset
                ):
                    return self._gm.not_found(get_error_message("COLUMN_NOT_FOUND"))
            if operation_type == "api_call":
                api_error = api_config_error(
                    self._api_call_config(effective_metadata), column.dataset
                )
                if api_error:
                    return self._gm.bad_request(api_error)
            if operation_type == "conditional":
                api_error = conditional_api_config_error(
                    effective_metadata.get("config"), column.dataset
                )
                if api_error:
                    return self._gm.bad_request(api_error)
            if operation_type == "vector_db" and _invalid_embedding_config(
                effective_metadata.get("embedding_config")
            ):
                return self._gm.bad_request(HUB_MODEL_ID_MESSAGE)

            conditional_config = (
                effective_metadata.get("config")
                if operation_type == "conditional"
                else None
            )
            refusal = _code_refusal(operation_type, conditional_config)
            if refusal:
                return self._gm.bad_request(refusal)

            selected_row_ids, selection_refusal = self._selected_rows(data, column)
            if selection_refusal is not None:
                return selection_refusal

            # The queue can fail. Then the settings and the cells stay as they
            # were, instead of waiting for a job that never runs.
            with transaction.atomic():
                if metadata:
                    column.metadata = effective_metadata
                    column.save(update_fields=["metadata"])
                response = self._clear_and_queue(
                    column, operation_type, effective_metadata, scope, selected_row_ids
                )
                if response.status_code >= 400:
                    transaction.set_rollback(True)
            return response

        except Exception as e:
            logger.exception(f"Error in rerunning operation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RERUN_OPERATION")
            )

    def _selected_rows(self, data, column):
        """``(row ids, refusal)`` for the rows a request selects.

        The ids are None when the request has no ``row_ids`` at all: that means
        the whole column, as older clients send it. An empty selection is
        refused, so it can never turn into the whole column.
        """
        if "row_ids" not in data:
            return None, None
        named = set(data["row_ids"])
        if not named:
            return None, self._gm.bad_request(get_error_message("MISSING_ROW_IDS"))
        row_ids = [
            str(row_id)
            for row_id in Row.objects.filter(
                dataset_id=column.dataset_id, deleted=False, id__in=named
            )
            .order_by("order")
            .values_list("id", flat=True)
        ]
        # A row of another dataset, or one that was deleted meanwhile.
        if len(row_ids) != len(named):
            return None, self._gm.not_found("Row not found")
        return row_ids, None

    def _clear_and_queue(
        self, column, operation_type, metadata, scope, selected_row_ids
    ):
        """Set the cells of this run to Running and queue the job for them."""
        row_ids = selected_row_ids
        cleared = {
            "value": None,
            "value_infos": json.dumps({}),
            "status": CellStatus.RUNNING.value,
            # update() leaves updated_at alone, and it tells a cell that waits
            # for a job from one that an older release left Running.
            "updated_at": timezone.now(),
        }
        if scope in ("failed", "failed_only"):
            failed_cells = Cell.objects.filter(
                column_id=column.id,
                deleted=False,
                row__deleted=False,
                status=CellStatus.ERROR.value,
            )
            if selected_row_ids is not None:
                failed_cells = failed_cells.filter(row_id__in=selected_row_ids)
            failed_row_ids = list(failed_cells.values_list("row_id", flat=True))
            if not failed_row_ids:
                if selected_row_ids is None:
                    column.status = StatusType.COMPLETED.value
                    column.save(update_fields=["status"])
                return self._gm.success_response(
                    {
                        "message": "No failed cells to rerun",
                        "column_id": str(column.id),
                        "status": "completed",
                        "rows": 0,
                    }
                )
            row_ids = [str(rid) for rid in failed_row_ids]
            Cell.objects.filter(
                column_id=column.id,
                row_id__in=failed_row_ids,
                deleted=False,
            ).update(**cleared)
        elif selected_row_ids is not None:
            # Two requests at once must not both add the same missing cell.
            Column.objects.select_for_update().get(id=column.id)
            cells = Cell.objects.filter(
                column_id=column.id, row_id__in=selected_row_ids, deleted=False
            )
            present = {str(rid) for rid in cells.values_list("row_id", flat=True)}
            cells.update(**cleared)
            # A row added after the column has no cell yet. Give it one, so that
            # it shows as running like the other selected rows.
            Cell.objects.bulk_create(
                [
                    Cell(
                        dataset_id=column.dataset_id,
                        column_id=column.id,
                        row_id=row_id,
                        value=None,
                        value_infos=json.dumps({}),
                        status=CellStatus.RUNNING.value,
                    )
                    for row_id in selected_row_ids
                    if row_id not in present
                ],
                batch_size=BATCH_SIZE,
            )
        else:
            # Clear existing cell values but keep the cells. A deleted row can
            # keep live cells: no job would ever finish them, so skip them.
            Cell.objects.filter(
                column_id=column.id, deleted=False, row__deleted=False
            ).update(**cleared)

        # Reset column status
        column.status = StatusType.RUNNING.value
        column.save(update_fields=["status"])

        rerun = {
            "classify": self._rerun_classification,
            "extract_entities": self._rerun_entity_extraction,
            "extract_json": self._rerun_json_extraction,
            "execute_code": self._rerun_python_code,
            "conditional": self._rerun_conditional,
            "vector_db": self._rerun_vector_db,
            "api_call": self._rerun_api_call,
        }[operation_type]
        response = rerun(column, metadata, column.dataset.id, row_ids=row_ids)
        if row_ids is not None and response.status_code < 400:
            response.data["result"]["rows"] = len(row_ids)
        return response

    def _rerun_config_error(self, operation_type, metadata):
        if operation_type == "classify":
            if not all([metadata.get("column_id"), metadata.get("labels")]):
                return "INVALID_CLASSIFICATION_CONFIGURATION"
        elif operation_type == "extract_entities":
            if not all([metadata.get("column_id"), metadata.get("instruction")]):
                return "INVALID_ENTITY_EXTRACTION_CONFIGURATION"
        elif operation_type == "extract_json":
            if not all([metadata.get("column_id"), metadata.get("json_key")]):
                return "INVALID_JSON_EXTRACTION_CONFIGURATION"
        elif operation_type == "execute_code":
            if not metadata.get("code"):
                return "INVALID_PYTHON_CODE_CONFIGURATION"
        elif operation_type == "conditional":
            if not metadata.get("config"):
                return "INVALID_CONDITIONAL_CONFIGURATION"
        elif operation_type == "vector_db":
            if not all([metadata, metadata.get("column_id")]):
                return "INVALID_VECTOR_DB_CONFIGURATION"
        elif operation_type == "api_call":
            api_config = self._api_call_config(metadata)
            if not all(
                [
                    api_config.get("url"),
                    api_config.get("method"),
                    api_config.get("output_type"),
                ]
            ):
                return "INVALID_API_CALL_CONFIGURATION"
        return None

    def _api_call_config(self, metadata):
        return metadata.get("config") or {
            "url": metadata.get("url"),
            "method": metadata.get("method"),
            "output_type": metadata.get("output_type"),
            "params": metadata.get("params", {}),
            "headers": metadata.get("headers", {}),
            "body": metadata.get("body", {}),
        }

    def _rerun_classification(self, column, metadata, dataset_id, row_ids=None):
        """Rerun classification operation"""
        try:
            # Extract configuration from metadata
            source_column_id = metadata.get("column_id")
            labels = metadata.get("labels")
            model = metadata.get("language_model_id", "gpt-4o")
            concurrency = metadata.get("concurrency", 5)

            if not all([source_column_id, labels]):
                return self._gm.bad_request(
                    get_error_message("INVALID_CLASSIFICATION_CONFIGURATION")
                )

            # Trigger the async task
            _queue_column_job(
                classify_column_async,
                source_column_id,
                labels,
                model,
                concurrency,
                dataset_id,
                str(column.id),
                True,
                row_ids=row_ids,
            )

            return self._gm.success_response(
                {
                    "message": "Classification operation rerun successfully",
                    "column_id": str(column.id),
                    "status": "running",
                }
            )

        except Exception as e:
            logger.exception(f"Error in rerunning classification: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RERUN_CLASSIFICATION")
            )

    def _rerun_entity_extraction(self, column, metadata, dataset_id, row_ids=None):
        """Rerun entity extraction operation"""
        try:
            # Extract configuration from metadata
            source_column_id = metadata.get("column_id")
            instruction = metadata.get("instruction")
            model = metadata.get("language_model_id", "gpt-4o")
            concurrency = metadata.get("concurrency", 5)
            if not all([source_column_id, instruction]):
                return self._gm.bad_request(
                    get_error_message("INVALID_ENTITY_EXTRACTION_CONFIGURATION")
                )

            # Trigger the async task
            _queue_column_job(
                extract_async,
                source_column_id,
                instruction,
                model,
                concurrency,
                dataset_id,
                str(column.id),
                True,
                row_ids=row_ids,
            )

            return self._gm.success_response(
                {
                    "message": "Entity extraction operation rerun successfully",
                    "column_id": str(column.id),
                    "status": "running",
                }
            )

        except Exception as e:
            logger.exception(f"Error in rerunning entity extraction: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RERUN_ENTITY_EXTRACTION")
            )

    def _rerun_json_extraction(self, column, metadata, dataset_id, row_ids=None):
        """Rerun JSON extraction operation"""
        try:
            # Extract configuration from metadata
            source_column_id = metadata.get("column_id")
            json_key = metadata.get("json_key")
            concurrency = metadata.get("concurrency", 5)

            if not all([source_column_id, json_key]):
                return self._gm.bad_request(
                    get_error_message("INVALID_JSON_EXTRACTION_CONFIGURATION")
                )

            # Trigger the async task
            _queue_column_job(
                extract_json_async,
                source_column_id,
                json_key,
                concurrency,
                dataset_id,
                str(column.id),
                True,
                row_ids=row_ids,
            )

            return self._gm.success_response(
                {
                    "message": "JSON extraction operation rerun successfully",
                    "column_id": str(column.id),
                    "status": "running",
                }
            )

        except Exception as e:
            logger.exception(f"Error in rerunning JSON extraction: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RERUN_JSON_EXTRACTION")
            )

    def _rerun_python_code(self, column, metadata, dataset_id, row_ids=None):
        """Rerun Python code execution operation"""
        try:
            if code_refusal_applies("execute_code"):
                return self._gm.bad_request(code_execution_disabled_message())
            if custom_code_paused():
                return self._gm.bad_request(PAUSED_MESSAGE)
            # Extract configuration from metadata
            code = metadata.get("code")
            concurrency = metadata.get("concurrency", 5)

            if not code:
                return self._gm.bad_request(
                    get_error_message("INVALID_PYTHON_CODE_CONFIGURATION")
                )

            # Trigger the async task
            _queue_column_job(
                execute_python_code_async,
                code,
                dataset_id,
                concurrency,
                str(column.id),
                True,
                row_ids=row_ids,
            )

            return self._gm.success_response(
                {
                    "message": "Python code execution operation rerun successfully",
                    "column_id": str(column.id),
                    "status": "running",
                }
            )

        except Exception as e:
            logger.exception(f"Error in rerunning Python code execution: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RERUN_PYTHON_CODE")
            )

    def _rerun_conditional(self, column, metadata, dataset_id, row_ids=None):
        """Rerun conditional operation"""
        try:
            # Extract configuration from metadata
            conditional_config = metadata.get("config")
            concurrency = metadata.get("concurrency", 5)

            if not conditional_config:
                return self._gm.bad_request(
                    get_error_message("INVALID_CONDITIONAL_CONFIGURATION")
                )

            if code_refusal_applies("conditional", conditional_config):
                return self._gm.bad_request(code_execution_disabled_message())
            if (
                operation_uses_code("conditional", conditional_config)
                and custom_code_paused()
            ):
                return self._gm.bad_request(PAUSED_MESSAGE)

            # Trigger the async task
            _queue_column_job(
                conditional_column_async,
                conditional_config,
                dataset_id,
                concurrency,
                str(column.id),
                True,
                row_ids=row_ids,
            )

            return self._gm.success_response(
                {
                    "message": "Conditional operation rerun successfully",
                    "column_id": str(column.id),
                    "status": "running",
                }
            )

        except Exception as e:
            logger.exception(f"Error in rerunning conditional operation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RERUN_CONDITIONAL")
            )

    def _rerun_vector_db(self, column, metadata, dataset_id, row_ids=None):
        """Rerun vector database operation"""
        try:
            # Extract configuration from metadata
            vector_db_config = metadata
            source_column_id = metadata.get("column_id")
            concurrency = metadata.get("concurrency", 5)
            organization_id = column.dataset.organization.id

            if not all([vector_db_config, source_column_id]):
                return self._gm.bad_request(
                    get_error_message("INVALID_VECTOR_DB_CONFIGURATION")
                )

            # Trigger the async task
            _queue_column_job(
                add_vector_db_column_async,
                vector_db_config,
                dataset_id,
                concurrency,
                source_column_id,
                organization_id,
                str(column.id),
                str(column.dataset.workspace_id)
                if column.dataset.workspace_id
                else None,
                True,
                row_ids=row_ids,
            )

            return self._gm.success_response(
                {
                    "message": "Vector database operation rerun successfully",
                    "column_id": str(column.id),
                    "status": "running",
                }
            )

        except Exception as e:
            logger.exception(f"Error in rerunning vector database operation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RERUN_VECTOR_DB")
            )

    def _rerun_api_call(self, column, metadata, dataset_id, row_ids=None):
        """Rerun API call operation"""
        try:
            # Extract configuration from metadata
            api_config = self._api_call_config(metadata)
            concurrency = metadata.get("concurrency", 5)

            if not all(
                [
                    api_config.get("url"),
                    api_config.get("method"),
                    api_config.get("output_type"),
                ]
            ):
                return self._gm.bad_request(
                    get_error_message("INVALID_API_CALL_CONFIGURATION")
                )

            # Trigger the async task
            _queue_column_job(
                add_api_column_async,
                api_config,
                dataset_id,
                concurrency,
                str(column.id),
                True,
                row_ids=row_ids,
            )

            return self._gm.success_response(
                {
                    "message": "API call operation rerun successfully",
                    "column_id": str(column.id),
                    "status": "running",
                }
            )

        except Exception as e:
            logger.exception(f"Error in rerunning API call operation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RERUN_API_CALL")
            )


@temporal_activity(time_limit=3600, queue="tasks_l")
@_settles_its_cells
def classify_column_async(
    column_id,
    labels,
    model,
    concurrency,
    dataset_id,
    new_column_id,
    is_rerun=False,
    row_ids=None,
):
    concurrency = bounded_concurrency(concurrency)
    view = ClassifyColumnView()
    # Process cells concurrently with select_related for optimization.
    # A deleted row can keep live cells; never call the model for them.
    source_cells_qs = Cell.objects.filter(
        column_id=column_id,
        column__dataset_id=dataset_id,
        column__deleted=False,
        dataset_id=dataset_id,
        row__dataset_id=dataset_id,
        row__deleted=False,
        deleted=False,
    ).select_related("row", "column")
    if row_ids is not None:
        source_cells_qs = source_cells_qs.filter(row_id__in=row_ids)
    source_cells = list(source_cells_qs)
    total_processed = 0
    failed_cells = 0
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    if is_rerun:
        prepare_source_rerun_cells(
            [cell.row_id for cell in source_cells],
            dataset_id,
            new_column_id,
            selected_row_ids=row_ids,
        )
        # Update existing cells with select_related
        existing_cells = list(
            _cells_of_run(new_column_id, row_ids).select_related("row")
        )
        existing_cells_map = {str(cell.row_id): cell for cell in existing_cells}
        cells_to_update = []
        cells_to_create = []

        # Wrap function with OTel context propagation for thread safety
        wrapped_classify_cell = wrap_for_thread(view._classify_cell)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_cell = {
                executor.submit(wrapped_classify_cell, cell, labels, model): cell
                for cell in source_cells
            }

            for future in as_completed(future_to_cell):
                cell = future_to_cell[future]
                try:
                    classification, value_infos = future.result()
                    existing_cell = existing_cells_map.get(str(cell.row_id))

                    is_new_cell = existing_cell is None
                    target_cell = existing_cell or Cell(
                        dataset_id=dataset_id,
                        column_id=new_column_id,
                        row=cell.row,
                    )
                    if value_infos and "reason" in value_infos:
                        failed_cells += 1
                        target_cell.value = None
                        target_cell.value_infos = json.dumps(value_infos)
                        target_cell.status = CellStatus.ERROR.value
                    else:
                        target_cell.value = classification
                        target_cell.value_infos = json.dumps(
                            value_infos if value_infos else {}
                        )
                        target_cell.status = CellStatus.PASS.value
                        total_processed += 1
                    if is_new_cell:
                        cells_to_create.append(target_cell)
                        logger.warning(
                            "Created new cell for row %s in column %s during rerun",
                            cell.row_id,
                            new_column_id,
                        )
                    else:
                        cells_to_update.append(target_cell)

                except Exception as e:
                    failed_cells += 1
                    logger.error(f"Error processing cell: {str(e)}")
                    failed_cell = existing_cells_map.get(str(cell.row_id))
                    if failed_cell is not None:
                        failed_cell.value = None
                        failed_cell.value_infos = json.dumps({"reason": str(e)})
                        failed_cell.status = CellStatus.ERROR.value
                        cells_to_update.append(failed_cell)

        # Bulk update and create (optimization)
        if cells_to_update:
            Cell.objects.bulk_update(
                cells_to_update,
                ["value", "value_infos", "status"],
                batch_size=BATCH_SIZE,
            )
        if cells_to_create:
            Cell.objects.bulk_create(cells_to_create, batch_size=BATCH_SIZE)
    else:
        # Create new cells (original behavior) with rate limiting
        new_cells = []

        # Wrap function with OTel context propagation for thread safety
        wrapped_classify_cell = wrap_for_thread(view._classify_cell)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_cell = {
                executor.submit(wrapped_classify_cell, cell, labels, model): cell
                for cell in source_cells
            }

            for future in as_completed(future_to_cell):
                cell = future_to_cell[future]
                try:
                    classification, value_infos = future.result()
                    if value_infos and "reason" in value_infos:
                        failed_cells += 1
                        new_cells.append(
                            Cell(
                                dataset_id=dataset_id,
                                column_id=new_column_id,
                                row=cell.row,
                                value=None,
                                value_infos=json.dumps(value_infos),
                                status=CellStatus.ERROR.value,
                            )
                        )
                    else:
                        new_cells.append(
                            Cell(
                                dataset_id=dataset_id,
                                column_id=new_column_id,
                                row=cell.row,
                                value=classification,
                                value_infos=json.dumps(
                                    value_infos if value_infos else {}
                                ),
                            )
                        )
                        total_processed += 1
                except Exception:
                    failed_cells += 1

        # Bulk create all cells with batch_size (optimization)
        if new_cells:
            Cell.objects.bulk_create(new_cells, batch_size=BATCH_SIZE)

    Column.objects.filter(id=new_column_id).update(status=StatusType.COMPLETED.value)


@temporal_activity(time_limit=3600, queue="tasks_l")
@_settles_its_cells
def extract_async(
    source_column_id,
    instruction,
    model,
    concurrency,
    dataset_id,
    new_column_id,
    is_rerun=False,
    row_ids=None,
):
    concurrency = bounded_concurrency(concurrency)
    # Process cells concurrently with select_related (optimization).
    # A deleted row can keep live cells; never call the model for them.
    source_cells_qs = Cell.objects.filter(
        column_id=source_column_id,
        column__dataset_id=dataset_id,
        column__deleted=False,
        dataset_id=dataset_id,
        row__dataset_id=dataset_id,
        row__deleted=False,
        deleted=False,
    ).select_related("row", "column")
    if row_ids is not None:
        source_cells_qs = source_cells_qs.filter(row_id__in=row_ids)
    source_cells = list(source_cells_qs)
    total_processed = 0
    failed_cells = 0
    view = ExtractEntitiesView()
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    if is_rerun:
        prepare_source_rerun_cells(
            [cell.row_id for cell in source_cells],
            dataset_id,
            new_column_id,
            selected_row_ids=row_ids,
        )
        # Update existing cells with select_related
        existing_cells = list(
            _cells_of_run(new_column_id, row_ids).select_related("row")
        )
        existing_cells_map = {str(cell.row_id): cell for cell in existing_cells}
        cells_to_update = []
        cells_to_create = []

        # Wrap function with OTel context propagation for thread safety
        wrapped_extract_entities = wrap_for_thread(view._extract_entities)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_cell = {
                executor.submit(
                    wrapped_extract_entities, cell, instruction, model
                ): cell
                for cell in source_cells
            }

            for future in as_completed(future_to_cell):
                cell = future_to_cell[future]
                try:
                    entities, value_infos = future.result()
                    existing_cell = existing_cells_map.get(str(cell.row_id))

                    is_new_cell = existing_cell is None
                    target_cell = existing_cell or Cell(
                        dataset_id=dataset_id,
                        column_id=new_column_id,
                        row=cell.row,
                    )
                    if value_infos and "reason" in value_infos:
                        failed_cells += 1
                        target_cell.value = None
                        target_cell.value_infos = json.dumps(value_infos)
                        target_cell.status = CellStatus.ERROR.value
                    else:
                        target_cell.value = entities
                        target_cell.value_infos = json.dumps(
                            value_infos if value_infos else {}
                        )
                        target_cell.status = CellStatus.PASS.value
                        total_processed += 1
                    if is_new_cell:
                        cells_to_create.append(target_cell)
                        logger.warning(
                            "Created new cell for row %s in column %s during rerun",
                            cell.row_id,
                            new_column_id,
                        )
                    else:
                        cells_to_update.append(target_cell)

                except Exception as e:
                    traceback.print_exc()
                    logger.error(f"Failed to process cell: {str(e)}")
                    failed_cells += 1
                    failed_cell = existing_cells_map.get(str(cell.row_id))
                    if failed_cell is not None:
                        failed_cell.value = None
                        failed_cell.value_infos = json.dumps({"reason": str(e)})
                        failed_cell.status = CellStatus.ERROR.value
                        cells_to_update.append(failed_cell)

        # Bulk update and create (optimization)
        if cells_to_update:
            Cell.objects.bulk_update(
                cells_to_update,
                ["value", "value_infos", "status"],
                batch_size=BATCH_SIZE,
            )
        if cells_to_create:
            Cell.objects.bulk_create(cells_to_create, batch_size=BATCH_SIZE)
    else:
        # Create new cells (original behavior) with rate limiting
        new_cells = []

        # Wrap function with OTel context propagation for thread safety
        wrapped_extract_entities = wrap_for_thread(view._extract_entities)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_cell = {
                executor.submit(
                    wrapped_extract_entities, cell, instruction, model
                ): cell
                for cell in source_cells
            }

            for future in as_completed(future_to_cell):
                cell = future_to_cell[future]
                try:
                    entities, value_infos = future.result()
                    if value_infos and "reason" in value_infos:
                        failed_cells += 1
                        new_cells.append(
                            Cell(
                                dataset_id=dataset_id,
                                column_id=new_column_id,
                                row=cell.row,
                                value=None,
                                value_infos=json.dumps(value_infos),
                                status=CellStatus.ERROR.value,
                            )
                        )
                    else:
                        new_cells.append(
                            Cell(
                                dataset_id=dataset_id,
                                column_id=new_column_id,
                                row=cell.row,
                                value=entities,
                                value_infos=json.dumps(
                                    value_infos if value_infos else {}
                                ),
                            )
                        )
                        total_processed += 1
                except Exception as e:
                    logger.error(f"Failed to process cell: {str(e)}")
                    failed_cells += 1

        # Bulk create all cells with batch_size (optimization)
        if new_cells:
            Cell.objects.bulk_create(new_cells, batch_size=BATCH_SIZE)

    Column.objects.filter(id=new_column_id).update(status=StatusType.COMPLETED.value)


@temporal_activity(time_limit=3600, queue="tasks_l")
@_settles_its_cells
def extract_json_async(
    column_id,
    json_key,
    concurrency,
    dataset_id,
    new_column_id,
    is_rerun=False,
    row_ids=None,
):
    concurrency = bounded_concurrency(concurrency)
    view = ExtractJsonColumnView()
    # Process cells concurrently
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)
    source_cells = Cell.objects.filter(
        column_id=column_id,
        column__dataset_id=dataset_id,
        column__deleted=False,
        dataset_id=dataset_id,
        row__dataset_id=dataset_id,
        row__deleted=False,
        deleted=False,
    )
    if row_ids is not None:
        source_cells = source_cells.filter(row_id__in=row_ids)
    total_processed = 0
    failed_cells = 0

    if is_rerun:
        rerun_source_cells = list(source_cells)
        prepare_source_rerun_cells(
            [cell.row_id for cell in rerun_source_cells],
            dataset_id,
            new_column_id,
            selected_row_ids=row_ids,
        )
        # Update existing cells
        existing_cells = _cells_of_run(new_column_id, row_ids)
        existing_cells_map = {str(cell.row_id): cell for cell in existing_cells}

        # Wrap function with OTel context propagation for thread safety
        wrapped_process_cell = wrap_for_thread(view._process_cell)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            # Submit all cells for processing
            future_to_cell = {
                executor.submit(wrapped_process_cell, cell, json_key): cell
                for cell in rerun_source_cells
            }

            # Process results as they complete
            for future in as_completed(future_to_cell):
                cell = future_to_cell[future]
                try:
                    value = future.result()
                    existing_cell = existing_cells_map.get(str(cell.row_id))

                    if existing_cell:
                        existing_cell.value = value
                        existing_cell.status = CellStatus.PASS.value
                        existing_cell.save()
                    else:
                        new_cell = Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=cell.row,
                            value=value,
                            value_infos=json.dumps({}),
                            status=CellStatus.PASS.value,
                        )
                        new_cell.save()
                        logger.warning(
                            "Created new cell for row %s in column %s during rerun",
                            cell.row_id,
                            new_column_id,
                        )
                    total_processed += 1

                except Exception as e:
                    failed_cells += 1
                    logger.error("Error processing cell: %s", str(e))
                    target_cell = existing_cells_map.get(str(cell.row_id)) or Cell(
                        dataset_id=dataset_id,
                        column_id=new_column_id,
                        row=cell.row,
                    )
                    target_cell.value = None
                    target_cell.value_infos = json.dumps({"reason": str(e)})
                    target_cell.status = CellStatus.ERROR.value
                    target_cell.save()
    else:
        # Create new cells (original behavior)
        new_cells = []

        # Wrap function with OTel context propagation for thread safety
        wrapped_process_cell = wrap_for_thread(view._process_cell)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            # Submit all cells for processing
            future_to_cell = {
                executor.submit(wrapped_process_cell, cell, json_key): cell
                for cell in source_cells
            }

            # Process results as they complete
            for future in as_completed(future_to_cell):
                cell = future_to_cell[future]
                try:
                    value = future.result()
                    new_cells.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=cell.row,
                            value=value,
                        )
                    )
                    total_processed += 1
                except Exception as e:
                    failed_cells += 1
                    logger.error(f"Error processing cell: {str(e)}")
                    # Create a failed cell with error information
                    new_cells.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=cell.row,
                            value=None,
                            value_infos=json.dumps({"reason": str(e)}),
                            status=CellStatus.ERROR.value,
                        )
                    )

        # Bulk create all cells at once
        if new_cells:
            Cell.objects.bulk_create(new_cells)

    Column.objects.filter(id=new_column_id).update(status=StatusType.COMPLETED.value)
    # insert_embeddings_task.delay(column_ids=[str(new_column_id)])


@temporal_activity(time_limit=3600, queue="tasks_l")
@_settles_its_cells
def execute_python_code_async(
    code, dataset_id, concurrency, new_column_id, is_rerun=False, row_ids=None
):
    column_code.preflight_column_code()
    concurrency = bounded_concurrency(concurrency)
    view = ExecutePythonCodeView()
    # Process rows concurrently
    rows = Row.objects.filter(dataset_id=dataset_id, deleted=False)
    if row_ids is not None:
        rows = rows.filter(id__in=row_ids)
    total_processed = 0
    failed_cells = 0
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    if is_rerun:
        rerun_rows = list(rows)
        give_every_rerun_row_a_cell(
            [row.id for row in rerun_rows],
            dataset_id,
            new_column_id,
        )
        # Update existing cells
        existing_cells = _cells_of_run(new_column_id, row_ids)
        existing_cells_map = {str(cell.row_id): cell for cell in existing_cells}

        # Wrap function with OTel context propagation for thread safety
        wrapped_execute_python_code = wrap_for_thread(view._execute_python_code)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_row = {
                executor.submit(wrapped_execute_python_code, row, code): row
                for row in rerun_rows
            }

            for future in as_completed(future_to_row):
                row = future_to_row[future]
                try:
                    value, value_infos = future.result()
                    existing_cell = existing_cells_map.get(str(row.id))

                    is_new_cell = existing_cell is None
                    target_cell = existing_cell or Cell(
                        dataset_id=dataset_id,
                        column_id=new_column_id,
                        row=row,
                    )
                    if value_infos and "reason" in value_infos:
                        # Handle case where function returned error
                        target_cell.value = None
                        target_cell.value_infos = json.dumps(value_infos)
                        target_cell.status = CellStatus.ERROR.value
                        failed_cells += 1
                    else:
                        target_cell.value = value
                        target_cell.value_infos = json.dumps(
                            value_infos if value_infos else {}
                        )
                        target_cell.status = CellStatus.PASS.value
                        total_processed += 1
                    target_cell.save()
                    if is_new_cell:
                        logger.warning(
                            "Created new cell for row %s in column %s during rerun",
                            row.id,
                            new_column_id,
                        )

                except Exception as e:
                    logger.exception("Failed to process row: %s", str(e))
                    failed_cells += 1
                    target_cell = existing_cells_map.get(str(row.id)) or Cell(
                        dataset_id=dataset_id,
                        column_id=new_column_id,
                        row=row,
                    )
                    target_cell.value = None
                    target_cell.value_infos = json.dumps({"reason": str(e)})
                    target_cell.status = CellStatus.ERROR.value
                    target_cell.save()
    else:
        # Create new cells (original behavior)
        new_cells = []

        # Wrap function with OTel context propagation for thread safety
        wrapped_execute_python_code = wrap_for_thread(view._execute_python_code)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_row = {
                executor.submit(wrapped_execute_python_code, row, code): row
                for row in rows
            }

            for future in as_completed(future_to_row):
                row = future_to_row[future]
                try:
                    value, value_infos = future.result()
                    if value_infos and "reason" in value_infos:
                        # Handle case where function returned error
                        new_cells.append(
                            Cell(
                                dataset_id=dataset_id,
                                column_id=new_column_id,
                                row=row,
                                value=None,
                                value_infos=json.dumps(value_infos),
                                status=CellStatus.ERROR.value,
                            )
                        )
                        failed_cells += 1
                    else:
                        new_cells.append(
                            Cell(
                                dataset_id=dataset_id,
                                column_id=new_column_id,
                                row=row,
                                value=value,
                                value_infos=json.dumps(
                                    value_infos if value_infos else {}
                                ),
                            )
                        )
                        total_processed += 1
                except Exception as e:
                    logger.exception(f"Failed to process row: {str(e)}")
                    failed_cells += 1
                    # Create a failed cell with error information
                    new_cells.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=row,
                            value=None,
                            value_infos=json.dumps({"reason": str(e)}),
                            status=CellStatus.ERROR.value,
                        )
                    )

        # Bulk create all cells
        if new_cells:
            Cell.objects.bulk_create(new_cells)

    Column.objects.filter(id=new_column_id).update(status=StatusType.COMPLETED.value)
    # insert_embeddings_task.delay(column_ids=[str(new_column_id)])


@temporal_activity(time_limit=3600, queue="tasks_l")
@_settles_its_cells
def conditional_column_async(
    config, dataset_id, concurrency, new_column_id, is_rerun=False, row_ids=None
):
    if conditional_config_uses_code(config):
        column_code.preflight_column_code()
    concurrency = bounded_concurrency(concurrency)
    view = ConditionalColumnView()
    # Process rows
    rows = Row.objects.filter(dataset_id=dataset_id, deleted=False)
    if row_ids is not None:
        rows = rows.filter(id__in=row_ids)
    organization_id = Dataset.objects.get(id=dataset_id).organization.id
    total_processed = 0
    failed_cells = 0
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    if is_rerun:
        rerun_rows = list(rows)
        give_every_rerun_row_a_cell(
            [row.id for row in rerun_rows],
            dataset_id,
            new_column_id,
        )
        # Update existing cells
        existing_cells = _cells_of_run(new_column_id, row_ids)
        existing_cells_map = {str(cell.row_id): cell for cell in existing_cells}

        # Wrap function with OTel context propagation for thread safety
        wrapped_process_row = wrap_for_thread(view._process_row)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_row = {
                executor.submit(
                    wrapped_process_row, row, config, organization_id, new_column_id
                ): row
                for row in rerun_rows
            }

            for future in as_completed(future_to_row):
                row = future_to_row[future]
                try:
                    value, value_infos = future.result()
                    cell = existing_cells_map.get(str(row.id))
                    if cell is None:
                        cell = Cell(
                            dataset_id=dataset_id, column_id=new_column_id, row=row
                        )

                    cell.value_infos = json.dumps(value_infos or {})
                    if value_infos and "reason" in value_infos:
                        cell.value = None
                        cell.status = CellStatus.ERROR.value
                        failed_cells += 1
                    else:
                        cell.value = value
                        cell.status = CellStatus.PASS.value
                        total_processed += 1
                    cell.save()

                except Exception as e:
                    logger.error("traceback : ", traceback.format_exc())
                    logger.error(f"Error processing row: {str(e)}")
                    failed_cells += 1
                    existing_cell = existing_cells_map.get(str(row.id))
                    if existing_cell:
                        existing_cell.value = None
                        existing_cell.value_infos = json.dumps({"reason": str(e)})
                        existing_cell.status = CellStatus.ERROR.value
                        existing_cell.save()
    else:
        # Create new cells (original behavior)
        new_cells = []

        # Wrap function with OTel context propagation for thread safety
        wrapped_process_row = wrap_for_thread(view._process_row)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_row = {
                executor.submit(
                    wrapped_process_row, row, config, organization_id, new_column_id
                ): row
                for row in rows
            }

            for future in as_completed(future_to_row):
                row = future_to_row[future]
                try:
                    value, value_infos = future.result()
                    if value_infos and "reason" in value_infos:
                        new_cells.append(
                            Cell(
                                dataset_id=dataset_id,
                                column_id=new_column_id,
                                row=row,
                                value=None,
                                value_infos=json.dumps(value_infos),
                                status=CellStatus.ERROR.value,
                            )
                        )
                    else:
                        new_cells.append(
                            Cell(
                                dataset_id=dataset_id,
                                column_id=new_column_id,
                                row=row,
                                value=value,
                                value_infos=json.dumps(
                                    value_infos if value_infos else {}
                                ),
                            )
                        )
                        total_processed += 1
                except Exception as e:
                    logger.error("traceback : ", traceback.format_exc())
                    logger.error(f"Error processing row: {str(e)}")
                    failed_cells += 1
                    # Create a failed cell with error information
                    new_cells.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=row,
                            value=None,
                            value_infos=json.dumps({"reason": str(e)}),
                            status=CellStatus.ERROR.value,
                        )
                    )

        if new_cells:
            Cell.objects.bulk_create(new_cells)

    Column.objects.filter(id=new_column_id).update(status=StatusType.COMPLETED.value)
    # insert_embeddings_task.delay(column_ids=[str(new_column_id)])


@temporal_activity(time_limit=3600, queue="tasks_l")
@_settles_its_cells
def add_vector_db_column_async(
    config,
    dataset_id,
    concurrency,
    input_column_id,
    org_id,
    new_column_id,
    workspace_id=None,
    is_rerun=False,
    row_ids=None,
):
    concurrency = bounded_concurrency(concurrency)
    # Ensure config is properly deserialized if needed
    if isinstance(config, str):
        config = json.loads(config)
    view = AddVectorDBColumnView()
    input_column = Column.objects.filter(
        id=input_column_id, dataset_id=dataset_id, deleted=False
    ).first()
    rows_qs = Row.objects.filter(dataset_id=dataset_id, deleted=False)
    if row_ids is not None:
        rows_qs = rows_qs.filter(id__in=row_ids)
    rows = list(rows_qs)
    total_processed = 0
    failed_cells = 0
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    existing = (
        {cell.row_id: cell for cell in _cells_of_run(new_column_id, row_ids)}
        if is_rerun
        else {}
    )
    dataset = Dataset.no_workspace_objects.filter(id=dataset_id).first()
    refusal_reason = None
    if input_column is None:
        refusal_reason = get_error_message("COLUMN_NOT_FOUND")
    elif config.get("api_key") and (
        dataset is None
        or _resolve_scoped_vector_db_secret(dataset, config.get("api_key")) is None
    ):
        refusal_reason = SECRET_NOT_FOUND_MESSAGE
    if refusal_reason is not None:
        refused_cells = []
        info_json = json.dumps({"reason": refusal_reason})
        for row in rows:
            cell = existing.get(row.id)
            if cell is None:
                refused_cells.append(
                    Cell(
                        dataset_id=dataset_id,
                        column_id=new_column_id,
                        row=row,
                        value=None,
                        status=CellStatus.ERROR.value,
                        value_infos=info_json,
                    )
                )
            else:
                cell.value = None
                cell.status = CellStatus.ERROR.value
                cell.value_infos = info_json
                cell.save(
                    update_fields=["value", "status", "value_infos", "updated_at"]
                )
        if refused_cells:
            Cell.objects.bulk_create(refused_cells)
        Column.objects.filter(id=new_column_id).update(status=StatusType.FAILED.value)
        return
    new_cells = []
    wrapped_process_row = wrap_for_thread(view._process_row)
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = {
            executor.submit(
                wrapped_process_row, row, input_column, config, org_id, workspace_id
            ): row
            for row in rows
        }
        for future in as_completed(futures):
            row = futures[future]
            try:
                value, info = future.result()
            except Exception as exc:
                logger.exception("vector_db_row_failed", error=str(exc))
                value, info = None, {"reason": str(exc)}

            cell = existing.get(row.id)
            if cell is None:
                cell = Cell(dataset_id=dataset_id, column_id=new_column_id, row=row)
                new_cells.append(cell)
            if "reason" in info:
                cell.value, cell.status = None, CellStatus.ERROR.value
                failed_cells += 1
            else:
                cell.value, cell.status = value, CellStatus.PASS.value
                total_processed += 1
            cell.value_infos = json.dumps(info)
            if row.id in existing:
                cell.save(
                    update_fields=["value", "status", "value_infos", "updated_at"]
                )

    if new_cells:
        Cell.objects.bulk_create(new_cells)
    status = StatusType.COMPLETED
    if failed_cells:
        status = StatusType.PARTIAL_COMPLETED if total_processed else StatusType.FAILED
    Column.objects.filter(id=new_column_id).update(status=status.value)


@temporal_activity(time_limit=3600, queue="tasks_l")
@_settles_its_cells
def add_api_column_async(
    config, dataset_id, concurrency, new_column_id, is_rerun=False, row_ids=None
):
    concurrency = bounded_concurrency(concurrency)
    view = AddApiColumnView()
    # Loaded once so secrets are not looked up through each cell's dataset.
    datasets = Dataset.no_workspace_objects.select_related("workspace")
    dataset = datasets.filter(id=dataset_id).first()
    # A refused address or a missing secret raises, so the cell is an error.
    make_api_call = partial(view._make_api_call, raise_errors=True)
    # Process all rows ordered by row order
    rows_qs = Row.objects.filter(dataset_id=dataset_id, deleted=False).order_by("order")
    if row_ids is not None:
        rows_qs = rows_qs.filter(id__in=row_ids)
    rows = list(rows_qs)
    total_processed = 0
    failed_cells = 0
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    if is_rerun:
        give_every_rerun_row_a_cell(
            [row.id for row in rows],
            dataset_id,
            new_column_id,
        )
        # Update existing cells with select_related
        existing_cells = list(
            _cells_of_run(new_column_id, row_ids).select_related("row")
        )
        existing_cells_map = {str(cell.row_id): cell for cell in existing_cells}

        # Wrap function with OTel context propagation for thread safety
        wrapped_make_api_call = wrap_for_thread(make_api_call)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_row = {}
            for row in rows:
                existing_cell = existing_cells_map.get(str(row.id))
                cell = (
                    existing_cell
                    if existing_cell
                    else Cell(
                        dataset_id=dataset_id,
                        column_id=new_column_id,
                        row=row,
                        value=None,
                    )
                )
                future = executor.submit(wrapped_make_api_call, cell, config, dataset)
                future_to_row[future] = row

            # Flush buffers to DB in batches as results complete
            cells_to_update = []
            cells_to_create = []

            def _flush_rerun_buffers():
                nonlocal cells_to_update, cells_to_create
                if cells_to_update:
                    Cell.objects.bulk_update(
                        cells_to_update,
                        ["value", "value_infos", "status"],
                        batch_size=concurrency,
                    )
                    cells_to_update = []
                if cells_to_create:
                    Cell.objects.bulk_create(cells_to_create, batch_size=concurrency)
                    cells_to_create = []

            for future in as_completed(future_to_row):
                row = future_to_row[future]
                try:
                    value, value_infos = future.result()
                    failed = bool(value_infos) and "reason" in value_infos
                    if failed:
                        value = None
                        cell_status = CellStatus.ERROR.value
                    else:
                        cell_status = CellStatus.PASS.value
                    existing_cell = existing_cells_map.get(str(row.id))

                    if existing_cell:
                        existing_cell.value = value
                        existing_cell.value_infos = (
                            json.dumps(value_infos) if value_infos else None
                        )
                        existing_cell.status = cell_status
                        cells_to_update.append(existing_cell)
                    else:
                        cells_to_create.append(
                            Cell(
                                dataset_id=dataset_id,
                                column_id=new_column_id,
                                row=row,
                                value=value,
                                value_infos=json.dumps(
                                    value_infos if value_infos else {}
                                ),
                                status=cell_status,
                            )
                        )
                        logger.warning(
                            f"Created new cell for row {row.id} in column {new_column_id} during rerun"
                        )
                    if failed:
                        failed_cells += 1
                    else:
                        total_processed += 1

                except ApiColumnError as e:
                    failed_cells += 1
                    error_infos = json.dumps(handled_api_column_error(e).value_infos())
                    existing_cell = existing_cells_map.get(str(row.id))
                    if existing_cell:
                        existing_cell.value = None
                        existing_cell.value_infos = error_infos
                        existing_cell.status = CellStatus.ERROR.value
                        cells_to_update.append(existing_cell)
                    else:
                        cells_to_create.append(
                            Cell(
                                dataset_id=dataset_id,
                                column_id=new_column_id,
                                row=row,
                                value=None,
                                value_infos=error_infos,
                                status=CellStatus.ERROR.value,
                            )
                        )
                except Exception as e:
                    failed_cells += 1
                    logger.error(f"Error processing cell: {str(e)}")
                    existing_cell = existing_cells_map.get(str(row.id))
                    if existing_cell:
                        existing_cell.value = None
                        existing_cell.value_infos = json.dumps({"reason": str(e)})
                        existing_cell.status = CellStatus.ERROR.value
                        cells_to_update.append(existing_cell)
                    else:
                        cells_to_create.append(
                            Cell(
                                dataset_id=dataset_id,
                                column_id=new_column_id,
                                row=row,
                                value=None,
                                value_infos=json.dumps({"reason": str(e)}),
                                status=CellStatus.ERROR.value,
                            )
                        )

                # Flush every `concurrency` completed results
                if len(cells_to_update) + len(cells_to_create) >= concurrency:
                    _flush_rerun_buffers()

            # Flush any remaining results
            _flush_rerun_buffers()
    else:
        # Create new cells — flush to DB in batches as results complete
        # Wrap function with OTel context propagation for thread safety
        wrapped_make_api_call = wrap_for_thread(make_api_call)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_row = {}
            for row in rows:
                cell = Cell(
                    dataset_id=dataset_id, column_id=new_column_id, row=row, value=None
                )
                future = executor.submit(wrapped_make_api_call, cell, config, dataset)
                future_to_row[future] = row

            # Flush buffer to DB in batches as results complete
            cells_to_create = []

            for future in as_completed(future_to_row):
                row = future_to_row[future]
                try:
                    value, value_infos = future.result()
                    failed = bool(value_infos) and "reason" in value_infos
                    if failed:
                        value = None
                        cell_status = CellStatus.ERROR.value
                    else:
                        cell_status = CellStatus.PASS.value
                    cells_to_create.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=row,
                            value=value,
                            value_infos=json.dumps(value_infos)
                            if value_infos
                            else None,
                            status=cell_status,
                        )
                    )
                    if failed:
                        failed_cells += 1
                    else:
                        total_processed += 1
                except ApiColumnError as e:
                    failed_cells += 1
                    error = handled_api_column_error(e)
                    cells_to_create.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=row,
                            value=None,
                            value_infos=json.dumps(error.value_infos()),
                            status=CellStatus.ERROR.value,
                        )
                    )
                except Exception as e:
                    failed_cells += 1
                    logger.error(f"Error processing cell: {str(e)}")
                    cells_to_create.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=row,
                            value=None,
                            value_infos=json.dumps({"reason": str(e)}),
                            status=CellStatus.ERROR.value,
                        )
                    )

                # Flush every `concurrency` completed results
                if len(cells_to_create) >= concurrency:
                    Cell.objects.bulk_create(cells_to_create, batch_size=concurrency)
                    cells_to_create = []

            # Flush any remaining results
            if cells_to_create:
                Cell.objects.bulk_create(cells_to_create, batch_size=concurrency)

    column_status = StatusType.COMPLETED
    if failed_cells:
        column_status = (
            StatusType.PARTIAL_COMPLETED if total_processed else StatusType.FAILED
        )
    Column.objects.filter(id=new_column_id).update(status=column_status.value)


class PreviewDatasetOperationView(PlatformFeatureLimited, APIView):
    platform_throttle = CodeColumnThrottle
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _get_sample_rows(self, dataset, sample_size=3):
        """Get a sample of rows from the dataset"""
        return Row.objects.filter(dataset=dataset, deleted=False).order_by(
            "created_at"
        )[:sample_size]

    @validated_request(
        request_serializer=PreviewDatasetOperationRequestSerializer,
        responses={
            200: PreviewDatasetOperationResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, dataset_id, operation_type):
        try:
            dataset = _request_dataset(request, dataset_id)
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            # Get sample rows
            sample_rows = self._get_sample_rows(dataset)
            organization_id = _request_organization_id(request)

            # Get the appropriate preview handler based on operation type
            preview_handlers = {
                "extract_json": self._preview_extract_json,
                "classify": self._preview_classify,
                "extract_entities": self._preview_extract_entities,
                "api_call": self._preview_api_call,
                "execute_code": self._preview_execute_code,
                "conditional": self._preview_conditional,
                "vector_db": self._preview_vector_db,
            }

            handler = preview_handlers.get(operation_type)
            if not handler:
                return self._gm.bad_request(f"Invalid operation type: {operation_type}")

            data = request.validated_data
            api_error = None
            if operation_type == "api_call":
                api_error = api_config_error(data.get("config", data), dataset)
            elif operation_type == "conditional":
                api_error = conditional_api_config_error(data.get("config"), dataset)
            elif operation_type == "vector_db":
                api_error = vector_db_config_error(data.get("config", data))
            if api_error:
                return self._gm.bad_request(api_error)

            conditional_config = (
                data.get("config") if operation_type == "conditional" else None
            )
            if code_refusal_applies(operation_type, conditional_config):
                return self._gm.bad_request(code_execution_disabled_message())
            if (
                operation_uses_code(operation_type, conditional_config)
                and custom_code_paused()
            ):
                return self._gm.bad_request(PAUSED_MESSAGE)

            # Execute preview
            preview_results = handler(
                request.validated_data, sample_rows, organization_id, dataset
            )

            return self._gm.success_response(
                {
                    "message": "Preview completed successfully",
                    "preview_results": preview_results,
                    "sample_size": len(sample_rows),
                }
            )

        except Exception as e:
            traceback.print_exc()
            logger.exception(f"Error in preview the datasets operations: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_PREVIEW_DATASET_OPERATIONS")
            )

    def _preview_extract_json(self, config, sample_rows, organization_id, dataset):
        """Preview JSON extraction operation"""
        extractor = ExtractJsonColumnView()
        results = []

        for row in sample_rows:
            cell = Cell.objects.get(
                row=row,
                column_id=config["column_id"],
                column__dataset=dataset,
                deleted=False,
            )
            value = extractor._process_cell(cell, config["json_key"])
            results.append(
                {"row_id": str(row.id), "input": cell.value, "output": value}
            )

        return results

    def _preview_classify(self, config, sample_rows, organization_id, dataset):
        """Preview classification operation"""
        classifier = ClassifyColumnView()
        results = []

        for row in sample_rows:
            cell = Cell.objects.get(
                row=row,
                column_id=config["column_id"],
                column__dataset=dataset,
                deleted=False,
            )
            value, value_infos = classifier._classify_cell(
                cell=cell,
                labels=config["labels"],
                model=config.get("language_model_id", "gpt-4o"),
            )
            results.append(
                {
                    "row_id": str(row.id),
                    "input": cell.value,
                    "output": value,
                    "details": value_infos,
                }
            )

        return results

    def _preview_extract_entities(self, config, sample_rows, organization_id, dataset):
        """Preview entity extraction operation"""
        extractor = ExtractEntitiesView()
        results = []

        for row in sample_rows:
            cell = Cell.objects.get(
                row=row,
                column_id=config["column_id"],
                column__dataset=dataset,
                deleted=False,
            )
            value, value_infos = extractor._extract_entities(
                cell=cell,
                instruction=config["instruction"],
                model=config.get("language_model_id", "gpt-4o"),
            )
            results.append(
                {
                    "row_id": str(row.id),
                    "input": cell.value,
                    "output": json.dumps(value),
                    "details": value_infos,
                }
            )

        return results

    def _preview_api_call(self, config, sample_rows, organization_id, dataset):
        """Preview API call operation"""
        api_caller = AddApiColumnView()
        results = []

        api_config = config.get("config", config)

        for row in sample_rows:
            if "column_id" not in config:
                # Create a temporary cell with the row so variable substitution works
                cell = Cell(row=row, value=None)
                value = api_caller._make_api_call(
                    cell=cell, config=api_config, dataset=dataset
                )
                results.append({"row_id": str(row.id), "output": json.dumps(value)})
            else:
                cell = Cell.objects.get(
                    row=row,
                    column_id=config["column_id"],
                    column__dataset=dataset,
                    deleted=False,
                )
                value = api_caller._make_api_call(cell, api_config, dataset=dataset)
                results.append(
                    {
                        "row_id": str(row.id),
                        "input": cell.value,
                        "output": json.dumps(value),
                    }
                )

        return results

    def _preview_execute_code(self, config, sample_rows, organization_id, dataset):
        """Preview Python code execution"""
        executor = ExecutePythonCodeView()
        results = []

        for row in sample_rows:
            value, value_infos = executor._execute_python_code(row, config["code"])
            results.append(
                {
                    "row_id": str(row.id),
                    "output": json.dumps(value),
                    "details": value_infos,
                }
            )

        return results

    def _preview_conditional(self, config, sample_rows, organization_id, dataset):
        """Preview conditional operation"""
        conditional = ConditionalColumnView()
        results = []

        for row in sample_rows:
            value, value_infos = conditional._process_row(
                row, config["config"], organization_id
            )
            results.append(
                {
                    "row_id": str(row.id),
                    "output": json.dumps(value),
                    "details": value_infos,
                }
            )

        return results

    def _preview_vector_db(self, config, sample_rows, organization_id, dataset):
        """Preview vector database operation"""
        vector_db = AddVectorDBColumnView()
        results = []
        workspace_id = getattr(_request_workspace(self.request), "id", None)
        vector_config = config.get("config", config)

        for row in sample_rows:
            column = Column.objects.get(
                id=config["column_id"], dataset=dataset, deleted=False
            )
            value, value_infos = vector_db._process_row(
                row, column, vector_config, organization_id, workspace_id
            )
            results.append(
                {
                    "row_id": str(row.id),
                    "input": Cell.objects.get(row=row, column=column).value,
                    "output": f"Error: {value_infos['reason']}"
                    if "reason" in value_infos
                    else json.dumps(value),
                    **({"details": value_infos} if value_infos else {}),
                }
            )

        return results
