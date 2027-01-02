"""Compatibility wrapper delegating to ``experiment_source_capabilities``.

``experiment_source_capabilities.get_experiment_run_sources`` is the single
source of truth for ``GET /api/capabilities/`` ``experiment_run_sources``.
"""

from types import SimpleNamespace

from model_hub.services.experiment_source_capabilities import (
    AGENTS_TURNED_OFF,
    get_experiment_run_sources,
)

NO_WORKSPACE = "Select a workspace to create an experiment."


def experiment_run_sources(workspace_id):
    """{"workspace_id": ..., "sources": {kind: {"available", "reason"}}}."""
    if not workspace_id:
        return get_experiment_run_sources(None)
    org_id = "workspace-scope"
    scope = SimpleNamespace(
        organization=SimpleNamespace(id=org_id),
        workspace=SimpleNamespace(
            id=workspace_id, organization_id=org_id, is_active=True
        ),
    )
    return get_experiment_run_sources(scope)


__all__ = ["AGENTS_TURNED_OFF", "NO_WORKSPACE", "experiment_run_sources"]
