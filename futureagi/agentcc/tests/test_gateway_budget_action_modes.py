from unittest.mock import patch

import pytest

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.config_push import _build_payload, check_budget_warn_thresholds
from agentcc.views.gateway import _set_budget_level_config


@pytest.mark.integration
@pytest.mark.api
class TestGatewayBudgetActionModes:
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_build_payload_maps_budget_actions_to_gateway_hard_flags(
        self, _mock_providers
    ):
        config = AgentccOrgConfig(
            budgets={
                "enabled": True,
                "org_limit": 100,
                "action": "block",
                "teams": {
                    "engineering": {"limit": 50, "action": "warn"},
                    "sales": {"limit": 75, "action": "block"},
                    "ops": {"limit": 25, "action": "throttle"},
                },
            }
        )

        payload = _build_payload("org-123", config)

        budgets = payload["budgets"]
        assert budgets["action"] == "block"
        assert budgets["hard_limit"] is True
        assert budgets["teams"]["engineering"]["action"] == "warn"
        assert budgets["teams"]["engineering"]["hard"] is False
        assert budgets["teams"]["sales"]["action"] == "block"
        assert budgets["teams"]["sales"]["hard"] is True
        assert budgets["teams"]["ops"]["action"] == "throttle"
        assert budgets["teams"]["ops"]["hard"] is False

    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_build_payload_flattens_organization_budget_for_gateway(
        self, _mock_providers
    ):
        config = AgentccOrgConfig(
            budgets={
                "enabled": True,
                "organization": {
                    "limit": 125,
                    "period": "monthly",
                    "action": "block",
                },
            }
        )

        payload = _build_payload("org-123", config)

        budgets = payload["budgets"]
        assert budgets["org_limit"] == 125
        assert budgets["org_period"] == "monthly"
        assert budgets["action"] == "block"
        assert budgets["hard_limit"] is True

    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_build_payload_supports_action_mode_alias_for_nested_levels(
        self, _mock_providers
    ):
        config = AgentccOrgConfig(
            budgets={
                "enabled": True,
                "users": {
                    "alice": {"limit": 20, "action_mode": "block"},
                },
                "keys": {
                    "svc-key": {"limit": 10, "action_mode": "warn"},
                },
                "tags": {
                    "env:prod": {"limit": 5, "action_mode": "throttle"},
                },
            }
        )

        payload = _build_payload("org-123", config)

        budgets = payload["budgets"]
        assert budgets["users"]["alice"]["action"] == "block"
        assert budgets["users"]["alice"]["hard"] is True
        assert budgets["keys"]["svc-key"]["action"] == "warn"
        assert budgets["keys"]["svc-key"]["hard"] is False
        assert budgets["tags"]["env:prod"]["action"] == "throttle"
        assert budgets["tags"]["env:prod"]["hard"] is False

    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_build_payload_supports_org_alias_with_action_mode(self, _mock_providers):
        config = AgentccOrgConfig(
            budgets={
                "enabled": True,
                "org": {
                    "limit": 80,
                    "period": "monthly",
                    "action_mode": "warn",
                },
            }
        )

        payload = _build_payload("org-123", config)

        budgets = payload["budgets"]
        assert budgets["org_limit"] == 80
        assert budgets["org_period"] == "monthly"
        assert budgets["action"] == "warn"
        assert budgets["hard_limit"] is False

    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_build_payload_normalizes_flat_org_limit_object_shape(
        self, _mock_providers
    ):
        config = AgentccOrgConfig(
            budgets={
                "enabled": True,
                "org_limit": {
                    "limit": 125,
                    "period": "monthly",
                    "on_exceed": "block",
                },
            }
        )

        payload = _build_payload("org-123", config)

        budgets = payload["budgets"]
        assert budgets["org_limit"] == 125
        assert budgets["org_period"] == "monthly"
        assert budgets["action"] == "block"
        assert budgets["hard_limit"] is True

    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_build_payload_keeps_the_stored_warn_threshold(self, _mock_providers):
        # The Settings tab edits warn_threshold after a dialog save; the
        # level's alert_threshold does not override it at push time.
        config = AgentccOrgConfig(
            budgets={
                "enabled": True,
                "warn_threshold": 0.9,
                "org_limit": {
                    "limit": 100,
                    "alert_threshold": 85,
                    "on_exceed": "warn",
                },
            }
        )

        payload = _build_payload("org-123", config)

        budgets = payload["budgets"]
        assert budgets["org_limit"] == 100
        assert budgets["warn_threshold"] == 0.9
        assert budgets["hard_limit"] is False

    def test_set_budget_level_sets_warn_threshold_from_alert_threshold(self):
        budgets = _set_budget_level_config(
            {"warn_threshold": 0.9},
            "hardLimit",
            {"limit": 100, "alert_threshold": 95, "on_exceed": "block"},
        )

        assert budgets["warn_threshold"] == 0.95
        assert budgets["hard_limit"]["alert_threshold"] == 95

    @pytest.mark.parametrize("alert_threshold", [0, 100, 150, -5, None, "x", True])
    def test_set_budget_level_ignores_alert_threshold_outside_the_range(
        self, alert_threshold
    ):
        budgets = _set_budget_level_config(
            {"warn_threshold": 0.9},
            "org_limit",
            {"limit": 100, "alert_threshold": alert_threshold, "on_exceed": "warn"},
        )

        assert budgets["warn_threshold"] == 0.9

    def test_set_budget_level_maps_alert_thresholds_to_warn_thresholds(self):
        budgets = _set_budget_level_config(
            {"enabled": True, "warn_threshold": 0.5},
            "org_limit",
            {
                "limit": 100,
                "alert_threshold": 80,
                "alert_thresholds": [95, 80, 95],
                "on_exceed": "warn",
            },
        )

        # Ascending, without repeats; the lowest is also the legacy value the
        # Settings tab shows.
        assert budgets["warn_thresholds"] == [0.8, 0.95]
        assert budgets["warn_threshold"] == 0.8

    def test_set_budget_level_with_one_threshold_drops_a_stale_list(self):
        # The gateway uses warn_threshold and warn_thresholds together, so a
        # list left over from an earlier save would keep a removed threshold.
        budgets = _set_budget_level_config(
            {"enabled": True, "warn_threshold": 0.8, "warn_thresholds": [0.8, 0.95]},
            "org_limit",
            {"limit": 100, "alert_threshold": 90, "on_exceed": "warn"},
        )

        assert budgets["warn_threshold"] == 0.9
        assert "warn_thresholds" not in budgets

    def test_set_budget_level_keeps_the_single_threshold_payload_unchanged(self):
        budgets = _set_budget_level_config(
            {"enabled": True},
            "org_limit",
            {
                "limit": 100,
                "alert_threshold": 85,
                "alert_thresholds": [85],
                "on_exceed": "warn",
            },
        )

        assert budgets["warn_threshold"] == 0.85
        assert "warn_thresholds" not in budgets

    @pytest.mark.parametrize(
        "alert_thresholds",
        [
            [80, 0],
            [80, 100],
            [80, -1],
            [80, "x"],
            [80, "95"],
            [80, True],
            [80, None],
            "80,95",
            [10, 20, 30, 40, 50, 60],
        ],
    )
    def test_set_budget_level_rejects_invalid_alert_thresholds(self, alert_thresholds):
        with pytest.raises(ValueError):
            _set_budget_level_config(
                {"enabled": True},
                "org_limit",
                {
                    "limit": 100,
                    "alert_threshold": 80,
                    "alert_thresholds": alert_thresholds,
                    "on_exceed": "warn",
                },
            )

    def test_set_budget_level_accepts_five_thresholds(self):
        budgets = _set_budget_level_config(
            {"enabled": True},
            "org_limit",
            {"limit": 100, "alert_thresholds": [50, 60, 70, 80, 90]},
        )

        assert budgets["warn_thresholds"] == [0.5, 0.6, 0.7, 0.8, 0.9]

    @pytest.mark.parametrize("existing", [{}, {"enabled": False}, None])
    def test_set_budget_level_turns_budgets_on(self, existing):
        budgets = _set_budget_level_config(
            existing,
            "org_limit",
            {"limit": 100, "alert_threshold": 80, "on_exceed": "warn"},
        )

        assert budgets["enabled"] is True

    def test_set_budget_level_turns_budgets_on_over_other_dialog_budgets(self):
        budgets = _set_budget_level_config(
            {
                "enabled": False,
                "org_limit": {"limit": 100, "alert_threshold": 80},
                "teams": {"draft": {"limit": 0}},
            },
            "hard_limit",
            {"limit": 150, "alert_threshold": 80, "on_exceed": "block"},
        )

        assert budgets["enabled"] is True

    @pytest.mark.parametrize(
        "existing",
        [
            {"teams": {"eng": {"limit": 50}}},
            {"users": {"alice": {"limit": 5}}},
            {"keys": {"ci": {"limit": 1}}},
            {"tags": {"env:prod": {"limit": 3}}},
            {"organization": {"limit": 200}},
            {"org": {"limit": 200}},
            {"org_limit": 300, "hard_limit": True},
        ],
    )
    def test_set_budget_level_does_not_turn_on_budgets_set_in_settings(self, existing):
        # Turning budgets on would also start enforcing these, which the
        # dialog does not show; the user turns them on in Settings instead.
        with pytest.raises(ValueError, match="turn budgets on in gateway Settings"):
            _set_budget_level_config(
                {"enabled": False, **existing},
                "hard_limit",
                {"limit": 150, "alert_threshold": 80, "on_exceed": "block"},
            )

    @pytest.mark.parametrize(
        "existing, level, config",
        [
            # A dormant dialog Block budget: the org_limit object's action
            # decides the pushed hard_limit, and the new hard_limit entry is
            # not read after it.
            (
                {"org_limit": {"limit": 100, "on_exceed": "block"}},
                "hard_limit",
                {"limit": 150, "alert_threshold": 80, "on_exceed": "warn"},
            ),
            # A dormant dialog Hard Limit set to Block, with an Organization
            # save that sets no action of its own.
            (
                {"hard_limit": {"limit": 50, "on_exceed": "block"}},
                "org_limit",
                {"limit": 150, "alert_threshold": 80},
            ),
            # The Settings hard limit switch, kept by a save with no action.
            (
                {"hard_limit": True},
                "org_limit",
                {"limit": 150, "alert_threshold": 80},
            ),
            # A top-level block action, kept by a save with no action.
            (
                {"action": "block"},
                "org_limit",
                {"limit": 150, "alert_threshold": 80},
            ),
        ],
    )
    def test_set_budget_level_does_not_turn_on_blocking_for_a_non_block_save(
        self, existing, level, config
    ):
        with pytest.raises(ValueError, match="would then block requests"):
            _set_budget_level_config({"enabled": False, **existing}, level, config)

    @pytest.mark.parametrize(
        "existing, level, config",
        [
            # A Warn save replaces the Settings hard limit switch.
            (
                {"hard_limit": True},
                "org_limit",
                {"limit": 150, "alert_threshold": 80, "on_exceed": "warn"},
            ),
            # The saved budget itself asks to block.
            (
                {"org_limit": {"limit": 100, "on_exceed": "block"}},
                "hard_limit",
                {"limit": 150, "alert_threshold": 80, "on_exceed": "block"},
            ),
            # Another dialog budget that only warns.
            (
                {"hard_limit": {"limit": 50, "on_exceed": "warn"}},
                "org_limit",
                {"limit": 150, "alert_threshold": 80, "on_exceed": "throttle"},
            ),
            # The Organization level's action is the one the gateway gets, so
            # a Warn save there does not start a dormant Hard Limit block.
            (
                {"hard_limit": {"limit": 50, "on_exceed": "block"}},
                "org_limit",
                {"limit": 150, "alert_threshold": 80, "on_exceed": "warn"},
            ),
        ],
    )
    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_set_budget_level_turns_budgets_on_when_nothing_else_blocks(
        self, _mock_providers, existing, level, config
    ):
        budgets = _set_budget_level_config(
            {"enabled": False, **existing}, level, config
        )

        assert budgets["enabled"] is True
        pushed = _build_payload("org-123", AgentccOrgConfig(budgets=budgets))
        assert pushed["budgets"]["hard_limit"] is (config.get("on_exceed") == "block")

    @pytest.mark.parametrize(
        "budgets",
        [
            {"warn_threshold": 1.5},
            {"warn_threshold": 80},
            {"warn_threshold": -0.1},
            {"warn_threshold": "0.8"},
            {"warn_threshold": True},
            {"warn_thresholds": [0.8, 1]},
            {"warn_thresholds": [0.8, "0.9"]},
            {"warn_thresholds": "0.8"},
            # Six distinct values: the gateway would keep only the lowest five.
            {"warn_threshold": 0.5, "warn_thresholds": [0.6, 0.7, 0.8, 0.9, 0.95]},
        ],
    )
    def test_settings_save_refuses_warn_thresholds_the_gateway_drops(self, budgets):
        with pytest.raises(ValueError):
            check_budget_warn_thresholds({}, {"enabled": True, **budgets})

    @pytest.mark.parametrize(
        "budgets",
        [
            {"warn_threshold": 0},
            {"warn_threshold": 0.85, "warn_thresholds": [0.8, 0.95]},
            # The Settings value repeats the lowest list entry: five distinct.
            {"warn_threshold": 0.8, "warn_thresholds": [0.8, 0.85, 0.9, 0.95, 0.99]},
        ],
    )
    def test_settings_save_accepts_warn_thresholds_the_gateway_uses(self, budgets):
        check_budget_warn_thresholds({}, {"enabled": True, **budgets})

    def test_settings_save_does_not_recheck_unchanged_warn_thresholds(self):
        stored = {"enabled": True, "warn_threshold": 80, "org_limit": 100}

        check_budget_warn_thresholds(stored, {**stored, "org_limit": 200})

    def test_set_budget_level_without_a_threshold_leaves_budgets_off(self):
        budgets = _set_budget_level_config(
            {"enabled": False, "teams": {"eng": {"limit": 50}}},
            "org_limit",
            {"limit": 100, "on_exceed": "warn"},
        )

        assert budgets["enabled"] is False

    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_build_payload_pushes_warn_thresholds(self, _mock_providers):
        # Needs warn_thresholds in the generated gateway admin contract
        # (BudgetsConfig); until it is regenerated the contract rejects it.
        config = AgentccOrgConfig(
            budgets=_set_budget_level_config(
                {},
                "org_limit",
                {
                    "limit": 100,
                    "alert_threshold": 80,
                    "alert_thresholds": [80, 95],
                    "on_exceed": "warn",
                },
            )
        )

        payload = _build_payload("org-123", config)

        budgets = payload["budgets"]
        assert budgets["enabled"] is True
        assert budgets["org_limit"] == 100
        assert budgets["warn_threshold"] == 0.8
        assert budgets["warn_thresholds"] == [0.8, 0.95]

    @patch("agentcc.services.config_push._assemble_providers", return_value={})
    def test_build_payload_single_threshold_has_no_list(self, _mock_providers):
        config = AgentccOrgConfig(
            budgets=_set_budget_level_config(
                {},
                "org_limit",
                {"limit": 100, "alert_threshold": 85, "on_exceed": "warn"},
            )
        )

        payload = _build_payload("org-123", config)

        budgets = payload["budgets"]
        assert budgets["enabled"] is True
        assert budgets["warn_threshold"] == 0.85
        assert "warn_thresholds" not in budgets
