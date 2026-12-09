"""The declared response schemas match what dataset version create and the runs catalog send."""

from drf_yasg import openapi
from rest_framework.views import APIView

from model_hub.serializers.dataset_versions import (
    DatasetVersionCreateResponseSerializer,
)
from model_hub.serializers.results_runs import ResultsRunsResponseSerializer
from tfc.utils.api_contracts import ManagementAPIAutoSchema


def _definitions(serializer):
    inspector = ManagementAPIAutoSchema(
        view=APIView(),
        path="/shape/",
        method="GET",
        components=openapi.ReferenceResolver(
            openapi.SCHEMA_DEFINITIONS, force_init=True
        ),
        request=None,
        overrides={},
    )
    inspector.serializer_to_schema(serializer)
    return inspector.components.with_scope(openapi.SCHEMA_DEFINITIONS)


def test_runs_scope_declares_a_count_and_a_flag():
    scope = _definitions(ResultsRunsResponseSerializer())["ResultsRunsResult"][
        "properties"
    ]["scope"]
    scope = (
        scope
        if "properties" in scope
        else _definitions(ResultsRunsResponseSerializer())[
            scope["$ref"].rsplit("/", 1)[-1]
        ]
    )
    assert scope["properties"]["population"]["type"] == "integer"
    assert scope["properties"]["complete"]["type"] == "boolean"
    assert set(scope["required"]) == {"population", "complete"}


def test_version_create_result_is_one_of_two_disjoint_shapes():
    result = _definitions(DatasetVersionCreateResponseSerializer())[
        "DatasetVersionCreateResult"
    ]
    row_save, snapshot = result["x-oneOf"]
    assert row_save["required"] == ["version", "row_id_map"]
    assert not set(row_save["required"]) & set(snapshot["required"])
    assert {"id", "dataset", "created_at"} <= set(snapshot["required"])
    assert snapshot["properties"]["created_by"]["format"] == "uuid"
    assert snapshot["properties"]["created_by"]["x-nullable"] is True
