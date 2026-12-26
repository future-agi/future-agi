import pytest
from rest_framework import serializers

from tracer.serializers.eval_task import EvalTaskDetailsResultSerializer
from tracer.serializers.filters import (
    EVAL_TASK_DETAILS_FILTERS_SCHEMA,
    EVAL_TASK_FILTERS_SCHEMA,
    EvalTaskDetailsFiltersField,
    eval_task_filters_field,
)
from tracer.services.eval_tasks.dataset_source import DATASET_FILTER_KEYS

BASE = {"project_id": "11111111-1111-1111-1111-111111111111"}
DATASET_SCOPE = {
    **BASE,
    "source_type": "dataset",
    "dataset_id": "22222222-2222-2222-2222-222222222222",
    "dataset_name": "Support Golden Set",
}


class TestEvalTaskDetailsDatasetFilters:
    """get_eval_details returns a dataset task's scope inside filters_applied.

    The documented response schema must list those keys, or the frontend's
    runtime contract check reports "Unrecognized keys" for every dataset task.
    """

    def test_details_schema_documents_every_saved_dataset_key(self):
        documented = set(EVAL_TASK_DETAILS_FILTERS_SCHEMA["properties"])
        assert DATASET_FILTER_KEYS <= documented
        assert EVAL_TASK_DETAILS_FILTERS_SCHEMA["additionalProperties"] is False

    def test_details_schema_keeps_the_trace_keys(self):
        trace_keys = set(EVAL_TASK_FILTERS_SCHEMA["properties"])
        assert trace_keys <= set(EVAL_TASK_DETAILS_FILTERS_SCHEMA["properties"])

    def test_details_result_uses_the_dataset_aware_field(self):
        field = EvalTaskDetailsResultSerializer().fields["filters_applied"]
        assert isinstance(field, EvalTaskDetailsFiltersField)

    def test_request_field_still_refuses_dataset_keys(self):
        # Only the dataset-source endpoints may write the dataset scope.
        with pytest.raises(serializers.ValidationError):
            eval_task_filters_field().run_validation(DATASET_SCOPE)
