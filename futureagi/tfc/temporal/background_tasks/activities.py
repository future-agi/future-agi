"""
Temporal activities for background tasks.

These activities replace the IMPROVED_EXECUTOR ThreadPoolExecutor pattern
with Temporal workflows for better reliability and observability.
"""

from typing import Any

from tfc.temporal.drop_in import temporal_activity
from tfc.temporal.drop_in.marks_failed import MarksFailedTaskWorkflow, failure_marker


@temporal_activity(time_limit=600, queue="default")
def run_post_registration_activity(
    user_id: str, _legacy_arg: object = None, organization_id: str | None = None
):
    """
    Process post-registration steps.

    - Sends the welcome email (with a set-password link) to an account that
      has no password yet
    - Sends HubSpot notification
    - Sends Slack notification
    - Dispatches demo seeding to seed_demo_data_activity (its own retry
      boundary, so seeding retries never resend the notifications above)

    ``_legacy_arg`` is kept for one release, for rolling deploys:

    - The previous release passed a second positional argument, set only
      when it had generated a password for the account. A truthy value here
      (from an old web pod, or a job queued before the deploy) means "send
      the set-password link", even though that account has a usable
      password. Only its truthiness is used; the value is never read or
      logged.
    - New senders pass ``None`` in that position, so a worker still on the
      previous release accepts the job. ``None`` keeps the current rule.

    Remove it, with the placeholder in process_post_registration, in the
    release after this one.
    """
    from accounts.utils import _run_post_registration

    send_link = bool(_legacy_arg)
    del _legacy_arg  # only its truthiness is used
    kwargs: dict[str, Any] = {}
    if organization_id is not None:
        kwargs["organization_id"] = organization_id
    if send_link:
        kwargs["send_set_password_link"] = True
    return _run_post_registration(user_id, **kwargs)


@temporal_activity(time_limit=120, queue="default")
def publish_demo_trace_activity(trace_id: str):
    """Retry CH publication using saved IDs without creating another demo project."""
    from accounts.demo_seeding import publish_pending_demo_trace

    return publish_pending_demo_trace(trace_id)


@temporal_activity(time_limit=600, queue="default")
def seed_demo_data_activity(organization_id: str):
    from accounts.demo_seeding import seed_pending_demo_data

    return seed_pending_demo_data(organization_id)


@temporal_activity(time_limit=300, queue="default")
def recover_demo_data_activity():
    from accounts.demo_seeding import recover_pending_demo_data

    return recover_pending_demo_data()


@temporal_activity(time_limit=600, queue="default")
def run_invite_acceptance_reporting_activity(user_id: str):
    """Report a first invite acceptance to HubSpot, Slack, and Mixpanel.

    Separate from owner post-registration so it does not email a generated
    password or seed demo traces into the inviting organization.
    """
    from accounts.utils import report_invite_acceptance

    return report_invite_acceptance(user_id)


@temporal_activity(time_limit=120, queue="default")
def send_waitlist_notification_activity(notification_id: str):
    """Send one launch-waitlist email or Slack alert from the outbox."""
    from accounts.waitlist.notifications import send

    return send(notification_id)


@temporal_activity(time_limit=120, queue="default")
def waitlist_sweep_activity():
    """Launch-waitlist safety net: runtime-switch release, reports, outbox retries."""
    from accounts.waitlist.services import waitlist_sweep

    return waitlist_sweep()


@temporal_activity(
    time_limit=3600,
    queue="tasks_l",
    workflow_class=MarksFailedTaskWorkflow,
)
def process_huggingface_dataset_activity(
    dataset_id: str,
    huggingface_dataset_name: str,
    huggingface_dataset_config: str,
    huggingface_dataset_split: str,
    organization_id: str,
    num_rows: int,
    column_order: list,
    rows: dict,
    revision: str | None = None,
    imported_column_ids: list[str] | None = None,
):
    """
    Process HuggingFace dataset creation/import asynchronously.

    ``revision`` is the Hub commit the request previewed; when set, every row
    is read from that commit rather than the branch's latest state.
    ``imported_column_ids`` narrows column status updates to columns owned by
    this import (e.g. an append onto a dataset with existing columns).
    """
    from model_hub.views.utils.hugginface import process_huggingface_dataset

    kwargs: dict[str, Any] = {}
    if revision:
        kwargs["revision"] = revision
    if imported_column_ids is not None:
        kwargs["imported_column_ids"] = imported_column_ids
    return process_huggingface_dataset(
        dataset_id,
        huggingface_dataset_name,
        huggingface_dataset_config,
        huggingface_dataset_split,
        organization_id,
        num_rows,
        column_order,
        rows,
        **kwargs,
    )


@failure_marker("process_huggingface_dataset_activity")
def mark_huggingface_dataset_import_failed(
    dataset_id: str,
    huggingface_dataset_name: str = "",
    huggingface_dataset_config: str = "",
    huggingface_dataset_split: str = "",
    organization_id: str = "",
    num_rows: int = 0,
    column_order: list | None = None,
    rows: dict | None = None,
    revision: str | None = None,
    imported_column_ids: list[str] | None = None,
) -> None:
    """Settle still-RUNNING HuggingFace import columns if the activity dies."""
    from model_hub.views.utils.hugginface import mark_huggingface_import_columns_failed

    mark_huggingface_import_columns_failed(
        dataset_id=dataset_id,
        column_order=column_order,
        imported_column_ids=imported_column_ids,
        rows=rows,
    )


@temporal_activity(time_limit=300, queue="default")
def delete_compare_folder_activity(compare_id: str):
    """
    Delete compare folder and associated files.
    """
    from model_hub.utils.compare_cleanup import cleanup_compare_folder

    cleanup_compare_folder(compare_id)


@temporal_activity(time_limit=3600, queue="tasks_l")
def prepare_compare_dataset_activity(
    dataset_id: str,
    common_base_values: list,
    base_column_name: str,
    data_by_dataset: dict,
    comparison_datasets: list,
    columns_lookup: dict,
    main_base_column: dict,
    common_columns: list,
    compare_id: str,
    column_config: list,
    dataset_info: list,
    dynamic_sources: dict,
):
    """
    Prepare compare dataset JSON files.

    This replicates the CompareDatasetsView.prepare_compare_dataset method.
    """
    from model_hub.views.develop_dataset import _prepare_compare_dataset_impl

    return _prepare_compare_dataset_impl(
        dataset_id,
        common_base_values,
        base_column_name,
        data_by_dataset,
        comparison_datasets,
        columns_lookup,
        main_base_column,
        common_columns,
        compare_id,
        column_config,
        dataset_info,
        dynamic_sources,
    )


@temporal_activity(time_limit=600, queue="default")
def ingest_kb_files_activity(file_metadata: dict, kb_id: str, org_id: str):
    """
    Wait for S3 uploads to complete, then ingest knowledge base files.

    S3 uploads happen in background daemon threads on the backend pod.
    This activity polls S3 to check if files exist before triggering
    the ingestion process (embedding generation, chunking, etc.).

    Args:
        file_metadata: Dict mapping file_id -> {name, extension}
        kb_id: Knowledge Base ID
        org_id: Organization ID
    """
    from model_hub.utils.kb_helpers import ingest_kb_files_impl

    return ingest_kb_files_impl(file_metadata, kb_id, org_id)


__all__ = [
    "run_post_registration_activity",
    "run_invite_acceptance_reporting_activity",
    "process_huggingface_dataset_activity",
    "delete_compare_folder_activity",
    "prepare_compare_dataset_activity",
    "ingest_kb_files_activity",
]
