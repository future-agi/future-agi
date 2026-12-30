"""Rule completion emails identify the person who requested the run."""

from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model

from model_hub.utils.annotation_queue_helpers import send_rule_completion_email


@pytest.mark.unit
@pytest.mark.parametrize("error_message", [None, "Rule evaluation failed"])
@pytest.mark.parametrize(
    "name, trigger, expected",
    [
        ("Ada Lovelace", "user", "Ada Lovelace"),
        ("", "user", "ada@example.com"),
        ("Ada Lovelace", "schedule", "the rule schedule"),
        ("Ada Lovelace", "deleted", "the rule schedule"),
    ],
)
def test_rule_completion_actor(name, trigger, expected, error_message):
    user_model = get_user_model()
    user = user_model(name=name, email="ada@example.com")
    triggered_by_user_id = None if trigger == "schedule" else str(user.pk)
    with (
        patch(
            "model_hub.utils.annotation_queue_helpers._rule_completion_recipients",
            return_value=["manager@example.com"],
        ),
        patch.object(
            user_model.objects,
            "get",
            return_value=user,
            side_effect=user_model.DoesNotExist if trigger == "deleted" else None,
        ) as get_user,
        patch("tfc.utils.email.email_helper") as email_helper,
    ):
        send_rule_completion_email(
            MagicMock(),
            {"added": 1},
            triggered_by_user_id=triggered_by_user_id,
            error_message=error_message,
        )
    email_helper.assert_called_once()
    template_data = email_helper.call_args.kwargs["template_data"]
    assert template_data["triggered_by_name"] == expected
    if trigger == "schedule":
        get_user.assert_not_called()
    else:
        get_user.assert_called_once_with(pk=triggered_by_user_id)


@pytest.mark.unit
def test_open_queue_leads_to_the_queue_page(settings):
    settings.FRONTEND_BASE_URL = "https://app.example.com"
    rule = MagicMock()
    rule.queue.id = "11111111-2222-3333-4444-555555555555"
    with (
        patch(
            "model_hub.utils.annotation_queue_helpers._rule_completion_recipients",
            return_value=["manager@example.com"],
        ),
        patch("tfc.utils.email.email_helper") as email_helper,
    ):
        send_rule_completion_email(rule, {"added": 1})
    # The web route is annotations/queues/:queueId under /dashboard.
    assert email_helper.call_args.kwargs["template_data"]["queue_url"] == (
        "https://app.example.com/dashboard/annotations/queues/"
        "11111111-2222-3333-4444-555555555555"
    )


@pytest.mark.unit
@pytest.mark.parametrize("truncated", [False, True])
def test_email_says_when_more_items_are_waiting(truncated):
    result = {"matched": 3, "added": 2, "duplicates": 0, "truncated": truncated}
    with (
        patch(
            "model_hub.utils.annotation_queue_helpers._rule_completion_recipients",
            return_value=["manager@example.com"],
        ),
        patch("tfc.utils.email.email_helper") as email_helper,
    ):
        send_rule_completion_email(MagicMock(), result)
    template_data = email_helper.call_args.kwargs["template_data"]
    assert template_data["more_waiting"] is truncated
