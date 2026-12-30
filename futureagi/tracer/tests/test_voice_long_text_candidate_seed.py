"""Voice long-text reads must use exact acquisition without speculative caps."""

from datetime import datetime, timedelta

import pytest

from tracer.services.trajectdb.query_builders.voice_call_list import (
    VoiceCallListQueryBuilderV2,
)

pytestmark = pytest.mark.unit
PROJECT = "11111111-1111-4111-8111-111111111111"
END = datetime(2026, 8, 1)
VALUES = [
    f"https://recordings.example.invalid/{'a' * 90}/{index}" for index in range(3)
]


def voice_builder(*, operation="in", values=None, days=365, **kwargs):
    return VoiceCallListQueryBuilderV2(
        project_id=PROJECT,
        page_size=25,
        filters=[
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [END - timedelta(days=days), END],
                },
            },
            {
                "column_id": "call.recording.url",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "text",
                    "filter_op": operation,
                    "filter_value": VALUES if values is None else values,
                },
            },
        ],
        **kwargs,
    )


@pytest.mark.parametrize(
    "operation,values",
    [
        ("in", [VALUES[0], "short"]),
        ("in", [VALUES[0], "K" * 100]),
        ("not_in", VALUES),
        ("not_equals", VALUES[0]),
        ("not_contains", VALUES[0]),
    ],
)
def test_voice_filters_without_exhaustive_long_text_witness_keep_existing_plan(
    operation, values
):
    builder = voice_builder(operation=operation, values=values)
    assert not builder.supports_filter_candidate_seed_page()


