"""Falcon tool routing over the generated MCP catalog plus native tools."""

import uuid
from types import SimpleNamespace

import pytest

from ai_tools.generated import GeneratedAPITool, register_generated_tools
from ai_tools.registry import ToolRegistry, registry
from ee.falcon_ai.agent import _extract_primary_entity_id
from ee.falcon_ai.modes import (
    ALL_CATEGORIES,
    COMMON_TOOLS,
    CORE_TOOLS,
    MODES,
    PAGE_TO_MODE,
    chosen_focus,
    detect_mode,
    drop_unentitled_tools,
    filter_tools_for_message,
    load_tools_for_mode,
)
from tfc.ee_gating import FeatureUnavailable
from tfc.ee_loader import has_ee

pytestmark = pytest.mark.django_db


def _names(tools):
    return {t.name for t in tools}


def test_core_and_common_tools_all_resolve():
    missing = [name for name in CORE_TOOLS + COMMON_TOOLS if registry.get(name) is None]
    assert missing == []


# Categories a specific mode offers that general/auto mode deliberately does
# not: "web" is opt-in per mode (only its search_knowledge_base is in every
# chat, through COMMON_TOOLS), and "visualization" is Imagine-only (its
# render_widget is kept out of general chat).
MODE_ONLY_CATEGORIES = {"web", "visualization"}


def test_every_mode_category_has_registered_tools():
    for category in ALL_CATEGORIES:
        if category == "usage" and not has_ee("ee.cloud"):
            assert not registry.list_by_category(category)
        else:
            assert registry.list_by_category(category), category
    for mode, config in MODES.items():
        for category in config["categories"]:
            assert category in ALL_CATEGORIES or category in MODE_ONLY_CATEGORIES, (
                mode,
                category,
            )


def test_general_mode_mixes_catalog_and_native_tools():
    tools = load_tools_for_mode("general")
    names = _names(tools)

    # Catalog tools arrive through the generated wrapper
    assert {
        "list_datasets",
        "search_traces",
        "list_dashboards",
        "list_gateways",
    } <= names
    assert isinstance(registry.get("list_datasets"), GeneratedAPITool)
    # Natives with no API equivalent stay
    assert {"search", "read_schema", "search_docs"} <= names
    # ...but not render_widget: it is Imagine-only, so "visualization" is not in
    # ALL_CATEGORIES and general chat must not offer it.
    assert "render_widget" not in names
    assert registry.get("render_widget") is not None
    assert {"list_users", "list_api_keys", "create_workspace"} <= names
    assert "create_api_key" not in names
    assert {"explore_trace_legacy", "read_trace_span", "analyze_error_cluster"} <= names
    # Nothing left from the retired proxy tools
    assert not {"add_columns", "get_cost_breakdown", "list_alert_monitors"} & names


def test_general_mode_keeps_every_tool_and_those_of_the_skill():
    skill = SimpleNamespace(tool_names=["web_search"])
    names = _names(load_tools_for_mode("general", active_skill=skill))

    for category in ALL_CATEGORIES:
        assert _names(registry.list_by_category(category)) <= names, category
    assert "web_search" in names


@pytest.mark.parametrize("mode", ["general", "tracing", "evaluations"])
def test_eval_tasks_alert_rules_and_error_issues_can_be_changed(mode):
    assert {
        "create_eval_task",
        "pause_eval_task",
        "create_alert_rule",
        "update_error_cluster",
    } <= _names(load_tools_for_mode(mode))


def test_imagine_mode_is_where_render_widget_is_offered():
    """The other half of keeping render_widget out of general chat: Imagine is
    the one mode that still offers it."""
    assert detect_mode("imagine", "build me a widget") == "imagine"
    assert "render_widget" in _names(load_tools_for_mode("imagine"))


@pytest.mark.parametrize(
    ("mode", "focus", "chosen"),
    [
        ("imagine", "datasets", "datasets"),
        ("imagine", "agents", "agents"),
        # Nothing picked, nothing to add, or not a context at all.
        ("imagine", None, None),
        ("imagine", "auto", None),
        ("imagine", "general", None),
        ("imagine", "imagine", None),
        ("imagine", ["datasets"], None),
        # Elsewhere the page itself carries the pick.
        ("tracing", "datasets", None),
    ],
)
def test_only_an_imagine_chat_takes_a_second_context(mode, focus, chosen):
    assert chosen_focus(mode, {"page": mode, "focus": focus}) == chosen


def test_focus_only_adds_tools():
    plain = _names(load_tools_for_mode("imagine"))
    focused = _names(load_tools_for_mode("imagine", focus="datasets"))
    assert chosen_focus("imagine", None) is None
    assert plain < focused
    assert {"add_dataset_rows", "get_eval_template"} <= focused - plain


def test_tracing_mode_includes_error_feed_and_dashboards():
    names = _names(load_tools_for_mode("tracing"))
    assert {"get_trace", "list_error_clusters", "query_dashboard_metrics"} <= names
    assert "create_environment_build" not in names


def test_gateway_pages_route_to_gateway_mode():
    assert detect_mode("gateway", "show me the request logs") == "gateway"
    assert {"list_gateways", "get_gateway_analytics"} <= _names(
        load_tools_for_mode("gateway")
    )


def test_annotation_pages_route_to_datasets_mode():
    for page in ("annotations", "annotation_queues", "annotation_labels"):
        assert PAGE_TO_MODE[page] == "datasets"
    assert "submit_annotation" in _names(load_tools_for_mode("datasets"))


def test_skill_tool_names_are_loaded():
    class Skill:
        tool_names = ["evaluate_with_agent", "get_dashboard"]

    names = _names(load_tools_for_mode("prompts", active_skill=Skill()))
    assert {"evaluate_with_agent", "get_dashboard"} <= names


def test_skill_render_widget_is_offered_only_in_imagine_mode():
    class Skill:
        tool_names = ["render_widget", "get_dashboard"]

    general = _names(load_tools_for_mode("general", active_skill=Skill()))
    imagine = _names(load_tools_for_mode("imagine", active_skill=Skill()))

    assert "render_widget" not in general
    assert "get_dashboard" in general
    assert "render_widget" in imagine


def test_simulation_can_actually_be_executed():
    """The environment flow is reachable end to end in the modes that serve it.

    `agents` holds list_agents and list_test_executions; `simulation` holds the
    version, environment and run tools. With either group missing, Falcon could
    build an environment and then have no tool to run it or read the run back.
    """
    for mode in ("general", "agents"):
        names = _names(load_tools_for_mode(mode))
        assert {
            "change_agent_version",
            "get_build_preflight",
            "preflight_environment_build",
            "create_environment_build",
            "list_harness_scenarios",
            "get_environment_run_plan",
            "run_environment",
        } <= names, mode
        # reading a run back matters as much as starting one
        assert {"list_run_calls", "get_run_analytics", "list_test_executions"} <= (
            names
        ), mode
        assert not {"run_simulation", "create_scenario"} & names, mode


def test_added_catalog_tools_are_reachable_in_general_mode():
    """Tools added to close incomplete flows — annotate, correct, clean up, filter."""
    names = _names(load_tools_for_mode("general"))
    assert {
        # annotating was impossible: no tool returned label settings, and
        # submit alone never completed an item
        "get_annotation_item_detail",
        "complete_annotation_item",
        # datasets were a one-way ratchet: no cell edit, no delete
        "update_dataset_cell",
        "delete_datasets",
        # trace filters need valid column ids from somewhere
        "list_trace_properties",
        # alerts had no coverage at all
        "list_fired_alerts",
        # dashboards could be created but never removed
        "delete_dashboard",
    } <= names


CATALOG_ASKS = [
    ("List the Epochs for this environment", "list_epochs"),
    ("List the published skills in this workspace", "list_skills"),
]


def test_general_mode_offers_epoch_and_skills_tools():
    """General chat is auto mode: an Epoch or skills ask needs no connector, so
    both catalog groups reach ranking and each ask ranks its tool in."""
    tools = load_tools_for_mode("general")
    assert {
        "list_epochs",
        "launch_epoch",
        "list_evidence_imports",
        "get_debug_failures",
        "list_skills",
        "get_skill",
    } <= _names(tools)
    for ask, name in CATALOG_ASKS:
        assert detect_mode("", ask) == "general", ask
        assert name in _names(filter_tools_for_message(tools, ask)), ask


@pytest.mark.parametrize("entitled", [True, False])
def test_epoch_tools_follow_the_plan_entitlement(monkeypatch, entitled):
    checked = []

    def check(feature, *, org_id=None, **_):
        checked.append((feature, org_id))
        if not entitled:
            raise FeatureUnavailable(feature)

    monkeypatch.setattr("ee.falcon_ai.modes.check_ee_feature", check)
    organization = SimpleNamespace(id=uuid.uuid4())
    names = _names(drop_unentitled_tools(load_tools_for_mode("general"), organization))

    assert ("list_epochs" in names) is entitled
    assert ("launch_epoch" in names) is entitled
    # Debug failures, evidence imports and skills need no plan feature.
    assert {
        "get_debug_failures",
        "list_evidence_imports",
        "list_skills",
        "list_datasets",
    } <= names
    # One check per relevant feature per load, for the caller's organization.
    org_id = str(organization.id)
    assert set(checked) == {
        ("error_feed", org_id),
        ("fix_my_agent", org_id),
        ("optimization", org_id),
    }
    assert len(checked) == len(set(checked))


@pytest.mark.parametrize("cloud", [False, True])
def test_optimization_tools_without_entitlement(
    monkeypatch: pytest.MonkeyPatch, cloud: bool
) -> None:
    def deny(feature: str, **_: object) -> None:
        raise FeatureUnavailable(feature)

    monkeypatch.setattr("ee.falcon_ai.modes.check_ee_feature", deny)
    monkeypatch.setattr(
        "tfc.capabilities.optimization.uses_cloud_optimization_plan", lambda: cloud
    )
    tools = load_tools_for_mode("prompts")
    existing = {
        "list_optimization_runs",
        "get_optimization_run",
        "stop_optimization_run",
    }
    optimization = existing | {"create_optimization_run"}
    organization = SimpleNamespace(id=uuid.uuid4())
    names = _names(drop_unentitled_tools(tools, organization))

    assert names & optimization == (set() if cloud else existing)
    assert not (_names(drop_unentitled_tools(tools, None)) & optimization)


def test_entitled_tools_are_hidden_without_an_organization(monkeypatch):
    monkeypatch.setattr("ee.falcon_ai.modes.check_ee_feature", lambda *_, **__: None)
    names = _names(drop_unentitled_tools(load_tools_for_mode("general"), None))

    assert "list_epochs" not in names
    assert {"list_evidence_imports", "list_skills"} <= names


def test_builtin_skills_only_reference_registered_tools():
    from ee.falcon_ai.builtin_skills_loader import load_builtin_skills

    unknown = {
        skill["slug"]: [n for n in skill["tool_names"] if registry.get(n) is None]
        for skill in load_builtin_skills()
    }
    assert {slug: names for slug, names in unknown.items() if names} == {}


def test_message_filter_keeps_catalog_discovery_tools():
    tools = load_tools_for_mode("general")
    filtered = filter_tools_for_message(tools, "how much did we spend this week?")
    names = _names(filtered)
    assert len(filtered) <= 40
    assert {"list_dashboard_metrics", "list_dashboards", "list_datasets"} <= names


def test_primary_entity_id_prefers_top_level_json_id():
    nested = '{"workspace": {"id": "11111111-1111-1111-1111-111111111111"}, "id": "22222222-2222-2222-2222-222222222222"}'
    assert _extract_primary_entity_id(nested) == "22222222-2222-2222-2222-222222222222"
    assert (
        _extract_primary_entity_id("Created `33333333-3333-3333-3333-333333333333`")
        == "33333333-3333-3333-3333-333333333333"
    )
    assert _extract_primary_entity_id('{"id": 12, "name": "x"}') is None


@pytest.mark.parametrize("cloud_available", [False, True])
def test_usage_tools_follow_cloud_availability(monkeypatch, cloud_available):
    original_has_ee = has_ee
    monkeypatch.setattr(
        "tfc.ee_loader.has_ee",
        lambda module: (
            cloud_available if module == "ee.cloud" else original_has_ee(module)
        ),
    )
    target = ToolRegistry()
    for tool in registry.list_all():
        if not isinstance(tool, GeneratedAPITool):
            target.register(tool)
    register_generated_tools(target=target)
    register_generated_tools(target=target)
    monkeypatch.setattr("ee.falcon_ai.modes.tool_registry", target)
    for mode in ("general", "gateway"):
        names = _names(load_tools_for_mode(mode))
        assert ("get_usage_overview" in names) is cloud_available
        assert "list_dashboard_metrics" in names
    from ee.falcon_ai.builtin_skills_loader import load_builtin_skills

    skill = next(s for s in load_builtin_skills() if s["slug"] == "analyze-costs")
    assert all(target.get(name) for name in skill["tool_names"])
    assert "get_usage_overview" not in skill["instructions"]


def test_datasets_mode_offers_eval_template_tools():
    names = _names(load_tools_for_mode("datasets"))
    assert {"create_eval_template", "get_eval_template"} <= names


def test_evaluations_mode_can_find_what_it_can_change():
    names = _names(load_tools_for_mode("evaluations"))
    assert {
        "list_eval_tasks",
        "get_eval_task",
        "list_eval_task_errors",
        "list_eval_configs",
        "list_alert_rules",
    } <= names


def test_message_filter_keeps_its_limit_after_many_recent_tools():
    tools = load_tools_for_mode("general")
    recent = [tool.name for tool in tools][:45]
    filtered = filter_tools_for_message(tools, "run the evaluation again", recent)
    assert set(recent) <= _names(filtered)
    # Only the recent tools and the fixed core, none by relevance.
    assert len(filtered) < 70


@pytest.mark.parametrize("mode", sorted(MODES))
def test_every_chat_can_search_a_knowledge_base(mode):
    """Also when the message does not say "knowledge base". Web search stays
    with the modes that ask for it."""
    tools = load_tools_for_mode(mode)
    picked = _names(filter_tools_for_message(tools, "How long is the warranty?"))

    assert "search_knowledge_base" in picked
    assert ("web_search" in _names(tools)) == ("web" in MODES[mode]["categories"])
