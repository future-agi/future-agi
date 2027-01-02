"""Dataset attachments are curated graph references, not execution datasets."""

from uuid import UUID

from agent_playground.models.graph import Graph
from model_hub.utils.workspace_scope import request_workspace

AGENTS_MAX = 20
# Stored ids may include other workspaces' (copies); read past those so they
# never push this workspace's own attachments out of view.
STORED_AGENTS_MAX = 200


class DatasetAgentsError(ValueError):
    """An agent change cannot be saved; its message is the dialog's sentence."""


def available_graphs(request):
    """Never fall back to an organization-wide graph query without a workspace."""
    workspace = request_workspace(request)
    organization = getattr(request, "organization", None)
    if organization is None and not hasattr(request, "organization"):
        organization = getattr(request.user, "organization", None)
    if (
        not organization
        or not workspace
        or workspace.organization_id != organization.id
        or not request.user.can_access_workspace(workspace)
    ):
        return Graph.no_workspace_objects.none()
    return Graph.no_workspace_objects.filter(
        organization=organization,
        workspace=workspace,
        deleted=False,
        is_template=False,
    )


def stored_agent_ids(dataset, limit=STORED_AGENTS_MAX):
    """Ignore malformed legacy references rather than failing the dataset list.

    Reads stop at ``limit`` entries (the list window); writes pass None so a
    merge never drops what lies past it.
    """
    config = dataset.dataset_config
    values = config.get("agent_ids", []) if isinstance(config, dict) else []
    if not isinstance(values, list):
        return []
    identities = []
    for value in values if limit is None else values[:limit]:
        try:
            identity = str(UUID(str(value)))
        except (ValueError, TypeError, AttributeError):
            continue
        if identity not in identities:
            identities.append(identity)
    return identities


def attachment_readback(request, datasets):
    """One scoped lookup for a page; never return foreign, deleted or stale ids."""
    identities = {dataset.id: stored_agent_ids(dataset) for dataset in datasets}
    all_ids = {identity for values in identities.values() for identity in values}
    # Unattached pages keep the list's query budget: no scope or graph lookup.
    graphs = (
        {
            str(graph.id): {"id": str(graph.id), "name": graph.name}
            for graph in available_graphs(request).filter(id__in=all_ids)
        }
        if all_ids
        else {}
    )
    return {
        dataset_id: {
            "agent_ids": [identity for identity in values if identity in graphs],
            "agents": [graphs[identity] for identity in values if identity in graphs],
        }
        for dataset_id, values in identities.items()
    }


def merged_agent_ids(dataset, attach, detach):
    """The locked row's ids minus ``detach`` plus ``attach``, in stored order.

    Ids that no longer name a live graph of the dataset's organization are
    dropped. Live graphs of other workspaces are kept: this request cannot
    see them, so it must not detach them.
    """
    stored = stored_agent_ids(dataset, limit=None)
    live = (
        {
            str(identity)
            for identity in Graph.no_workspace_objects.filter(
                organization_id=dataset.organization_id,
                id__in=stored,
                deleted=False,
                is_template=False,
            ).values_list("id", flat=True)
        }
        if stored
        else set()
    )
    removed = {str(identity) for identity in detach}
    merged = [
        identity for identity in stored if identity in live and identity not in removed
    ]
    for identity in map(str, attach):
        if identity not in merged:
            merged.append(identity)
    return merged


def change_agents(request, dataset, attach, detach):
    """The locked row's ``dataset_config`` after attaching and detaching agents.

    Only graphs of the request's workspace can be attached or detached; an id of
    another workspace gets the same answer as one that does not exist.
    """
    attach = list(dict.fromkeys(str(identity) for identity in attach))
    detach = {str(identity) for identity in detach}
    graphs = available_graphs(request)
    known = {
        str(identity)
        for identity in graphs.filter(id__in={*attach, *detach}).values_list(
            "id", flat=True
        )
    }
    missing = next((identity for identity in attach if identity not in known), None)
    if missing is not None:
        raise DatasetAgentsError(f"Agent {missing} doesn't exist in this workspace.")
    merged = merged_agent_ids(dataset, attach, detach & known)
    if attach and graphs.filter(id__in=merged).count() > AGENTS_MAX:
        raise DatasetAgentsError(
            f"A dataset can be attached to up to {AGENTS_MAX} agents."
        )
    config = dataset.dataset_config
    return {**(config if isinstance(config, dict) else {}), "agent_ids": merged}


def scoped_dataset_config(request, dataset, config):
    """``config`` with ``agent_ids`` narrowed to what this request may see.

    Copies and clones carry the source's ids; a reader of the copy must not
    learn graph ids of a workspace it cannot access.
    """
    if not isinstance(config, dict) or "agent_ids" not in config:
        return config
    scoped = attachment_readback(request, [dataset])[dataset.id]["agent_ids"]
    return {**config, "agent_ids": scoped}
