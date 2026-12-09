"""Isolated pricing/conversion regression proof, not application integration.

Compile production functions unchanged; stub persistence, normalization and the
catalog rate reader. Real alias resolution and token-price selection execute.
"""
import ast
import math
import re
from datetime import datetime
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


ROOT = Path(__file__).resolve().parents[3]
PROVIDER_KEYS = (
    "gen_ai.provider.name", "llm.system", "gen_ai.system", "llm.vendor", "llm.provider",
)
PATHS = ("calculate", "single", "bulk")
CONVERTERS = ("single", "bulk")


@pytest.fixture
def pricing():
    path = ROOT / "futureagi/tracer/utils/otel.py"
    tree = ast.parse(path.read_text())
    names = {
        "calculate_cost", "calculate_cost_from_tokens", "_catalog_pricing_model",
        "_is_openrouter", "convert_otel_span_to_observation_span", "_convert_single_span",
        "SpanAttributes", "_usage_cost_number", "_cost_is_absent", "_go_hex_float", "_conventional_cost",
    }
    body = [node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
    semconv = runpy.run_path(str(ROOT / "futureagi/tracer/utils/semantic_conventions.py"))
    catalog = {
        "test-model": {"input_cost_per_token": 0.000001, "output_cost_per_token": 0.000002},
        "openrouter/test-model": {"input_cost_per_token": 0.00001, "output_cost_per_token": 0.00002},
    }

    def cost_per_token(model, prompt_tokens, completion_tokens):
        rate = catalog[model]
        return (prompt_tokens * rate["input_cost_per_token"],
                completion_tokens * rate["output_cost_per_token"])

    decoder = SimpleNamespace(parse_json_string=lambda value: value,
                              parse_nested_json=lambda value: value)
    project = SimpleNamespace(id="project")
    namespace = dict(
        math=math, re=re,
        model_cost=catalog, cost_per_token=Mock(side_effect=cost_per_token),
        get_attribute=semconv["get_attribute"], AttributeRegistry=semconv["AttributeRegistry"],
        detect_semconv=semconv["detect_semconv"],
        normalize_span=lambda span: None, requires_immutable_admission=lambda attrs: False,
        store_details=lambda span: None, process_attributes=lambda attrs, **kwargs: attrs,
        get_or_create_project=lambda *args: project,
        get_or_create_project_version=lambda **kwargs: None,
        AttributeDecoder=lambda: decoder, DECODER=decoder,
        get_observation_type=lambda kind: kind,
        timezone=SimpleNamespace(make_aware=lambda value: value), datetime=datetime,
        StatusType=SimpleNamespace(NOT_STARTED=SimpleNamespace(value="not_started")),
        ResourceLimitError=type("ResourceLimitError", (Exception,), {}),
        DatabaseError=type("DatabaseError", (Exception,), {}),
        InterfaceError=type("InterfaceError", (Exception,), {}),
    )
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)

    def price(route, attributes, resource=None):
        attrs = {"gen_ai.request.model": "test-model", "gen_ai.usage.input_tokens": 1_000_000,
                 "gen_ai.usage.output_tokens": 500_000, **attributes}
        if route == "calculate":
            return namespace["calculate_cost"](attrs, 1_000_000, 500_000, "test-model"), None
        span = {"attributes": attrs, "resource": {"attributes": resource or {}},
                "trace_id": "trace", "span_id": "span", "project_name": "project"}
        if route == "single":
            result = namespace["convert_otel_span_to_observation_span"](span)
        else:
            result = namespace["_convert_single_span"](
                span, {("project", None, None): project}, {}, None)
        observation = result["observation_span"]
        return observation["cost"], observation["provider"]

    return namespace, price


@pytest.mark.parametrize("route", PATHS)
@pytest.mark.parametrize("alias", PROVIDER_KEYS)
@pytest.mark.parametrize("provider", ["openrouter", "OpEnRoUtEr"])
def test_each_go_alias_selects_router_catalog_price(pricing, route, alias, provider):
    ns, price = pricing
    cost, _ = price(route, {alias: provider})
    assert cost == pytest.approx(20)
    assert ns["cost_per_token"].call_args.kwargs["model"] == "openrouter/test-model"


@pytest.mark.parametrize("route", PATHS)
@pytest.mark.parametrize("alias", PROVIDER_KEYS[1:])
def test_conflicting_alias_does_not_hide_route_or_change_display(pricing, route, alias):
    ns, price = pricing
    cost, display = price(route, {"gen_ai.provider.name": "native", alias: "OpenRouter"})
    assert cost == pytest.approx(20)
    if route != "calculate":
        assert display == "native"


@pytest.mark.parametrize("route", PATHS)
@pytest.mark.parametrize("value", [None, 42, True, ["openrouter"], {"name": "openrouter"}, b"openrouter"])
def test_nonstring_aliases_are_ignored_without_hiding_other_aliases(pricing, route, value):
    _, price = pricing
    attrs = {key: value for key in PROVIDER_KEYS}
    assert price(route, attrs)[0] == pytest.approx(2)
    attrs["llm.provider"] = "OPENROUTER"
    assert price(route, attrs)[0] == pytest.approx(20)


@pytest.mark.parametrize("route", CONVERTERS)
@pytest.mark.parametrize("service", ["openrouter", "OpenRouter", "OPENROUTER"])
def test_resource_service_routes_actual_price(pricing, route, service):
    _, price = pricing
    cost, display = price(route, {"gen_ai.provider.name": "native"}, {"service.name": service})
    assert cost == pytest.approx(20)
    assert display == "native"


@pytest.mark.parametrize("route", PATHS)
@pytest.mark.parametrize("key", [
    "trace.metadata.openrouter.id", "span.metadata.openrouter.id",
    "trace.metadata.openrouter_generation.id", "span.metadata.openrouter_cost_allocation.cost",
])
def test_local_go_prefix_routes_actual_price(pricing, route, key):
    _, price = pricing
    assert price(route, {key: None})[0] == pytest.approx(20)


@pytest.mark.parametrize("route", CONVERTERS)
@pytest.mark.parametrize("service", [None, 42, ["openrouter"], {"name": "openrouter"}, "native", " openrouter"])
def test_nonrouter_resource_does_not_change_price(pricing, route, service):
    _, price = pricing
    assert price(route, {"unrelated.openrouter.id": "x"}, {"service.name": service})[0] == pytest.approx(2)


@pytest.mark.parametrize("route", PATHS)
@pytest.mark.parametrize("explicit,want", [
    ({"gen_ai.cost.total": 0}, 0),
    ({"gen_ai.cost.total": "7.5", "gen_ai.cost.input": 100}, 7.5),
    ({"llm.cost.total": "4.5"}, 4.5),
    ({"gen_ai.cost.input": 0, "gen_ai.cost.output": 0}, 0),
    ({"gen_ai.cost.input": "2", "gen_ai.cost.output": "3"}, 5),
    ({"llm.cost.prompt": "2", "llm.cost.completion": "3"}, 5),
    ({"gen_ai.usage.total_cost": 0}, 0),
    ({"gen_ai.usage.total_cost": 7, "gen_ai.usage.input_cost": 2}, 7),
    ({"gen_ai.usage.input_cost": "2", "gen_ai.usage.output_cost": 3}, 5),
    ({"llm.cost.prompt": 0, "gen_ai.usage.total_cost": 7}, 0),
])
def test_explicit_cost_still_wins_over_router_pricing(pricing, route, explicit, want):
    ns, price = pricing
    attrs = {"gen_ai.provider.name": "native", "llm.provider": "OpenRouter",
             "span.metadata.openrouter.id": "id", **explicit}
    assert price(route, attrs, {"service.name": "OpenRouter"})[0] == want
    ns["cost_per_token"].assert_not_called()


@pytest.mark.parametrize("route", PATHS)
@pytest.mark.parametrize("explicit,want,estimated", [
    ({"gen_ai.usage.total_cost": "unavailable", "gen_ai.usage.input_cost": "2.5"}, 2.5, False),
    ({"gen_ai.usage.total_cost": True, "gen_ai.usage.output_cost": 0}, 0, False),
    ({"gen_ai.usage.input_cost": "invalid", "gen_ai.usage.output_cost": "3"}, 3, False),
    ({"gen_ai.usage.input_cost": 4, "gen_ai.usage.output_cost": True}, 4, False),
    ({"gen_ai.usage.total_cost": False, "gen_ai.usage.input_cost": [],
      "gen_ai.usage.output_cost": "n/a"}, 20, True),
    # Like the collector's firstNumber, an unparseable conventional alias does
    # not hide the Broadcast fallback.
    ({"gen_ai.cost.total": "invalid", "gen_ai.usage.total_cost": 5}, 5, False),
    ({"llm.cost.total": True, "gen_ai.usage.total_cost": 5}, 5, False),
    ({"gen_ai.cost.total": "n/a", "gen_ai.usage.total_cost": 0.7}, 0.7, False),
    ({"gen_ai.cost.total": "NaN", "llm.cost.prompt": [],
      "gen_ai.usage.input_cost": "2", "gen_ai.usage.output_cost": 1}, 3, False),
    # Without a usable fallback, the conventional coercion is unchanged.
    ({"gen_ai.cost.total": "invalid"}, 0, False),
    ({"llm.cost.total": True, "gen_ai.usage.total_cost": "n/a"}, 1, False),
    # Like the collector's userCost, a conventional cost that parses to a
    # non-finite value, or a typed number outside the collector's numeric map,
    # is absent: never billed, and never hiding a parseable alias or tokens.
    ({"gen_ai.cost.total": "NaN"}, 20, True),
    ({"gen_ai.cost.input": "Infinity", "gen_ai.cost.output": 1}, 1, False),
    ({"gen_ai.cost.total": 2**53 + 1}, 20, True),
    ({"gen_ai.cost.total": float("nan")}, 20, True),
    ({"llm.cost.total": float("inf"), "gen_ai.cost.input": 2}, 2, False),
    ({"gen_ai.usage.total_cost": "NaN"}, 20, True),
    ({"gen_ai.usage.total_cost": "Infinity", "gen_ai.usage.input_cost": "0.5"}, 0.5, False),
    # Aliases are walked like firstNumber: the first alias that parses wins.
    ({"gen_ai.cost.total": "n/a", "llm.cost.total": 3}, 3, False),
    ({"gen_ai.cost.input": "NaN", "llm.cost.prompt": "2", "gen_ai.cost.output": 1}, 3, False),
    # A hex float that overflows is a ParseFloat range error, like 1e500.
    ({"gen_ai.cost.total": "0x1p5000"}, 20, True),
    ({"gen_ai.cost.input": "0x1p2000", "gen_ai.cost.output": "1"}, 1, False),
])
def test_malformed_usage_cost_falls_through(pricing, route, explicit, want, estimated):
    ns, price = pricing
    assert price(route, {"llm.provider": "OpenRouter", **explicit})[0] == want
    assert ns["cost_per_token"].called == estimated


@pytest.mark.parametrize("raw,want,estimated", [
    ("  3.5e+1\t", 35, False),
    ("0x1_0p-1", 8, False),
    ("1e500", 2, True),  # ParseFloat returns a range error, not a usable infinity.
    ("１２", 2, True),   # ParseFloat accepts ASCII digits only.
    (b"123", 2, True),  # OTLP bytes aren't string attributes.
    (2**53 + 1, 2, True),  # Out-of-range integers and nonfinite doubles go to overflow.
    (float("inf"), 2, True),
    # ParseFloat accepts these, but a non-finite cost must not bill.
    ("+Inf", 2, True),
    ("Infinity", 2, True),
    ("-infinity", 2, True),
    ("NaN", 2, True),
    ("nan", 2, True),
    (float("nan"), 2, True),
])
def test_usage_cost_matches_collector_numeric_parsing(pricing, raw, want, estimated):
    ns, price = pricing
    assert price("calculate", {"gen_ai.usage.total_cost": raw})[0] == want
    assert ns["cost_per_token"].called == estimated


@pytest.mark.parametrize("route", CONVERTERS)
@pytest.mark.parametrize("attributes,resource", [
    ({"gen_ai.provider.name": "native", "llm.provider": "OpenRouter"}, {}),
    ({}, {"service.name": "OpenRouter"}),
    ({"trace.metadata.openrouter.id": "id"}, {}),
])
def test_converter_defensive_fallback_uses_same_route(pricing, route, attributes, resource):
    ns, price = pricing
    # The normal calculate_cost path returns a number; exercise the retained
    # converter fallback independently so all three token-price callsites agree.
    ns["calculate_cost"] = Mock(return_value=None)
    assert price(route, attributes, resource)[0] == pytest.approx(20)
    assert ns["cost_per_token"].call_args.kwargs["model"] == "openrouter/test-model"
