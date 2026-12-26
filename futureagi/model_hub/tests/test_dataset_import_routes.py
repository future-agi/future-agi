"""The dataset import paths the launch doors call have a route, and the import
operations the launch keeps off are ones the imports serializer really refuses."""

import re
import uuid

import pytest
from django.urls import Resolver404, resolve

# The dataset import templates the launch doors call
# (frontend/src/launch/madeReal.js MADE_REAL_PATHS).
SERVED_TEMPLATES = [
    "/model-hub/datasets/imports/",
    "/model-hub/datasets/imports/jobs/{job_id}/",
    "/model-hub/datasets/{dataset_id}/sources/",
    "/model-hub/datasets/{dataset_id}/sources/{source_id}/",
    "/model-hub/datasets/{dataset_id}/sources/{source_id}/refresh/",
]


def _sample_path(template):
    return re.sub(r"\{([^}]+)\}", lambda _: str(uuid.uuid4()), template)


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
