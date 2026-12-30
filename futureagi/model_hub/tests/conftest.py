"""
Conftest for model_hub app tests.
Provides fixtures specific to model_hub models and test data.
"""

from importlib import import_module
from itertools import product

import pytest

from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)


@pytest.fixture(scope="session", autouse=True)
def load_model_hub_routes():
    # View classes construct querysets on import. Load them before a test sets
    # a workspace, so the first request can't bind them to that test's data.
    import_module("model_hub.urls")


@pytest.fixture(scope="module")
def urlconf_loaded_without_workspace_context():
    """The URLconf import with no workspace context, for modules that ask for it.

    ``load_model_hub_routes`` already imports it once per session; the results
    suites name this fixture explicitly, so it clears any context and imports
    again (a no-op once loaded) before their ``reverse()`` calls.
    """
    clear_workspace_context()
    import_module("model_hub.urls")
    yield


@pytest.fixture(autouse=True)
def set_workspace_context_fixture(request):
    """Ensure workspace context is set for each test via thread-local storage.

    Only applies to tests that use the workspace and organization fixtures.
    """
    if "workspace" in request.fixturenames and "organization" in request.fixturenames:
        workspace = request.getfixturevalue("workspace")
        organization = request.getfixturevalue("organization")
        set_workspace_context(workspace=workspace, organization=organization)
        yield
        clear_workspace_context()
    else:
        yield


def _evidence_execute_naming_nothing(sent):
    """Stands in for ``simulation_recordings.evidence_execute`` over a trace
    store whose every trace holds rows and no row names a call or a mark.

    Answers the size probe and the evidence statement for each trace the read
    asks for with one row that names nothing: ``read_trace_evidence`` then
    decides the trace with no link, as it does over a real store, and its own
    probe, size and missing-row rules still run. Nothing was named before a
    span was replaced either. Each statement is recorded in ``sent``.
    """
    from tracer.services.simulation_recordings import PROVENANCE_TABLE

    def execute(sql, params, settings, timeout_ms):
        sent.append((sql, params, settings, timeout_ms))
        if PROVENANCE_TABLE in sql:
            return []
        answer = {"ev_rows": 1} if "AS ev_rows" in sql else {"ev_part": "trace"}
        return [
            {"ev_project_id": project_id, "ev_trace_id": trace_id, **answer}
            for project_id, trace_id in product(
                params["ev_key_projects"], params["ev_key_traces"]
            )
        ]

    return execute


@pytest.fixture
def trace_evidence_names_nothing(monkeypatch):
    """Give the annotation queue's recording gate a verdict for every trace it
    asks about: rows exist, and none names a call or a simulation mark.

    For tests of source resolution, copy scope, export batching and eval
    fences, which fake the content of a trace item in the trace store but hold
    no evidence rows for it, so the gate would reach no verdict and fail
    closed. Opt in with ``usefixtures``; it is not applied to the recording
    gate's own tests, which stand in for the evidence read themselves.
    Returns the list of statements sent.
    """
    sent: list = []
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.evidence_execute",
        _evidence_execute_naming_nothing(sent),
    )
    return sent


@pytest.fixture
def prompt_template(db, organization, workspace):
    """Create a PromptTemplate for testing."""
    from model_hub.models.run_prompt import PromptTemplate

    return PromptTemplate.no_workspace_objects.create(
        name="Test Prompt Template",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def prompt_version(db, prompt_template):
    """Create a PromptVersion linked to prompt_template."""
    from model_hub.models.run_prompt import PromptVersion

    return PromptVersion.no_workspace_objects.create(
        original_template=prompt_template,
        template_version="v1",
        prompt_config_snapshot={
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Hello"}]}
            ],
            "configuration": {},
        },
        variable_names={},
    )
