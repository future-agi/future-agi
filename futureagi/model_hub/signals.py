"""
Django signals for model_hub app.

Handles cross-app synchronization between prompt playground (model_hub)
and agent playground when PromptVersion changes occur.

Also handles cascade soft-delete when Dataset, PromptTemplate, or
PromptVersion are soft-deleted.
"""

from functools import partial
from threading import local

import structlog
from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

logger = structlog.get_logger(__name__)

# Thread-local storage for capturing old state before save
_thread_locals = local()


@receiver(pre_save, sender="model_hub.PromptVersion")
def capture_prompt_version_old_state(sender, instance, **kwargs):
    """Capture old state before save for comparison in post_save."""
    if instance.pk:
        # Only capture if this is an update (not a new creation)
        from model_hub.models.run_prompt import PromptVersion

        try:
            old_instance = PromptVersion.objects.get(pk=instance.pk)
            # Store old state in thread-local storage
            _thread_locals.prompt_version_old_state = {
                "variable_names": old_instance.variable_names,
                "prompt_config_snapshot": old_instance.prompt_config_snapshot,
            }
        except PromptVersion.DoesNotExist:
            _thread_locals.prompt_version_old_state = None
    else:
        _thread_locals.prompt_version_old_state = None


@receiver(post_save, sender="model_hub.PromptVersion")
def sync_agent_playground_on_prompt_change(
    sender, instance, created, using=None, **kwargs
):
    """
    Auto-sync agent playground nodes when PromptVersion changes.

    Triggers sync when:
    - Variables change ({{var}} additions/removals in messages)
    - response_format changes (string/json/json_schema)

    Does NOT trigger on:
    - Message content changes (not stored at node level)
    - is_draft or is_default flag changes
    - Metadata or evaluation config changes

    The sync runs after the saving transaction commits (immediately in
    autocommit), and not at all if it rolls back. Writers lock graph nodes
    before prompt templates and versions; reconciling ports while the caller
    still holds its template/version locks would take graph rows in the
    reverse order.

    Only the nodes linked to this version when it is saved are synced. A node
    linked later in the same transaction was built by the path that linked it
    (for example with front-end-supplied output ports), so the deferred sync
    must not rebuild it.
    """
    try:
        # Skip creations (no previous state to compare) and irrelevant edits.
        if created or not _has_relevant_changes(instance):
            return
    finally:
        _thread_locals.prompt_version_old_state = None

    from agent_playground.models.prompt_template_node import PromptTemplateNode

    # Read on the saving connection so links made earlier in this transaction
    # are seen (a replica would miss them).
    ptn_ids = tuple(
        PromptTemplateNode.no_workspace_objects.using(using)
        .filter(prompt_version_id=instance.pk)
        .values_list("pk", flat=True)
    )
    transaction.on_commit(
        partial(_sync_committed_prompt_version, sender, instance.pk, using, ptn_ids),
        using=using,
    )


def _sync_committed_prompt_version(sender, version_id, using, ptn_ids):
    # Import here to avoid circular imports
    from agent_playground.services.prompt_sync import sync_nodes_for_prompt_version
    from tfc.routers import force_primary

    try:
        # Read the committed row on the primary: the instance may have been
        # edited again before commit, and a replica may not have the write yet.
        with force_primary():
            instance = sender._base_manager.using(using).filter(pk=version_id).first()
            if instance is None:
                return
            sync_nodes_for_prompt_version(instance, ptn_ids=ptn_ids)
        logger.info(
            "agent_playground_sync_completed",
            prompt_version_id=str(version_id),
            prompt_template_id=str(instance.original_template_id),
        )
    except Exception as e:
        logger.error(
            "agent_playground_sync_failed",
            prompt_version_id=str(version_id),
            error=str(e),
            exc_info=True,
        )
        # Don't raise - the prompt save has already committed


def _has_relevant_changes(prompt_version) -> bool:
    """
    Check if PromptVersion has changes requiring agent playground sync.

    Compares current state with previous state captured in pre_save.
    Returns True if variables or response_format changed.
    """
    # Get old state from thread-local storage (captured in pre_save)
    old_state = getattr(_thread_locals, "prompt_version_old_state", None)
    if not old_state:
        return False

    def _variable_keys(value):
        if isinstance(value, dict):
            return set(value.keys())
        if isinstance(value, (list, tuple, set)):
            return set(value)
        return set()

    old_vars = _variable_keys(old_state.get("variable_names"))
    new_vars = _variable_keys(prompt_version.variable_names)

    if old_vars != new_vars:
        logger.info(
            "variables_changed",
            prompt_version_id=str(prompt_version.id),
            added=list(new_vars - old_vars),
            removed=list(old_vars - new_vars),
        )
        return True

    # Check if response_format changed
    def _response_format(config):
        if not isinstance(config, dict):
            return None
        configuration = config.get("configuration")
        if not isinstance(configuration, dict):
            return None
        return configuration.get("response_format")

    old_format = _response_format(old_state.get("prompt_config_snapshot"))
    new_format = _response_format(prompt_version.prompt_config_snapshot)

    if old_format != new_format:
        logger.info(
            "response_format_changed",
            prompt_version_id=str(prompt_version.id),
            old_format=old_format,
            new_format=new_format,
        )
        return True

    return False


@receiver(pre_save, sender="model_hub.Dataset")
def cascade_soft_delete_on_dataset_deletion(sender, instance, **kwargs):
    """
    When a Dataset is soft-deleted, cascade soft-delete all experiments
    that use it as their source dataset (along with their EDTs, EPCs, EACs,
    and snapshot datasets).
    """
    if not instance.pk:
        return

    from model_hub.models.develop_dataset import Dataset

    try:
        old_instance = Dataset.all_objects.get(pk=instance.pk)
    except Dataset.DoesNotExist:
        return

    if not old_instance.deleted and instance.deleted:
        _cascade_soft_delete_dataset_experiments(instance)


def _cascade_soft_delete_dataset_experiments(dataset):
    """Soft-delete experiments and their children when source dataset is deleted."""
    from django.utils import timezone

    from model_hub.models.experiments import (
        ExperimentAgentConfig,
        ExperimentDatasetTable,
        ExperimentPromptConfig,
        ExperimentsTable,
    )

    now = timezone.now()

    experiments = ExperimentsTable.all_objects.filter(dataset=dataset, deleted=False)

    for exp in experiments:
        # Soft-delete EDTs, EPCs, and EACs
        edts = ExperimentDatasetTable.all_objects.filter(experiment=exp, deleted=False)
        edt_ids = list(edts.values_list("id", flat=True))

        ExperimentPromptConfig.all_objects.filter(
            experiment_dataset_id__in=edt_ids, deleted=False
        ).update(deleted=True, deleted_at=now)

        ExperimentAgentConfig.all_objects.filter(
            experiment_dataset_id__in=edt_ids, deleted=False
        ).update(deleted=True, deleted_at=now)

        edts.update(deleted=True, deleted_at=now)

        # Soft-delete snapshot dataset (triggers this signal recursively
        # to clean up the snapshot's experiments if any)
        if exp.snapshot_dataset_id:
            snapshot = exp.snapshot_dataset
            if snapshot and not snapshot.deleted:
                snapshot.deleted = True
                snapshot.deleted_at = now
                snapshot.save(update_fields=["deleted", "deleted_at"])

    experiments_deleted = experiments.update(deleted=True, deleted_at=now)

    logger.info(
        "dataset_soft_delete_cascaded",
        dataset_id=str(dataset.id),
        experiments_deleted=experiments_deleted,
    )


@receiver(pre_save, sender="model_hub.PromptTemplate")
def cascade_soft_delete_on_prompt_template_deletion(sender, instance, **kwargs):
    """
    When a PromptTemplate is soft-deleted, cascade soft-delete the agent playground
    nodes linked to it in drafts. A saved version never changes: its steps stay and
    run from the prompt version they stored.
    """
    if not instance.pk:
        return  # New object, not an update

    try:
        old_instance = sender.no_workspace_objects.get(pk=instance.pk)
    except sender.DoesNotExist:
        return  # Should not happen, but be defensive

    # Check if this is a soft delete operation
    if not old_instance.deleted and instance.deleted:
        # Soft delete is happening - cascade to nodes
        from agent_playground.models.choices import GraphVersionStatus
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services.node_crud import cascade_soft_delete_node

        # Find the draft PromptTemplateNodes linked to this template
        ptn_records = PromptTemplateNode.no_workspace_objects.filter(
            prompt_template=instance,
            deleted=False,
            node__graph_version__status=GraphVersionStatus.DRAFT,
        ).select_related("node")

        nodes_cascaded = 0
        for ptn in ptn_records:
            # Cascade soft delete the node (which will also delete the PTN)
            cascade_soft_delete_node(ptn.node)
            nodes_cascaded += 1

        if nodes_cascaded > 0:
            logger.info(
                "prompt_template_soft_delete_cascaded",
                prompt_template_id=str(instance.id),
                nodes_deleted=nodes_cascaded,
            )


@receiver(pre_save, sender="model_hub.PromptVersion")
def cascade_soft_delete_on_prompt_version_deletion(sender, instance, **kwargs):
    """
    When a PromptVersion is soft-deleted, cascade soft-delete the agent playground
    nodes linked to it in drafts. Saved versions keep theirs, as above.
    """
    if not instance.pk:
        return  # New object, not an update

    # Import PromptVersion to get the actual model class with managers
    from model_hub.models.run_prompt import PromptVersion

    try:
        # PromptVersion doesn't have a workspace field, so use all_objects
        old_instance = PromptVersion.all_objects.get(pk=instance.pk)
    except PromptVersion.DoesNotExist:
        return

    # Check if this is a soft delete operation
    if not old_instance.deleted and instance.deleted:
        # Soft delete is happening - cascade to nodes
        from agent_playground.models.choices import GraphVersionStatus
        from agent_playground.models.prompt_template_node import PromptTemplateNode
        from agent_playground.services.node_crud import cascade_soft_delete_node

        # Find the draft PromptTemplateNodes linked to this version
        ptn_records = PromptTemplateNode.no_workspace_objects.filter(
            prompt_version=instance,
            deleted=False,
            node__graph_version__status=GraphVersionStatus.DRAFT,
        ).select_related("node")

        nodes_cascaded = 0
        for ptn in ptn_records:
            # Cascade soft delete the node (which will also delete the PTN)
            cascade_soft_delete_node(ptn.node)
            nodes_cascaded += 1

        if nodes_cascaded > 0:
            logger.info(
                "prompt_version_soft_delete_cascaded",
                prompt_version_id=str(instance.id),
                nodes_deleted=nodes_cascaded,
            )


# Feedback ids per tombstone task, so one run fits its time limit.
_TOMBSTONE_TASK_FEEDBACK = 500
# How long a request waits for Temporal to accept a tombstone task.
_TOMBSTONE_QUEUE_TIMEOUT_SECONDS = 5


class _FeedbackVectorTombstones:
    """Commit hook for the Feedback rows a delete removed.

    One tombstone waits for one ClickHouse mutation. A single row is done in
    place; the rows of a cascade go to a worker, so the request does not wait
    for a mutation per row.
    """

    def __init__(self, feedback_id):
        self.feedback_ids = [feedback_id]

    def __call__(self):
        from model_hub.models.evals_metric import tombstone_feedback_vectors

        remaining = [str(feedback_id) for feedback_id in self.feedback_ids]
        if len(remaining) > 1:
            remaining = _queue_feedback_vector_tombstones(remaining)
        for feedback_id in remaining:
            tombstone_feedback_vectors(feedback_id)


def _queue_feedback_vector_tombstones(feedback_ids):
    """Queue these tombstones and return the ids that could not be queued."""
    start = 0
    try:
        from model_hub.tasks.feedback_vectors import tombstone_feedback_vectors_task

        for start in range(0, len(feedback_ids), _TOMBSTONE_TASK_FEEDBACK):
            tombstone_feedback_vectors_task.apply_async(
                args=[feedback_ids[start : start + _TOMBSTONE_TASK_FEEDBACK]],
                dispatch_timeout_seconds=_TOMBSTONE_QUEUE_TIMEOUT_SECONDS,
            )
    except Exception as exc:  # noqa: BLE001 - the delete has committed
        logger.warning(
            "feedback_vector_tombstones_not_queued",
            n_feedback=len(feedback_ids) - start,
            error_type=type(exc).__name__,
        )
        return feedback_ids[start:]
    return []


@receiver(post_delete, sender="model_hub.Feedback")
def tombstone_feedback_vectors_on_delete(sender, instance, using, **kwargs):
    """Revoke vector eligibility on collector-path deletes.

    ``Feedback.delete()`` only covers instance deletes (soft-delete saves);
    queryset ``.delete()`` and FK cascades reach the collector instead and
    fire ``post_delete`` — tombstone the ClickHouse vectors here.
    """
    connection = transaction.get_connection(using)
    if connection.run_on_commit:
        # The rows of one delete arrive one after another: they share a hook.
        # Only within the same savepoints, so a rollback drops the right rows.
        savepoints, hook, *_ = connection.run_on_commit[-1]
        if isinstance(hook, _FeedbackVectorTombstones) and savepoints == set(
            connection.savepoint_ids
        ):
            hook.feedback_ids.append(instance.id)
            return
    transaction.on_commit(_FeedbackVectorTombstones(instance.id), using=using)


def _purge_import_image_slots(using, **scope):
    """Delete the objects of the image slots in ``scope``. Never raises: the
    delete has committed, and anything left is deleted by the sweeper
    (import_image_slots.sweep_orphaned_slots), which keeps the claims."""
    from model_hub.models.dataset_imports import ImportImageSlotClaim
    from model_hub.services.import_image_slots import (
        SlotPurgeIncomplete,
        delete_slot_objects,
    )

    try:
        delete_slot_objects(ImportImageSlotClaim.objects.using(using).filter(**scope))
    except SlotPurgeIncomplete as error:
        reason = ",".join(error.args[0]) if error.args else "incomplete"
    except Exception:  # noqa: BLE001 - left for the sweeper
        reason = "purge_error"
    else:
        return
    logger.warning(
        "import_image_slot_purge_failed",
        scope={name: str(value) for name, value in scope.items()},
        reason=reason,
    )


def _schedule_import_image_slot_purge(using, **scope):
    """After the deleting transaction commits, delete every object under the
    image slot prefixes in ``scope``: the recorded one and any attempt's
    uncommitted one. Only physical (collector) deletes reach this; soft
    deletes keep a restorable cell's object. Each purge is its own robust
    callback, so one that fails neither reaches the caller nor stops the
    others; the sweeper deletes what it left."""
    from model_hub.models.dataset_imports import ImportImageSlotClaim

    try:
        # A savepoint: a failed lookup leaves the deleting transaction usable,
        # and the purge is then scheduled anyway.
        with transaction.atomic(using=using):
            if not ImportImageSlotClaim.objects.using(using).filter(**scope).exists():
                return
    except Exception:  # noqa: BLE001 - never fail the delete
        logger.warning(
            "import_image_slot_purge_lookup_failed",
            scope={name: str(value) for name, value in scope.items()},
            reason="lookup_failed",
        )
    transaction.on_commit(
        partial(_purge_import_image_slots, using, **scope), using=using, robust=True
    )


@receiver(post_delete, sender="model_hub.Dataset")
def purge_import_image_slots_of_deleted_dataset(sender, instance, using, **kwargs):
    _schedule_import_image_slot_purge(using, dataset_id=instance.pk)


@receiver(post_delete, sender="model_hub.Row")
def purge_import_image_slots_of_deleted_row(sender, instance, using, **kwargs):
    _schedule_import_image_slot_purge(
        using, dataset_id=instance.dataset_id, row_id=instance.pk
    )


@receiver(post_delete, sender="model_hub.Column")
def purge_import_image_slots_of_deleted_column(sender, instance, using, **kwargs):
    if instance.dataset_id is None:
        return
    _schedule_import_image_slot_purge(
        using, dataset_id=instance.dataset_id, column_id=instance.pk
    )
