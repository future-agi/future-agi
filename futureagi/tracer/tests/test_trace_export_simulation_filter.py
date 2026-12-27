import uuid

import pytest

from tracer.serializers.trace import (
    TraceExportQuerySerializer,
    TraceVoiceCallListQuerySerializer,
)


@pytest.mark.parametrize("choice", ["exclude", "include", "only"])
def test_trace_export_query_serializer_accepts_simulation_filter(choice):
    pid = str(uuid.uuid4())
    serializer = TraceExportQuerySerializer(
        data={"project_id": pid, "simulation_filter": choice}
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["simulation_filter"] == choice


def test_trace_export_query_serializer_omits_simulation_filter_by_default():
    pid = str(uuid.uuid4())
    serializer = TraceExportQuerySerializer(data={"project_id": pid})
    assert serializer.is_valid(), serializer.errors
    assert "simulation_filter" not in serializer.validated_data


def test_trace_export_query_serializer_rejects_invalid_and_legacy_param():
    pid = str(uuid.uuid4())
    bad_choice = TraceExportQuerySerializer(
        data={"project_id": pid, "simulation_filter": "invalid"}
    )
    assert not bad_choice.is_valid()
    assert "simulation_filter" in bad_choice.errors

    unknown_param = TraceExportQuerySerializer(
        data={"project_id": pid, "remove_simulation_calls": "true"}
    )
    assert not unknown_param.is_valid()
    assert "remove_simulation_calls" in unknown_param.errors


def test_voice_call_list_serializer_preserves_simulation_filter_contract():
    pid = str(uuid.uuid4())
    serializer = TraceVoiceCallListQuerySerializer(
        data={
            "project_id": pid,
            "remove_simulation_calls": True,
            "simulation_filter": "exclude",
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["simulation_filter"] == "exclude"
    assert serializer.validated_data["remove_simulation_calls"] is True
