"""Destination policy for incoming Slack webhooks on alert monitors."""

import re

from django.core.exceptions import ValidationError

# Match the whole destination, not just a hostname or a path prefix. Slack
# and GovSlack incoming webhooks have three opaque identifiers under /services.
_SLACK_WEBHOOK = re.compile(
    r"(?i:https://hooks\.slack(?:-gov)?\.com)(?::443)?"
    r"/services/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/?",
    re.ASCII,
)


def validate_slack_webhook_url(value):
    if value is None or value == "":
        return
    if not isinstance(value, str) or not _SLACK_WEBHOOK.fullmatch(value):
        raise ValidationError("Enter a valid Slack incoming-webhook URL.")
