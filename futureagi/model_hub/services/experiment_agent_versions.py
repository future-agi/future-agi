"""Look up the agent version an experiment config entry may use.

An experiment runs agents from the workspace that holds its source dataset. A
version is usable when that workspace is active and the version's graph is a
live, non-template graph of the same organization and workspace. Graphs with
no workspace belong to the organization's default workspace. Every other pair
answers exactly like a missing one.
"""

from typing import Any

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db.models import Q

from accounts.models.workspace import Workspace
from agent_playground.models.choices import GraphVersionStatus
from agent_playground.models.graph_version import GraphVersion
from model_hub.models.develop_dataset import Dataset


class AgentVersionUnavailable(ValueError):
    """The selected agent version cannot be used by this experiment."""

    def __init__(self, version_id: Any) -> None:
        super().__init__(f"Agent version {version_id} not found.")


def _dataset_workspace(dataset: Dataset, workspace: Any = None) -> Any:
    """Return the active workspace that holds ``dataset``, or None.

    A dataset without a workspace belongs to its organization's default
    workspace. When ``workspace`` is given it must be that same workspace.
    """
    if dataset.organization_id is None:
        return None
    scope = Workspace.no_workspace_objects.filter(
        organization_id=dataset.organization_id,
        is_active=True,
    )
    if dataset.workspace_id is not None:
        scope = scope.filter(id=dataset.workspace_id)
    else:
        scope = scope.filter(is_default=True)
    if workspace is not None:
        scope = scope.filter(id=workspace.id)
    return scope.first()


def resolve_agent_version(
    dataset_id: Any,
    graph_id: Any,
    version_id: Any,
    *,
    workspace: Any = None,
) -> GraphVersion:
    """Return the GraphVersion an experiment on ``dataset_id`` may use.

    ``workspace`` is the request's workspace, when there is one. Raises
    AgentVersionUnavailable unless ``version_id`` is a version of ``graph_id``
    and that graph is a live agent of the dataset's active workspace. Raises
    ValueError when the version is still a draft.
    """
    try:
        dataset = Dataset.no_workspace_objects.get(id=dataset_id)
    except (ObjectDoesNotExist, ValidationError, ValueError, TypeError):
        raise AgentVersionUnavailable(version_id) from None

    current = _dataset_workspace(dataset, workspace)
    if current is None:
        raise AgentVersionUnavailable(version_id)

    graph_scope = Q(graph__workspace_id=current.id)
    if current.is_default:
        graph_scope |= Q(graph__workspace__isnull=True)

    try:
        version = GraphVersion.no_workspace_objects.select_related("graph").get(
            graph_scope,
            id=version_id,
            graph_id=graph_id,
            graph__organization_id=dataset.organization_id,
            graph__is_template=False,
            graph__deleted=False,
        )
    except (ObjectDoesNotExist, ValidationError, ValueError, TypeError):
        raise AgentVersionUnavailable(version_id) from None

    if version.status == GraphVersionStatus.DRAFT:
        raise ValueError(
            f"Agent '{version.graph.name} v{version.version_number}' is in draft "
            "state and cannot be used in experiments."
        )
    return version
