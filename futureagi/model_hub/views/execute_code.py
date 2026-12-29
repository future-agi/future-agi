"""Sandboxed Python code column execution endpoint."""

import logging

from django.core.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from agentic_eval.core_evals.fi_utils.custom_code_pause import (
    PAUSED_MESSAGE,
    custom_code_paused,
)
from model_hub.models.choices import DataTypeChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Column
from model_hub.serializers.contracts import (
    MODEL_HUB_ERROR_RESPONSES,
    PythonCodeColumnRequestSerializer,
)
from model_hub.serializers.develop_dataset_contracts import (
    DynamicColumnCreateResponseSerializer,
)
from model_hub.services import column_code
from model_hub.throttles import CodeColumnThrottle, PlatformFeatureLimited
from model_hub.views.dynamic_columns import (
    _request_dataset,
    execute_python_code_async,
)
from model_hub.views.utils.disabled_code import (
    code_execution_disabled_message,
    code_refusal_applies,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = logging.getLogger(__name__)


class SandboxedExecutePythonCodeView(PlatformFeatureLimited, APIView):
    """Execute custom Python code column via sandboxed executor."""

    platform_throttle = CodeColumnThrottle
    always_runs_code = True
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]

    def _execute_python_code(self, row, code, *, target_column_id=None, timeout_s=None):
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
            except Exception:
                logger.exception("Failed to clean up column after permission error")
            return self._gm.bad_request("Access denied.")
        except Exception as e:
            try:
                if "new_column" in locals():
                    new_column.delete()
            except Exception:
                logger.exception("Failed to clean up column after execution error")
            logger.exception("Error in execution of code: %s", e)
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_EXECUTE_CODE")
            )
