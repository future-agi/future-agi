"""Validation tests for call_metadata on ALKSimulateResultSerializer."""

import pytest

from simulate.serializers.alk_simulate_ingestion import ALKSimulateResultSerializer


@pytest.mark.parametrize(
    "bad_metadata",
    [
        ["not", "a", "dict"],
        "plain-string",
        42,
        True,
    ],
)
def test_result_serializer_rejects_non_object_call_metadata(bad_metadata):
    serializer = ALKSimulateResultSerializer(
        data={"status": "completed", "call_metadata": bad_metadata}
    )

    assert not serializer.is_valid()
    assert "call_metadata" in serializer.errors


def test_result_serializer_accepts_object_or_omitted_call_metadata():
    with_dict = ALKSimulateResultSerializer(
        data={"status": "completed", "call_metadata": {"source": "sdk"}}
    )
    assert with_dict.is_valid(), with_dict.errors

    without_field = ALKSimulateResultSerializer(data={"status": "completed"})
    assert without_field.is_valid(), without_field.errors
