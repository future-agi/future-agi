"""The fit's pairing on a labelled set of agents for seven ready worlds (`tool_matching_cases`):
the rules alone, and the rules with the model asked about what they leave undecided. The model
is mocked: it answers as the labels say, from the candidates it is shown."""

import uuid

import pytest
from django.core.cache.backends.locmem import LocMemCache

from simulate.services import harness_fit
from simulate.services.harness_tool_matching import match_tools, rules_pairing
from simulate.tests.tool_matching_cases import CASES, WORLDS, T, acceptable, score

# The pairing by names the fit made before (`suggested_pairing` on dev, without a model): how
# many world tools it paired as the labels say, per case. The rules alone leave to the model
# what they can't tell apart, so on a case they may pair fewer, but never wrongly, and over the
# set they pair more as labelled.
NAMES_BEFORE = {
    "retail-complete-camel": 1.0,
    "retail-renamed-partial": 0.9,
    "retail-decoys-params": 0.867,
    "banking-complete-renamed": 0.967,
    "banking-coarse-partial": 0.9,
    "banking-decoys": 0.867,
    "appointments-complete-renamed": 0.667,
    "appointments-nothing-matches": 1.0,
    "appointments-decoys-params": 0.778,
    "appointments-partial-types": 1.0,
    "retail-other-terminology": 0.833,
    "banking-units-formats": 1.0,
    "retail-casing-plurals": 1.0,
    "retail-many-to-one-extra-args": 0.967,
    "appointments-one-to-many": 0.778,
    "telecom-renamed-partial": 0.872,
    "telecom-mailbox-renamed": 0.923,
    "hospitality-decoys": 0.844,
    "utilities-renamed-partial": 0.839,
    "utilities-coarse-exact": 0.935,
    "property-renamed-decoys": 0.917,
}
IDS = [case["id"] for case in CASES]


def _case(case_id):
    case = next(one for one in CASES if one["id"] == case_id)
    return case, WORLDS[case["world"]]


@pytest.fixture
def cache(monkeypatch):
    cache = LocMemCache(str(uuid.uuid4()), {})
    monkeypatch.setattr(harness_fit, "cache", cache)
    return cache


def _labelled_model(monkeypatch, truth, asked):
    """A model that picks, for each world tool it is shown, the labelled agent tool when it is
    among the candidates, else none."""

    def ask(task, material, **options):
        asked.append(material)
        return {
            "pairs": [
                {
                    "world": tool["name"],
                    "agent": next(
                        (
                            a
                            for a in acceptable(truth.get(tool["name"]))
                            if a in tool["candidates"]
                        ),
                        None,
                    ),
                }
                for tool in material["world_tools"]
            ]
        }

    monkeypatch.setattr(harness_fit, "_ask_model", ask)


class TestRules:
    @pytest.mark.parametrize("case_id", IDS)
    def test_the_rules_never_pair_wrongly(self, case_id):
        case, world = _case(case_id)
        found = score(
            rules_pairing(match_tools(case["tools"], world)), case["truth"], world
        )
        assert found["precision"] == 1.0, found["wrong"]

    def test_the_rules_alone_do_better_than_the_names_did(self):
        accuracy = {
            case["id"]: score(
                rules_pairing(match_tools(case["tools"], WORLDS[case["world"]])),
                case["truth"],
                WORLDS[case["world"]],
            )["accuracy"]
            for case in CASES
        }
        assert sum(accuracy.values()) / len(accuracy) > sum(
            NAMES_BEFORE.values()
        ) / len(NAMES_BEFORE)

    @pytest.mark.parametrize("case_id", IDS)
    def test_every_right_pair_is_made_or_shown_to_the_model(self, case_id):
        case, world = _case(case_id)
        for name, pair in match_tools(case["tools"], world).pairs.items():
            expected = acceptable(case["truth"].get(name))
            if pair.decided:
                assert pair.agent in expected or (
                    not expected and pair.agent is None
                ), (
                    name,
                    pair,
                )
            elif expected:
                assert set(expected) & set(pair.candidates), (name, pair)

    @pytest.mark.parametrize(
        "case_id",
        [
            "retail-complete-camel",
            "appointments-complete-renamed",
            "appointments-partial-types",
            "banking-units-formats",
        ],
    )
    def test_a_clear_agent_needs_no_model(self, case_id):
        case, world = _case(case_id)
        assert match_tools(case["tools"], world).undecided == []

    @pytest.mark.parametrize(
        "case_id, decoys",
        [
            (
                "retail-decoys-params",
                [
                    "cancel_subscription",
                    "get_product_reviews",
                    "refund_payment",
                    "update_order",
                ],
            ),
            (
                "banking-decoys",
                ["lock_account", "close_card", "withdraw_cash", "transfer_funds"],
            ),
            (
                "appointments-decoys-params",
                ["verify_insurance", "send_reminder", "find_doctor"],
            ),
            (
                "hospitality-decoys",
                ["cancel_room_service", "hotel_weather", "book_spa"],
            ),
            ("property-renamed-decoys", ["cancel_lease", "pay_rent", "get_unit_price"]),
        ],
    )
    def test_a_decoy_is_never_taken_by_the_rules(self, case_id, decoys):
        case, world = _case(case_id)
        assert not set(decoys) & set(
            rules_pairing(match_tools(case["tools"], world)).values()
        )

    def test_a_list_and_a_single_read_are_told_apart_by_their_plural(self):
        case, world = _case("banking-complete-renamed")
        pairs = match_tools(case["tools"], world).pairs
        assert pairs["list_transactions"].agent == "getTransactions"
        assert pairs["get_transaction"].agent == "getTransaction"

    def test_casing_kebab_case_and_plurals_read_as_the_same_name(self):
        case, world = _case("retail-casing-plurals")
        pairs = match_tools(case["tools"], world).pairs
        assert pairs["get_order"].agent == "GET-ORDER"
        assert pairs["get_order"].reason.startswith(
            "the same name, written differently"
        )
        assert pairs["search_orders"].agent == "SEARCH_ORDERS"

    def test_argument_differences_are_said_but_do_not_stop_a_pair(self):
        case, world = _case("retail-decoys-params")
        pair = match_tools(case["tools"], world).pairs["create_return"]
        assert pair.agent == "create_return"
        assert "its tool has no customer" in pair.reason

        case, world = _case("banking-units-formats")
        pair = match_tools(case["tools"], world).pairs["get_transaction"]
        assert pair.agent == "get_transaction"
        assert "other types for transaction" in pair.reason

    def test_a_coarse_tool_is_offered_for_each_job_it_says(self):
        case, world = _case("banking-coarse-partial")
        pairs = match_tools(case["tools"], world).pairs
        assert pairs["lock_card"].agent == "report_lost_card"
        assert "report_lost_card" in pairs["create_dispute"].candidates
        assert pairs["create_dispute"].fallback == "report_lost_card"
        # Its description names no replacement: the rules never take it there.
        assert pairs["request_replacement_card"].fallback is None

    def test_an_agent_with_nothing_in_common_is_left_to_the_model(self):
        # The rules pair nothing, so they can't say nothing matches: every world tool goes to
        # the model with every agent tool, and without it nothing is paired.
        case, world = _case("appointments-nothing-matches")
        matching = match_tools(case["tools"], world)
        assert not any(rules_pairing(matching).values())
        names = {tool["name"] for tool in case["tools"]}
        for pair in matching.pairs.values():
            assert not pair.decided and set(pair.candidates) == names, pair

    def test_tools_named_in_another_language_reach_the_model(self):
        tools = [
            T("obtener_pedido", "Obtiene los datos de un pedido.", ["pedido_id"]),
            T(
                "anular_pedido",
                "Anula un pedido que aún no se ha enviado.",
                ["pedido_id", "motivo"],
            ),
            T("get_product", "Product details by SKU.", ["sku"]),
        ]
        matching = match_tools(tools, WORLDS["retail"])
        assert matching.pairs["get_product"].agent == "get_product"
        for world in ("get_order", "cancel_order"):
            pair = matching.pairs[world]
            assert not pair.decided
            assert {"obtener_pedido", "anular_pedido"} <= set(pair.candidates)

    def test_a_pair_missing_the_world_tools_id_is_checked_not_taken(self):
        # A profile address is not an order's shipping address: it scores well on its words,
        # but takes no order, so the model decides and the rules alone leave it unpaired.
        tools = [
            T(
                "update_customer_address",
                "Change the address on the customer's profile, not on any order.",
                ["customer_id", "new_address"],
            ),
            T("get_order", "Read an order.", ["order_id"]),
        ]
        matching = match_tools(tools, WORLDS["retail"])
        pair = matching.pairs["update_shipping_address"]
        assert not pair.decided
        assert "update_customer_address" in pair.candidates
        assert rules_pairing(matching)["update_shipping_address"] is None


class TestWithTheModel:
    @pytest.mark.parametrize("case_id", IDS)
    def test_the_rules_and_the_model_pair_as_labelled(
        self, case_id, cache, monkeypatch
    ):
        case, world = _case(case_id)
        asked = []
        _labelled_model(monkeypatch, case["truth"], asked)

        pairing = harness_fit.model_pairing(
            {"tools": case["tools"], "digest": case_id}, world, "world"
        )

        found = score(pairing, case["truth"], world)
        assert found["accuracy"] == 1.0, found["wrong"]
        # One call at most, about the undecided tools only.
        undecided = match_tools(case["tools"], world).undecided
        assert len(asked) == (1 if undecided else 0)
        if asked:
            assert {t["name"] for t in asked[0]["world_tools"]} == {
                p.world for p in undecided
            }

    def test_a_pair_the_model_names_outside_the_candidates_is_dropped(
        self, cache, monkeypatch
    ):
        case, world = _case("retail-decoys-params")
        monkeypatch.setattr(
            harness_fit,
            "_ask_model",
            lambda task, material, **options: {
                "pairs": [
                    # `get_order` is already paired by its name: never a candidate.
                    {"world": "get_product", "agent": "get_order"},
                    {"world": "not_a_world_tool", "agent": "get_order"},
                ]
            },
        )
        matching = match_tools(case["tools"], world)
        assert "get_order" not in matching.pairs["get_product"].candidates

        pairing = harness_fit.model_pairing(
            {"tools": case["tools"], "digest": "d"}, world, "world"
        )

        assert pairing["get_product"] is None

    def test_without_the_model_the_rules_answer_and_it_is_not_asked_again_at_once(
        self, cache, monkeypatch
    ):
        case, world = _case("banking-coarse-partial")
        calls = []

        def down(task, material, **options):
            calls.append(1)
            raise harness_fit.httpx.ReadTimeout("slow")

        monkeypatch.setattr(harness_fit, "_ask_model", down)
        agent = {"tools": case["tools"], "digest": "d"}

        first = harness_fit.model_pairing(agent, world, "world")
        second = harness_fit.model_pairing(agent, world, "world")

        assert first == second
        assert first["lock_card"] == "report_lost_card"
        assert (
            first["verify_identity"] is None
            or first["verify_identity"] == "authenticate"
        )
        assert len(calls) == 1

    def test_only_real_pairs_count_as_mapped(self, cache, monkeypatch):
        case, world = _case("appointments-nothing-matches")
        monkeypatch.setattr(
            harness_fit, "_ask_model", lambda task, material, **options: {"pairs": []}
        )
        progress = harness_fit.FitProgress(f"progress:{uuid.uuid4()}")
        monkeypatch.setattr(harness_fit, "cache", cache)

        harness_fit.model_pairing(
            {"tools": case["tools"], "digest": "d"}, world, "w", progress=progress
        )

        steps = {step["key"]: step for step in progress.state()["steps"]}
        assert steps["map"]["detail"] == f"0 of {len(world)} tools mapped"

    def test_the_model_is_asked_to_think_little(self, cache, monkeypatch):
        case, world = _case("retail-renamed-partial")
        seen = {}

        def ask(task, material, **options):
            seen.update(options)
            return {"pairs": []}

        monkeypatch.setattr(harness_fit, "_ask_model", ask)
        harness_fit.model_pairing({"tools": case["tools"], "digest": "d"}, world, "w")

        assert seen == {"effort": "low"}
