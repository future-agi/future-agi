"""
Service for syncing agent playground nodes when prompt templates change.

Called by Django signals from model_hub when PromptVersion updates occur.
"""

import structlog
from django.db import transaction

logger = structlog.get_logger(__name__)


def sync_nodes_for_prompt_version(prompt_version, ptn_ids=None) -> None:
    """
    Sync all agent playground nodes linked to a PromptVersion.

    When a PromptVersion's variables or response_format changes:
    1. Find all PromptTemplateNode records referencing this version
    2. For each linked node:
       - Extract variables from prompt_config_snapshot messages
       - Reconcile input ports (add/remove based on variables)
       - Update output port schema (based on response_format)
       - Sync dataset columns for the node's graph

    Args:
        prompt_version: The PromptVersion that changed. Only its id is used:
            each node is synced from the version row re-read under that
            node's lock, so a stale instance never overwrites newer ports.
        ptn_ids: If given, only these PromptTemplateNode records are synced
            (the links that existed when the version was saved). None syncs
            every live link.
    """
    from agent_playground.models.prompt_template_node import PromptTemplateNode

    # Find all nodes using this prompt version. Each node is locked and its
    # link re-checked in _sync_single_node, so this read takes no locks.
    ptn_query = PromptTemplateNode.no_workspace_objects.filter(
        prompt_version=prompt_version,
        deleted=False,
    )
    if ptn_ids is not None:
        ptn_query = ptn_query.filter(pk__in=ptn_ids)
    ptn_records = list(ptn_query)

    if not ptn_records:
        logger.info(
            "no_nodes_to_sync",
            prompt_version_id=str(prompt_version.id),
        )
        return

    synced_count = 0
    skipped_count = 0
    failed_count = 0

    for ptn in ptn_records:
        try:
            if _sync_single_node(ptn, prompt_version.pk):
                synced_count += 1
            else:
                skipped_count += 1
        except Exception as e:
            failed_count += 1
            logger.error(
                "node_sync_failed",
                node_id=str(ptn.node_id),
                prompt_version_id=str(prompt_version.id),
                error=str(e),
                exc_info=True,
            )

    logger.info(
        "sync_completed",
        prompt_version_id=str(prompt_version.id),
        synced=synced_count,
        skipped=skipped_count,
        failed=failed_count,
    )


def _prompt_data(prompt_version) -> dict:
    """Build the node PATCH's prompt_data from a version's config snapshot."""
    config_snapshot = prompt_version.prompt_config_snapshot or {}
    configuration = config_snapshot.get("configuration") or {}
    return {
        "messages": config_snapshot.get("messages", []),
        "response_format": configuration.get("response_format"),
        "response_schema": configuration.get("response_schema"),
        # Extract variables the way the node PATCH does; this sync now runs
        # after that PATCH's own reconcile and must not undo it.
        "template_format": configuration.get("template_format"),
    }


def _sync_single_node(ptn, prompt_version_id) -> bool:
    """
    Sync a single node's ports and dataset based on prompt changes.

    Args:
        ptn: PromptTemplateNode record (possibly stale)
        prompt_version_id: Id of the updated PromptVersion. The row is re-read
            under the node lock, so the last sync to lock a node applies the
            latest committed snapshot, whichever save's callback it came from.

    Returns:
        False if the node or version was deleted, or the node relinked, since
        ``ptn`` was read (nothing written), True once its ports and dataset
        are synced.
    """
    from agent_playground.models.node import Node
    from agent_playground.models.prompt_template_node import PromptTemplateNode
    from agent_playground.services.dataset_bridge import sync_dataset_columns
    from agent_playground.services.node_crud import _reconcile_prompt_ports
    from model_hub.models.run_prompt import PromptVersion

    with transaction.atomic():
        # Lock the node as a node PATCH does (graph row only, node first),
        # then re-read its link: a PATCH that committed after ``ptn`` was read
        # may have relinked or deleted the node, and its ports are then not
        # this version's to rewrite.
        node = (
            Node.no_workspace_objects.select_for_update(no_key=True)
            .filter(pk=ptn.node_id, deleted=False)
            .first()
        )
        prompt_version = None
        if node is not None:
            db = node._state.db
            links = PromptTemplateNode.no_workspace_objects.using(db)
            if links.filter(
                node=node, prompt_version_id=prompt_version_id, deleted=False
            ).exists():
                # Re-read the version on the node's connection, after the
                # lock: a later edit may have committed since this sync's
                # caller read it, and that edit's own sync may already have
                # run. The base manager does not hide soft-deleted rows, so
                # a deleted version is seen and skipped here.
                prompt_version = (
                    PromptVersion._base_manager.using(db)
                    .filter(pk=prompt_version_id)
                    .first()
                )
                if prompt_version is not None and prompt_version.deleted:
                    prompt_version = None
        if prompt_version is not None and node is not None:
            version = node.graph_version
            graph = version.graph

            # Reconcile ports (add/remove based on variables, update output schema)
            _reconcile_prompt_ports(node, _prompt_data(prompt_version))

            # Sync dataset columns to match new exposed ports
            sync_dataset_columns(graph, version)

    if prompt_version is None or node is None:
        logger.info(
            "node_sync_skipped",
            node_id=str(ptn.node_id),
            prompt_version_id=str(prompt_version_id),
        )
        return False

    logger.info(
        "node_synced",
        node_id=str(node.id),
        node_name=node.name,
        graph_version_id=str(version.id),
        prompt_version_id=str(prompt_version_id),
    )
    return True
