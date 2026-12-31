"""Best-effort notifications for completed span/trace evaluations of a task."""

import logging
import math
import time
from uuid import uuid4

from django.utils.crypto import salted_hmac

from model_hub.services.skills_hub.events.signing import (
    SECRET_PREFIX,
    signature_headers,
)
from tfc.utils.webhook_delivery import post_webhook
from tracer.models.observation_span import EvalEntryStatus, EvalTargetType
from tracer.services.eval_tasks.gates import result_value

logger = logging.getLogger(__name__)

DELIVERY_HEADER = "X-FutureAGI-Delivery"
_SECRET_SALT = "tracer.eval_task.result_webhook"


def signing_secret(task):
    """The key a receiver checks this task's deliveries with.

    Derived from the installation's key and the task, so nothing is stored and
    two tasks never share one.
    """
    digest = salted_hmac(_SECRET_SALT, str(task.id), algorithm="sha256").hexdigest()
    return f"{SECRET_PREFIX}{digest}"


def _numeric(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _matches(condition, value):
    operator = condition.get("operator")
    threshold = condition.get("value")
    if operator == "fail":
        # A failed evaluation means a boolean Fail, not an execution error.
        return value is False
    if operator == "eq":
        # A multi-choice result matches a selected label, as choice filters do.
        if isinstance(value, list) and isinstance(threshold, str):
            return threshold in value
        # JSON booleans must not compare equal to numeric 0/1 in Python.
        return value == threshold and (
            type(value) is type(threshold) or (_numeric(value) and _numeric(threshold))
        )
    if not (_numeric(value) and _numeric(threshold)):
        return False
    if operator == "gt":
        return value > threshold
    if operator == "lt":
        return value < threshold
    return False


def notify_eval_task_result(task, entry, config):
    """Send at most twice; notification failures never change an eval verdict.

    Delivery is best effort (not an outbox). A timeout may have reached the
    recipient, so receivers must tolerate a duplicate on the single retry; both
    attempts carry the same delivery ID. The shared transport pins public DNS
    destinations and refuses redirects.
    """
    try:
        condition = task.webhook_condition
        if (
            not task.webhook_url
            or not isinstance(condition, dict)
            or str(condition.get("eval_config_id")) != str(config.id)
            or entry.target_type not in (EvalTargetType.SPAN, EvalTargetType.TRACE)
            or entry.status != EvalEntryStatus.COMPLETED
            or entry.error
        ):
            return
        value = result_value(entry)
        if not _matches(condition, value):
            return
        payload = {
            "project": str(task.project_id),
            "eval_task": str(task.id),
            "source_type": entry.target_type,
            "source_id": str(
                entry.observation_span_id
                if entry.target_type == EvalTargetType.SPAN
                else entry.trace_id
            ),
            "trace_id": str(entry.trace_id),
            "eval_config_id": str(config.id),
            "eval_name": config.name,
            "score": entry.output_float,
            "value": value,
            "explanation": entry.eval_explanation,
            "created_at": entry.created_at.isoformat(),
        }
        secret = signing_secret(task)
        # One ID a result, the same on the retry. Not the entry's: a rerun
        # evaluates the same entry again, and a receiver that drops the IDs it
        # knows would lose the new result.
        delivery_id = str(uuid4())
        for attempt in range(2):
            try:
                post_webhook(
                    task.webhook_url,
                    json=payload,
                    headers={
                        "Content-Type": "application/json",
                        DELIVERY_HEADER: delivery_id,
                    },
                    timeout=10,
                    signer=lambda body: signature_headers(
                        secret, str(int(time.time())), body
                    ),
                )
                return
            except Exception:
                if attempt == 1:
                    raise
    except Exception:  # noqa: BLE001 - best-effort webhook delivery boundary; never fail eval pipeline
        # Do not log URLs, response bodies, payloads or exception text: they may
        # contain credentials or private evaluation content.
        logger.warning("eval_task_webhook_failed task=%s entry=%s", task.id, entry.id)
