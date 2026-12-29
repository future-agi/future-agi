"""Durable operation identity for SDK prompt chat sends with an explicit key."""

import json
from datetime import timedelta
from typing import Any

from django.utils import timezone
from django.utils.crypto import salted_hmac

import simulate.models.chat_simulator as _chat_simulator_models
import simulate.services.test_executor as _test_executor

SDKPromptChatSend: Any = getattr(_chat_simulator_models, "SDKPromptChatSend", None)
PROMPT_CHAT_ACTIVITY_TIMEOUT: Any = getattr(
    _test_executor, "PROMPT_CHAT_ACTIVITY_TIMEOUT", None
)
PROMPT_CHAT_TERMINAL_KEY: Any = getattr(
    _test_executor, "PROMPT_CHAT_TERMINAL_KEY", None
)

SDK_PROMPT_CHAT_LAST_SEND_KEY = "prompt_chat_sdk_last_send"


class SDKPromptChatSendConflict(Exception):
    """This key does not name a new send that the caller can start."""


class SDKPromptChatSendOutcomeUnknown(SDKPromptChatSendConflict):
    """The provider may have accepted the send without a recorded response."""

    code = "send_outcome_unknown"

    def __init__(self):
        super().__init__(
            "The outcome for this Idempotency-Key is unknown. Check the transcript "
            "and use a new Idempotency-Key if you still need to send the message."
        )


def _digest(namespace: str, value) -> str:
    return salted_hmac(
        f"sdk-prompt-chat:{namespace}:v1",
        json.dumps(value, sort_keys=True, separators=(",", ":")),
        algorithm="sha256",
    ).hexdigest()


def reserve_send(
    locked_call,
    attempt,
    session_id,
    send_key,
    messages,
    metrics,
    *,
    can_start,
    outcome_is_atomic: bool,
):
    """Reserve a new send or read a prior response while holding the call lock."""
    operation_digest = _digest(
        "operation",
        [
            str(locked_call.pk),
            attempt.claim_token or attempt.legacy_dispatch or attempt.run_id,
            session_id,
            str(send_key),
        ],
    )
    payload_digest = _digest("payload", [messages, metrics])
    send = SDKPromptChatSend.objects.filter(
        call_execution=locked_call, operation_digest=operation_digest
    ).first()
    if send is not None:
        if send.payload_digest != payload_digest:
            raise SDKPromptChatSendConflict(
                "Idempotency-Key was used with a different request"
            )
        if send.response is not None:
            return send

    now = timezone.now()
    if send is not None and send.lease_expires_at <= now and not outcome_is_atomic:
        # A missing local response does not mean a remote send was rolled back.
        # Keep its expired lease so retries cannot resend, even after the call closes.
        raise SDKPromptChatSendOutcomeUnknown
    if not can_start:
        return None

    expires = now + timedelta(seconds=PROMPT_CHAT_ACTIVITY_TIMEOUT)
    if send is None:
        return SDKPromptChatSend.objects.create(
            call_execution=locked_call,
            operation_digest=operation_digest,
            payload_digest=payload_digest,
            lease_expires_at=expires,
        )
    if send.lease_expires_at > now:
        raise SDKPromptChatSendConflict(
            "The send with this Idempotency-Key is still in progress"
        )
    send.lease_expires_at = expires
    send.save(update_fields=["lease_expires_at"])
    return send


def complete_send(send: Any, response: dict) -> str:
    """Save the replay result in the same transaction as its usage receipt."""
    if not SDKPromptChatSend.objects.filter(
        pk=send.pk, lease_expires_at=send.lease_expires_at, response__isnull=True
    ).update(response=response):
        raise SDKPromptChatSendConflict("The send no longer owns this Idempotency-Key")
    return str(send.pk)


def sdk_prompt_terminal_payload(metadata: dict) -> dict | None:
    terminal = metadata.get(PROMPT_CHAT_TERMINAL_KEY)
    if not isinstance(terminal, dict) or not terminal.get("receipt"):
        return None
    if terminal.get("sdk") is True:
        return terminal
    # Before explicit handoff markers, the last SDK cursor pointed at its
    # per-send receipt. This also recovers those terminal handoffs.
    cursor = metadata.get(SDK_PROMPT_CHAT_LAST_SEND_KEY)
    if isinstance(cursor, dict) and cursor.get("receipt") == terminal["receipt"]:
        return terminal
    return None
