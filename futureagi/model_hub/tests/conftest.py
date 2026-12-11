"""
Conftest for model_hub app tests.
Provides fixtures specific to model_hub models and test data.
"""

import pytest
from django.urls import get_resolver

from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)


@pytest.fixture(scope="module")
def urlconf_loaded_without_workspace_context():
    """Import the URLconf, and with it every view module, with no workspace context.

    A view's class-level queryset goes through BaseModelManager, which filters
    by the thread-local workspace context when the view module is imported.
    When a test body's ``reverse()`` is the session's first URLconf import, the
    ``user`` fixture's context is still set, and those querysets stay pinned to
    that test's workspace for the rest of the session: later suites (dataset
    optimization, the structured knowledge base) then get 404s and empty lists
    in every other workspace. Modules that call ``reverse()`` in test bodies
    request this fixture, so the import happens here, outside any context.
    """
    clear_workspace_context()
    get_resolver().url_patterns  # noqa: B018 - imports the URLconf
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
    asks for (``ev_pairs``, without its ``("", "")`` filler) with one row that
    names nothing: ``read_trace_evidence`` then decides the trace with no
    link, as it does over a real store, and its own probe, size and
    missing-row rules still run. Each statement is recorded in ``sent``.
    """

    def execute(sql, params, settings, timeout_ms):
        sent.append((sql, params, settings, timeout_ms))
        rows = []
        for project_id, trace_id in params["ev_pairs"]:
            if not trace_id:
                continue
            key = {"ev_project_id": project_id, "ev_trace_id": trace_id}
            if "AS ev_rows" in sql:
                rows.append({**key, "ev_rows": 1})
            else:
                rows.append({**key, "evidence_rows": 0, "evidence": []})
        return rows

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
