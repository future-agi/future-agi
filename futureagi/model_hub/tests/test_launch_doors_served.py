"""Every path a launch build offers has a route, and the import operations the
launch keeps off are ones the imports serializer really refuses."""

import re
import uuid

import pytest
from django.urls import Resolver404, resolve

# The templates the launch doors call (frontend/src/launch/madeReal.js
# MADE_REAL_PATHS); the frontend test src/launch/__tests__/paths-offered.test.js
# holds the same list.
SERVED_TEMPLATES = [
    "/model-hub/datasets/{dataset_id}/baseline/",
    "/agentcc/decisions/models/",
    "/model-hub/datasets/{dataset_id}/result-reviews/",
    "/model-hub/datasets/{dataset_id}/corrections/",
    "/model-hub/datasets/{dataset_id}/corrections/{correction_id}/",
    "/model-hub/annotation-queues/{queue_id}/invites/",
    "/model-hub/annotation-queues/{queue_id}/invites/{invite_id}/",
    "/model-hub/review-links/{token}/",
    "/model-hub/review-links/{token}/items/{item_id}/",
    "/model-hub/experiments/v2/{experiment_id}/runs/",
    "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/session/",
    "/model-hub/datasets/imports/",
    "/model-hub/datasets/imports/jobs/{job_id}/",
    "/model-hub/datasets/{dataset_id}/sources/",
    "/model-hub/datasets/{dataset_id}/sources/{source_id}/",
    "/model-hub/datasets/{dataset_id}/sources/{source_id}/refresh/",
    "/model-hub/r4/connect/machines/",
    "/model-hub/r4/runs/{run_id}/activity/",
    "/model-hub/r4/runs/{run_id}/control/",
    "/model-hub/datasets/{dataset_id}/access/",
    "/model-hub/datasets/{dataset_id}/assignments/",
    "/model-hub/datasets/{dataset_id}/assignments/{assignment_id}/",
    "/model-hub/datasets/{dataset_id}/best-of/",
    "/model-hub/datasets/{dataset_id}/classification/",
    "/model-hub/datasets/{dataset_id}/comments/",
    "/model-hub/datasets/{dataset_id}/derived-metrics/",
    "/model-hub/datasets/{dataset_id}/result-columns/",
    "/model-hub/datasets/{dataset_id}/result-columns/values/",
    "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/",
    "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/{comment_id}/",
    "/model-hub/datasets/{dataset_id}/task-compare/",
    "/model-hub/datasets/{dataset_id}/task-compare/review/",
    "/model-hub/develops/{dataset_id}/add_expression_column/",
    "/model-hub/leaderboards/",
    "/model-hub/leaderboards/{leaderboard_id}/",
    "/model-hub/r4/datasets/{dataset_id}/voice-summary/",
    "/model-hub/r4/runs/{run_id}/paths/",
    "/model-hub/results/match/",
    "/model-hub/workspaces/{workspace_id}/sharing-policy/",
]


def _sample_path(template):
    def fill(match):
        name = match.group(1)
        # A review token is an opaque string; every other id is a UUID.
        return "x" * 43 if name == "token" else str(uuid.uuid4())

    return re.sub(r"\{([^}]+)\}", fill, template)


def test_the_list_holds_39_distinct_templates():
    assert len(set(SERVED_TEMPLATES)) == 39


@pytest.mark.parametrize("template", SERVED_TEMPLATES)
def test_a_served_template_resolves_to_a_view(template):
    try:
        match = resolve(_sample_path(template))
    except Resolver404:
        pytest.fail(f"no route serves {template}")
    assert callable(match.func)


def _imports(**override):
    from model_hub.serializers.dataset_imports import ImportRequestSerializer

    body = {
        "op": "preview",
        "source": {"kind": "dataset", "dataset_id": str(uuid.uuid4())},
        "target": {"dataset_id": str(uuid.uuid4())},
        **override,
    }
    return ImportRequestSerializer(data=body)


def test_the_imports_serializer_accepts_its_real_shapes():
    assert _imports().is_valid()
    assert _imports(shape="per_trace").is_valid()


@pytest.mark.parametrize(
    "override",
    [
        {"shape": "match_rows", "match": {"by": "metadata", "key": "row_id"}},
        {"target": {"new": {"name": "copy"}}},
        {"source": {"kind": "generate", "mode": "kb_refresh"}},
    ],
)
def test_the_imports_serializer_accepts_the_operations_once_kept_off(override):
    if override.get("shape") == "match_rows":
        override = {
            **override,
            "source": {"kind": "traces", "project_id": str(uuid.uuid4())},
        }
    assert _imports(**override).is_valid()


@pytest.mark.parametrize(
    "override",
    [
        {"shape": "match_rows"},
        {"target": {}},
        {"target": {"dataset_id": str(uuid.uuid4()), "new": {"name": "copy"}}},
        {"target": {"new": {"name": ""}}},
        {"source": {"kind": "generate", "mode": "regenerate"}},
    ],
)
def test_the_imports_serializer_still_refuses_incomplete_operations(override):
    assert not _imports(**override).is_valid()
