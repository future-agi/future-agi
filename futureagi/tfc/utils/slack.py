import os

import structlog
from django.conf import settings
from slack_sdk import WebhookClient

logger = structlog.get_logger(__name__)


def send_critical_slack_notification(
    message: str, blocks: list | None = None, timeout: int = 30
) -> bool:
    """
    Send a notification to the #critical Slack channel.

    Args:
        message: The message to send (the notification fallback when blocks are given)
        blocks: Optional Block Kit blocks; an environment context block is appended
        timeout: Webhook request timeout in seconds

    Returns:
        True if notification was sent successfully, False otherwise
    """
    try:
        env_type = os.getenv("ENV_TYPE", "local")

        # Don't send in local/test environments
        if env_type in ["local", "test"]:
            logger.info(
                "Skipping Slack notification in local/test environment",
                message=message[:100],
            )
            return True

        # Unset on a self-hosted install: nothing to post to, so no client, no
        # request and nothing logged above debug.
        if not str(getattr(settings, "ERROR_LOGS_WEBHOOK", "") or "").strip():
            logger.debug(
                "Skipping critical Slack notification: ERROR_LOGS_WEBHOOK is not set"
            )
            return False

        formatted_message = f"{message}\n\n*Environment:* {env_type}"
        webhook = WebhookClient(settings.ERROR_LOGS_WEBHOOK, timeout=timeout)
        if blocks:
            blocks = [
                *blocks,
                {
                    "type": "context",
                    "elements": [
                        {"type": "mrkdwn", "text": f"*Environment:* {env_type}"}
                    ],
                },
            ]
        response = webhook.send(text=formatted_message, blocks=blocks)

        if response.status_code == 200:
            logger.info("Critical Slack notification sent successfully")
            return True
        else:
            logger.error(
                "Failed to send critical Slack notification",
                status_code=response.status_code,
            )
            return False

    except Exception as e:
        logger.error(f"Failed to send critical Slack notification: {str(e)}")
        return False


def escape_slack_text(value: object) -> str:
    """Slack mrkdwn escaping: user text cannot ping (<!channel>) or forge a link."""
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class SlackWebhookError(Exception):
    """A webhook post failed. Carries only the status code, never the URL."""

    def __init__(self, status_code: int | None):
        super().__init__(f"Slack webhook failed (status {status_code})")
        self.status_code = status_code


def post_slack_webhook(url: str, text: str, *, timeout: int = 10) -> None:
    """One message to an incoming webhook. Raises SlackWebhookError on a non-2xx or a client error."""
    try:
        response = WebhookClient(url, timeout=timeout).send(text=text)
    except Exception as exc:
        raise SlackWebhookError(None) from exc
    if not 200 <= response.status_code < 300:
        raise SlackWebhookError(response.status_code)
