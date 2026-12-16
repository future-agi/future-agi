# ruff: noqa: F811  (pytest fixtures imported from the sibling module)
"""Live Langfuse patches and the trace-level environment / release (schema 028).

Real PG persistence with all ClickHouse I/O faked, through the live ingestion
path (``patch_mode``).
"""

import pytest

from tracer.models.observation_span import ObservationSpan
from tracer.tests.test_langfuse_live_persistence import (  # noqa: F401
    _generation,
    _trace,
    live,
)

pytestmark = pytest.mark.django_db


def _attrs(span_id):
    return ObservationSpan.no_workspace_objects.get(id=span_id).span_attributes


def test_trace_only_patch_reaches_saved_observations_that_inherited_it(live):
    live.send(
        {**_trace(), "environment": "staging", "release": "r1"},
        [
            _generation("gen-inherits"),
            _generation("gen-own", environment="obs-env", release="obs-rel"),
        ],
    )
    assert _attrs("gen-inherits")["langfuse.environment"] == "staging"

    live.send({"id": "trace-live", "environment": "production", "release": "r2"})

    inherited = _attrs("gen-inherits")
    assert inherited["langfuse.environment"] == "production"
    assert inherited["langfuse.release"] == "r2"
    own = _attrs("gen-own")
    assert own["langfuse.environment"] == "obs-env"
    assert own["langfuse.release"] == "obs-rel"
    root = _attrs("root-trace-live")
    assert root["langfuse.environment"] == "production"
    # The rewritten observation is mirrored to ClickHouse with the new value.
    mirrored = [r for r in live.client.spans if r["id"] == "gen-inherits"]
    assert mirrored[-1]["environment"] == "production"


def test_observation_value_is_not_taken_as_inherited_without_root_value(live):
    live.send(_trace(), [_generation(environment="obs-env", release="obs-rel")])
    assert "langfuse.environment" not in _attrs("root-trace-live")

    live.send(
        {"id": "trace-live", "environment": "production", "release": "r2"},
        [{"id": "generation-live", "type": "GENERATION", "output": "later"}],
    )

    attrs = _attrs("generation-live")
    assert attrs["langfuse.environment"] == "obs-env"
    assert attrs["langfuse.release"] == "obs-rel"
