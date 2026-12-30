"""Users membership over typed, latest-per-span attribute values."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import serializers

from tracer.serializers.filters import FilterListField
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.users_list_manager import UsersListManager

pytestmark = pytest.mark.unit

USER_ID = "00000000-0000-4000-8000-000000000001"
PROJECT_ID = "00000000-0000-4000-8000-000000000002"
ATTRIBUTE_KEY = "customer.tags"


@pytest.fixture
def manager() -> UsersListManager:
    return UsersListManager(
        organization_id="00000000-0000-4000-8000-000000000003",
        allowed_project_ids=[PROJECT_ID],
        requested_columns=[],
        attribute_keys=[ATTRIBUTE_KEY],
    )


def _config(filter_type, operation, expected):
    return FilterListField().run_validation(
        [
            {
                "column_id": ATTRIBUTE_KEY,
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": filter_type,
                    "filter_op": operation,
                    "filter_value": expected,
                },
            }
        ]
    )[0]["filter_config"]


def _collected_row(manager, stored_values):
    """Exercise the collector's JSON serialization and storage provenance."""
    row = {"end_user_id": USER_ID}
    data = (
        [
            {
                "end_user_id": USER_ID,
                "attribute_key": ATTRIBUTE_KEY,
                "attribute_typed_values": [
                    (storage_type, json.dumps(value))
                    for storage_type, value in stored_values
                ],
            }
        ]
        if stored_values
        else []
    )
    with patch(
        "tracer.services.users_list_manager.V2AnalyticsQueryService"
    ) as analytics:
        analytics.return_value.execute_ch_query.return_value = SimpleNamespace(
            data=data
        )
        attributes = manager._read_span_attributes([row], ReadDeadline.start(10_000))
    manager._apply_span_attributes([row], attributes)
    return row


@pytest.mark.parametrize("filter_type", ["text", "string"])
@pytest.mark.parametrize("operation", ["contains", "not_contains"])
def test_text_substring_list_operand_is_rejected_by_serializer(filter_type, operation):
    with pytest.raises(serializers.ValidationError, match="must be strings"):
        _config(filter_type, operation, ["vip", "active"])


