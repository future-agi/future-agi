import inspect
import json
import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import wraps

import numpy as np
import structlog
from django.db import close_old_connections, transaction
from django.db.models import Q
from drf_yasg.utils import swagger_auto_schema
from requests.exceptions import HTTPError
from requests.exceptions import JSONDecodeError as ResponseJSONDecodeError
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.models.workspace import Workspace
from agentic_eval.core.embeddings.embedding_manager import (
    model_manager,
)
from agentic_eval.core.embeddings.serving_client import (
    HUB_MODEL_ID_MESSAGE,
    HUB_MODEL_PROVIDERS,
    SERVING_UNAVAILABLE_MESSAGE,
    require_serving,
    serving_available,
)

try:
    from agentic_eval.core.embeddings.serving_client import ServingRequestRefusedError
except ImportError:
    from model_hub._compat.ext_symbols import ServingRequestRefusedError
from agentic_eval.core.utils.functions import is_uuid
from agentic_eval.core_evals.fi_evals import *  # noqa: F403
from agentic_eval.core_evals.run_prompt.litellm_response import RunPrompt
from model_hub.models.api_key import SecretModel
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
    huggingface_embedding_model_refusal,
)
from model_hub.serializers.develop_dataset_contracts import (
    DynamicColumnCreateResponseSerializer,
    DynamicColumnMessageResponseSerializer,
    PreviewDatasetOperationResponseSerializer,
)
from model_hub.services import column_code
from model_hub.services.selective_rerun import selected_rows, track_generation_inputs
from model_hub.throttles import CodeColumnThrottle, PlatformFeatureLimited
from model_hub.utils.api_column_request import (
    VECTOR_DB_UNAVAILABLE_MESSAGE,
    VECTOR_DB_URL_SUB_TYPES,
    ApiColumnError,
    api_config_error,
    check_client_address,
    check_weaviate_address,
    conditional_api_config_error,
    redirect_message,
    response_text,
    vector_db_config_error,
)
from model_hub.utils.column_concurrency import bounded_concurrency
from model_hub.utils.json_path_resolver import parse_json_safely, resolve_json_path
from model_hub.utils.model_endpoints import (
    refuse_platform_values,
    without_platform_identity_fields_at_any_depth,
)
from model_hub.utils.secret_scope import (
    SCOPE_DENIED,
    authorized_dataset,
    live_authority,
    request_authority,
    scoped_embedding_key,
    scoped_secret,
    validate_conditional_config,
    validate_operation_config,
    validate_vector_config,
)
from model_hub.utils.utils import (
    remove_empty_text_from_messages,
)
from model_hub.views.run_prompt import populate_placeholders
from model_hub.views.utils.disabled_code import (
    code_execution_disabled_message,
    code_refusal_applies,
    conditional_config_uses_code,
    custom_code_columns_enabled,
    refuse_disabled_code_task,
)
from model_hub.views.utils.rerun_cells import (
    ROW_PROCESSING_ERROR,
    give_every_rerun_row_a_cell,
    prepare_source_rerun_cells,
)

# Define a Celery task for running the evaluation
# Define a Celery task for running the evaluation
from tfc.telemetry import wrap_for_thread
from tfc.temporal import temporal_activity

try:
    from tfc.utils import outbound_destination
except ImportError:
    from model_hub._compat import outbound_destination
from tfc.utils.api_contracts import validated_request
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

# =============================================================================
# Constants for batch processing
# =============================================================================
BATCH_SIZE = 500  # Number of cells to process in each batch for bulk operations


def _invalid_embedding_config(embedding_config) -> bool:
    if embedding_config is None:
        return False
    if not isinstance(embedding_config, dict):
        return True
    provider = embedding_config.get("type")
    if provider is not None and not isinstance(provider, str):
        return True
    return provider in HUB_MODEL_PROVIDERS and not is_hub_model_id(  # noqa: F405
        embedding_config.get("model", "all-mpnet-base-v2")
    )


def _request_organization(request):
    return getattr(request, "organization", None) or request.user.organization


def _request_organization_id(request):
    organization = _request_organization(request)
    return getattr(organization, "id", organization)


def _request_workspace(request):
    return getattr(request, "workspace", None)


def _request_workspace_filter(request, field_name="workspace"):
    workspace = _request_workspace(request)
    if not workspace:
        try:
            from tfc.utils.workspace_scope import empty_workspace_filter
        except ImportError:
            from model_hub._compat.workspace_scope import empty_workspace_filter

        return empty_workspace_filter()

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
    return Dataset.no_workspace_objects.filter(
        organization_id=_request_organization_id(request)
    ).filter(_request_workspace_filter(request))


def _request_column_queryset(request):
    return Column.objects.filter(
        dataset__organization_id=_request_organization_id(request)
    ).filter(_request_workspace_filter(request, field_name="dataset__workspace"))


def _request_dataset(request, dataset_id):
    return _request_dataset_queryset(request).filter(id=dataset_id).first()


def _api_config_secret_ids(config):
    """The secret ids an API-call config names in its params and headers."""
    secret_ids = []
    if not isinstance(config, dict):
        return secret_ids
    for section in ("params", "headers"):
        entries = config.get(section) or {}
        if not isinstance(entries, dict):
            continue
        for entry in entries.values():
            if isinstance(entry, dict) and entry.get("type") == "Secret":
                secret_ids.append(entry.get("value"))
    return secret_ids


def _unknown_secret_ids(secret_ids, organization_id):
    """The non-empty ids among ``secret_ids`` that name no secret of
    ``organization_id``."""
    wanted = {str(secret_id) for secret_id in secret_ids if secret_id}
    valid = [secret_id for secret_id in wanted if is_uuid(secret_id)]
    found = {
        str(secret_id)
        for secret_id in SecretModel.objects.filter(
            id__in=valid, organization_id=organization_id
        ).values_list("id", flat=True)
    }
    return wanted - found


class AddVectorDBColumnView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    organization_id = None

    def _get_api_key_for_provider(
        self, organization_id, workspace_id, provider, *, authority=None
    ):
        live_authority(authority, organization_id, workspace_id)
        key = scoped_embedding_key(provider, authority).actual_key
        # A key that holds a reference instead of a literal value is refused
        # before any call uses it (ModelConfigurationRefused); a key is
        # returned without the reserved identity fields at any depth.
        refuse_platform_values(key)
        return without_platform_identity_fields_at_any_depth(key)

    def _query_vector_db(
        self, text_input, config, organization_id, workspace_id=None, *, authority=None
    ):
        """Query only after both credential references and the dataset are authorized.
        Qdrant and Weaviate columns are refused before any embedding or client call."""
        if config.get("sub_type") in VECTOR_DB_URL_SUB_TYPES:
            raise ValueError(VECTOR_DB_UNAVAILABLE_MESSAGE)
        live_authority(authority, organization_id, workspace_id)
        validate_vector_config(config, authority)
        # A saved config (column metadata, a conditional branch) can name a
        # Hugging Face model that is now off the allowlist. Refuse it before
        # model serving, with the message add_vector_db_column gives. Raised
        # outside the try below, like require_serving(), so the row is
        # recorded as an error with this message.
        refusal = huggingface_embedding_model_refusal(config.get("embedding_config"))
        if refusal:
            raise ValueError(refusal)
        # Every embedding type goes through model serving.
        require_serving()
        try:
            # 1. Set up the embedding model based on config
            embedding_config = config.get("embedding_config", {})
            embedding_type = embedding_config.get("type", "")
            if embedding_type == "openai":
                api_key = self._get_api_key_for_provider(
                    organization_id, workspace_id, "openai", authority=authority
                )
                embedding_vector = model_manager.get_embeddings(
                    text_input,
                    "openai",
                    embedding_config.get("model", "text-embedding-3-small"),
                    model_params={"api_key": api_key},
                )
            elif embedding_type == "huggingface":
                api_key = self._get_api_key_for_provider(
                    organization_id, workspace_id, "huggingface", authority=authority
                )
                embedding_vector = model_manager.get_embeddings(
                    text_input,
                    "huggingface",
                    embedding_config.get("model", "all-mpnet-base-v2"),
                    model_params={"api_key": api_key},
                )
            elif embedding_type == "sentence_transformers":
                api_key = self._get_api_key_for_provider(
                    organization_id, workspace_id, "huggingface", authority=authority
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
            if isinstance(embedding_vector, list) or hasattr(
                embedding_vector, "tolist"
            ):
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
                return self._query_pinecone(
                    embedding_vector,
                    config,
                    organization_id,
                    workspace_id,
                    authority=authority,
                )

            elif sub_type == "qdrant":
                return self._query_qdrant(
                    embedding_vector,
                    config,
                    organization_id,
                    workspace_id,
                    authority=authority,
                )

            elif sub_type == "weaviate":
                return self._query_weaviate(
                    embedding_vector,
                    text_input,
                    config,
                    organization_id,
                    workspace_id,
                    authority=authority,
                )

            else:
                raise ValueError(f"Unsupported vector database type: {sub_type}")

        except PermissionDenied:
            raise
        except ServingRequestRefusedError:
            # Model serving refused this config and said why: fail the row
            # with that reason instead of a passing cell holding the text.
            raise
        except Exception as e:
            logger.exception(f"Error in vector embedding database: {str(e)}")  # noqa: G004
            return str(e)

    def _query_pinecone(
        self, query, config, organization_id=None, workspace_id=None, *, authority=None
    ):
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

        live_authority(authority, organization_id, workspace_id)
        validate_vector_config(config, authority)
        Pinecone = load_extra("pinecone", "vectordb").Pinecone

        pc = Pinecone(
            api_key=scoped_secret(
                config["api_key"], organization_id, workspace_id, authority=authority
            ).actual_key
        )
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

    def _query_qdrant(
        self, query, config, organization_id=None, workspace_id=None, *, authority=None
    ):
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
        live_authority(authority, organization_id, workspace_id)
        validate_vector_config(config, authority)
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
            qdrant_url = check_client_address(config["url"])  # noqa: F841
            client = QdrantClient(
                url=config["url"],
                api_key=scoped_secret(
                    config["api_key"],
                    organization_id,
                    workspace_id,
                    authority=authority,
                ).actual_key,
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

        except PermissionDenied:
            raise
        except Exception as e:
            raise ValueError(f"Failed to query Qdrant: {e}") from e

    def get_client(
        self,
        config,
        organization_id,
        workspace_id=None,
        use_hybrid=False,
        *,
        authority=None,
    ):
        from tfc.utils.lazy_extras import load_extra

        weaviate = load_extra("weaviate", "vectordb")
        AuthApiKey = weaviate.AuthApiKey

        live_authority(authority, organization_id, workspace_id)
        validate_vector_config(config, authority)
        embedding_config = config.get("embedding_config", {})
        embedding_type = embedding_config.get("type", "")
        key = None
        if embedding_type:
            key = self._get_api_key_for_provider(
                organization_id,
                workspace_id,
                "huggingface"
                if embedding_type == "sentence_transformers"
                else embedding_type,
                authority=authority,
            )

        auth = AuthApiKey(
            api_key=scoped_secret(
                config["api_key"], organization_id, workspace_id, authority=authority
            ).actual_key
        )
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
        *,
        authority=None,
    ):
        try:
            client = self.get_client(
                config,
                organization_id,
                workspace_id,
                config.get("search_type") == "hybrid",
                authority=authority,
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

        except PermissionDenied:
            raise
        except Exception as e:
            raise ValueError(f"Failed to query Weaviate: {e}") from e

    def _process_row(
        self, row, column, config, organization_id, workspace_id=None, *, authority=None
    ):
        live_authority(authority, organization_id, workspace_id)
        if column is None or str(config.get("column_id")) != str(column.pk):
            raise PermissionDenied(SCOPE_DENIED)
        authorized_dataset(
            authority, row.dataset_id, source_id=column.pk, row_id=row.pk
        )
        try:
            input_cell = Cell.objects.get(
                row=row, column=column, dataset_id=row.dataset_id
            )
            query = input_cell.value
            result_info = self._query_vector_db(
                query, config, organization_id, workspace_id, authority=authority
            )
            return result_info, {}
        except PermissionDenied:
            raise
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

            authority = request_authority(request, dataset.id)
            validate_vector_config(config, authority)

            if Column.objects.filter(
                name=new_column_name, dataset=dataset, deleted=False
            ).exists():
                return self._gm.bad_request(get_error_message("COLUMN_NAME_EXISTS"))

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
                    "api_key": config.get("api_key"),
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
                authority["workspace_id"],
                authority={**authority, "destination_id": str(new_column.id)},
            )

            return self._gm.success_response(
                {
                    "message": "Vector DB column created successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except PermissionDenied:
            return self._gm.bad_request(SCOPE_DENIED)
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

        try:
            close_old_connections()
            return extract_json_value(cell.value, json_key)
        finally:
            close_old_connections()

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

    @staticmethod
    def _stored_secret(secret_id, dataset):
        if dataset is None or dataset.organization_id is None:
            raise outbound_destination.DestinationError("secret_scope_missing")
        # Background threads have no reliable middleware workspace context.
        scope = Q(workspace_id=dataset.workspace_id)
        if (
            dataset.workspace_id is None
            or Workspace.no_workspace_objects.filter(
                id=dataset.workspace_id,
                organization_id=dataset.organization_id,
                is_default=True,
            ).exists()
        ):
            # Match the default-workspace visibility rule, including legacy rows.
            scope |= Q(workspace__isnull=True) | Q(
                workspace__is_default=True,
                workspace__organization_id=dataset.organization_id,
            )
        return (
            SecretModel.no_workspace_objects.filter(scope)
            .get(
                id=secret_id,
                organization_id=dataset.organization_id,
                deleted=False,
            )
            .actual_key
        )

    def _make_api_call(self, cell, config, *, dataset=None):
        """Make a bounded API call within the authorized dataset's tenant scope."""
        try:
            # Workers do not necessarily inherit authentication's thread context.
            # Derive authority from the trusted row, never from caller config.
            if cell is not None and cell.row is not None:
                dataset = cell.row.dataset
            # Process parameters
            processed_params = {}
            for param_name, param_config in config.get("params", {}).items():
                if param_config["type"] == "PlainText":
                    processed_params[param_name] = param_config["value"]
                elif param_config["type"] == "Secret":
                    processed_params[param_name] = self._stored_secret(
                        param_config["value"], dataset
                    )
                elif param_config["type"] == "Variable":
                    try:
                        raw_val = param_config["value"]
                        if "{{" in raw_val:
                            processed_params[param_name] = self._replace_variables(
                                raw_val, cell.row
                            )
                        else:
                            processed_params[param_name] = (
                                self._resolve_cell_value(raw_val, cell.row) or ""
                            )
                    except Exception as e:
                        logger.error(f"Error replacing variable: {str(e)}")

            # Process headers
            processed_headers = {}
            for header_name, header_config in config.get("headers", {}).items():
                if header_config["type"] == "PlainText":
                    processed_headers[header_name] = header_config["value"]
                elif header_config["type"] == "Secret":
                    processed_headers[header_name] = self._stored_secret(
                        header_config["value"], dataset
                    )
                elif header_config["type"] == "Variable":
                    try:
                        raw_val = header_config["value"]
                        if "{{" in raw_val:
                            processed_headers[header_name] = self._replace_variables(
                                raw_val, cell.row
                            )
                        else:
                            processed_headers[header_name] = self._resolve_cell_value(
                                raw_val, cell.row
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

            # Make the API call
            response = outbound_destination.request(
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
            response.raise_for_status()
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
            if raise_errors:  # noqa: F405
                raise
            return str(e), {"response_status": 400}
        except Exception as e:
            # Codes only: exception messages may contain stored header/URL secrets.
            reason = (
                str(e)
                if isinstance(e, outbound_destination.DestinationError)
                else type(e).__name__
            )
            logger.warning("API column request refused or failed", reason=reason)
            if isinstance(e, HTTPError):
                return "upstream request failed", {"response_status": 400}
            if isinstance(e, ResponseJSONDecodeError):
                return "upstream response could not be decoded", {
                    "response_status": 400
                }
            return outbound_destination.PUBLIC_ERROR, {"response_status": 400}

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

            if _unknown_secret_ids(
                _api_config_secret_ids(config), dataset.organization_id
            ):
                return self._gm.bad_request("Secret not found")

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

    def _execute_python_code(self, row, code, *, target_column_id=None, timeout_s=None):
        """Run the column's code for one row in the sandboxed executor.

        Returns (text, None) for a value or (None, {"reason": ...}) for an
        error cell. Nothing runs in this process. A column that cannot run at
        all (executor unreachable, sandbox unavailable, deployment pause,
        switch off) raises ColumnCodeSetupError.
        """
        return column_code.run_row(
            row,
            code,
            target_column_id=target_column_id,
            timeout_s=(
                column_code.DEFAULT_TIMEOUT_S if timeout_s is None else timeout_s
            ),
        )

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
            concurrency = column_code.clamp_concurrency(data.get("concurrency", 5))
            timeout_s = column_code.clamp_timeout(
                data.get("timeout_s", column_code.DEFAULT_TIMEOUT_S)
            )

            # Validation
            if not all([code]):
                return self._gm.bad_request(get_error_message("CODE_MISSING"))

            dataset = _request_dataset(request, dataset_id)
            if not dataset:
                return self._gm.not_found(get_error_message("DATASET_NOT_FOUND"))

            # Capability contract: with the deployment switch off, no column is
            # created and no task is queued.
            if code_refusal_applies("execute_code"):
                return self._gm.bad_request(code_execution_disabled_message())

            authority = request_authority(request, dataset.id)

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
                metadata={
                    "code": code,
                    "concurrency": concurrency,
                    "timeout_s": timeout_s,
                    "code_language": "python",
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
            execute_python_code_async.delay(
                code,
                dataset.id,
                concurrency,
                new_column.id,
                authority={**authority, "destination_id": str(new_column.id)},
            )

            return self._gm.success_response(
                {
                    "message": "Python code execution completed successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except PermissionDenied:
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:  # noqa: BLE001, S110
                pass
            return self._gm.bad_request(SCOPE_DENIED)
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


class ConditionalColumnView(APIView):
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
                        cell = Cell.objects.get(column__id=match, row=row)
                        value = cell.value
                        if value:
                            try:
                                json_data = json.loads(value)
                                value = json.dumps(
                                    json_data
                                )  # Keep JSON data as string for evaluation
                            except json.JSONDecodeError:
                                value = str(value).strip().lower()
                        condition = condition.replace(
                            f"{{{{{match}}}}}",
                            str(cell.value) if cell.value is not None else "",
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
            logger.error("conditional_row_traceback", traceback=traceback.format_exc())
            return False

    def _process_branch(self, row, branch_config, org_id=None, *, authority=None):
        """Process a branch without borrowing an owner or ambient workspace."""
        live_authority(authority, org_id)
        authorized_dataset(authority, row.dataset_id, row_id=row.pk)
        validate_conditional_config([branch_config], authority)
        try:
            node_config = branch_config.get("branch_node_config", {})
            output_type = node_config.get("type")
            config = node_config.get("config", {})

            logger.debug("Processing branch", branch_type=output_type)

            # Get source column if specified
            source_column = None
            if config.get("column_id"):
                source_column = Column.objects.get(id=config["column_id"])

            if output_type == "static_value":
                return config.get("value"), None

            elif output_type == "column_value":
                if not config.get("column_id"):
                    return None, None
                cell = Cell.objects.get(column_id=config["column_id"], row=row)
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
                return executor._execute_python_code(
                    row,
                    config.get("code"),
                    target_column_id=(authority or {}).get("destination_id"),
                    timeout_s=config.get("timeout_s"),
                )

            elif output_type == "api_call":
                executor = AddApiColumnView()
                if not source_column:
                    return executor._make_api_call(
                        cell=None,
                        config=config.get("config"),
                        dataset=row.dataset,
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
                    col_id=None,
                    model_name=config.get("model"),
                    template_format=config.get("configuration", {}).get(
                        "template_format"
                    ),
                )
                messages = remove_empty_text_from_messages(messages)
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
                    tools=config.get("tools"),  # Default tools
                    output_format=config.get("output_format"),  # Default output format
                    workspace_id=(
                        row.dataset.workspace.id if row.dataset.workspace else None
                    ),
                )
                return executor.litellm_response()

            elif output_type == "retrieval":
                executor = AddVectorDBColumnView()
                return executor._process_row(
                    row,
                    source_column,
                    config,
                    org_id,
                    authority["workspace_id"],
                    authority=authority,
                )

            else:
                return None, None

        except PermissionDenied:
            raise
        except Exception as e:
            traceback.print_exc()
            logger.error(f"Error processing branch: {str(e)}")
            return None, None

    def _process_row(self, row, config, org_id=None, *, authority=None):
        """Process a row only with explicit current execution authority."""
        live_authority(authority, org_id)
        authorized_dataset(authority, row.dataset_id, row_id=row.pk)
        validate_conditional_config(config, authority)
        try:
            final_value = None
            final_value_infos = None

            # Track if any condition has been met
            condition_met = False

            logger.debug("Processing conditional row")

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
                        row, branch, org_id=org_id, authority=authority
                    )
                    if value is not None:
                        final_value = value
                        final_value_infos = value_infos
                        break  # Exit after first matching condition

            return final_value, final_value_infos

        except PermissionDenied:
            raise
        except Exception as e:
            logger.error("conditional_row_traceback", traceback=traceback.format_exc())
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

            # Capability contract: a branch that runs custom code is refused before
            # any column is created or task queued.
            if code_refusal_applies("conditional", config):
                return self._gm.bad_request(code_execution_disabled_message())

            authority = request_authority(request, dataset.id)
            validate_conditional_config(config, authority)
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
                config,
                dataset.id,
                concurrency,
                new_column.id,
                authority={**authority, "destination_id": str(new_column.id)},
            )

            return self._gm.success_response(
                {
                    "message": "Conditional column created successfully",
                    "new_column_id": str(new_column.id),
                    "new_column_name": new_column.name,
                }
            )

        except PermissionDenied:
            return self._gm.bad_request(SCOPE_DENIED)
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

            authority = request_authority(
                request, operation_column.dataset_id, require_write=False
            )
            validate_operation_config(
                operation_column.metadata, authority, source=operation_column.source
            )
            return self._gm.success_response(
                {
                    "column_id": str(operation_column.id),
                    "metadata": operation_column.metadata,
                }
            )

        except PermissionDenied:
            return self._gm.bad_request(SCOPE_DENIED)
        except Exception:  # noqa: BLE001
            # Neither exception text nor traceback locals may contain saved refs.
            logger.error("Error in getting operation configurations")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_OPERATION_CONFIGURATIONS")
            )


class RerunOperationView(PlatformFeatureLimited, APIView):
    platform_throttle = CodeColumnThrottle
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    valid_operation_types = {
        "classify",
        "extract_entities",
        "extract_json",
        "execute_code",
        "conditional",
        "vector_db",
        "api_call",
    }

    @validated_request(
        request_serializer=RerunOperationRequestSerializer,
        responses={200: RerunOperationResponseSerializer, **MODEL_HUB_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    @transaction.atomic
    def post(self, request, column_id, *args, **kwargs):
        """Rerun a specific operation with its stored configuration"""
        try:
            data = request.validated_data
            operation_type = data.get("operation_type")
            metadata = data.get("config", {})

            if not operation_type:
                return self._gm.bad_request(get_error_message("MISSING_OPERATION_TYPE"))

            if operation_type not in self.valid_operation_types:
                return self._gm.bad_request(f"Invalid operation type: {operation_type}")

            # Get the column with its metadata
            column = (
                _request_column_queryset(request)
                .select_for_update(of=("self",))
                .filter(
                    id=column_id,
                    deleted=False,
                )
                .first()
            )
            if not column:
                return self._gm.not_found(get_error_message("COLUMN_NOT_FOUND"))

            # The stored source is authoritative: choosing a non-code operation
            # must not repurpose a disabled Python column or clear its cells.
            # Keep authentication, validation and scoped not-found answers first.
            if column.source == SourceChoices.PYTHON_CODE.value:
                if not custom_code_columns_enabled():
                    return self._gm.bad_request(code_execution_disabled_message())
                if operation_type != "execute_code":
                    return self._gm.bad_request(
                        "This column runs custom code and can only be re-run as code."
                    )
            elif operation_type == "execute_code" and custom_code_columns_enabled():
                return self._gm.bad_request(
                    "Only a custom code column can be re-run as code."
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
                    new_code = metadata.get("code", effective_metadata.get("code"))
                    if isinstance(new_code, str) and (
                        len(new_code.encode("utf-8")) > column_code.MAX_CODE_BYTES
                    ):
                        return self._gm.bad_request("The code is larger than 64 KB.")
                    timeout_s = metadata.get(
                        "timeout_s", effective_metadata.get("timeout_s")
                    )
                    if timeout_s is not None and not (
                        isinstance(timeout_s, int)
                        and not isinstance(timeout_s, bool)
                        and 1 <= timeout_s <= column_code.MAX_TIMEOUT_S
                    ):
                        return self._gm.bad_request(
                            "The time limit must be a whole number from 1 to 30 seconds."
                        )
                    effective_metadata.update(
                        {
                            "code": new_code,
                            "concurrency": column_code.clamp_concurrency(
                                metadata.get(
                                    "concurrency",
                                    effective_metadata.get("concurrency", 5),
                                )
                            ),
                            "timeout_s": column_code.clamp_timeout(timeout_s),
                            "code_language": "python",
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
                            "api_key": metadata.get(
                                "api_key", effective_metadata.get("api_key")
                            ),
                            "embedding_config": metadata.get(
                                "embedding_config",
                                effective_metadata.get("embedding_config"),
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

            # Capability contract: custom code (execute_code, or a conditional whose
            # effective config, sent or stored, has a code branch) is refused
            # before the metadata, status and cell writes below and before
            # any task is queued.
            if code_refusal_applies(operation_type, effective_metadata.get("config")):
                return self._gm.bad_request(code_execution_disabled_message())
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

            config_error = self._rerun_config_error(operation_type, effective_metadata)
            if config_error:
                return self._gm.bad_request(get_error_message(config_error))
            authority = None
            if operation_type in {"conditional", "vector_db", "execute_code"}:
                authority = {
                    **request_authority(request, column.dataset_id),
                    "destination_id": str(column.pk),
                }
            reference_error = self._rerun_reference_error(
                operation_type, effective_metadata, column, authority=authority
            )
            if reference_error:
                return self._gm.bad_request(reference_error)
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

            if column.status == StatusType.RUNNING.value:
                return self._gm.bad_request("Wait for the current generation to finish")

            if metadata:
                column.metadata = effective_metadata
                column.save(update_fields=["metadata"])

            scope = data.get("scope", "all")
            if operation_type == "execute_code" and scope == "changed":
                # Nothing records what a code column's inputs were, so there is
                # no reliable "changed" signal: re-run every row.
                scope = "all"
            self.row_ids = selected_rows(column, scope)
            if not self.row_ids:
                return self._gm.success_response(
                    {
                        "message": "No rows need rerunning",
                        "column_id": str(column.id),
                        "status": "completed",
                    }
                )
            existing_rows = set(
                map(
                    str,
                    Cell.objects.filter(
                        column=column,
                        dataset_id=column.dataset_id,
                        deleted=False,
                        row_id__in=self.row_ids,
                    ).values_list("row_id", flat=True),
                )
            )
            Cell.objects.bulk_create(
                [
                    Cell(
                        column=column,
                        dataset_id=column.dataset_id,
                        row_id=row_id,
                        status=CellStatus.RUNNING.value,
                    )
                    for row_id in self.row_ids
                    if row_id not in existing_rows
                ]
            )
            Cell.objects.filter(
                column=column,
                dataset_id=column.dataset_id,
                row_id__in=self.row_ids,
                deleted=False,
            ).update(status=CellStatus.RUNNING.value, value_infos=json.dumps({}))

            # Reset column status
            column.status = StatusType.RUNNING.value
            column.save(update_fields=["status"])

            if operation_type == "classify":
                return self._rerun_classification(
                    column, effective_metadata, column.dataset.id
                )
            elif operation_type == "extract_entities":
                return self._rerun_entity_extraction(
                    column, effective_metadata, column.dataset.id
                )
            elif operation_type == "extract_json":
                return self._rerun_json_extraction(
                    column, effective_metadata, column.dataset.id
                )
            elif operation_type == "execute_code":
                return self._rerun_python_code(
                    column, effective_metadata, column.dataset.id, authority=authority
                )
            elif operation_type == "conditional":
                return self._rerun_conditional(
                    column, effective_metadata, column.dataset.id, authority=authority
                )
            elif operation_type == "vector_db":
                return self._rerun_vector_db(
                    column, effective_metadata, column.dataset.id, authority=authority
                )
            elif operation_type == "api_call":
                return self._rerun_api_call(
                    column, effective_metadata, column.dataset.id
                )

        except PermissionDenied:
            return self._gm.bad_request(SCOPE_DENIED)
        except Exception as e:
            logger.exception(f"Error in rerunning operation: {str(e)}")
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RERUN_OPERATION")
            )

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

    def _rerun_reference_error(
        self, operation_type, metadata, column, *, authority=None
    ):
        """Validate effective references before metadata/status/cell mutation."""
        if operation_type in {"conditional", "vector_db"}:
            authorized_dataset(authority, column.dataset_id, destination_id=column.pk)
            if operation_type == "conditional":
                validate_conditional_config(metadata.get("config"), authority)
            else:
                validate_vector_config(metadata, authority)
            return None
        if operation_type in {
            "classify",
            "extract_entities",
            "extract_json",
            "vector_db",
        }:
            source_column_id = str(metadata.get("column_id"))
            if not (
                is_uuid(source_column_id)
                and Column.objects.filter(
                    id=source_column_id, dataset_id=column.dataset_id, deleted=False
                ).exists()
            ):
                return get_error_message("COLUMN_NOT_FOUND")
        organization_id = column.dataset.organization_id
        if operation_type == "vector_db" and _unknown_secret_ids(
            [metadata.get("api_key")], organization_id
        ):
            return "Secret not found"
        if operation_type == "api_call" and _unknown_secret_ids(
            _api_config_secret_ids(self._api_call_config(metadata)), organization_id
        ):
            return "Secret not found"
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

    def _rerun_classification(self, column, metadata, dataset_id):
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
            transaction.on_commit(
                lambda: classify_column_async.delay(
                    source_column_id,
                    labels,
                    model,
                    concurrency,
                    dataset_id,
                    str(column.id),
                    True,
                    row_ids=self.row_ids,
                )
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

    def _rerun_entity_extraction(self, column, metadata, dataset_id):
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
            transaction.on_commit(
                lambda: extract_async.delay(
                    source_column_id,
                    instruction,
                    model,
                    concurrency,
                    dataset_id,
                    str(column.id),
                    True,
                    row_ids=self.row_ids,
                )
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

    def _rerun_json_extraction(self, column, metadata, dataset_id):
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
            transaction.on_commit(
                lambda: extract_json_async.delay(
                    source_column_id,
                    json_key,
                    concurrency,
                    dataset_id,
                    str(column.id),
                    True,
                    row_ids=self.row_ids,
                )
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

    def _rerun_python_code(self, column, metadata, dataset_id, *, authority=None):
        """Rerun Python code execution for the selected rows, under the
        caller's authority."""
        authorized_dataset(authority, dataset_id, destination_id=column.id)
        try:
            # Extract configuration from metadata
            code = metadata.get("code")
            concurrency = metadata.get("concurrency", 5)

            if not code:
                return self._gm.bad_request(
                    get_error_message("INVALID_PYTHON_CODE_CONFIGURATION")
                )

            # Trigger the async task once the row writes above are committed.
            transaction.on_commit(
                lambda: execute_python_code_async.delay(
                    code,
                    dataset_id,
                    concurrency,
                    str(column.id),
                    True,
                    row_ids=self.row_ids,
                    authority=authority,
                )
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

    def _rerun_conditional(self, column, metadata, dataset_id, *, authority=None):
        """Rerun conditional operation with the newly admitted selected scope."""
        authorized_dataset(authority, dataset_id, destination_id=column.pk)
        validate_conditional_config(metadata.get("config"), authority)
        try:
            # Extract configuration from metadata
            conditional_config = metadata.get("config")
            concurrency = metadata.get("concurrency", 5)

            if not conditional_config:
                return self._gm.bad_request(
                    get_error_message("INVALID_CONDITIONAL_CONFIGURATION")
                )

            # Trigger the async task
            transaction.on_commit(
                lambda: conditional_column_async.delay(
                    conditional_config,
                    dataset_id,
                    concurrency,
                    str(column.id),
                    True,
                    row_ids=self.row_ids,
                    authority=authority,
                )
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

    def _rerun_vector_db(self, column, metadata, dataset_id, *, authority=None):
        """Rerun vector database operation without deriving authority from its row."""
        authorized_dataset(authority, dataset_id, destination_id=column.pk)
        validate_vector_config(metadata, authority)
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
            transaction.on_commit(
                lambda: add_vector_db_column_async.delay(
                    vector_db_config,
                    dataset_id,
                    concurrency,
                    source_column_id,
                    organization_id,
                    str(column.id),
                    authority["workspace_id"],
                    True,
                    row_ids=self.row_ids,
                    authority=authority,
                )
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

    def _rerun_api_call(self, column, metadata, dataset_id):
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
            transaction.on_commit(
                lambda: add_api_column_async.delay(
                    api_config,
                    dataset_id,
                    concurrency,
                    str(column.id),
                    True,
                    row_ids=self.row_ids,
                )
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
@track_generation_inputs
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
    # Process cells concurrently with select_related for optimization
    source_cells = list(
        Cell.objects.filter(column_id=column_id, deleted=False).select_related(
            "row", "column"
        )
    )
    eligible = Row.objects.filter(dataset_id=dataset_id, deleted=False)
    if row_ids is not None:
        eligible = eligible.filter(id__in=row_ids)
    selected = set(map(str, eligible.values_list("id", flat=True)))
    source_cells = [cell for cell in source_cells if str(cell.row_id) in selected]
    total_processed = 0
    failed_cells = 0
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    if is_rerun:
        # Every row this rerun processes gets a cell to refill first, so each
        # row is stored by the rule below: never a PASS cell with value None.
        # Finalize missing sources within the same live-row scope as execution.
        prepare_source_rerun_cells(
            [cell.row_id for cell in source_cells],
            dataset_id,
            new_column_id,
            selected_row_ids=selected,
        )
        # Update existing cells with select_related
        existing_cells = list(
            Cell.objects.filter(column_id=new_column_id, deleted=False).select_related(
                "row"
            )
        )
        existing_cells_map = {str(cell.row_id): cell for cell in existing_cells}
        cells_to_update = []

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
                    existing_cell = existing_cells_map[str(cell.row_id)]

                    if value_infos and "reason" in value_infos:
                        failed_cells += 1
                        existing_cell.value = None
                        existing_cell.value_infos = json.dumps(value_infos)
                        existing_cell.status = CellStatus.ERROR.value
                    else:
                        existing_cell.value = classification
                        existing_cell.value_infos = json.dumps(
                            value_infos if value_infos else {}
                        )
                        existing_cell.status = CellStatus.PASS.value
                        total_processed += 1
                    cells_to_update.append(existing_cell)

                except Exception as e:
                    failed_cells += 1
                    logger.error(f"Error processing cell: {str(e)}")
                    # A row that raised gets a controlled public reason; raw
                    # exception details belong only in the server log above.
                    existing_cell = existing_cells_map.get(str(cell.row_id))
                    if existing_cell is not None:
                        existing_cell.value = None
                        existing_cell.value_infos = json.dumps(
                            {"reason": ROW_PROCESSING_ERROR}
                        )
                        existing_cell.status = CellStatus.ERROR.value
                        cells_to_update.append(existing_cell)

        # Bulk update (optimization)
        if cells_to_update:
            Cell.objects.bulk_update(
                cells_to_update,
                ["value", "value_infos", "status"],
                batch_size=BATCH_SIZE,
            )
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


@temporal_activity(time_limit=3600, queue="tasks_l")
@track_generation_inputs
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
    # Process cells concurrently with select_related (optimization)
    source_cells = list(
        Cell.objects.filter(column_id=source_column_id, deleted=False).select_related(
            "row", "column"
        )
    )
    eligible = Row.objects.filter(dataset_id=dataset_id, deleted=False)
    if row_ids is not None:
        eligible = eligible.filter(id__in=row_ids)
    selected = set(map(str, eligible.values_list("id", flat=True)))
    source_cells = [cell for cell in source_cells if str(cell.row_id) in selected]
    total_processed = 0
    failed_cells = 0
    view = ExtractEntitiesView()
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    if is_rerun:
        # Every row this rerun processes gets a cell to refill first, so each
        # row is stored by the rule below: never a PASS cell with value None.
        # Finalize missing sources within the same live-row scope as execution.
        prepare_source_rerun_cells(
            [cell.row_id for cell in source_cells],
            dataset_id,
            new_column_id,
            selected_row_ids=selected,
        )
        # Update existing cells with select_related
        existing_cells = list(
            Cell.objects.filter(column_id=new_column_id, deleted=False).select_related(
                "row"
            )
        )
        existing_cells_map = {str(cell.row_id): cell for cell in existing_cells}
        cells_to_update = []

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
                    existing_cell = existing_cells_map[str(cell.row_id)]

                    if value_infos and "reason" in value_infos:
                        failed_cells += 1
                        existing_cell.value = None
                        existing_cell.value_infos = json.dumps(value_infos)
                        existing_cell.status = CellStatus.ERROR.value
                    else:
                        existing_cell.value = entities
                        existing_cell.value_infos = json.dumps(
                            value_infos if value_infos else {}
                        )
                        existing_cell.status = CellStatus.PASS.value
                        total_processed += 1
                    cells_to_update.append(existing_cell)

                except Exception as e:
                    traceback.print_exc()
                    logger.error(f"Failed to process cell: {str(e)}")
                    failed_cells += 1
                    # A row that raised gets a controlled public reason; raw
                    # exception details belong only in the server log above.
                    existing_cell = existing_cells_map.get(str(cell.row_id))
                    if existing_cell is not None:
                        existing_cell.value = None
                        existing_cell.value_infos = json.dumps(
                            {"reason": ROW_PROCESSING_ERROR}
                        )
                        existing_cell.status = CellStatus.ERROR.value
                        cells_to_update.append(existing_cell)

        # Bulk update (optimization)
        if cells_to_update:
            Cell.objects.bulk_update(
                cells_to_update,
                ["value", "value_infos", "status"],
                batch_size=BATCH_SIZE,
            )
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


@temporal_activity(time_limit=3600, queue="tasks_l")
@track_generation_inputs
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
    source_cells = Cell.objects.filter(column_id=column_id, deleted=False)
    eligible = Row.objects.filter(dataset_id=dataset_id, deleted=False)
    if row_ids is not None:
        eligible = eligible.filter(id__in=row_ids)
    selected = set(map(str, eligible.values_list("id", flat=True)))
    source_cells = [cell for cell in source_cells if str(cell.row_id) in selected]
    total_processed = 0
    failed_cells = 0

    if is_rerun:
        # Every row this rerun processes gets a cell to refill first, so each
        # row is stored by the rule below: its value as a PASS cell, or None as
        # an ERROR cell with the reason; never a PASS cell with value None.
        source_cells = list(source_cells)
        # Finalize missing sources within the same live-row scope as execution.
        prepare_source_rerun_cells(
            [cell.row_id for cell in source_cells],
            dataset_id,
            new_column_id,
            selected_row_ids=selected,
        )
        # Update existing cells
        existing_cells = Cell.objects.filter(column_id=new_column_id, deleted=False)
        existing_cells_map = {str(cell.row_id): cell for cell in existing_cells}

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
                    existing_cell = existing_cells_map[str(cell.row_id)]
                    existing_cell.value = value
                    existing_cell.value_infos = json.dumps({})
                    existing_cell.status = CellStatus.PASS.value
                    existing_cell.save()
                    total_processed += 1

                except Exception as e:
                    failed_cells += 1
                    logger.error(f"Error processing cell: {str(e)}")
                    existing_cell = existing_cells_map.get(str(cell.row_id))
                    if existing_cell is not None:
                        existing_cell.value = None
                        existing_cell.value_infos = json.dumps(
                            {"reason": ROW_PROCESSING_ERROR}
                        )
                        existing_cell.status = CellStatus.ERROR.value
                        existing_cell.save()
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
                            value_infos=json.dumps({"reason": ROW_PROCESSING_ERROR}),
                            status=CellStatus.ERROR.value,
                        )
                    )

        # Bulk create all cells at once
        if new_cells:
            Cell.objects.bulk_create(new_cells)

    # insert_embeddings_task.delay(column_ids=[str(new_column_id)])


CODE_COLUMN_SETUP_ERROR = "CodeColumnSetupError"


def _setup_application_error(exc):
    """A Temporal failure for a column that cannot run: retryable only when
    the executor could not be reached (the default policy bounds it to three
    attempts)."""
    from temporalio.exceptions import ApplicationError

    return ApplicationError(
        exc.reason, type=CODE_COLUMN_SETUP_ERROR, non_retryable=not exc.retryable
    )


def _stop_code_column(column_id, dataset_id, exc, row_ids=None):
    """End a code column once: Column FAILED with one reason, and any cell this
    run left RUNNING becomes an ERROR cell with the same reason. No cell is
    written per row."""
    column = Column.objects.filter(id=column_id, dataset_id=dataset_id).first()
    if column is None:
        return
    metadata = dict(column.metadata or {})
    metadata["error_reason"] = exc.reason
    Column.objects.filter(id=column_id).update(
        status=StatusType.FAILED.value, metadata=metadata
    )
    running = Cell.objects.filter(
        column_id=column_id, dataset_id=dataset_id, status=CellStatus.RUNNING.value
    )
    if row_ids is not None:
        running = running.filter(row_id__in=list(row_ids))
    running.update(
        status=CellStatus.ERROR.value,
        value=None,
        value_infos=json.dumps({"reason": exc.reason}),
    )


from temporalio.exceptions import ApplicationError as ApplicationErrorBase  # noqa: E402


def _run_code_batch(code, timeout_s, concurrency, items, stop):
    """Send one batch to the executor. ``items`` are (row, inputs-or-None,
    error-reason-or-None); the calls themselves touch no database. Returns the
    (row, value, infos) results in row order, and the first setup error if
    the column must stop."""

    def one(item):
        row, inputs, reason = item
        if reason is not None:
            return row, None, {"reason": reason}
        if stop.is_set():
            return row, None, None
        try:
            value, infos = column_code.call_executor(code, inputs, timeout_s)
        except column_code.ColumnCodeSetupError as exc:
            stop.set()
            return row, exc, None
        return row, value, infos

    wrapped = wrap_for_thread(one)
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(wrapped, items))
    setup_error = next((r[1] for r in results if isinstance(r[1], Exception)), None)
    return results, setup_error


@temporal_activity(time_limit=3600, queue="tasks_l")
def execute_python_code_async(
    code,
    dataset_id,
    concurrency,
    new_column_id,
    is_rerun=False,
    row_ids=None,
    *,
    authority=None,
):
    # Capability contract: with the deployment switch off this refuses before
    # the first read or the RUNNING status write; stored cells, status and
    # metadata stay as they are.
    if not custom_code_columns_enabled():
        refuse_disabled_code_task()
    # Live authority before the first read (never a cached request decision).
    authorized_dataset(authority, dataset_id, destination_id=new_column_id)
    column = Column.objects.filter(
        id=new_column_id, dataset_id=dataset_id, deleted=False
    ).first()
    if column is None:
        raise PermissionDenied(SCOPE_DENIED)
    try:
        column_code.preflight_column_code()
    except column_code.ColumnCodeSetupError as exc:
        _stop_code_column(new_column_id, dataset_id, exc, row_ids)
        raise _setup_application_error(exc) from exc

    try:
        started = time.monotonic()
        concurrency = bounded_concurrency(column_code.clamp_concurrency(concurrency))
        timeout_s = column_code.clamp_timeout(
            (column.metadata or {}).get("timeout_s", column_code.DEFAULT_TIMEOUT_S)
        )
        rows = list(
            Row.objects.filter(dataset_id=dataset_id, deleted=False).order_by(
                "order", "id"
            )
        )
        if row_ids is not None:
            selected = set(map(str, row_ids))
            rows = [row for row in rows if str(row.id) in selected]
        metadata = dict(column.metadata or {})
        metadata.pop("error_reason", None)
        Column.objects.filter(id=new_column_id).update(
            status=StatusType.RUNNING.value, metadata=metadata
        )

        if is_rerun:
            # Every row this rerun processes gets a cell to refill first, so each
            # row is stored by the rule below: never a PASS cell with value None.
            give_every_rerun_row_a_cell(
                [row.id for row in rows], dataset_id, new_column_id
            )
        existing = {
            str(cell.row_id): cell
            for cell in Cell.objects.filter(column_id=new_column_id, deleted=False)
        }
        if not is_rerun:
            # A retried activity skips rows whose cell is already written.
            rows = [row for row in rows if str(row.id) not in existing]
        run_row_ids = [row.id for row in rows]

        ok = errors = 0
        stop = threading.Event()
        for start in range(0, len(rows), column_code.BATCH_ROWS):
            batch = rows[start : start + column_code.BATCH_ROWS]
            # Authority is live before each batch's calls and again before its
            # writes, so at most one batch runs or is written after a revocation.
            authorized_dataset(authority, dataset_id, destination_id=new_column_id)
            items = []
            for row in batch:
                try:
                    items.append(
                        (row, column_code.row_inputs(row, new_column_id), None)
                    )
                except column_code.RowInputTooLarge:
                    items.append((row, None, column_code.INPUT_TOO_LARGE))
            results, setup_error = _run_code_batch(
                code, timeout_s, concurrency, items, stop
            )
            if setup_error is not None:
                _stop_code_column(new_column_id, dataset_id, setup_error, run_row_ids)
                raise _setup_application_error(setup_error) from setup_error
            authorized_dataset(authority, dataset_id, destination_id=new_column_id)
            new_cells = []
            with transaction.atomic():
                for row, value, infos in results:
                    failed = value is None
                    cell = existing.get(str(row.id))
                    fields = {
                        "value": None if failed else value,
                        "value_infos": json.dumps(infos if failed else {}),
                        "status": (
                            CellStatus.ERROR.value if failed else CellStatus.PASS.value
                        ),
                    }
                    if failed and not infos:
                        fields["value_infos"] = json.dumps(
                            {"reason": column_code.UNUSABLE_ANSWER}
                        )
                    if cell is not None:
                        for name, field_value in fields.items():
                            setattr(cell, name, field_value)
                        cell.save()
                    else:
                        new_cells.append(
                            Cell(
                                dataset_id=dataset_id,
                                column_id=new_column_id,
                                row=row,
                                **fields,
                            )
                        )
                    if failed:
                        errors += 1
                    else:
                        ok += 1
                if new_cells:
                    Cell.objects.bulk_create(new_cells)

    except (column_code.ColumnCodeSetupError, PermissionDenied):
        raise
    except Exception as exc:
        # Any other failure must not leave the column Running for good.
        if not isinstance(exc, ApplicationErrorBase):
            _stop_code_column(
                new_column_id,
                dataset_id,
                column_code.ColumnCodeSetupError(
                    column_code.STOPPED_REASON, retryable=True
                ),
                row_ids,
            )
        raise
    Column.objects.filter(id=new_column_id).update(status=StatusType.COMPLETED.value)
    column_code.audit_line(
        org=(authority or {}).get("organization_id"),
        workspace=(authority or {}).get("workspace_id"),
        user=(authority or {}).get("actor_id"),
        dataset=str(dataset_id),
        column=str(new_column_id),
        rows=len(rows),
        ok=ok,
        errors=errors,
        ms=int((time.monotonic() - started) * 1000),
    )


def _track_authorized_generation_inputs(function):
    """Keep fingerprint reads and finalization inside the worker's authority checks."""
    signature = inspect.signature(function)

    def check_authority(args, kwargs):
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        values = bound.arguments
        authority = values["authority"]
        dataset_id = values["dataset_id"]
        config = values["config"]
        if function.__name__ == "conditional_column_async":
            # Disabled code must still fail before any fingerprint or dataset read.
            if conditional_config_uses_code(config) and not (
                custom_code_columns_enabled()
            ):
                refuse_disabled_code_task()
            authorized_dataset(
                authority, dataset_id, destination_id=values["new_column_id"]
            )
            validate_conditional_config(config, authority)
        else:
            live_authority(authority, values["org_id"], values["workspace_id"])
            authorized_dataset(
                authority, dataset_id, destination_id=values["new_column_id"]
            )
            if isinstance(config, str):
                config = json.loads(config)
            validate_vector_config(config, authority)
            authorized_dataset(
                authority, dataset_id, source_id=values["input_column_id"]
            )

    @wraps(function)
    def checked(*args, **kwargs):
        result = function(*args, **kwargs)
        # Recheck after execution, before tracking writes outputs and snapshots.
        check_authority(args, kwargs)
        return result

    tracked = track_generation_inputs(checked)

    @wraps(function)
    def guarded(*args, **kwargs):
        # The tracking decorator reads inputs before calling the worker body.
        check_authority(args, kwargs)
        return tracked(*args, **kwargs)

    return guarded


@temporal_activity(time_limit=3600, queue="tasks_l")
@_track_authorized_generation_inputs
def conditional_column_async(
    config,
    dataset_id,
    concurrency,
    new_column_id,
    is_rerun=False,
    row_ids=None,
    *,
    authority=None,
):
    # Capability contract: a config with a code branch is refused before the first
    # read or the RUNNING status write.
    if conditional_config_uses_code(config):
        if not custom_code_columns_enabled():
            refuse_disabled_code_task()
        authorized_dataset(authority, dataset_id, destination_id=new_column_id)
        try:
            column_code.preflight_column_code()
        except column_code.ColumnCodeSetupError as exc:
            _stop_code_column(new_column_id, dataset_id, exc, row_ids)
            raise _setup_application_error(exc) from exc
    authorized_dataset(authority, dataset_id, destination_id=new_column_id)
    validate_conditional_config(config, authority)
    concurrency = bounded_concurrency(concurrency)
    view = ConditionalColumnView()
    # Actor/org/selected-workspace authority is independent of resource ownership.
    rows = Row.objects.filter(dataset_id=dataset_id, deleted=False)
    if row_ids is not None:
        selected = set(map(str, row_ids))
        rows = [row for row in rows if str(row.id) in selected]
    organization_id = authority["organization_id"]
    total_processed = 0
    failed_cells = 0
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    if is_rerun:
        # Update existing cells
        existing_cells = Cell.objects.filter(column_id=new_column_id, deleted=False)
        existing_cells_map = {str(cell.row_id): cell for cell in existing_cells}

        # Wrap function with OTel context propagation for thread safety
        wrapped_process_row = wrap_for_thread(view._process_row)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_row = {
                executor.submit(
                    wrapped_process_row,
                    row,
                    config,
                    organization_id,
                    authority=authority,
                ): row
                for row in rows
            }

            for future in as_completed(future_to_row):
                row = future_to_row[future]
                authorized_dataset(
                    authority, dataset_id, destination_id=new_column_id, row_id=row.pk
                )
                validate_conditional_config(config, authority)
                try:
                    value, value_infos = future.result()
                    existing_cell = existing_cells_map.get(str(row.id))

                    if existing_cell:
                        if value_infos and "reason" in value_infos:
                            existing_cell.value = None
                            existing_cell.value_infos = json.dumps(value_infos)
                            existing_cell.status = CellStatus.ERROR.value
                        else:
                            existing_cell.value = value
                            existing_cell.value_infos = json.dumps(
                                value_infos if value_infos else {}
                            )
                            existing_cell.status = CellStatus.PASS.value
                            total_processed += 1
                        existing_cell.save()
                    else:
                        # Create new cell if it doesn't exist during rerun,
                        # with the same status rule as an existing cell: a
                        # row that failed (a refused embedding model, say)
                        # is an ERROR cell carrying its reason.
                        failed = bool(value_infos and "reason" in value_infos)
                        new_cell = Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=row,
                            value=None if failed else value,
                            value_infos=json.dumps(value_infos if value_infos else {}),
                            status=(
                                CellStatus.ERROR.value
                                if failed
                                else CellStatus.PASS.value
                            ),
                        )
                        new_cell.save()
                        if not failed:
                            total_processed += 1
                        logger.error(
                            f"Created new cell for row {row.id} in column {new_column_id} during rerun"
                        )

                except PermissionDenied:
                    raise
                except Exception as e:
                    logger.error(
                        "conditional_row_traceback", traceback=traceback.format_exc()
                    )
                    logger.error(f"Error processing row: {str(e)}")
                    failed_cells += 1
                    existing_cell = existing_cells_map.get(str(row.id))
                    if existing_cell is None:
                        existing_cell = Cell(
                            dataset_id=dataset_id, column_id=new_column_id, row=row
                        )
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
                    wrapped_process_row,
                    row,
                    config,
                    organization_id,
                    authority=authority,
                ): row
                for row in rows
            }

            for future in as_completed(future_to_row):
                row = future_to_row[future]
                authorized_dataset(
                    authority, dataset_id, destination_id=new_column_id, row_id=row.pk
                )
                validate_conditional_config(config, authority)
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
                except PermissionDenied:
                    raise
                except Exception as e:
                    logger.error(
                        "conditional_row_traceback", traceback=traceback.format_exc()
                    )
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
            authorized_dataset(authority, dataset_id, destination_id=new_column_id)
            validate_conditional_config(config, authority)
            for cell in new_cells:
                authorized_dataset(authority, dataset_id, row_id=cell.row_id)
            Cell.objects.bulk_create(new_cells)

    authorized_dataset(authority, dataset_id, destination_id=new_column_id)
    # insert_embeddings_task.delay(column_ids=[str(new_column_id)])


@temporal_activity(time_limit=3600, queue="tasks_l")
@_track_authorized_generation_inputs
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
    *,
    authority=None,
):
    # Missing authority in old serialized jobs is an intentional typed refusal.
    live_authority(authority, org_id, workspace_id)
    authorized_dataset(authority, dataset_id, destination_id=new_column_id)
    # Ensure config is properly deserialized if needed
    if isinstance(config, str):
        config = json.loads(config)
    validate_vector_config(config, authority)
    if str(config.get("column_id")) != str(input_column_id):
        raise PermissionDenied(SCOPE_DENIED)
    authorized_dataset(authority, dataset_id, source_id=input_column_id)
    concurrency = bounded_concurrency(concurrency)
    view = AddVectorDBColumnView()
    input_column = Column.objects.get(id=input_column_id, dataset_id=dataset_id)
    rows = Row.objects.filter(dataset_id=dataset_id, deleted=False)
    if row_ids is not None:
        selected = set(map(str, row_ids))
        rows = [row for row in rows if str(row.id) in selected]
    total_processed = 0
    failed_cells = 0
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    existing = (  # noqa: F841
        {
            cell.row_id: cell
            for cell in Cell.objects.filter(column_id=new_column_id, deleted=False)
        }
        if is_rerun
        else {}
    )
    new_cells = []
    wrapped_process_row = wrap_for_thread(view._process_row)
    if is_rerun:
        # Update existing cells
        existing_cells = Cell.objects.filter(column_id=new_column_id, deleted=False)
        existing_cells_map = {str(cell.row_id): cell for cell in existing_cells}

        # Wrap function with OTel context propagation for thread safety
        wrapped_process_row = wrap_for_thread(view._process_row)

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_row = {
                executor.submit(
                    wrapped_process_row,
                    row,
                    input_column,
                    config,
                    org_id,
                    workspace_id,
                    authority=authority,
                ): row
                for row in rows
            }

            for future in as_completed(future_to_row):
                row = future_to_row[future]
                authorized_dataset(
                    authority,
                    dataset_id,
                    destination_id=new_column_id,
                    source_id=input_column_id,
                    row_id=row.pk,
                )
                validate_vector_config(config, authority)
                if isinstance(future.exception(), PermissionDenied):
                    raise future.exception()
                try:
                    value, value_infos = future.result()
                    existing_cell = existing_cells_map.get(str(row.id))

                    if existing_cell:
                        if value_infos and "reason" in value_infos:
                            # Handle case where function returned error
                            existing_cell.value = None
                            existing_cell.value_infos = json.dumps(value_infos)
                            existing_cell.status = CellStatus.ERROR.value
                            failed_cells += 1
                        else:
                            existing_cell.value = value
                            existing_cell.value_infos = json.dumps(
                                value_infos if value_infos else {}
                            )
                            existing_cell.status = CellStatus.PASS.value
                            total_processed += 1
                        existing_cell.save()
                    else:
                        # Create new cell if it doesn't exist during rerun,
                        # with the same status rule as an existing cell: a
                        # row that failed (a refused embedding model, say)
                        # is an ERROR cell carrying its reason.
                        failed = bool(value_infos and "reason" in value_infos)
                        new_cell = Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=row,
                            value=None if failed else value,
                            value_infos=json.dumps(value_infos if value_infos else {}),
                            status=(
                                CellStatus.ERROR.value
                                if failed
                                else CellStatus.PASS.value
                            ),
                        )
                        new_cell.save()
                        if failed:
                            failed_cells += 1
                        else:
                            total_processed += 1
                        logger.error(
                            f"Created new cell for row {row.id} in column {new_column_id} during rerun"  # noqa: G004
                        )

                except Exception as e:
                    logger.exception(f"Failed to process row: {str(e)}")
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
                    wrapped_process_row,
                    row,
                    input_column,
                    config,
                    org_id,
                    workspace_id,
                    authority=authority,
                ): row
                for row in rows
            }

            for future in as_completed(future_to_row):
                row = future_to_row[future]
                authorized_dataset(
                    authority,
                    dataset_id,
                    destination_id=new_column_id,
                    source_id=input_column_id,
                    row_id=row.pk,
                )
                validate_vector_config(config, authority)
                if isinstance(future.exception(), PermissionDenied):
                    raise future.exception()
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

        if new_cells:
            authorized_dataset(authority, dataset_id, destination_id=new_column_id)
            validate_vector_config(config, authority)
            for cell in new_cells:
                authorized_dataset(authority, dataset_id, row_id=cell.row_id)
            Cell.objects.bulk_create(new_cells)

    authorized_dataset(authority, dataset_id, destination_id=new_column_id)
    # insert_embeddings_task.delay(column_ids=[str(new_column_id)])


@temporal_activity(time_limit=3600, queue="tasks_l")
@track_generation_inputs
def add_api_column_async(
    config, dataset_id, concurrency, new_column_id, is_rerun=False, row_ids=None
):
    view = AddApiColumnView()  # noqa: F841
    dataset = Dataset.no_workspace_objects.get(id=dataset_id)
    # Process all rows ordered by row order
    rows = list(
        Row.objects.filter(dataset_id=dataset_id, deleted=False).order_by("order")
    )
    if row_ids is not None:
        selected = set(map(str, row_ids))
        rows = [row for row in rows if str(row.id) in selected]
    total_processed = 0
    failed_cells = 0
    Column.objects.filter(id=new_column_id).update(status=StatusType.RUNNING.value)

    if is_rerun:
        # Update existing cells with select_related
        existing_cells = list(
            Cell.objects.filter(column_id=new_column_id, deleted=False).select_related(
                "row"
            )
        )
        existing_cells_map = {str(cell.row_id): cell for cell in existing_cells}

        # Wrap function with OTel context propagation for thread safety
        wrapped_make_api_call = wrap_for_thread(make_api_call)  # noqa: F405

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
                future_to_row[
                    executor.submit(
                        wrapped_make_api_call, cell, config, dataset=dataset
                    )
                ] = row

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
                    existing_cell = existing_cells_map.get(str(row.id))
                    result_status = (
                        CellStatus.ERROR.value
                        if value_infos
                        and value_infos.get("response_status", 200) >= 400
                        else CellStatus.PASS.value
                    )

                    if existing_cell:
                        existing_cell.value = value
                        existing_cell.value_infos = (
                            json.dumps(value_infos) if value_infos else None
                        )
                        existing_cell.status = result_status
                        cells_to_update.append(existing_cell)
                        total_processed += 1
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
                                status=result_status,
                            )
                        )
                        total_processed += 1
                        logger.warning(
                            f"Created new cell for row {row.id} in column {new_column_id} during rerun"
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
        wrapped_make_api_call = wrap_for_thread(make_api_call)  # noqa: F405

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_to_row = {}
            for row in rows:
                cell = Cell(
                    dataset_id=dataset_id, column_id=new_column_id, row=row, value=None
                )
                future_to_row[
                    executor.submit(
                        wrapped_make_api_call, cell, config, dataset=dataset
                    )
                ] = row

            # Flush buffer to DB in batches as results complete
            cells_to_create = []

            for future in as_completed(future_to_row):
                row = future_to_row[future]
                try:
                    value, value_infos = future.result()
                    cells_to_create.append(
                        Cell(
                            dataset_id=dataset_id,
                            column_id=new_column_id,
                            row=row,
                            value=value,
                            value_infos=json.dumps(value_infos)
                            if value_infos
                            else None,
                            status=(
                                CellStatus.ERROR.value
                                if value_infos
                                and value_infos.get("response_status", 200) >= 400
                                else CellStatus.PASS.value
                            ),
                        )
                    )
                    total_processed += 1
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

            # Capability contract: no code preview (execute_code, or a conditional with
            # a code branch) reads a row or reaches the executor.
            if code_refusal_applies(
                operation_type, request.validated_data.get("config")
            ):
                return self._gm.bad_request(code_execution_disabled_message())

            if operation_type == "execute_code" and not request.validated_data.get(
                "code"
            ):
                return self._gm.bad_request(get_error_message("CODE_MISSING"))

            authority = None
            if operation_type in {"conditional", "vector_db", "execute_code"}:
                authority = request_authority(request, dataset.id)
                if operation_type == "conditional":
                    validate_conditional_config(
                        request.validated_data.get("config"), authority
                    )
                elif operation_type == "vector_db":
                    validate_vector_config(request.validated_data, authority)
            # Get sample rows only after all credential/source references pass.
            sample_rows = self._get_sample_rows(
                dataset,
                column_code.PREVIEW_ROWS if operation_type == "execute_code" else 3,
            )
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

            # Execute preview
            preview_results = handler(
                request.validated_data,
                sample_rows,
                organization_id,
                dataset,
                **({"authority": authority} if authority is not None else {}),
            )

            return self._gm.success_response(
                {
                    "message": "Preview completed successfully",
                    "preview_results": preview_results,
                    "sample_size": len(sample_rows),
                }
            )

        except PermissionDenied:
            return self._gm.bad_request(SCOPE_DENIED)
        except column_code.ColumnCodeSetupError as e:
            return self._gm.bad_request(e.reason)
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

    def _preview_execute_code(
        self, config, sample_rows, organization_id, dataset, *, authority=None
    ):
        """Preview Python code: at most 5 sample rows, one call in flight, and
        a time limit of at most 10 s. Nothing is stored."""
        authorized_dataset(authority, dataset.pk)
        executor = ExecutePythonCodeView()
        results = []
        options = config.get("config")
        timeout_s = column_code.clamp_timeout(
            (options if isinstance(options, dict) else {}).get(
                "timeout_s", column_code.PREVIEW_TIMEOUT_S
            ),
            cap=column_code.PREVIEW_TIMEOUT_S,
        )

        for row in list(sample_rows)[: column_code.PREVIEW_ROWS]:
            authorized_dataset(authority, dataset.pk, row_id=row.pk)
            value, value_infos = executor._execute_python_code(
                row, config["code"], timeout_s=timeout_s
            )
            results.append(
                {
                    "row_id": str(row.id),
                    "output": json.dumps(value),
                    "details": value_infos,
                }
            )

        return results

    def _preview_conditional(
        self, config, sample_rows, organization_id, dataset, *, authority=None
    ):
        """Preview conditional operation under explicit selected authority."""
        authorized_dataset(authority, dataset.pk)
        validate_conditional_config(config.get("config"), authority)
        conditional = ConditionalColumnView()
        results = []

        for row in sample_rows:
            value, value_infos = conditional._process_row(
                row, config["config"], organization_id, authority=authority
            )
            results.append(
                {
                    "row_id": str(row.id),
                    "output": json.dumps(value),
                    "details": value_infos,
                }
            )

        return results

    def _preview_vector_db(
        self, config, sample_rows, organization_id, dataset, *, authority=None
    ):
        """Preview vector database operation with no ambient/owner grant."""
        authorized_dataset(authority, dataset.pk)
        validate_vector_config(config, authority)
        vector_db = AddVectorDBColumnView()
        results = []
        workspace_id = getattr(_request_workspace(self.request), "id", None)  # noqa: F841
        vector_config = config.get("config", config)  # noqa: F841

        for row in sample_rows:
            column = Column.objects.get(
                id=config["column_id"], dataset=dataset, deleted=False
            )
            value, value_infos = vector_db._process_row(
                row,
                column,
                config,
                organization_id,
                authority["workspace_id"],
                authority=authority,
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
