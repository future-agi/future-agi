"""The declared response schema matches what the runs catalog sends."""

from drf_yasg import openapi
from rest_framework.views import APIView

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

