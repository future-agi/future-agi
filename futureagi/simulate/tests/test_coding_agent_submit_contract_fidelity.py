from drf_yasg import openapi

from simulate.serializers.agent_fix import (
    AgentFixBaselineRunSerializer,
    AgentFixCheckRunSerializer,
    AgentFixCodingAgentAttemptSerializer,
    AgentFixVerdictSerializer,
)
from tfc.utils.schema_defaults import RepeatedQueryArrayInspector


def test_locked_paths_form_data_emits_collection_format_multi():
    field = AgentFixCodingAgentAttemptSerializer().fields["locked_paths"]
    assert getattr(field, "swagger_collection_format", None) == "multi"

    param = openapi.Parameter(
        name="locked_paths",
        in_=openapi.IN_FORM,
        type=openapi.TYPE_ARRAY,
        items=openapi.Items(type=openapi.TYPE_STRING),
    )
    inspector = RepeatedQueryArrayInspector(None, None, None, None, None, [])
    result = inspector.process_result(param, "field_to_swagger_object", field)
    assert result["collectionFormat"] == "multi"


def test_redacted_read_fields_preserve_allow_null():
    verdict_fields = AgentFixVerdictSerializer().fields
    assert verdict_fields["held_back_pass_rate"].allow_null is True

    check_run_fields = AgentFixCheckRunSerializer().fields
    assert check_run_fields["run_id"].allow_null is True
    assert check_run_fields["test_execution_id"].allow_null is True

    baseline_fields = AgentFixBaselineRunSerializer().fields
    assert baseline_fields["run_id"].allow_null is True
