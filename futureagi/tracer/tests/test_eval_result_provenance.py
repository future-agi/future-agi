from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.models.observation_span import EvalTargetType
from tracer.services.eval_result_provenance import (
    EXECUTION_PROJECT_KEY,
    stamp_execution_project,
)


@pytest.mark.parametrize(
    ("target", "field"),
    [(EvalTargetType.SPAN, "observation_span"), (EvalTargetType.TRACE, "trace")],
)
def test_execution_provenance_uses_the_loaded_source(target, field):
    project = uuid4()
    metadata = {EXECUTION_PROJECT_KEY: "untrusted", "explanation": "keep me"}
    fields = {
        "target_type": target,
        field: SimpleNamespace(project_id=project),
        "custom_eval_config": SimpleNamespace(project_id=uuid4()),
        "output_metadata": metadata,
    }

    stamp_execution_project(fields)

    assert fields["output_metadata"] == {
        EXECUTION_PROJECT_KEY: str(project),
        "explanation": "keep me",
    }
    assert metadata[EXECUTION_PROJECT_KEY] == "untrusted"


def test_missing_source_does_not_trust_an_evaluator_supplied_project():
    fields = {"output_metadata": {EXECUTION_PROJECT_KEY: "untrusted"}}
    stamp_execution_project(fields)
    assert fields["output_metadata"] == {}


@pytest.mark.parametrize("outcome", [{"error": True}, {"skipped_reason": "no input"}])
def test_non_verdict_metadata_is_unchanged(outcome):
    metadata = {"error": "existing diagnostic"}
    fields = {
        **outcome,
        "observation_span": SimpleNamespace(project_id=uuid4()),
        "output_metadata": metadata,
    }
    stamp_execution_project(fields)
    assert fields["output_metadata"] is metadata
