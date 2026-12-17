"""Regression tests ensuring connected-account analytics never fall back to raw IDs."""

from unittest.mock import MagicMock, patch

from agentcc.views import account_pool_analytics as views


def test_fetch_pool_meta_preserves_durable_label_when_live_entry_omits_label():
    """An unlabeled live gateway entry must never overwrite a saved human label with raw pool id."""
    persisted = {
        "pool_raw_001": {
            "label": "Team Codex Primary",
            "provider": "openai-codex",
            "scope": "workspace",
            "owner_user_id": "u-1",
        }
    }
    mock_client = MagicMock()
    mock_client.account_pools_request.return_value = (
        200,
        {
            "accounts": [
                {
                    "id": "pool_raw_001",
                    "label": "",
                    "provider": "openai-codex",
                    "scope": "workspace",
                },
                {
                    "id": "pool_raw_002",
                    "label": "",
                    "provider": "anthropic",
                    "scope": "personal",
                },
            ]
        },
    )

    with (
        patch.object(
            views.gateway_client, "get_gateway_client", return_value=mock_client
        ),
        patch.object(views, "persisted_pool_meta", return_value=persisted),
    ):
        meta = views._fetch_pool_meta("org-1", "u-1", "owner")

    assert meta["pool_raw_001"]["label"] == "Team Codex Primary"
    assert meta["pool_raw_002"]["label"] == ""
    assert meta["pool_raw_002"]["label"] != "pool_raw_002"
