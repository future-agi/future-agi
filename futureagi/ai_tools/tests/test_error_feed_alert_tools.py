"""The assistant points the user to the app to connect Slack for alerts.

Connecting Slack links an outside workspace to the organization, so it starts
from the user's own sign-in in the app; the tool never starts the install.
"""

import uuid
from unittest.mock import patch

import pytest

from ai_tools.tools.tracing.error_feed_alert_rules import (
    StartSlackAlertInstallInput,
    StartSlackAlertInstallTool,
)

pytestmark = pytest.mark.django_db

INTEGRATIONS_SETTINGS_PATH = "/dashboard/settings/integrations"


@pytest.mark.parametrize(
    "params",
    [{}, {"connection_id": uuid.UUID("00000000-0000-4000-8000-0000000000aa")}],
    ids=["new-connection", "reinstall"],
)
def test_start_slack_alert_install_points_to_the_integrations_settings(
    tool_context, params
):
    with patch("integrations.services.slack_oauth.start_slack_install") as start:
        result = StartSlackAlertInstallTool().execute(
            StartSlackAlertInstallInput(**params), tool_context
        )

    start.assert_not_called()
    assert result.is_error is False
    assert result.data == {"settings_path": INTEGRATIONS_SETTINGS_PATH}
    assert "Settings" in result.content
    assert "Integrations" in result.content
    assert "https://" not in result.content
