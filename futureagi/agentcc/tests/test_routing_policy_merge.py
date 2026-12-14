"""Active routing policies are laid over the saved routing, in contract fields."""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agentcc.contracts.gateway_admin import RoutingConfig
from agentcc.services import routing_policy_merge
from agentcc.services.routing_policy_merge import (
    RoutingPolicyRejected,
    apply_routing_policies,
    merge_routing_policies,
)


def _policy(name, config, version=1, policy_id=None):
    return SimpleNamespace(
        id=policy_id or uuid.uuid4(), name=name, version=version, config=config
    )


class TestMergeRoutingPolicies:
    def test_first_name_wins_each_field_and_keyed_maps_union(self):
        merged = merge_routing_policies(
            [
                _policy(
                    "b",
                    {
                        "strategy": "weighted",
                        "model_timeouts": {"o3": "60s", "gpt-4o": "5s"},
                    },
                ),
                _policy(
                    "a", {"strategy": "fastest", "modelTimeouts": {"gpt-4o": "30s"}}
                ),
            ]
        )

        assert merged == {
            "strategy": "fastest",
            "model_timeouts": {"gpt-4o": "30s", "o3": "60s"},
        }
        RoutingConfig.model_validate(merged)

    def test_nested_blocks_are_never_blended(self):
        merged = merge_routing_policies(
            [
                _policy("a", {"failover": {"enabled": True, "max_attempts": 2}}),
                _policy("b", {"failover": {"enabled": True, "on_timeout": True}}),
            ]
        )

        assert merged == {"failover": {"enabled": True, "max_attempts": 2}}

    def test_explicit_false_beats_a_lower_true(self):
        merged = merge_routing_policies(
            [
                _policy("b", {"retry": {"enabled": True}, "fallback_enabled": True}),
                _policy("a", {"retry": {"enabled": False}, "fallback_enabled": False}),
            ]
        )

        assert merged == {"retry": {"enabled": False}, "fallback_enabled": False}

    def test_failover_group_comes_whole_from_the_top_policy(self):
        merged = merge_routing_policies(
            [
                _policy("b", {"fallback_enabled": True, "retry": {"enabled": True}}),
                _policy("a", {"failover": {"enabled": False}}),
            ]
        )

        assert merged == {"failover": {"enabled": False}}

    def test_a_policy_failover_group_replaces_the_saved_group(self):
        merged = merge_routing_policies(
            [_policy("a", {"failover": {"enabled": False}})],
            saved_routing={
                "fallback_enabled": True,
                "fallback_on_status_codes": [429],
                "strategy": "round_robin",
            },
        )

        assert merged == {"failover": {"enabled": False}, "strategy": "round_robin"}

    def test_saved_failover_group_stays_when_no_policy_sets_one(self):
        saved = {"fallback_enabled": True, "retry": {"enabled": True}}

        merged = merge_routing_policies(
            [_policy("a", {"strategy": "fastest"})], saved_routing=saved
        )

        assert merged == {**saved, "strategy": "fastest"}

    def test_rank_ignores_name_case(self):
        merged = merge_routing_policies(
            [
                _policy("Zeta", {"strategy": "weighted"}),
                _policy("alpha", {"strategy": "fastest"}),
            ]
        )

        assert merged == {"strategy": "fastest"}

    def test_same_name_higher_version_ranks_first(self):
        merged = merge_routing_policies(
            [
                _policy("p", {"strategy": "weighted"}, version=1),
                _policy("p", {"strategy": "fastest"}, version=2),
            ]
        )

        assert merged == {"strategy": "fastest"}

    def test_full_ties_break_by_id(self):
        low = uuid.UUID(int=1)
        high = uuid.UUID(int=2)

        merged = merge_routing_policies(
            [
                _policy("p", {"strategy": "weighted"}, policy_id=high),
                _policy("p", {"strategy": "fastest"}, policy_id=low),
            ]
        )

        assert merged == {"strategy": "fastest"}

    def test_no_policies_give_an_empty_routing_config(self):
        assert merge_routing_policies([]) == {}

    def test_a_field_the_contract_lacks_is_refused_naming_the_policy(self):
        with pytest.raises(RoutingPolicyRejected) as rejected:
            merge_routing_policies(
                [
                    _policy("ok", {"strategy": "fastest"}),
                    _policy("legacy", {"default_strategy": "round-robin"}, version=3),
                ]
            )

        assert "'legacy' v3" in str(rejected.value)
        assert "default_strategy" in str(rejected.value)

    @pytest.mark.parametrize(
        ("config", "path"),
        [
            ({"adaptive": {"smoothing_factor": "NaN"}}, "adaptive"),
            ({"adaptive": {"smoothing_factor": "1e999"}}, "adaptive"),
            ({"failover": {"max_attempts": 2**63}}, "failover.max_attempts"),
            (
                {"conditional_routes": [{"value": 10**400}]},
                "conditional_routes[0].value",
            ),
        ],
    )
    def test_a_value_the_gateway_cannot_read_is_refused_naming_it(self, config, path):
        with pytest.raises(RoutingPolicyRejected) as rejected:
            merge_routing_policies([_policy("odd", config, version=2)])

        assert "'odd' v2" in str(rejected.value)
        assert rejected.value.paths == [path]
        assert path in str(rejected.value)


class TestApplyRoutingPolicies:
    def test_no_active_policy_returns_the_saved_routing_itself(self):
        saved = {"fallbackEnabled": True, "failover": {"enabled": True}}

        assert apply_routing_policies(saved, []) is saved

    def test_policies_overlay_the_saved_routing(self):
        effective = apply_routing_policies(
            {"strategy": "round_robin", "modelFallbacks": {"o3": ["o4-mini"]}},
            [_policy("a", {"model_fallbacks": {"gpt-4o": ["gpt-4o-mini"]}})],
        )

        assert effective == {
            "strategy": "round_robin",
            "model_fallbacks": {"gpt-4o": ["gpt-4o-mini"], "o3": ["o4-mini"]},
        }

    def test_a_policy_the_contract_lacks_is_skipped_when_pushing(self):
        effective = apply_routing_policies(
            {"strategy": "round_robin"},
            [
                _policy("legacy", {"default_strategy": "round-robin"}),
                _policy("ok", {"default_model": "o3"}),
            ],
        )

        assert effective == {"strategy": "round_robin", "default_model": "o3"}

    def test_a_value_the_gateway_cannot_read_is_skipped_by_path(self):
        odd = _policy("odd", {"adaptive": {"smoothing_factor": "NaN"}})

        with patch.object(routing_policy_merge, "logger") as merge_logger:
            effective = apply_routing_policies(
                {"strategy": "round_robin"},
                [odd, _policy("ok", {"default_model": "o3"})],
            )

        assert effective == {"strategy": "round_robin", "default_model": "o3"}
        merge_logger.warning.assert_called_once_with(
            "routing_policy_skipped",
            policy_id=str(odd.id),
            policy_version=1,
            error_locations=["adaptive"],
        )

    def test_a_skipped_policy_increments_the_skip_counter(self):
        with patch.object(routing_policy_merge, "cache") as cache:
            apply_routing_policies(
                {"strategy": "round_robin"},
                [_policy("legacy", {"default_strategy": "round-robin"})],
            )

        key = routing_policy_merge.SKIPPED_COUNTER_KEY
        cache.add.assert_called_once_with(key, 0, None)
        cache.incr.assert_called_once_with(key)

    def test_a_counter_failure_does_not_stop_the_push(self):
        with patch.object(routing_policy_merge, "cache") as cache:
            cache.incr.side_effect = ConnectionError("cache unreachable")
            effective = apply_routing_policies(
                {"strategy": "round_robin"},
                [
                    _policy("legacy", {"default_strategy": "round-robin"}),
                    _policy("ok", {"default_model": "o3"}),
                ],
            )

        assert effective == {"strategy": "round_robin", "default_model": "o3"}

    def test_a_strict_merge_raises_without_counting(self):
        with patch.object(routing_policy_merge, "cache") as cache:
            with pytest.raises(RoutingPolicyRejected):
                merge_routing_policies(
                    [_policy("legacy", {"default_strategy": "round-robin"})]
                )

        cache.incr.assert_not_called()

    @pytest.mark.parametrize(
        "empty",
        [
            {"failover": {}},
            {"failover": {"enabled": None}},
            {"retry": {}},
            {"fallback_on_status_codes": []},
            {"failover": {}, "retry": {}, "fallback_on_status_codes": []},
        ],
    )
    def test_an_empty_failover_value_does_not_claim_the_group(self, empty):
        saved = {
            "fallback_enabled": True,
            "fallback_on_status_codes": [429],
            "failover": {"enabled": True, "max_attempts": 3},
        }

        effective = apply_routing_policies(
            saved, [_policy("a", {**empty, "strategy": "fastest"})]
        )

        assert effective == {**saved, "strategy": "fastest"}

    def test_an_empty_failover_value_leaves_the_group_to_a_lower_policy(self):
        merged = merge_routing_policies(
            [
                _policy("a", {"failover": {}}),
                _policy("b", {"retry": {"enabled": False}}),
            ]
        )

        assert merged == {"retry": {"enabled": False}}
