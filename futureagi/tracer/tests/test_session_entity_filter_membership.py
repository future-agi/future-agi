"""Offline session routing/entity-grain regressions; no live SQL execution."""

from datetime import datetime, timedelta


import pytest

from tracer.services.trajectdb.query_builders.session_list import (
    SessionListQueryBuilderV2,
)

pytestmark = pytest.mark.unit
PROJECT = "00000000-0000-4000-8000-000000000001"
OTHER_PROJECT = "00000000-0000-4000-8000-000000000002"
SESSION = "00000000-0000-4000-8000-000000000003"
LABEL = "00000000-0000-4000-8000-000000000004"
END = datetime(2026, 9, 5, 7)


def _filter(
    key, value=None, *, kind="text", operation="equals", source="SPAN_ATTRIBUTE"
):
    return {
        "column_id": key,
        "filter_config": {
            "col_type": source,
            "filter_type": kind,
            "filter_op": operation,
            "filter_value": value,
        },
    }


def _builder(*filters, org=False):
    return SessionListQueryBuilderV2(
        **(
            {"project_ids": [PROJECT, OTHER_PROJECT]}
            if org
            else {"project_id": PROJECT}
        ),
        filters=[
            _filter(
                "created_at",
                [(END - timedelta(days=7)).isoformat(), END.isoformat()],
                kind="datetime",
                operation="between",
                source="SYSTEM_METRIC",
            ),
            *filters,
        ],
        annotation_label_ids=[LABEL],
        annotation_label_ids_by_project={PROJECT: [LABEL], OTHER_PROJECT: []},
        eval_config_ids=[],
        bounded_internal_scan=True,
    )
