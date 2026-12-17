import os
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from enum import Enum

import structlog
from django.conf import settings
from slack_sdk import WebhookClient

# Server-side product events go to PostHog (TH-11673). The "mixpanel" names in
# this module are kept because call sites and tests import them; the events
# keep the names and properties they had when they went to Mixpanel.
from analytics.product_events import product_event_tracker as mixpanel_tracker

logger = structlog.get_logger(__name__)


def mixpanel_slack_notfy(msg):
    """Post an internal alert to the ERROR_LOGS_WEBHOOK Slack channel.

    No-op, with no network call, when the webhook is unset (the self-hosted
    default) or ENV_TYPE is local/test.
    """
    if not str(getattr(settings, "ERROR_LOGS_WEBHOOK", "") or "").strip():
        logger.debug("Skipping Slack notification: ERROR_LOGS_WEBHOOK is not set")
        return
    if os.getenv("ENV_TYPE") in ["local", "test"]:
        logger.debug("Skipping Slack notification in local/test environment")
        return
    try:
        data = msg + "\n" + f"ENV_TYPE: {os.getenv('ENV_TYPE')}"
        webhook = WebhookClient(settings.ERROR_LOGS_WEBHOOK, timeout=10)
        webhook.send(text=data)
        logger.info("Slack notification sent successfully")
    except Exception as e:
        logger.error(f"Failed to send Slack notification: {str(e)}")


def track_mixpanel_event(event_name, properties, raise_on_error=False):
    """Send a server-side product event (to PostHog; see analytics.product_events)."""
    try:
        if raise_on_error:
            return bool(
                mixpanel_tracker.track_event(
                    event_name,
                    properties,
                    raise_on_error=True,
                )
            )
        mixpanel_tracker.track_event(event_name, properties)
    except Exception as e:
        error_message = f"""
            *Event:* Product Analytics Event
            *Event Name:* {event_name}
            *Event Error:* {str(e)}
            """
        mixpanel_slack_notfy(error_message.strip())
        logger.error("product_event_track_failed", event_name=event_name, error=str(e))
        if raise_on_error:
            raise
    return None


# Request paths that must not wait on analytics hand the event to this small
# pool instead of sending it inline. (The PostHog client already queues
# events and uploads them from its own thread; the pool is kept so these call
# sites behave as before.) The slots bound the backlog (ThreadPoolExecutor's
# own queue is unbounded); when they are all taken the event is sent inline,
# as before, rather than dropped.
#
# What is delivered when a process exits:
# - A normal interpreter exit first waits for this pool (its workers are
#   non-daemon), so every event handed to it reaches the PostHog client. The
#   app does not flush the client at a normal exit; only the client's own
#   atexit hook runs, which stops its upload threads after the batch in
#   flight rather than draining the queue. Events still queued in the client
#   beyond that batch are not guaranteed to be sent.
# - The Temporal worker command ends with os._exit, which skips both. It calls
#   posthog_tracker.shutdown() just before, which flushes the client's queue,
#   and waits for it at most 10 seconds; events not sent by then, and events
#   still waiting in this pool, are lost.
# - A process that is killed (SIGKILL, or a container whose PID 1 exits
#   first) loses every event still queued, here or in the client.
MIXPANEL_BACKGROUND_WORKERS = 2
MIXPANEL_BACKGROUND_BACKLOG = 256
_background_sender = ThreadPoolExecutor(
    max_workers=MIXPANEL_BACKGROUND_WORKERS,
    thread_name_prefix="product-events-sender",
)
_background_slots = threading.BoundedSemaphore(MIXPANEL_BACKGROUND_BACKLOG)


def track_mixpanel_event_in_background(event_name, properties) -> Future[None] | None:
    """``track_mixpanel_event`` without waiting for the analytics client.

    Takes the same arguments and sends the same event, from a worker thread.
    The event time is taken now, not when the worker sends it: it goes in the
    ``time`` property, which is sent as the PostHog event timestamp (as it was
    the Mixpanel event time) and kept as a property. Returns the queued future,
    or None when nothing was queued: analytics is off (no POSTHOG_API_KEY),
    the backlog is full, or the pool could not take it; in the last two cases
    the event was sent inline rather than lost. Events still queued when a
    process is killed outright are lost. Never raises.
    """
    try:
        if not mixpanel_tracker._is_enabled():
            return None
        # A copy: the caller's dict stays the caller's, and track_event pops
        # keys from the one it is given.
        properties = dict(properties or {})
        properties.setdefault("time", time.time())
        if not _background_slots.acquire(blocking=False):
            logger.warning("mixpanel_background_backlog_full", event_name=event_name)
            track_mixpanel_event(event_name, properties)
            return None
        try:
            future = _background_sender.submit(
                track_mixpanel_event, event_name, properties
            )
        except Exception:  # noqa: BLE001 - fall back to sending inline
            # Not queued (e.g. the pool is shut down at exit): send it here.
            _background_slots.release()
            logger.warning(
                "mixpanel_background_submit_failed",
                event_name=event_name,
                exc_info=True,
            )
            track_mixpanel_event(event_name, properties)
            return None
        future.add_done_callback(lambda _: _background_slots.release())
        return future
    except Exception:  # noqa: BLE001 - best-effort analytics never raises
        logger.exception("mixpanel_background_track_failed", event_name=event_name)
        return None


def get_mixpanel_properties(
    user=None,
    org=None,
    dataset=None,
    source=None,
    count=None,
    failed=None,
    endpoint=None,
    mode=None,
    file_ids=None,
    optimize_dataset=None,
    eval=None,
    eval_id=None,
    experiment=None,
    is_run=None,
    message=None,
    type=None,
    name=None,
    row_count=None,
    col_count=None,
    model=None,
    platform=None,
    project=None,
    span=None,
    span_id=None,
    experiment_id=None,
    dataset_id=None,
    uid=None,
    prompt_template=None,
    cost=None,
    knowledge_base=None,
):
    try:
        if user:
            try:
                from accounts.utils import get_user_organization

                org = get_user_organization(user)
            except Exception as e:
                logger.error(f"Error retrieving organization for user: {str(e)}")

        properties = {
            "$user_id": str(user.id) if user else None,
            "email": str(user.email) if user else None,
            "org_id": [str(org.id)] if org else None,
            "org_name": (
                org.display_name
                if org and org.display_name
                else (org.name if org else None)
            ),
            "endpoint": endpoint,
            "dataset_id": str(dataset.id) if dataset else dataset_id,
            "project_id": str(project.id) if project else None,
            "project_type": str(project.trace_type) if project else None,
            "optimize_dataset_id": (
                str(optimize_dataset.id) if optimize_dataset else None
            ),
            "source": source,
            "count": count,
            "failed": failed,
            "uid": uid,
            "eval_id": str(eval.id) if eval else eval_id,
            "span_id": str(span.id) if span else span_id,
            "experiment_id": str(experiment.id) if experiment else experiment_id,
            "file_ids": file_ids,
            "mode": mode,
            "is_run": is_run,
            "message": message,
            "type": type,
            "name": name,
            "row_count": row_count,
            "col_count": col_count,
            "model_name": model,
            "platform": platform,
            "prompt_template_id": str(prompt_template.id) if prompt_template else None,
            "Cost": cost,
            # A KnowledgeBaseFile or its id: callers pass either.
            "kb_id": (
                str(getattr(knowledge_base, "id", knowledge_base))
                if knowledge_base
                else None
            ),
        }
        return {k: v for k, v in properties.items() if v is not None}
    except Exception as e:
        logger.error(f"Error in get_mixpanel_properties: {str(e)}")
        return {}


class MixpanelTypes(Enum):
    EMPTY = "empty"
    LOCAL_FILE = "local_file"
    HUGGINGFACE = "huggingface"
    PROTECT = "protect"
    OBSERVE = "observe"
    EVAL_TASK = "eval_task"
    FEEDBACK = "feedback"


class MixpanelModes(Enum):
    EMAIL = "email"
    SAML = "saml"
    GOOGLE = "google"
    GITHUB = "github"
    MICROSOFT = "microsoft"


class MixpanelEvents(Enum):
    SDK_INIT = "SDK_initialization"
    SSO_SIGNUP = "SSO_signup_clicked"
    SSO_LOGIN = "SSO_login_clicked"
    SIGNUP = "Signup_details_submitted"
    RESET_PASS = "Send_password_clicked"
    LOGIN_CLICK = "Login_clicked"
    SET_UP_ORG = "Set_up_organization_clicked"
    SDK_KB_CREATE = "SDK_kb_create"
    SDK_DATASET_CREATE = "SDK_dataset_create"
    SDK_DATASET_EVAL = "SDK_dataset_eval_stats"
    SDK_PROMPT_CREATE_DRAFT = "SDK_prompt_create_draft"
    SDK_PROMPT_CREATE = "SDK_prompt_create"
    SDK_PROMPT_IMPROVED = "SDK_prompt_improved"
    SDK_PROMPT_IMPROVE = "SDK_prompt_improve"
    SDK_PROMPT_GENERATE = "SDK_prompt_generate"
    SDK_PROMPT_GENERATED = "SDK_prompt_generated"
    SDK_PROMPT_RUN = "SDK_prompt_run_template"
    SDK_PROMPT_COMMIT = "SDK_prompt_commit"
    SDK_CONFIGURE_EVALS = "SDK_configure_evals"
    SDK_OBSERVE_CREATE = "SDK_observe_create"
    EVAL_RUN_STARTED = "Eval_run_started"
    EVAL_RUN_COMPLETED = "Eval_run_finished"


class MixpanelSources(Enum):
    OPTIMIZE = "optimize"
    EXPERIMENT = "experiment"
    DATASET = "dataset"
    WORKBENCH = "workbench"
    SDK = "sdk"
