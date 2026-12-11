"""Readiness reads the contract a version's run actually uses, not the authored one alone."""

from types import SimpleNamespace

import pytest

from simulate.models import HarnessEnvironmentVersion
from simulate.selectors.environment_documents import RUN_CONTRACT_VERSION
from simulate.services.harness_readiness.evidence import (
    Evidence,
    _build_certification,
    contract_of,
)
from simulate.services.harness_readiness.release import release_checks_for
from simulate.services.harness_readiness.rules import _agent_gap, rows
from simulate.services.harness_readiness.selection import (
    NO_DOOR_ROW,
    _door_reach,
    _needs_a_missing_door,
    _voice,
    selection_report,
)
from simulate.services.harness_scenario_needs import CaseNeeds, door_needs
from simulate.services.harness_tool_reach import door_reach
from simulate.services.harness_versioning import archives
from simulate.tests.test_harness_readiness import (
    PASSED,
    _certify,
    _environment,
    _pairing,
    _with_a2,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("readiness_on")]


def _version_pairing(authored: dict, run_contract: dict) -> SimpleNamespace:
    return SimpleNamespace(
        environment=SimpleNamespace(organization_id=1),
        environment_version=SimpleNamespace(
            documents={
                "contract": authored,
                "run_contract": run_contract,
                "run_contract_version": RUN_CONTRACT_VERSION,
            }
        ),
        suite_version=SimpleNamespace(documents={}),
        agent_version=None,
        runtime=None,
    )


def _evidence_for(tools: list[str]) -> Evidence:
    return Evidence(
        source="pair_certificate",
        checks={**PASSED, "tool_contract": f"{len(tools)}/{len(tools)}"},
        tools=[
            {"tool": name, "availability": "certified", "reason": ""} for name in tools
        ],
        actions=[],
        checked_at="2026-12-09T00:00:00Z",
        routed=[{"tool": name, "routed": True} for name in tools],
    )


def _returns_contracts() -> tuple[dict, dict, list[str]]:
    tools = ["get_order", "issue_refund", "list_refunds", "update_order_status"]
    routes = {
        "get_order": ("orders/get", "read"),
        "issue_refund": ("refunds/issue", "write"),
        "list_refunds": ("refunds/list", "read"),
        "update_order_status": ("orders/update_status", "write"),
    }
    authored = {
        "agent": "returns_multi_agent",
        "modality": "chat",
        "runtime": {"language": "python"},
        "tools": [{"name": name} for name in tools],
        "tool_entrypoints": [{"tool": name, "mode": "unreachable"} for name in tools],
    }
    run_contract = {
        **authored,
        "tool_entrypoints": [
            {
                "tool": name,
                "mode": "service",
                "service": "tools-api",
                "endpoint": routes[name][0],
                "method": "POST",
                "effect": routes[name][1],
            }
            for name in tools
        ],
    }
    return authored, run_contract, tools


def test_run_contract_service_clears_structural_finding_and_door_reach():
    authored = {
        "runtime": {"language": "python"},
        "tools": [{"name": "issue_refund"}],
        "tool_entrypoints": [{"tool": "issue_refund", "mode": "unreachable"}],
    }
    run_contract = {
        "runtime": {"language": "python"},
        "tools": [{"name": "issue_refund"}],
        "tool_entrypoints": [
            {
                "tool": "issue_refund",
                "mode": "service",
                "service": "tools-api",
                "endpoint": "refunds/issue",
            }
        ],
    }
    pairing = _version_pairing(authored, run_contract)
    by_id = {
        row["id"]: row
        for row in rows(pairing, _evidence_for(["issue_refund"]), None, runs=[])
    }
    assert by_id["tool_routing"]["status"] == "supported"
    assert by_id["tool_routing"]["reason_code"] is None

    reach = _door_reach(pairing)
    assert reach == {"issue_refund": True, "refunds.issue": True}
    case = CaseNeeds(
        key="refund-1",
        number=1,
        name="refund-1",
        persona="",
        rows=frozenset({"start", "message"}),
        tools=frozenset({"issue_refund"}),
        unknown=False,
        recorded=True,
        grading_gap=None,
        door=door_needs(
            {
                "faults": [{"action": "refunds.issue", "mode": "unavailable"}],
                "actors": [{"id": "dana", "actions": [{"action": "approvals.put"}]}],
            }
        ),
    )
    assert _needs_a_missing_door(case, reach) is False


def test_returns_multi_agent_shape_clears_tool_routing_and_no_world_door(
    user, workspace, storage
):
    authored, run_contract, tools = _returns_contracts()
    scenario = {
        "key": "return-1",
        "number": 1,
        "name": "Return item",
        "persona": "Buyer",
        "solution": [{"tool": "get_order"}, {"tool": "issue_refund"}],
        "faults": [{"action": "refunds.issue", "mode": "unavailable"}],
        "actors": [{"id": "dana", "actions": [{"action": "approvals.put"}]}],
    }
    environment = _environment(user, workspace, storage, "rd-returns")
    version = environment.environment_version
    documents = dict(version.documents or {})
    documents["contract"] = authored
    documents["run_contract"] = run_contract
    documents["run_contract_version"] = RUN_CONTRACT_VERSION
    HarnessEnvironmentVersion.no_workspace_objects.filter(id=version.id).update(
        documents=documents
    )
    suite_docs = dict(environment.suite_version.documents or {})
    suite_docs["scenarios"] = [scenario]
    environment.suite_version.documents = suite_docs
    environment.suite_version.save(update_fields=["documents"])
    environment.refresh_from_db()

    _certify(
        environment,
        storage,
        checks={**PASSED, "tool_contract": "4/4", "action_behavior": "4/4"},
        tools=[
            {"tool": name, "availability": "certified", "reason": ""} for name in tools
        ],
        actions=[{"action": name, "status": "passed", "reason": ""} for name in tools],
        routed=tools,
    )
    report = selection_report(_pairing(environment), keys=None, trials=1)
    by_id = {row["id"]: row for row in report["rows"]}
    assert by_id["tool_routing"]["status"] == "supported"
    assert by_id["tool_routing"]["reason_code"] is None
    assert NO_DOOR_ROW not in report["selection"]["held_back"]["by"]


@pytest.mark.parametrize("mode", ["import", "construct"])
def test_promoted_in_process_mode_in_run_contract_clears_structural_and_door(mode):
    authored = {
        "runtime": {"language": "python"},
        "tools": [{"name": "lookup_order"}],
        "tool_entrypoints": [{"tool": "lookup_order", "mode": "unreachable"}],
    }
    run_contract = {
        "runtime": {"language": "python"},
        "tools": [{"name": "lookup_order"}],
        "tool_entrypoints": [
            {
                "tool": "lookup_order",
                "mode": mode,
                "module": "agent.tools",
                "callable": "lookup_order",
            }
        ],
    }
    pairing = _version_pairing(authored, run_contract)
    by_id = {
        row["id"]: row
        for row in rows(pairing, _evidence_for(["lookup_order"]), None, runs=[])
    }
    assert by_id["tool_routing"]["status"] == "supported"
    assert _door_reach(pairing) == {"lookup_order": True}


def test_latest_certification_in_stage_outputs_is_used():
    older = {
        "certificate": {
            "checks": {
                "static": "failed",
                "processes": "failed",
                "reset_equivalence": "failed",
            }
        },
        "action_certification": {"actions": [{"action": "old", "status": "failed"}]},
    }
    latest = {
        "certificate": {
            "checks": {
                "static": "passed",
                "processes": "passed",
                "reset_equivalence": "passed",
            }
        },
        "action_certification": {"actions": [{"action": "new", "status": "passed"}]},
    }
    documents = {
        "stage_outputs": [
            {"kind": "contract", "data": {}},
            {"kind": "certification", "data": older},
            {"kind": "certification", "data": latest},
        ],
        "release_checks": {
            "reference_passes": "passed",
            "wrong_answer_fails": "passed",
            "hidden_checks_kept": "passed",
        },
    }
    assert _build_certification(SimpleNamespace(documents=documents)) == latest
    checks = release_checks_for(documents)
    assert checks["status"] == "ready"
    assert checks["checks"]["starts"] == "passed"
    assert checks["checks"]["resets"] == "passed"


def test_shared_door_reach_handles_tool_and_route_keys():
    contract = {
        "runtime": {"language": "python"},
        "tool_entrypoints": [
            {
                "tool": "issue_refund",
                "mode": "service",
                "service": "tools-api",
                "endpoint": "/refunds/issue/",
            },
            {
                "tool": "lookup",
                "mode": "import",
                "module": "agent.tools",
                "callable": "lookup",
            },
            {"tool": "closure", "mode": "unreachable"},
        ],
    }
    assert door_reach(contract) == {
        "issue_refund": True,
        "lookup": True,
        "closure": False,
    }
    assert door_reach(contract, include_routes=True) == {
        "issue_refund": True,
        "refunds.issue": True,
        "lookup": True,
        "closure": False,
    }


def test_contract_of_reads_each_pairs_own_bundle_on_same_environment_version(
    user, workspace, storage
):
    environment, a2 = _with_a2(user, workspace, storage, "rd-two-bundles")
    pairing_a1 = _pairing(environment)
    pairing_a2 = _pairing(environment, agent=a2)

    contract_a1 = {
        "runtime": {"language": "python"},
        "tools": [{"name": "issue_refund"}],
        "tool_entrypoints": [
            {
                "tool": "issue_refund",
                "mode": "service",
                "endpoint": "refunds/issue",
                "method": "POST",
            }
        ],
    }
    contract_a2 = {
        "runtime": {"language": "python"},
        "tools": [{"name": "issue_refund"}],
        "tool_entrypoints": [{"tool": "issue_refund", "mode": "unreachable"}],
    }
    _certify(
        environment,
        storage,
        pairing=pairing_a1,
        tools=[{"tool": "issue_refund", "availability": "certified", "reason": ""}],
        routed=["issue_refund"],
        sealed={archives.SEALED_CONTRACT: contract_a1},
    )
    _certify(
        environment,
        storage,
        pairing=pairing_a2,
        tools=[{"tool": "issue_refund", "availability": "certified", "reason": ""}],
        routed=["issue_refund"],
        sealed={archives.SEALED_CONTRACT: contract_a2},
    )

    assert (
        contract_of(pairing_a1)["tool_entrypoints"] == contract_a1["tool_entrypoints"]
    )
    assert (
        contract_of(pairing_a2)["tool_entrypoints"] == contract_a2["tool_entrypoints"]
    )
    assert _door_reach(pairing_a1) == {"issue_refund": True, "refunds.issue": True}
    assert _door_reach(pairing_a2) == {"issue_refund": False}


def test_service_entrypoint_with_endpoint_only_clears_structural_and_door_reach():
    authored = {
        "runtime": {"language": "python"},
        "tools": [{"name": "get_order"}],
        "tool_entrypoints": [{"tool": "get_order", "mode": "unreachable"}],
    }
    run_contract = {
        "runtime": {"language": "python"},
        "tools": [{"name": "get_order"}],
        "tool_entrypoints": [
            {
                "tool": "get_order",
                "mode": "service",
                "endpoint": "/orders/get",
                "method": "POST",
            }
        ],
    }
    pairing = _version_pairing(authored, run_contract)
    by_id = {
        row["id"]: row
        for row in rows(pairing, _evidence_for(["get_order"]), None, runs=[])
    }
    assert by_id["tool_routing"]["status"] == "supported"
    assert by_id["tool_routing"]["reason_code"] is None
    assert _door_reach(pairing) == {"get_order": True, "orders.get": True}


def test_voice_and_agent_gap_follow_run_contract():
    authored = {
        "modality": "chat",
        "runtime": {"language": "python"},
        "tools": [{"name": "issue_refund"}],
        "tool_entrypoints": [
            {"tool": "issue_refund", "mode": "service", "service": "tools-api"}
        ],
    }
    run_contract = {
        "modality": "voice",
        "runtime": {"language": "python"},
        "tools": [{"name": "issue_refund"}, {"name": "get_order"}],
        "tool_entrypoints": [
            {"tool": "issue_refund", "mode": "service", "service": "tools-api"},
            {"tool": "get_order", "mode": "service", "service": "tools-api"},
        ],
    }
    pairing = _version_pairing(authored, run_contract)
    pairing.agent_version = SimpleNamespace(id="agent-2")
    pairing.environment_version.agent_version_id = None

    assert _voice(pairing) is True
    assert _agent_gap(pairing, [{"name": "issue_refund"}, {"name": "get_order"}]) == {}
