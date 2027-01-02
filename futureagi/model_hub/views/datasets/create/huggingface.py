import traceback
import uuid

import requests
import structlog
from django.db import transaction
from rest_framework.generics import CreateAPIView
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from analytics.utils import (
    MixpanelEvents,
    MixpanelTypes,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from model_hub.models.choices import (
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Column, Row
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    HuggingFaceDatasetConfigRequestSerializer,
    HuggingFaceDatasetCreateRequestSerializer,
)
from model_hub.serializers.develop_dataset import DatasetSerializer
from model_hub.serializers.develop_dataset_contracts import (
    DatasetCreateStartedResponseSerializer,
    HuggingFaceDatasetConfigResponseSerializer,
)
from model_hub.services.huggingface_access import (
    HubAccessTokenNeeded,
    hub_headers,
    needs_access_token,
    organization_hub_token,
)
from model_hub.services.huggingface_capability import (
    HUGGINGFACE_IMPORT_UNAVAILABLE,
    huggingface_import_available,
)
from model_hub.services.huggingface_revision import (
    RevisionImportError,
    import_revision,
    resolve_commit,
    revision_info,
)
from model_hub.utils.utils import (
    get_data_type_huggingface,
    load_hf_dataset_with_retries,
)
from model_hub.utils.workspace_scope import request_organization
from model_hub.views.utils.dataset_limit import (
    dataset_add_refusal,
    dataset_row_limit_reached_response,
)
from model_hub.views.utils.hugginface import (
    HuggingFaceDatasetInfoError,
    get_huggingface_dataset_info,
    mark_huggingface_import_columns_failed,
    record_huggingface_import_workflow_id,
)
from model_hub.views.utils.utils import get_recommendations
from tfc.constants.api_calls import APICallStatusChoices, APICallTypeChoices
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import DatasetLimitCheckFailedErrorSerializer
from tfc.utils.drf_hardening import SafeJSONParser as JSONParser
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.parse_errors import parse_serialized_errors

try:
    from ee.usage.utils.usage_entries import (
        ROW_LIMIT_REACHED_MESSAGE,
        log_and_deduct_cost_for_resource_request,
    )
except ImportError:
    ROW_LIMIT_REACHED_MESSAGE = None
    log_and_deduct_cost_for_resource_request = None

logger = structlog.get_logger(__name__)


def _latest_commit(dataset_path, organization_id):
    """The commit the configuration answer pins, or None to leave it unpinned.

    A pin is only offered where the import can read a commit (the `ml`
    extra). A Hub that cannot answer leaves the import unpinned, as before.
    """
    if not huggingface_import_available():
        return None
    try:
        return resolve_commit(dataset_path, organization_id)
    except HubAccessTokenNeeded:
        raise
    except Exception:
        # Best effort: the import still works from the branch's latest state.
        logger.exception(
            "huggingface_dataset_revision_unresolved", dataset_path=dataset_path
        )
        return None


class GetHuggingFaceDatasetConfigView(APIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer]
    parser_classes = (MultiPartParser, FormParser, JSONParser)

    @validated_request(
        request_serializer=HuggingFaceDatasetConfigRequestSerializer,
        responses={
            200: HuggingFaceDatasetConfigResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        try:
            dataset_path = request.validated_data["dataset_path"]
            organization = request_organization(self.request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            organization_id = organization.id

            if not dataset_path:
                return self._gm.bad_request(get_error_message("DATASET_PATH_MISSING"))

            if not organization_id:
                return self._gm.bad_request("Organization not found")

            try:
                revision = request.validated_data.get("revision")
                if revision:
                    # A named branch, tag or commit: answer for that commit.
                    if not huggingface_import_available():
                        return self._gm.bad_request(HUGGINGFACE_IMPORT_UNAVAILABLE)
                    dataset_info = revision_info(
                        dataset_path, organization_id, revision
                    )
                else:
                    dataset_info = get_huggingface_dataset_info(
                        dataset_path, organization_id
                    )
                    # Pin the commit this answer describes, so create and
                    # add-rows read the snapshot the user previewed.
                    commit = _latest_commit(dataset_path, organization_id)
                    if commit:
                        dataset_info["revision"] = commit
                return self._gm.success_response(
                    {
                        "message": "Dataset configuration retrieved successfully",
                        "dataset_info": dataset_info,
                    }
                )
            except HubAccessTokenNeeded as e:
                return self._gm.bad_request(str(e))
            except HuggingFaceDatasetInfoError as e:
                if 400 <= e.status_code < 500 or e.status_code == 501:
                    logger.warning(
                        "huggingface_dataset_config_unavailable",
                        dataset_path=dataset_path,
                        status_code=e.status_code,
                    )
                else:
                    logger.exception(
                        "huggingface_dataset_config_fetch_failed",
                        dataset_path=dataset_path,
                        status_code=e.status_code,
                    )
                if e.status_code == 501:
                    return self._gm.bad_request(
                        get_error_message("CONTAINS_ARBITRARY_CODE")
                    )
                return self._gm.bad_request(
                    get_error_message("FAILED_TO_FETCH_DATASET")
                )
            except Exception as e:
                logger.exception(
                    f"huggingface: Error in fetching the dataset configurations: {str(e)}"
                )
                if str(e) == "501":
                    return self._gm.bad_request(
                        get_error_message("CONTAINS_ARBITRARY_CODE")
                    )
                return self._gm.bad_request(
                    get_error_message("FAILED_TO_FETCH_DATASET")
                )

        except Exception as e:
            logger.exception(
                f"huggingface: Error in fetching the dataset configurations: {str(e)}"
            )
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_DATASET_CONFIG")
            )


class CreateDatasetFromHuggingFaceView(CreateAPIView):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    parser_classes = (MultiPartParser, FormParser, JSONParser)

    def get_huggingface_dataset_info(
        self,
        dataset_name,
        split_name,
        organization_id=None,
        config_name: str | None = None,
    ):
        """The dataset viewer's size entry for one split.

        Subsets often share split names, so a given subset must match as well.
        Without one, the first entry with the split name is used.
        """
        subset = (config_name or "").strip()
        hf_token = None
        try:
            # The organization's own saved Hugging Face key, or no token.
            hf_token = organization_hub_token(organization_id)
            headers = hub_headers(hf_token)
            API_URL = (
                f"https://datasets-server.huggingface.co/size?dataset={dataset_name}"
            )
            response = requests.get(API_URL, headers=headers, timeout=30)
            response.raise_for_status()
            splits = response.json().get("size").get("splits")
            try:
                split_info = next(
                    split_data
                    for split_data in splits
                    if split_data.get("split") == split_name
                    and (not subset or split_data.get("config") == subset)
                )
                return split_info
            except StopIteration:
                logger.error(
                    "huggingface_split_not_found",
                    dataset_name=dataset_name,
                    config_name=subset,
                    split_name=split_name,
                )
                return self._gm.internal_server_error_response(
                    get_error_message("FAILED_TO_LOAD_DATASET_FROM_HUGGINGFACE")
                )
        except Exception as e:
            if needs_access_token(e, hf_token):
                raise HubAccessTokenNeeded() from e
            logger.exception(
                f"huggingface: Error in fetching the dataset rows: {str(e)}"
            )
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_LOAD_DATASET_FROM_HUGGINGFACE")
            )

    @validated_request(
        request_serializer=HuggingFaceDatasetCreateRequestSerializer,
        responses={
            200: DatasetCreateStartedResponseSerializer,
            **MODEL_HUB_ERROR_RESPONSES,
            503: DatasetLimitCheckFailedErrorSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        try:
            organization = request_organization(request)
            if organization is None:
                return self._gm.forbidden_response("Organization context is required.")
            data = request.validated_data
            new_dataset_name = data.get("name")
            model_type = data.get("model_type")
            num_rows = data.get("num_rows")

            dataset_name = data.get("huggingface_dataset_name")
            config_name = data.get("huggingface_dataset_config")
            split = data.get("huggingface_dataset_split")
            revision = data.get("revision")

            if not dataset_name:
                return self._gm.bad_request(get_error_message("DATASET_NAME_MISSING"))

            try:
                file_name = dataset_name.replace(
                    "/", "_"
                )  # Convert path to valid filename
                new_dataset_name = new_dataset_name if new_dataset_name else file_name
            except Exception:
                traceback.print_exc()
                return self._gm.bad_request(
                    get_error_message("FAILED_TO_LOAD_DATASET_FROM_HUGGINGFACE")
                )

            from model_hub.validators.dataset_validators import (
                validate_dataset_name_unique,
            )

            try:
                validate_dataset_name_unique(new_dataset_name, organization)
            except Exception as validation_err:
                return self._gm.bad_request(str(validation_err.detail[0]))

            if num_rows:
                if int(num_rows) < 0:
                    return self._gm.bad_request(get_error_message("ROWS_NOT_POSITIVE"))

            dataset_id = uuid.uuid4()
            dataset_serializer = DatasetSerializer(
                data={
                    "id": dataset_id,
                    "name": new_dataset_name,
                    "organization": organization.id,
                    "model_type": model_type,
                    "user": request.user.id,
                }
            )

            if dataset_serializer.is_valid():
                try:
                    if revision:
                        # Check the subset and split, and size the import,
                        # at the commit the configuration answer pinned.
                        if not huggingface_import_available():
                            return self._gm.bad_request(HUGGINGFACE_IMPORT_UNAVAILABLE)
                        try:
                            revision, config_name, rows_in_dataset = import_revision(
                                dataset_name,
                                config_name,
                                split,
                                organization.id,
                                revision,
                                num_rows,
                            )
                        except RevisionImportError as e:
                            return self._gm.bad_request(str(e))
                    else:
                        dataset_info = self.get_huggingface_dataset_info(
                            dataset_name, split, organization.id, config_name
                        )
                        if not num_rows and not isinstance(dataset_info, dict):
                            # The lookup failed and answered with its error.
                            # A supplied row count does not need the lookup.
                            return dataset_info
                        rows_in_dataset = (
                            int(num_rows) if num_rows else int(dataset_info["num_rows"])
                        )
                    if log_and_deduct_cost_for_resource_request is not None:
                        call_log_row = log_and_deduct_cost_for_resource_request(
                            organization,
                            api_call_type=APICallTypeChoices.ROW_ADD.value,
                            config={"total_rows": rows_in_dataset},
                            workspace=request.workspace,
                        )
                        if (
                            call_log_row is None
                            or call_log_row.status
                            == APICallStatusChoices.RESOURCE_LIMIT.value
                        ):
                            return dataset_row_limit_reached_response(
                                ROW_LIMIT_REACHED_MESSAGE
                            )
                        call_log_row.status = APICallStatusChoices.SUCCESS.value
                        call_log_row.save()

                    try:
                        first_row = load_hf_dataset_with_retries(
                            dataset_name,
                            config_name,
                            split,
                            str(organization.id),
                            streaming=False,
                            **({"revision": revision} if revision else {}),
                        )
                        if not first_row:
                            return self._gm.bad_request(
                                get_error_message("FAILED_TO_PREVIEW_DATASET")
                            )
                    except HubAccessTokenNeeded as e:
                        return self._gm.bad_request(str(e))
                    except Exception as e:
                        logger.exception(
                            f"huggingface: Error in previewing the dataset: {str(e)}"
                        )
                        return self._gm.bad_request(
                            get_error_message("FAILED_TO_PREVIEW_DATASET")
                        )
                    if log_and_deduct_cost_for_resource_request is not None:
                        call_log_row_entry = log_and_deduct_cost_for_resource_request(
                            organization=organization,
                            api_call_type=APICallTypeChoices.DATASET_ADD.value,
                            workspace=request.workspace,
                        )
                        refusal = dataset_add_refusal(call_log_row_entry)
                        if refusal is not None:
                            return refusal
                        call_log_row_entry.status = APICallStatusChoices.SUCCESS.value
                        call_log_row_entry.save()

                    columns_to_create = []
                    column_order = []
                    column_config_updates = {}

                    for column_info in first_row["features"]:
                        try:
                            column_name = column_info["name"].strip()

                            data_type = get_data_type_huggingface(column_info)

                            # Create the column object
                            column = Column(
                                id=uuid.uuid4(),
                                name=column_name,
                                data_type=data_type,
                                status=StatusType.RUNNING.value,
                                source=SourceChoices.OTHERS.value,
                            )

                            columns_to_create.append(column)

                            column_config_updates[str(column.id)] = {
                                "is_visible": True,
                                "is_frozen": None,
                            }
                        except Exception as e:
                            logger.exception(
                                f"huggingface: Error in creating column: {str(e)}"
                            )
                            return self._gm.bad_request(
                                get_error_message(
                                    "FAILED_TO_CREATE_DATASET_FROM_HUGGINGFACE"
                                )
                            )

                    with transaction.atomic():
                        dataset = dataset_serializer.save(
                            workspace=getattr(request, "workspace", None)
                        )
                        for column in columns_to_create:
                            column.dataset = dataset
                        # Bulk create columns in the database
                        Column.objects.bulk_create(columns_to_create)

                        for column in columns_to_create:
                            column_order.append(str(column.id))

                        dataset.column_order = column_order
                        dataset.column_config = column_config_updates
                        dataset.save()

                        rows_to_create = [
                            Row(id=uuid.uuid4(), dataset=dataset, order=index)
                            for index in range(rows_in_dataset)
                        ]
                        if rows_to_create:
                            Row.objects.bulk_create(rows_to_create, batch_size=1000)

                    rows = {
                        index: str(row.id) for index, row in enumerate(rows_to_create)
                    }

                    get_recommendations(dataset)

                    if request.headers.get("X-Api-Key") is not None:
                        properties = get_mixpanel_properties(
                            user=request.user,
                            dataset=dataset,
                            row_count=rows_in_dataset,
                            type=MixpanelTypes.HUGGINGFACE.value,
                        )
                        track_mixpanel_event(
                            MixpanelEvents.SDK_DATASET_CREATE.value, properties
                        )

                except HubAccessTokenNeeded as e:
                    return self._gm.bad_request(str(e))
                except Exception as e:
                    logger.exception(
                        f"huggingface: Error in creating the dataset from huggingface: {str(e)}"
                    )
                    return self._gm.bad_request(
                        get_error_message("FAILED_TO_CREATE_DATASET_FROM_HUGGINGFACE")
                    )
            else:
                return self._gm.bad_request(parse_serialized_errors(dataset_serializer))

            # Start processing using Temporal
            # Import the activity to register it
            import tfc.temporal.background_tasks.activities  # noqa: F401
            from tfc.temporal.drop_in import start_activity

            try:
                workflow_id = start_activity(
                    "process_huggingface_dataset_activity",
                    args=(
                        str(dataset.id),
                        dataset_name,
                        config_name,
                        split,
                        str(organization.id),
                        rows_in_dataset,
                        column_order,
                        rows,
                        *([revision] if revision else []),
                    ),
                    queue="tasks_l",
                )
            except Exception:
                mark_huggingface_import_columns_failed(
                    dataset_id=str(dataset.id),
                    column_order=column_order,
                    imported_column_ids=column_order,
                    rows=rows,
                )
                raise
            record_huggingface_import_workflow_id(
                str(dataset.id), column_order, workflow_id
            )

            return self._gm.success_response(
                {
                    "message": "Dataset creation started successfully. Please check in some time",
                    "dataset_id": str(dataset.id),
                    "dataset_name": dataset.name,
                    "dataset_model_type": dataset.model_type,
                }
            )
        except Exception as e:
            traceback.print_exc()
            logger.exception(
                f"huggingface: Error in creating the dataset from huggingface: {str(e)}"
            )
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_DATASET_FROM_HUGGINGFACE")
            )
