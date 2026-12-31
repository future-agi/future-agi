"""Regression tests ensuring span list excludes pinned rescore eval copies."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from rest_framework import status

from model_hub.models.ai_model import AIModel
from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.why import RESCORE_CONFIG_KEY

LIST_SPANS_URL = "/tracer/observation-span/list_spans_observe/"


def _make_project(organization, workspace, name: str) -> Project:
    return Project.objects.create(
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
        config=[],
    )


def _date_window_filter() -> str:
    now = datetime.now(UTC).replace(microsecond=0)
    return json.dumps(
        [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [
                        (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                        (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                    ],
                },
            }
        ]
    )


@pytest.mark.django_db
def test_list_spans_observe_excludes_rescore_copies_in_project_and_org_scope(
    auth_client, organization, workspace, store_spans
):
    project = _make_project(organization, workspace, "SpanRescore")
    template = EvalTemplate.objects.create(
        name=f"span-rescore-tmpl-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        config={"type": "score"},
    )
    normal_cfg = CustomEvalConfig.objects.create(
        name="Active span eval",
        project=project,
        eval_template=template,
        config={},
        mapping={},
        filters={},
    )
    rescore_before = CustomEvalConfig.objects.create(
        name="Active span eval (before)",
        project=project,
        eval_template=template,
        config={RESCORE_CONFIG_KEY: "before"},
        mapping={},
        filters={},
    )
    rescore_after = CustomEvalConfig.objects.create(
        name="Active span eval (after)",
        project=project,
        eval_template=template,
        config={RESCORE_CONFIG_KEY: "after"},
        mapping={},
        filters={},
    )

    # Project-scoped span list
    proj_resp = auth_client.post(
        LIST_SPANS_URL,
        {
            "project_id": str(project.id),
            "page_size": 25,
            "page_number": 0,
            "cursor_mode": True,
            "filters": _date_window_filter(),
        },
        format="json",
    )
    assert proj_resp.status_code == status.HTTP_200_OK, proj_resp.data
    proj_col_ids = {
        col["id"] for col in proj_resp.data["result"]["config"] if "id" in col
    }
    assert str(normal_cfg.id) in proj_col_ids
    assert str(rescore_before.id) not in proj_col_ids
    assert str(rescore_after.id) not in proj_col_ids

    # Org/workspace-scoped span list (no project_id)
    org_resp = auth_client.post(
        LIST_SPANS_URL,
        {
            "page_size": 25,
            "page_number": 0,
            "cursor_mode": True,
            "filters": _date_window_filter(),
        },
        format="json",
    )
    assert org_resp.status_code == status.HTTP_200_OK, org_resp.data
    org_col_ids = {
        col["id"] for col in org_resp.data["result"]["config"] if "id" in col
    }
    assert str(normal_cfg.id) in org_col_ids
    assert str(rescore_before.id) not in org_col_ids
    assert str(rescore_after.id) not in org_col_ids
