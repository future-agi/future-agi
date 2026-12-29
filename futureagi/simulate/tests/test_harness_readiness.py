import json
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache

from simulate.models import (
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HarnessEnvironmentVersion,
    HostedHarnessJob,
)
from simulate.serializers.harness_environment import (
    HarnessCapabilityCasesQuerySerializer,
    HarnessCapabilityReportSerializer,
    HarnessCapabilitySelectionReportSerializer,
    HarnessCertifiedPairingPageSerializer,
)
from simulate.services import harness_readiness
from simulate.services.agent_setup import store_agent
from simulate.services.harness_readiness import catalogue as catalogue_module
from simulate.services.harness_readiness import evidence as evidence_module
from simulate.services.harness_readiness import report as report_module
from simulate.services.harness_readiness import rules as rules_module
from simulate.services.harness_readiness import selection as selection_module
from simulate.services.harness_tool_reach import production_only_reason
from simulate.services.harness_versioning import archives, assembly
from simulate.services.harness_versioning import validation as validation_module
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_agent_setup_service import source_agent
from simulate.tests.test_harness_agent_versions import (
    _a1,
    _create,
)
from simulate.tests.test_harness_agent_versions import _environment as _agent_env
from simulate.tests.test_harness_agent_versions import (  # noqa: F401 - fixture
    scheduled as scheduled,
)
from simulate.tests.test_harness_versioning_assembly import _row, _sealed_authoring
from simulate.tests.test_harness_versioning_backfill import (
    _agent_version,
    _definition,
)
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)
from simulate.tests.test_harness_versioning_runs import _run

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("readiness_on")]

BASE = "/simulate/api/harness-environments"
PASSED = {
    "static": "passed",
    "processes": "passed",
    "chat_ingress": "passed",
    "schema_and_seed": "passed",
    "tool_contract": "2/2",
    "action_behavior": "2/2",
    "reset_equivalence": "passed",
    "world_isolation": "passed",
}
TOOLS = [
    {"tool": "lookup_order", "availability": "certified", "reason": ""},
    {"tool": "issue_refund", "availability": "certified", "reason": ""},
]
ACTIONS = [
    {"action": "lookup_order", "status": "passed", "reason": ""},
    {"action": "issue_refund", "status": "passed", "reason": ""},
]
PRODUCTION_ONLY = {
    "tool_entrypoints": [{"tool": "issue_refund", "mode": "in_process"}],
    "dependencies": [
        {
            "name": "payments",
            "engine": "",
            "reached": {"host": "api.payments.example"},
            "used_by": ["issue_refund"],
        }
    ],
}

# The agent's own tools service: the build stands it up from the agent's source, so its tools reach the test world.
OWN_TOOLS_SERVICE = {
    "tool_entrypoints": [
        {"tool": "get_deal", "mode": "service", "service": "tools-api"},
        {"tool": "apply_discount", "mode": "service", "service": "tools-api"},
    ],
    "dependencies": [
        {
            "kind": "service",
            "name": "tools-api",
            "engine": "",
            "reached": {"host": "tools-api", "port": 8080, "dsn_env": "TOOLS_API_URL"},
            "used_by": ["get_deal", "apply_discount"],
        }
    ],
}


def _environment(user, workspace, storage, key):
    """Legacy A1 is the default; its pairing with E1 and S1 is certified."""
    environment = _agent_env(user, workspace, key, storage, body=_sealed_authoring())
    assert _row(environment).state == "ready"
    # Its build proved every case on this pair, so a run sends them.
    from simulate.tests.harness_validation import prove_pair

    prove_pair(environment)
    return environment


def _with_a2(user, workspace, storage, key, *, tools=()):
    """Also A2: checked, not the default, and a new prompt, so it runs bundles of its
    own. Its tools were read: ``tools``, or ``None`` for a version never read."""
    environment = _environment(user, workspace, storage, key)
    a2 = _create(_a1(environment), environment, secret_values={"OPENAI_API_KEY": "v2"})
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=a2).update(
        preflight_status="passed", prompt_hash="sha256:" + "f" * 64
    )
    assert not assembly.same_bundle_agent(a2.id, _a1(environment).id, environment)
    if tools is not None:
        _read_tools(a2, list(tools))
    return environment, a2


def _read_tools(agent, tools):
    """Store ``agent``'s document as a build's understand stage does, with ``tools``."""
    document = source_agent(tools=tools)
    document["behaviour"][0]["tools"] = [tool["name"] for tool in tools]
    assert (
        store_agent(agent_version_id=agent.id, agent=document, sdk_version="0.2.3")
        == "stored"
    )


def _certify(
    environment,
    storage,
    *,
    agent=None,
    checks=None,
    tools=None,
    actions=None,
    pairing=None,
    warnings=(),
    routed=None,
    unobserved=(),
    sealed=None,
):
    """Make the pairing of ``agent`` (the default when absent) with the defaults, or
    ``pairing``, a certified bundle holding this certificate, these per-tool and
    per-action files, the tools ``routed`` to the world in qualification (by default
    each tool whose probe passed or was refused), these warnings and any other
    ``sealed`` files, by archive path."""
    pairing = pairing or _pairing(environment, agent)
    if routed is None:
        routed = [
            one["action"]
            for one in (ACTIONS if actions is None else actions)
            if one["status"] in ("passed", "refused")
        ]
    key = assembly.bundle_key(
        pairing.runtime, pairing.environment_version, pairing.suite_version
    )
    object_key = f"harness-sealed/{environment.id}/{uuid.uuid4().hex}.tar.gz"
    storage.objects[object_key] = archives.pack_archive(
        {
            harness_readiness.TOOL_CERTIFICATION: json.dumps(
                {"tools": TOOLS if tools is None else tools}
            ).encode(),
            harness_readiness.ACTION_CERTIFICATION: json.dumps(
                {"actions": ACTIONS if actions is None else actions}
            ).encode(),
            **(
                {
                    evidence_module.TOOL_ROUTING: json.dumps(
                        {
                            "tools": [
                                {"tool": name, "routed": True, "calls": 1}
                                for name in routed
                            ],
                            "unobserved": list(unobserved),
                        }
                    ).encode()
                }
                if routed
                else {}
            ),
            **{
                path: json.dumps(body).encode() for path, body in (sealed or {}).items()
            },
        }
    )
    HarnessAssembledBundle._base_manager.update_or_create(
        job_id=environment.id,
        assembly_key=key,
        defaults={
            "organization_id": environment.organization_id,
            "agent_version_id": pairing.agent_version.id,
            "environment_version_id": pairing.environment_version.id,
            "suite_version_id": pairing.suite_version.id,
            "state": "ready",
            "object_key": object_key,
            "certificate": {"checks": PASSED if checks is None else checks},
            "warnings": list(warnings),
            "error": None,
        },
    )


def _built(environment, *, checks=None, actions=None, contract=None):
    """Give the default environment version a build certificate."""
    version = environment.environment_version
    documents = dict(version.documents or {})
    documents["stage_outputs"] = [
        *[
            one
            for one in documents.get("stage_outputs") or []
            if one.get("kind") != "certification"
        ],
        {
            "kind": "certification",
            "data": {
                "certificate": {"checks": PASSED if checks is None else checks},
                "action_certification": {
                    "actions": ACTIONS if actions is None else actions
                },
            },
        },
    ]
    if contract is not None:
        documents["contract"] = contract
    HarnessEnvironmentVersion.no_workspace_objects.filter(id=version.id).update(
        documents=documents
    )
    environment.refresh_from_db()


def _pairing(environment, agent=None):
    return harness_readiness.resolve_pairing(
        environment, agent_version_id=agent.id if agent is not None else None
    )


def _report(environment, agent=None):
    return harness_readiness.readiness_report(_pairing(environment, agent))


def _rows(report):
    return {row["id"]: row for row in report["rows"]}


def _committed_run(environment, capture):
    """A run of the defaults, with what follows its commit done."""
    with capture(execute=True):
        run = _run(environment)
    run.refresh_from_db()
    return run


def _bundle(environment, agent=None):
    return harness_readiness.pair_bundle(_pairing(environment, agent))


class TestRows:
    def test_certified_pair_reads_supported_measured_rows(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "rd-ready")
        _certify(environment, storage)

        report = _report(environment)

        statuses = {row["id"]: row["status"] for row in report["rows"]}
        measured = [row["id"] for row in report["rows"] if row["measured"]]
        assert measured == [
            "start",
            "message",
            "tool_discovery",
            "tool_routing",
            "state",
            "reset",
            "cancel",
        ]
        assert {statuses[one] for one in measured[:-1]} == {"supported"}
        assert (statuses["cancel"], _rows(report)["cancel"]["reason_code"]) == (
            "untested",
            "stop_not_observed",
        )
        assert report["pairing"]["evidence"] == "pair_certificate"
        assert report["answer"] == {
            "kind": "ready",
            "worst": "supported",
            "reason_code": None,
        }
        assert (statuses["continuity"], _rows(report)["continuity"]["reason_code"]) == (
            "untested",
            "no_multi_turn_run",
        )

    def test_refused_probe_counts_as_passed(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "rd-refused")
        # Refusals alone, and no probe count: only the refusal can make it pass.
        _certify(
            environment,
            storage,
            checks={
                name: value
                for name, value in PASSED.items()
                if name != "action_behavior"
            },
            actions=[
                {"action": "issue_refund", "status": "refused", "reason": "policy"},
            ],
        )

        routing = _rows(_report(environment))["tool_routing"]

        assert (routing["status"], routing["targets"]) == ("supported", [])

    def test_failed_probe_blocks_tool_routing(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "rd-probe-failed")
        _certify(
            environment,
            storage,
            checks={**PASSED, "action_behavior": "1/2"},
            actions=[
                {"action": "lookup_order", "status": "passed", "reason": ""},
                {"action": "issue_refund", "status": "failed", "reason": "no world"},
            ],
        )

        routing = _rows(_report(environment))["tool_routing"]

        assert routing["status"] == "blocked"
        assert routing["targets"] == [
            {"kind": "action", "name": "issue_refund", "result": "failed"}
        ]
        assert routing["evidence"] == [{"check": "action_behavior", "result": "1/2"}]
        assert routing["fix"]["target"] == "issue_refund"
        assert routing["fix"]["action"] == (
            "Rebuild this environment so the test world's probe passes for issue_refund"
        )

    def test_runtime_only_tool_is_partial(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "rd-runtime-only")
        _certify(
            environment,
            storage,
            tools=[
                {"tool": "lookup_order", "availability": "certified", "reason": ""},
                {"tool": "issue_refund", "availability": "runtime_only", "reason": ""},
            ],
        )

        rows = _rows(_report(environment))

        discovery = rows["tool_discovery"]
        assert (discovery["status"], discovery["reason_code"]) == (
            "partial",
            "runtime_only",
        )
        assert discovery["targets"] == [
            {"kind": "tool", "name": "issue_refund", "result": "runtime_only"}
        ]
        # Partial opens its gate: routing is still read.
        assert rows["tool_routing"]["status"] == "supported"

    def test_rejected_tool_blocks_discovery_and_gates_routing(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "rd-rejected")
        _certify(
            environment,
            storage,
            checks={**PASSED, "tool_contract": "1/2"},
            tools=[
                {"tool": "lookup_order", "availability": "certified", "reason": ""},
                {"tool": "issue_refund", "availability": "rejected", "reason": ""},
            ],
        )

        rows = _rows(_report(environment))

        assert rows["tool_discovery"]["status"] == "blocked"
        assert (rows["tool_routing"]["status"], rows["tool_routing"]["blocked_by"]) == (
            "untested",
            "tool_discovery",
        )

    def test_not_applicable_lane_is_unavailable(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "rd-not-applicable")
        _certify(
            environment, storage, checks={**PASSED, "schema_and_seed": "not_applicable"}
        )

        rows = _rows(_report(environment))

        assert (rows["state"]["status"], rows["state"]["reason_code"]) == (
            "unavailable",
            "not_applicable",
        )
        assert rows["state"]["fix"] is None

    def test_reset_is_partial_for_external_agents(self, user, workspace, storage):
        environment, a2 = _with_a2(user, workspace, storage, "rd-external")
        HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=a2).update(
            source_kind="provider"
        )
        _certify(environment, storage, agent=a2)

        reset = _rows(_report(environment, a2))["reset"]

        assert (reset["status"], reset["reason_code"]) == ("partial", "external_agent")
        _certify(environment, storage)
        assert _rows(_report(environment))["reset"]["status"] == "supported"

    def test_gate_closed_leaves_dependents_untested(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "rd-gate")
        _certify(environment, storage, checks={**PASSED, "processes": "failed"})

        rows = _rows(_report(environment))

        assert rows["start"]["status"] == "blocked"
        for one in ("message", "tool_discovery", "state"):
            assert (rows[one]["status"], rows[one]["blocked_by"]) == (
                "untested",
                "start",
            )
        assert rows["tool_routing"]["blocked_by"] == "tool_discovery"
        assert rows["reset"]["blocked_by"] == "state"

    def test_absent_chat_ingress_is_not_run(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "rd-no-ingress")
        checks = {
            name: value for name, value in PASSED.items() if name != "chat_ingress"
        }
        _certify(environment, storage, checks=checks)

        message = _rows(_report(environment))["message"]

        assert (message["status"], message["reason_code"]) == ("untested", "not_run")

    def test_a_certified_pairing_offers_no_recheck_that_cannot_change_a_row(
        self, user, workspace, storage, auth_client
    ):
        environment = _environment(user, workspace, storage, "rd-ready-not-run")
        _certify(
            environment,
            storage,
            checks={**PASSED, "action_behavior": "0/0"},
            actions=[{"action": "issue_refund", "status": "not_run", "reason": ""}],
        )
        jobs = HostedHarnessJob.no_workspace_objects.count()

        routing = _rows(_get(auth_client, environment.id).json())["tool_routing"]
        rechecked = _recheck(auth_client, environment.id).json()["validation"]

        # Checking the certified pairing again starts nothing, so it is not offered.
        assert (rechecked["state"], rechecked["job_id"]) == ("ready", None)
        assert HostedHarnessJob.no_workspace_objects.count() == jobs
        assert (routing["status"], routing["reason_code"]) == ("untested", "not_run")
        assert routing["fix"] == {
            "type": "tool_routing",
            "category": "tool_routing",
            "target": "issue_refund",
            "action": "Point issue_refund at the test world",
            "would": "issue_refund lands in the test world and its check passes",
            "recheck": None,
            "message": None,
        }

    def test_a_check_not_run_on_build_evidence_is_rechecked_on_the_pairing(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "rd-build-not-run")
        HarnessAssembledBundle._base_manager.filter(id=_row(environment).id).update(
            state="pending", object_key=None
        )
        checks = {
            name: value for name, value in PASSED.items() if name != "chat_ingress"
        }
        _built(environment, checks=checks)

        message = _rows(_report(environment))["message"]

        assert (message["status"], message["reason_code"]) == ("untested", "not_run")
        assert message["fix"]["type"] == "recheck"
        assert message["fix"]["recheck"]["scope"] == "pair"

    def test_the_agent_s_own_tools_service_is_not_production(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "rd-own-service")
        _certify(environment, storage)
        _built(environment, contract=OWN_TOOLS_SERVICE)

        routing = _rows(_report(environment))["tool_routing"]

        assert routing["reason_code"] != "production_only"
        assert routing["status"] != "blocked"

    def test_a_service_of_the_agent_s_own_compose_app_is_not_production(
        self, user, workspace, storage
    ):
        # Tools the agent's code calls over HTTP on a service its own compose file runs: the build runs that file.
        contract = {
            "runtime": {"execution": "compose", "compose_file": "docker-compose.yml"},
            "tool_entrypoints": [
                {"tool": "read_deal", "mode": "construct", "service": ""},
                {"tool": "update_deal", "mode": "construct", "service": ""},
            ],
            "dependencies": [
                {
                    "kind": "service",
                    "name": "tools-api",
                    "engine": "",
                    "reached": {
                        "host": "tools-api",
                        "port": 8080,
                        "dsn_env": "TOOLS_API_URL",
                    },
                    "used_by": ["read_deal", "update_deal"],
                }
            ],
        }
        environment = _environment(user, workspace, storage, "rd-compose-service")
        _certify(environment, storage)
        _built(environment, contract=contract)

        routing = _rows(_report(environment))["tool_routing"]

        assert routing["reason_code"] != "production_only"
        assert routing["status"] != "blocked"

    def test_a_service_of_the_agent_s_source_its_code_calls_is_not_production(
        self, user, workspace, storage
    ):
        # The agent's own code calls the tools service a tool entrypoint names, with no host recorded for it.
        contract = {
            "tool_entrypoints": [
                {"tool": "read_deal", "mode": "construct", "service": "tools-api"},
                {"tool": "update_deal", "mode": "construct", "service": "tools-api"},
            ],
            "dependencies": [
                {
                    "kind": "service",
                    "name": "tools-api",
                    "engine": "fastapi",
                    "reached": {},
                    "used_by": ["read_deal", "update_deal"],
                }
            ],
        }
        environment = _environment(user, workspace, storage, "rd-construct-service")
        _certify(environment, storage)
        _built(environment, contract=contract)

        routing = _rows(_report(environment))["tool_routing"]

        assert routing["reason_code"] != "production_only"
        assert routing["status"] != "blocked"

    def test_state_the_agent_keeps_in_its_own_process_is_not_production(
        self, user, workspace, storage
    ):
        # Tools that read and write dictionaries in the agent's process: nothing outside the test world is reached.
        contract = {
            "tool_entrypoints": [
                {
                    "tool": "get_order",
                    "mode": "import",
                    "module": "agent",
                    "callable": "get_order",
                },
                {
                    "tool": "issue_refund",
                    "mode": "import",
                    "module": "agent",
                    "callable": "issue_refund",
                },
            ],
            "dependencies": [
                {
                    "kind": "datastore",
                    "name": "in_memory_store",
                    "engine": "in_process",
                    "reached": {"host": "", "port": None, "dsn_env": ""},
                    "used_by": ["get_order", "issue_refund"],
                }
            ],
        }
        environment = _environment(user, workspace, storage, "rd-in-process-store")
        _certify(environment, storage)
        _built(environment, contract=contract)

        routing = _rows(_report(environment))["tool_routing"]

        assert routing["reason_code"] != "production_only"
        assert routing["status"] != "blocked"

    def test_a_named_host_outside_the_compose_app_is_still_production(
        self, user, workspace, storage
    ):
        contract = {
            "runtime": {"execution": "compose", "compose_file": "docker-compose.yml"},
            "tool_entrypoints": [
                {"tool": "charge", "mode": "construct", "service": ""}
            ],
            "dependencies": [
                {
                    "kind": "service",
                    "name": "payments",
                    "engine": "",
                    "reached": {
                        "host": "api.payments.example",
                        "dsn_env": "PAYMENTS_URL",
                    },
                    "used_by": ["charge"],
                }
            ],
        }
        environment = _environment(user, workspace, storage, "rd-compose-external")
        _certify(environment, storage)
        _built(environment, contract=contract)

        routing = _rows(_report(environment))["tool_routing"]

        assert (routing["status"], routing["reason_code"]) == (
            "blocked",
            "production_only",
        )

    def test_a_service_no_tool_entrypoint_serves_is_still_production(
        self, user, workspace, storage
    ):
        contract = {
            **OWN_TOOLS_SERVICE,
            "tool_entrypoints": [
                {"tool": "get_deal", "mode": "service", "service": "tools-api"},
                {"tool": "apply_discount", "mode": "in_process"},
            ],
            "dependencies": [
                *OWN_TOOLS_SERVICE["dependencies"],
                {
                    "kind": "service",
                    "name": "billing",
                    "engine": "",
                    "reached": {"host": "billing.example"},
                    "used_by": ["apply_discount"],
                },
            ],
        }
        environment = _environment(user, workspace, storage, "rd-other-service")
        _certify(environment, storage)
        _built(environment, contract=contract)

        routing = _rows(_report(environment))["tool_routing"]

        assert (routing["status"], routing["reason_code"]) == (
            "blocked",
            "production_only",
        )
        assert routing["targets"] == [
            {"kind": "tool", "name": "apply_discount", "result": "failed"}
        ]

    def test_production_only_reads_blocked_in_the_plan_words(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "rd-production")
        _certify(environment, storage)
        _built(environment, contract=PRODUCTION_ONLY)

        routing = _rows(_report(environment))["tool_routing"]

        assert routing["status"] == "blocked"
        assert routing["reason_code"] == "production_only"
        # The Tools card's sentence, so the two never disagree.
        assert routing["reason"] == production_only_reason("issue_refund")
        assert routing["targets"] == [
            {"kind": "tool", "name": "issue_refund", "result": "failed"}
        ]
        assert routing["fix"]["action"] == (
            "Upload a new agent version that serves issue_refund from its tools service, or remove it"
        )


class TestPairs:
    def test_failed_pair_blocks_named_rows(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "rd-failed-pair")
        _certify(environment, storage)
        HarnessAssembledBundle._base_manager.filter(id=_row(environment).id).update(
            state="failed",
            object_key=None,
            error={
                "code": "authoring_runtime_validation_failed",
                "message": "rejected",
                "source": "validation",
                "failed_actions": [{"action": "issue_refund", "reason": "live"}],
            },
        )
        _built(environment)

        report = _report(environment)

        routing = _rows(report)["tool_routing"]
        assert (routing["status"], routing["reason_code"]) == (
            "blocked",
            "action_failed",
        )
        assert routing["targets"] == [
            {"kind": "action", "name": "issue_refund", "result": "failed"}
        ]
        assert report["validation"]["state"] == "failed"
        assert report["validation"]["error"] == {
            "code": "authoring_runtime_validation_failed",
            "reason": "the agent did not pass this environment's checks"
            " (failed actions: issue_refund)",
            "failed_actions": [{"action": "issue_refund", "reason": "live"}],
        }
        assert report["answer"] == {
            "kind": "blocked",
            "worst": "blocked",
            "reason_code": None,
        }

    def test_failed_pair_naming_no_action_blocks_the_answer(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "rd-failed-unnamed")
        HarnessAssembledBundle._base_manager.filter(id=_row(environment).id).update(
            state="failed",
            object_key=None,
            error={"code": "certify_incomplete", "source": "validation"},
        )
        _built(environment)

        report = _report(environment)

        # A build certificate holds no record of the agent's calls reaching the world.
        assert _rows(report)["tool_routing"]["status"] == "partial"
        assert report["answer"]["kind"] == "blocked"
        assert report["answer"]["reason_code"] == "pair_failed"

    def test_ready_pair_clears_stale(self, user, workspace, storage):
        environment, a2 = _with_a2(user, workspace, storage, "rd-stale")
        _built(environment)

        stale = _report(environment, a2)

        assert stale["pairing"]["evidence"] == "build_certificate"
        routing = _rows(stale)["tool_routing"]
        assert (routing["status"], routing["was"], routing["stale_because"]) == (
            "stale",
            "partial",
            "agent_version",
        )
        assert stale["answer"]["kind"] == "stale"

        _certify(environment, storage, agent=a2)
        fresh = _report(environment, a2)

        assert fresh["pairing"]["evidence"] == "pair_certificate"
        assert {
            row["status"]
            for row in fresh["rows"]
            if row["measured"] and row["id"] != "cancel"
        } == {"supported"}

    def test_build_with_unknown_agent_is_untested(self, user, workspace, storage):
        environment, a2 = _with_a2(user, workspace, storage, "rd-unknown-agent")
        _built(environment)
        HarnessEnvironmentVersion.no_workspace_objects.filter(
            id=environment.environment_version_id
        ).update(agent_version=None)
        environment.refresh_from_db()

        routing = _rows(_report(environment, a2))["tool_routing"]

        assert (routing["status"], routing["reason_code"]) == (
            "untested",
            "built_with_unknown",
        )

    def test_preflight_never_goes_stale(self, user, workspace, storage):
        environment, a2 = _with_a2(user, workspace, storage, "rd-preflight")
        _built(environment)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=a2).update(
            preflight_status="failed",
            preflight_report={
                "checks": [
                    {
                        "id": "credentials_present",
                        "label": "Credentials",
                        "status": "failed",
                        "missing": ["OPENAI_API_KEY"],
                    }
                ]
            },
        )

        rows = _rows(_report(environment, a2))

        start = rows["start"]
        assert (start["status"], start["reason_code"]) == (
            "blocked",
            "preflight_failed",
        )
        assert start["stale_because"] is None
        assert start["reason"] == (
            "Agent start-up check failed: Credentials (missing OPENAI_API_KEY)"
        )
        assert start["fix"]["recheck"] == {
            "scope": "agent",
            "method": "POST",
            "path": f"{BASE}/{environment.id}/versions/agent/{a2.id}/retry/",
        }
        assert "OPENAI_API_KEY" in start["fix"]["action"]
        assert rows["message"]["status"] == "stale"

    def test_pending_preflight_blocks_start(self, user, workspace, storage):
        environment, a2 = _with_a2(user, workspace, storage, "rd-pending")
        HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=a2).update(
            preflight_status="pending"
        )
        _certify(environment, storage, agent=a2)

        start = _rows(_report(environment, a2))["start"]

        assert (start["status"], start["reason_code"]) == (
            "blocked",
            "preflight_pending",
        )

    def test_run_keeps_its_snapshot(
        self, user, workspace, storage, django_capture_on_commit_callbacks
    ):
        environment = _environment(user, workspace, storage, "rd-snapshot")
        _certify(environment, storage)

        run = _committed_run(environment, django_capture_on_commit_callbacks)

        snapshot = run.capability_snapshot
        assert snapshot["answer"]["kind"] == "ready"
        assert snapshot["pairing"]["agent_version"]["id"] == str(
            environment.agent_version_id
        )
        _built(environment, contract=PRODUCTION_ONLY)
        assert _report(environment)["answer"]["kind"] == "blocked"
        run.refresh_from_db()
        assert run.capability_snapshot == snapshot

    def test_snapshot_is_the_report_the_selection_was_decided_from(
        self, user, workspace, storage, django_capture_on_commit_callbacks
    ):
        environment = _environment(user, workspace, storage, "rd-snapshot-after")
        _certify(environment, storage)

        with (
            patch.object(
                selection_module, "read_evidence", wraps=selection_module.read_evidence
            ) as read,
            patch.object(harness_readiness, "store_run_snapshot") as stored,
        ):
            run = _committed_run(environment, django_capture_on_commit_callbacks)

        # Read once, before the environment's lock, and never again after the run.
        assert read.call_count == 1
        assert stored.call_count == 0
        assert run.capability_snapshot["answer"]["kind"] == "ready"

    def test_the_snapshot_is_not_read_again_once_the_run_changed_its_inputs(
        self, user, workspace, storage, django_capture_on_commit_callbacks
    ):
        environment = _environment(user, workspace, storage, "rd-snapshot-bundle")
        _certify(environment, storage)
        decided = {}
        real = harness_readiness.select_for_run

        def remember(pairing, **kwargs):
            plan = real(pairing, **kwargs)
            decided["report"] = plan.report
            return plan

        with patch.object(harness_readiness, "select_for_run", side_effect=remember):
            run = _committed_run(environment, django_capture_on_commit_callbacks)

        assert run.capability_snapshot == decided["report"]

    def test_unreadable_evidence_refuses_the_run_and_can_be_retried(
        self, user, workspace, storage, django_capture_on_commit_callbacks
    ):
        environment = _environment(user, workspace, storage, "rd-snapshot-error")
        _certify(environment, storage)
        runs = HostedHarnessJob.no_workspace_objects.filter(environment=environment)
        before = runs.count()

        with (
            patch.object(
                selection_module,
                "read_evidence",
                side_effect=ConnectionError("storage unreachable"),
            ),
            pytest.raises(HostedHarnessError) as refused,
        ):
            _committed_run(environment, django_capture_on_commit_callbacks)

        assert refused.value.code == "readiness_unavailable"
        assert (refused.value.status_code, refused.value.retryable) == (503, True)
        assert runs.count() == before

    def test_a_repeated_request_gets_its_run_even_when_readiness_cannot_be_read(
        self, user, workspace, storage, django_capture_on_commit_callbacks
    ):
        """A client retrying an accepted run is answered with that run, not a 503."""
        environment = _environment(user, workspace, storage, "rd-replay-unreadable")
        _certify(environment, storage)
        first = _committed_run(environment, django_capture_on_commit_callbacks)

        from simulate.services.hosted_harness import create_selected_harness_run
        from simulate.tests.test_harness_versioning_runs import NAMES, _key

        with patch.object(
            selection_module,
            "read_evidence",
            side_effect=ConnectionError("storage unreachable"),
        ):
            again, created = create_selected_harness_run(
                environment,
                scenario_keys=[_key(NAMES[0])],
                trials=1,
                idempotency_key="r",
            )

        assert (again.id, created) == (first.id, False)

    def test_an_unreadable_certification_archive_refuses_the_run(
        self, user, workspace, storage, django_capture_on_commit_callbacks
    ):
        environment = _environment(user, workspace, storage, "rd-archive-gone")
        _certify(environment, storage)
        bundle = _bundle(environment)
        storage.objects.pop(bundle.object_key, None)
        cache.clear()

        with pytest.raises(HostedHarnessError) as refused:
            _committed_run(environment, django_capture_on_commit_callbacks)

        assert refused.value.code == "readiness_unavailable"

    def test_the_report_says_when_the_certification_cannot_be_read(
        self, user, workspace, storage
    ):
        """Unmeasured rows from an unreadable archive are named as such."""
        environment = _environment(user, workspace, storage, "rd-report-unreadable")
        _certify(environment, storage)
        storage.objects.pop(_bundle(environment).object_key, None)
        cache.clear()

        assert _report(environment)["pairing"]["evidence_unreadable"] is True

    def test_evidence_that_changed_before_the_lock_refuses_the_run(
        self, user, workspace, storage, django_capture_on_commit_callbacks
    ):
        environment = _environment(user, workspace, storage, "rd-evidence-moved")
        _certify(environment, storage)
        runs = HostedHarnessJob.no_workspace_objects.filter(environment=environment)
        before = runs.count()
        real = harness_readiness.select_for_run

        def then_evidence_moves(pairing, **kwargs):
            plan = real(pairing, **kwargs)
            bundle = harness_readiness.pair_bundle(pairing)
            HarnessAssembledBundle._base_manager.filter(id=bundle.id).update(
                certificate={
                    **(bundle.certificate or {}),
                    "checks": {"start": "failed"},
                },
                updated_at=bundle.updated_at + timedelta(seconds=1),
            )
            return plan

        with (
            patch.object(
                harness_readiness, "select_for_run", side_effect=then_evidence_moves
            ),
            pytest.raises(HostedHarnessError) as refused,
        ):
            _committed_run(environment, django_capture_on_commit_callbacks)

        assert (refused.value.code, refused.value.status_code) == (
            "environment_not_ready",
            409,
        )
        assert refused.value.retryable is True
        assert runs.count() == before

    def test_versions_that_appeared_after_readiness_was_read_refuse_the_run(
        self, user, workspace, storage, django_capture_on_commit_callbacks
    ):
        from simulate.services import hosted_harness

        environment = _environment(user, workspace, storage, "rd-pins-appeared")
        _certify(environment, storage)
        runs = HostedHarnessJob.no_workspace_objects.filter(environment=environment)
        before = runs.count()
        real = hosted_harness.resolve_run_pins
        calls = []

        def unpinned_when_readiness_reads(*args, **kwargs):
            calls.append(1)
            return None if len(calls) == 1 else real(*args, **kwargs)

        # Readiness read the environment before it pinned versions; under the lock it
        # pins them, so nothing checked this pairing.
        with (
            patch.object(
                hosted_harness,
                "resolve_run_pins",
                side_effect=unpinned_when_readiness_reads,
            ),
            pytest.raises(HostedHarnessError) as refused,
        ):
            _committed_run(environment, django_capture_on_commit_callbacks)

        assert (refused.value.code, refused.value.status_code) == (
            "environment_not_ready",
            409,
        )
        assert runs.count() == before

    def test_a_run_committed_after_readiness_was_read_does_not_refuse_another(
        self, user, workspace, storage, monkeypatch
    ):
        """Two Runs of one pairing with different keys: the one whose readiness was
        read before the other committed is still created."""
        from simulate.services import hosted_harness
        from simulate.tests.test_harness_versioning_runs import NAMES, _key

        environment = _environment(user, workspace, storage, "rd-sibling-run")
        _certify(environment, storage)
        runs = HostedHarnessJob.no_workspace_objects.filter(environment=environment)
        before = runs.count()
        keys = [_key(NAMES[0])]
        planned_b = hosted_harness._readiness_plan(
            environment, rerun_of=None, picks=None, scenario_keys=keys, trials=1
        )
        assert planned_b is not None and planned_b.plan is not None
        pairing = _pairing(environment)
        bundle = harness_readiness.pair_bundle(pairing)
        revision = harness_readiness.evidence_revision(pairing, bundle)
        report_key = report_module._report_key(pairing, bundle)

        first = _run(environment, keys, key="a")

        # The report is read again; what decides hold-back did not change.
        assert report_module._report_key(pairing, bundle) != report_key
        assert harness_readiness.evidence_revision(pairing, bundle) == revision
        monkeypatch.setattr(
            hosted_harness, "_readiness_plan", lambda *args, **kwargs: planned_b
        )

        second = _run(environment, keys, key="b")

        assert second.id != first.id
        assert runs.count() == before + 2

    def test_a_sibling_run_saving_its_state_does_not_refuse_a_run(
        self, user, workspace, storage, monkeypatch
    ):
        from simulate.services import hosted_harness
        from simulate.tests.test_harness_versioning_runs import NAMES, _key

        environment = _environment(user, workspace, storage, "rd-sibling-saved")
        _certify(environment, storage)
        keys = [_key(NAMES[0])]
        first = _run(environment, keys, key="a")
        real = hosted_harness._readiness_plan

        def then_a_sibling_saves(*args, **kwargs):
            planned = real(*args, **kwargs)
            assert planned is not None and planned.plan is not None
            HostedHarnessJob.no_workspace_objects.filter(id=first.id).update(
                updated_at=first.updated_at + timedelta(minutes=1)
            )
            return planned

        monkeypatch.setattr(hosted_harness, "_readiness_plan", then_a_sibling_saves)

        second = _run(environment, keys, key="b")

        assert second.id != first.id

    @pytest.mark.parametrize(
        "note",
        [
            {"predates_cast": "sha256:" + "c" * 64},
            {"sealed_cast": True},
            {"source_digest": "sha256:" + "d" * 64},
        ],
        ids=["predates-cast", "sealed-cast", "source-digest"],
    )
    def test_a_sibling_launch_noting_the_bundle_does_not_refuse_a_run(
        self, user, workspace, storage, monkeypatch, note
    ):
        """A sibling Run's first launch notes on the certificate what its archive
        holds and moves the row's updated_at; the environment did not change."""
        from simulate.services import hosted_harness
        from simulate.tests.test_harness_versioning_runs import NAMES, _key

        name = next(iter(note)).replace("_", "-")
        environment = _environment(user, workspace, storage, f"rd-noted-{name}")
        _certify(environment, storage)
        runs = HostedHarnessJob.no_workspace_objects.filter(environment=environment)
        before = runs.count()
        real = hosted_harness._readiness_plan

        def then_it_is_noted(*args, **kwargs):
            planned = real(*args, **kwargs)
            assert planned is not None and planned.plan is not None
            bundle = _bundle(environment)
            noted = HarnessAssembledBundle._base_manager.filter(id=bundle.id).update(
                certificate={**(bundle.certificate or {}), **note},
                updated_at=bundle.updated_at + timedelta(seconds=1),
            )
            assert noted == 1
            return planned

        monkeypatch.setattr(hosted_harness, "_readiness_plan", then_it_is_noted)

        _run(environment, [_key(NAMES[0])], key=f"noted-{name}")

        assert runs.count() == before + 1

    def test_a_row_a_sibling_run_creates_pending_does_not_change_the_revision(
        self, user, workspace, storage
    ):
        """No bundle row yet, then a sibling Run creates it pending: both read as
        uncertified. Certifying it still changes the revision."""
        environment, a2 = _with_a2(user, workspace, storage, "rd-row-created")
        pairing = _pairing(environment, a2)
        assert harness_readiness.pair_bundle(pairing) is None
        revision = harness_readiness.evidence_revision(pairing)

        # As a run's assembly creates it under the environment's lock.
        HarnessAssembledBundle._base_manager.create(
            job_id=environment.id,
            assembly_key=assembly.bundle_key(
                pairing.runtime, pairing.environment_version, pairing.suite_version
            ),
            organization_id=environment.organization_id,
            agent_version_id=pairing.runtime.agent_version_id,
            environment_version_id=pairing.environment_version.id,
            suite_version_id=pairing.suite_version.id,
            state=HarnessAssembledBundle.State.PENDING,
        )

        assert harness_readiness.pair_bundle(pairing) is not None
        assert harness_readiness.evidence_revision(pairing) == revision
        _certify(environment, storage, pairing=pairing)
        assert harness_readiness.evidence_revision(pairing) != revision

    @pytest.mark.parametrize("change", ["archived", "proved"])
    def test_an_archive_or_a_proof_before_the_lock_still_refuses_the_run(
        self, user, workspace, storage, monkeypatch, change
    ):
        from django.utils import timezone

        from simulate.models import HarnessSuiteValidation, HostedHarnessScenario
        from simulate.services import hosted_harness
        from simulate.tests.test_harness_versioning_runs import NAMES, _key

        environment = _environment(user, workspace, storage, f"rd-window-{change}")
        _certify(environment, storage)
        runs = HostedHarnessJob.no_workspace_objects.filter(environment=environment)
        before = runs.count()
        requested = _key(NAMES[0])
        real = hosted_harness._readiness_plan

        def then_it_changes(*args, **kwargs):
            planned = real(*args, **kwargs)
            assert planned is not None and planned.plan is not None
            if change == "archived":
                # Another scenario of the environment is archived.
                changed = (
                    HostedHarnessScenario.no_workspace_objects.filter(job=environment)
                    .exclude(scenario_key=requested)
                    .update(archived_at=timezone.now())
                )
            else:
                changed = HarnessSuiteValidation.no_workspace_objects.filter(
                    suite_version_id=environment.suite_version_id,
                    environment_version_id=environment.environment_version_id,
                ).update(updated_at=timezone.now() + timedelta(minutes=1))
            assert changed >= 1
            return planned

        monkeypatch.setattr(hosted_harness, "_readiness_plan", then_it_changes)

        with pytest.raises(HostedHarnessError) as refused:
            _run(environment, [requested], key=f"window-{change}")

        assert (refused.value.code, refused.value.status_code) == (
            "environment_not_ready",
            409,
        )
        assert refused.value.retryable is True
        assert runs.count() == before


def _get(auth_client, environment_id, **params):
    return auth_client.get(f"{BASE}/{environment_id}/capabilities/", params)


def _recheck(auth_client, environment_id, **body):
    return auth_client.post(
        f"{BASE}/{environment_id}/capabilities/recheck/", body, format="json"
    )


class TestApi:
    def test_report_shape_and_counts(self, user, workspace, storage, auth_client):
        environment = _environment(user, workspace, storage, "rd-api-shape")
        _certify(environment, storage)

        response = _get(auth_client, environment.id)

        assert response.status_code == 200, response.content
        body = response.json()
        assert set(body) == {
            "pairing",
            "validation",
            "answer",
            "areas",
            "rows",
            "counts",
            "catalog_version",
            "rules_version",
            "computed_at",
            "selection",
            "workers",
            "blockers",
        }
        # A single agent declares no workers: no worker rows, and its blockers are its blocked rows.
        assert body["workers"] == []
        assert body["blockers"] == body["counts"]["blocked"]
        assert set(body["selection"]) == {
            "suite_total",
            "excluded",
            "changed",
            "requested",
            "eligible",
            "blocked",
            "stale",
            "untested",
            "lists",
            "held_by",
            "blocking_area",
            "dropped",
            "grading",
            "requirements_recorded",
            "next",
            "running",
            "held_back",
            "reasons",
        }
        # A single agent's workers hold nothing back.
        assert body["selection"]["held_by"] == []
        assert set(body["selection"]["lists"]) == {
            "eligible",
            "blocked",
            "stale",
            "untested",
        }
        assert set(body["selection"]["grading"]) == {
            "gradable",
            "not_gradable",
            "truncated",
        }
        assert set(body["pairing"]) == {
            "agent_version",
            "environment_version",
            "suite_version",
            "evidence",
            "agent_tools",
            "evidence_unreadable",
        }
        assert body["pairing"]["agent_tools"] == {"read": False, "count": 0}
        assert body["pairing"]["evidence_unreadable"] is False
        assert set(body["validation"]) == {
            "state",
            "job_id",
            "purpose",
            "finished_at",
            "error",
        }
        assert set(body["answer"]) == {"kind", "worst", "reason_code"}
        assert {frozenset(area) for area in body["areas"]} == {
            frozenset({"id", "status", "rows"})
        }
        assert [area["id"] for area in body["areas"]] == [
            "start_and_message",
            "tool_binding",
            "evidence",
            "reset",
            "cancellation",
        ]
        assert {frozenset(row) for row in body["rows"]} == {
            frozenset(
                {
                    "id",
                    "label",
                    "area",
                    "status",
                    "measured",
                    "finding",
                    "reason_code",
                    "reason",
                    "targets",
                    "blocked_by",
                    "stale_because",
                    "was",
                    "evidence",
                    "checked_at",
                    "fix",
                    "fix_group",
                    "consequence",
                    "needed_by",
                    "affected",
                }
            )
        }
        assert {frozenset(row["affected"]) for row in body["rows"]} == {
            frozenset({"count", "of", "keys", "truncated"})
        }
        cases_query = HarnessCapabilityCasesQuerySerializer().fields
        assert cases_query["row"].choices == {
            one.id: one.id for one in harness_readiness.CATALOGUE
        }
        assert cases_query["bucket"].choices == {
            one: one for one in harness_readiness.BUCKETS
        }
        assert len(body["rows"]) == 16
        assert sum(body["counts"].values()) == 16
        assert body["counts"] == {
            "blocked": 0,
            "stale": 0,
            "untested": 8,
            "partial": 0,
            # Sub-agent evidence reads not applicable for an agent that declares no workers.
            "unavailable": 2,
            "supported": 6,
        }
        assert body["validation"]["state"] == "ready"
        contract = HarnessCapabilitySelectionReportSerializer(data=body)
        assert contract.is_valid(), contract.errors

    def test_unknown_environment_is_404(self, auth_client):
        assert _get(auth_client, uuid.uuid4()).status_code == 404
        assert _recheck(auth_client, uuid.uuid4()).status_code == 404

    def test_versioning_disabled_is_404(
        self, user, workspace, storage, auth_client, settings
    ):
        environment = _environment(user, workspace, storage, "rd-api-off")
        settings.HARNESS_VERSIONING_ENABLED = False

        response = _get(auth_client, environment.id)

        assert response.status_code == 404
        assert response.json()["error"] == "versioning_disabled"

    def test_version_not_pickable_is_422(self, user, workspace, storage, auth_client):
        environment = _environment(user, workspace, storage, "rd-api-pick")
        stranger = _agent_version(_definition(user, workspace, name="Other agent"))

        agent = _get(auth_client, environment.id, agent_version_id=stranger.id)
        version = _get(auth_client, environment.id, environment_version_id=uuid.uuid4())
        recheck = _recheck(
            auth_client, environment.id, suite_version_id=str(uuid.uuid4())
        )

        for response, piece in (
            (agent, "agent"),
            (version, "environment"),
            (recheck, "suite"),
        ):
            assert response.status_code == 422, response.content
            assert response.json()["error"] == "version_not_pickable"
            assert response.json()["piece"] == piece

    def test_malformed_id_is_400(self, user, workspace, storage, auth_client):
        environment = _environment(user, workspace, storage, "rd-api-bad")

        assert (
            _get(auth_client, environment.id, agent_version_id="v2").status_code == 400
        )
        assert (
            _recheck(auth_client, environment.id, agent_version_id="v2").status_code
            == 400
        )

    def test_recheck_starts_a_recheck_validation_and_moves_nothing(
        self, user, workspace, storage, auth_client
    ):
        environment, a2 = _with_a2(user, workspace, storage, "rd-api-recheck")

        response = _recheck(auth_client, environment.id, agent_version_id=str(a2.id))

        assert response.status_code == 202, response.content
        validation = response.json()["validation"]
        assert (validation["state"], validation["purpose"]) == ("validating", "recheck")
        job = HostedHarnessJob.no_workspace_objects.get(id=validation["job_id"])
        assert job.payload["metadata"]["validation_purpose"] == "recheck"
        assert job.agent_version_id == a2.id
        assert "validation_move" not in job.payload["metadata"]
        environment.refresh_from_db()
        assert environment.agent_version_id == _a1(environment).id
        report = _get(auth_client, environment.id, agent_version_id=a2.id).json()
        assert report["validation"]["state"] == "validating"
        assert report["validation"]["job_id"] == validation["job_id"]
        assert report["answer"]["kind"] == "validating"

    def test_recheck_resets_a_failed_pairing(
        self, user, workspace, storage, auth_client
    ):
        environment = _environment(user, workspace, storage, "rd-api-reset")
        HarnessAssembledBundle._base_manager.filter(id=_row(environment).id).update(
            state="failed",
            object_key=None,
            error={"code": "certify_incomplete", "source": "validation"},
        )

        response = _recheck(auth_client, environment.id)

        assert response.status_code == 202, response.content
        assert response.json()["validation"]["state"] == "validating"
        assert _row(environment).state == "pending"

    def test_recheck_certifies_again_a_pairing_an_earlier_harness_checked(
        self, user, workspace, storage, auth_client
    ):
        environment, a2 = _with_a2(user, workspace, storage, "rd-api-harness")
        _made_by({"id": _row(environment).id}, harness_version="0.3.0")
        _certify(environment, storage, agent=a2)
        _made_by(
            {"job_id": environment.id, "agent_version_id": a2.id},
            harness_version="0.3.1",
        )

        response = _recheck(auth_client, environment.id)

        assert response.status_code == 202, response.content
        assert response.json()["validation"]["state"] == "validating"
        assert _row(environment).state == "pending"
        # The pairing the newer harness checked is reused, not checked again.
        again = _recheck(auth_client, environment.id, agent_version_id=str(a2.id))
        assert again.json()["validation"]["state"] == "ready"

    def test_recheck_is_unavailable_without_certifying(
        self, user, workspace, storage, auth_client, settings
    ):
        environment = _environment(user, workspace, storage, "rd-api-unavailable")
        settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
        jobs = HostedHarnessJob.no_workspace_objects.count()

        response = _recheck(auth_client, environment.id)

        assert response.status_code == 202, response.content
        assert response.json()["validation"] == {
            "state": "unavailable",
            "job_id": None,
            "purpose": "recheck",
            "finished_at": None,
            "error": None,
        }
        assert HostedHarnessJob.no_workspace_objects.count() == jobs

    def test_recheck_waits_for_a_failed_preflight(
        self, user, workspace, storage, auth_client
    ):
        environment, a2 = _with_a2(user, workspace, storage, "rd-api-preflight")
        HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=a2).update(
            preflight_status="failed"
        )
        jobs = HostedHarnessJob.no_workspace_objects.count()

        response = _recheck(auth_client, environment.id, agent_version_id=str(a2.id))

        assert response.status_code == 202, response.content
        assert response.json()["validation"]["state"] == "unavailable"
        assert HostedHarnessJob.no_workspace_objects.count() == jobs

    def test_run_header_shows_the_snapshot_it_was_created_with(
        self, user, workspace, storage, auth_client, django_capture_on_commit_callbacks
    ):
        environment = _environment(user, workspace, storage, "rd-api-header")
        _certify(environment, storage)
        run = _committed_run(environment, django_capture_on_commit_callbacks)
        _built(environment, contract=PRODUCTION_ONLY)

        header = auth_client.get(
            f"/simulate/v3/test-executions/{run.test_execution_id}/calls/"
        ).json()["execution"]

        assert header["capability_snapshot"] == run.capability_snapshot
        assert header["capability_snapshot"]["answer"]["kind"] == "ready"
        assert _get(auth_client, environment.id).json()["answer"]["kind"] == "blocked"

    def test_the_run_header_report_has_the_capabilities_report_s_shape(
        self, user, workspace, storage, auth_client, django_capture_on_commit_callbacks
    ):
        """The run dialog and the run header read one report: the run's kept snapshot carries every field and row
        field GET capabilities serves, less what only a selection adds, and an old snapshot reads the same way."""
        from simulate.serializers.harness_environment import (
            HarnessCapabilityReportSerializer,
        )

        environment = _environment(user, workspace, storage, "rd-api-shape")
        _certify(environment, storage)
        run = _committed_run(environment, django_capture_on_commit_callbacks)
        live = _get(auth_client, environment.id).json()

        def header():
            return auth_client.get(
                f"/simulate/v3/test-executions/{run.test_execution_id}/calls/"
            ).json()["execution"]["capability_snapshot"]

        selection_only = {"needed_by", "affected"}
        kept = header()
        assert set(kept) == set(live) - {"selection"}
        assert [set(row) for row in kept["rows"]] == [
            set(row) - selection_only for row in live["rows"]
        ]
        assert HarnessCapabilityReportSerializer(data=kept).is_valid()

        # A snapshot kept before workers and blockers were read serves them as the report does now.
        old = {
            key: value
            for key, value in run.capability_snapshot.items()
            if key not in ("workers", "blockers")
        }
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            capability_snapshot=old
        )
        assert set(header()) == set(kept)


class TestDoneWhen:
    def test_production_only_refund_tool_blocks_routing_then_goes_stale(
        self, user, workspace, storage, auth_client
    ):
        """A reference agent with a production-only refund tool: tool routing is
        Blocked with its reason and fix, every other row reads its real status; once
        the agent version changes the other rows turn Stale and routing stays Blocked.
        """
        environment, a2 = _with_a2(user, workspace, storage, "rd-done-when")
        _certify(environment, storage)
        _built(environment, contract=PRODUCTION_ONLY)

        body = _get(auth_client, environment.id).json()

        rows = _rows(body)
        routing = rows["tool_routing"]
        assert routing["status"] == "blocked"
        assert routing["reason_code"] == "production_only"
        assert routing["reason"] == production_only_reason("issue_refund")
        assert routing["fix"] == {
            "type": "production_only",
            "category": "agent_version",
            "target": "issue_refund",
            "action": "Upload a new agent version that serves issue_refund from its tools service, or remove it",
            "would": "issue_refund runs in the test world instead of reaching production",
            # Only a new agent version moves the tool off production: nothing to re-check.
            "recheck": None,
            "message": None,
        }
        assert {
            one: rows[one]["status"]
            for one in ("start", "message", "tool_discovery", "state", "reset")
        } == dict.fromkeys(
            ("start", "message", "tool_discovery", "state", "reset"), "supported"
        )
        assert body["answer"]["kind"] == "blocked"
        contract = HarnessCapabilityReportSerializer(data=body)
        assert contract.is_valid(), contract.errors
        assert body["counts"] == {
            "blocked": 1,
            "stale": 0,
            "untested": 8,
            "partial": 0,
            # Sub-agent evidence reads not applicable for an agent that declares no workers and showed none.
            "unavailable": 2,
            "supported": 5,
        }
        assert (rows["children"]["status"], rows["children"]["reason_code"]) == (
            "unavailable",
            "single_agent",
        )

        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            agent_version=a2
        )
        after = _get(auth_client, environment.id).json()

        assert after["pairing"]["agent_version"]["id"] == str(a2.id)
        # The other agent's evidence is Stale, but the contract still says the refund
        # tool reaches production: that holds whatever the agent.
        assert after["answer"]["kind"] == "blocked"
        routing = _rows(after)["tool_routing"]
        assert (routing["status"], routing["reason_code"]) == (
            "blocked",
            "production_only",
        )
        start = _rows(after)["start"]
        assert (start["status"], start["stale_because"]) == ("stale", "agent_version")


class TestReviewFollowUps:
    def test_a_gate_fix_names_the_gate_by_its_label(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "rd-gate-label")
        _certify(environment, storage, checks={**PASSED, "processes": "failed"})
        labels = {one.id: one.label for one in harness_readiness.CATALOGUE}

        fix = _rows(_report(environment))["message"]["fix"]

        assert fix["target"] == "start"
        assert fix["action"] == f"Fix {labels['start']} first"
        assert "start" not in fix["action"].replace(labels["start"], "")

    @pytest.mark.parametrize(
        ("code", "source", "state", "answer"),
        [
            ("authoring_runtime_validation_failed", "validation", "failed", "blocked"),
            ("authoring_runtime_validation_failed", None, "retry", "ready"),
            ("sandbox_disappeared", None, "retry", "ready"),
        ],
    )
    def test_only_a_check_that_ran_reads_a_failed_pairing(
        self, user, workspace, storage, code, source, state, answer
    ):
        environment = _environment(
            user, workspace, storage, f"rd-run-failed-{code[:8]}-{state}"
        )
        error = {"code": code} if source is None else {"code": code, "source": source}
        HarnessAssembledBundle._base_manager.filter(id=_row(environment).id).update(
            state="failed", object_key=None, error=error
        )
        _built(environment)

        report = _report(environment)

        assert report["validation"]["state"] == state
        shown = {"code": code}
        if state == "failed":
            shown["reason"] = "the agent did not pass this environment's checks"
            shown["fix"] = rules_module.pair_failed_fix(
                _pairing(environment), recheckable=True
            )
        assert report["validation"]["error"] == shown
        assert report["answer"]["kind"] == answer

    @pytest.mark.parametrize("source", ["validation", None])
    def test_the_answer_reads_pair_failed_only_when_the_run_gate_refuses(
        self, user, workspace, storage, source
    ):
        environment = _environment(user, workspace, storage, f"rd-gate-{source}")
        error = {"code": "certify_incomplete"}
        if source is not None:
            error["source"] = source
        HarnessAssembledBundle._base_manager.filter(id=_row(environment).id).update(
            state="failed", object_key=None, error=error
        )
        _built(environment)

        reason = _report(environment)["answer"]["reason_code"]
        try:
            _run(environment, key=f"gate-{source}")
            refused = None
        except HostedHarnessError as refusal:
            refused = refusal.code

        assert reason == refused

    def test_an_unreadable_archive_is_read_again_only_after_a_while(
        self, user, workspace, storage
    ):
        from simulate.services.harness_readiness import evidence

        environment = _environment(user, workspace, storage, "rd-archive-down")
        _certify(environment, storage)

        with patch.object(
            evidence.archives, "stream_members", side_effect=EOFError("truncated")
        ) as fetched:
            first = _report(environment)
            second = _report(environment)

        assert fetched.call_count == 1
        assert first["pairing"]["evidence"] == "pair_certificate"
        assert _rows(second)["tool_routing"]["targets"] == []

    def test_only_the_certification_files_are_read_off_the_archive_stream(
        self, storage
    ):
        import os

        from simulate.services.harness_readiness import evidence

        body = archives.pack_archive(
            {
                harness_readiness.TOOL_CERTIFICATION: json.dumps(
                    {"tools": TOOLS}
                ).encode(),
                harness_readiness.ACTION_CERTIFICATION: json.dumps(
                    {"actions": ACTIONS}
                ).encode(),
                evidence.TOOL_ROUTING: json.dumps(
                    {"tools": [], "unobserved": []}
                ).encode(),
                "zz/large.bin": os.urandom(2 * 1024 * 1024),
            }
        )
        # The archive's tail is lost: a full read fails, a streamed one never gets there.
        storage.objects["harness-sealed/stream/a.tar.gz"] = body[: len(body) // 2]

        files, readable = evidence._read_once("harness-sealed/stream/a.tar.gz")

        assert (files, readable) == (
            {
                "tools": TOOLS,
                "actions": ACTIONS,
                "routed": [],
                "unobserved": [],
                # No door files in this archive: each reads absent.
                **dict.fromkeys(
                    (
                        "worker_permissions",
                        "door_outcome",
                        "worker_limits",
                        "actions_to_tools",
                    )
                ),
                "door_unreadable": False,
            },
            True,
        )

    def test_certification_files_after_a_file_larger_than_the_read_limit_are_read(
        self, storage
    ):
        """A bundle member bigger than the certification read limit, sorted before the certification files, is
        streamed past, never kept, and the files after it are read in full."""
        import os

        from simulate.services.harness_readiness import evidence

        large = "a-large/world.bin"
        body = archives.pack_archive(
            {
                large: os.urandom(evidence._MAX_CERTIFICATION_BYTES + 1024),
                harness_readiness.TOOL_CERTIFICATION: json.dumps(
                    {"tools": TOOLS}
                ).encode(),
                harness_readiness.ACTION_CERTIFICATION: json.dumps(
                    {"actions": ACTIONS}
                ).encode(),
            }
        )
        storage.objects["harness-sealed/stream/large-first.tar.gz"] = body

        found = archives.stream_members(
            "harness-sealed/stream/large-first.tar.gz",
            {
                large,
                harness_readiness.TOOL_CERTIFICATION,
                harness_readiness.ACTION_CERTIFICATION,
            },
            evidence._MAX_CERTIFICATION_BYTES,
        )
        files, readable = evidence._read_once(
            "harness-sealed/stream/large-first.tar.gz"
        )

        assert large not in found
        assert json.loads(found[harness_readiness.TOOL_CERTIFICATION]) == {
            "tools": TOOLS
        }
        assert readable is True
        assert (files["tools"], files["actions"]) == (TOOLS, ACTIONS)

    def test_an_archive_without_the_certification_files_is_not_read_to_its_end(
        self, storage
    ):
        import io
        import os

        from simulate.services.harness_readiness import evidence

        body = archives.pack_archive(
            {
                "generic-harness/agent.json": b"{}",
                "zz/large.bin": os.urandom(2 * 1024 * 1024),
            }
        )
        read = []

        class Counted(io.BytesIO):
            def read(self, size=-1):
                chunk = super().read(size)
                read.append(len(chunk))
                return chunk

            def release_conn(self):
                pass

        # An older archive holds neither file: reading stops at the first member after
        # where they would sort, not at the archive's end.
        with patch.object(storage, "get_object", return_value=Counted(body)):
            files, readable = evidence._read_once("harness-sealed/stream/old.tar.gz")

        assert (files, readable) == (
            {
                "tools": [],
                "actions": [],
                "routed": [],
                "unobserved": [],
                # No door files in this archive: each reads absent.
                **dict.fromkeys(
                    (
                        "worker_permissions",
                        "door_outcome",
                        "worker_limits",
                        "actions_to_tools",
                    )
                ),
                "door_unreadable": False,
            },
            True,
        )
        assert sum(read) < len(body) // 4

    @pytest.mark.parametrize(
        "stored",
        [
            {"tools": [], "actions": [], "routed": [], "unobserved": []},
            ({"tools": []}, True, "extra"),
            "garbage",
        ],
    )
    def test_a_cached_reading_of_another_shape_is_read_again(self, storage, stored):
        import hashlib

        from simulate.services.harness_readiness import evidence

        key = "harness-sealed/stream/old-shape.tar.gz"
        storage.objects[key] = archives.pack_archive(
            {
                harness_readiness.TOOL_CERTIFICATION: json.dumps(
                    {"tools": TOOLS}
                ).encode(),
            }
        )
        cache_key = (
            "harness-readiness-certification:"
            + hashlib.sha256(key.encode()).hexdigest()
        )
        # What an earlier release could have left under the same key.
        cache.set(cache_key, stored)

        files, readable = evidence._read_once(key)

        assert readable is True
        assert files["tools"] == TOOLS
        cache.delete(cache_key)

    def test_a_stored_bundle_keeps_its_certification_files_on_its_row(
        self, user, workspace, storage
    ):
        """Under the production layout ``environment-bundle/`` sorts before the
        certification files, so streaming them reads the whole bundle first; a bundle
        stored now keeps them on its row and readiness never opens the archive."""
        import os

        from simulate.services.harness_readiness import evidence

        environment = _environment(user, workspace, storage, "rd-stored-files")
        pairing = _pairing(environment)
        sealed = {
            assembly.SEALED_MANIFEST: b'{"digest": "sha256:' + b"a" * 64 + b'"}',
            assembly.CERTIFICATE: json.dumps(
                {"checks": PASSED, "compiler": {"bundle_digest": "sha256:" + "a" * 64}}
            ).encode(),
            "environment-bundle/world.bin": os.urandom(1024 * 1024),
            harness_readiness.TOOL_CERTIFICATION: json.dumps({"tools": TOOLS}).encode(),
            harness_readiness.ACTION_CERTIFICATION: json.dumps(
                {"actions": ACTIONS}
            ).encode(),
        }
        HarnessAssembledBundle._base_manager.filter(job_id=environment.id).delete()
        bundle = assembly.seed_ready_bundle(
            HarnessAssembledBundle,
            job=environment,
            runtime=pairing.runtime,
            environment_version=pairing.environment_version,
            suite_version=pairing.suite_version,
            sealed=sealed,
            object_key="harness-sealed/stored/never-read.tar.gz",
            sha256="0" * 64,
            size=1,
        )

        assert bundle.certification_files == {
            "object_key": "harness-sealed/stored/never-read.tar.gz",
            # Stamped with the current files version, so readiness never reads it again.
            "files_version": assembly.CERTIFICATION_FILES_VERSION,
            "tools": TOOLS,
            "actions": ACTIONS,
            "routed": [],
            "unobserved": [],
            # No world door files in this sealed archive.
            **dict.fromkeys(
                (
                    "worker_permissions",
                    "door_outcome",
                    "worker_limits",
                    "actions_to_tools",
                )
            ),
            "door_unreadable": False,
        }
        with patch.object(evidence.archives, "stream_members") as streamed:
            read = evidence.read_evidence(pairing, bundle)
        streamed.assert_not_called()
        assert (read.source, read.tools, read.actions) == (
            "pair_certificate",
            TOOLS,
            ACTIONS,
        )

    def test_an_older_bundle_keeps_its_files_on_a_recheck_never_on_a_read(
        self, user, workspace, storage
    ):
        from simulate.services.harness_readiness import evidence
        from simulate.services.harness_readiness.evidence import (
            keep_certification_files,
        )

        environment = _environment(user, workspace, storage, "rd-backfill-files")
        _certify(environment, storage)
        cache.clear()

        before = _bundle(environment).certification_files
        first = _report(environment)
        bundle = _bundle(environment)
        # A read writes nothing: the row keeps its files only once a recheck runs.
        assert bundle.certification_files == before
        keep_certification_files(bundle, bundle.object_key)
        bundle.refresh_from_db()
        assert bundle.certification_files == {
            "object_key": bundle.object_key,
            "tools": TOOLS,
            "actions": ACTIONS,
            "routed": [
                {"tool": one["action"], "routed": True, "calls": 1}
                for one in ACTIONS
                if one["status"] in ("passed", "refused")
            ],
            "unobserved": [],
            **dict.fromkeys(
                (
                    "worker_permissions",
                    "door_outcome",
                    "worker_limits",
                    "actions_to_tools",
                )
            ),
            "door_unreadable": False,
            "files_version": assembly.CERTIFICATION_FILES_VERSION,
        }
        cache.clear()
        with patch.object(evidence.archives, "stream_members") as streamed:
            second = _report(environment)

        streamed.assert_not_called()
        assert _rows(second) == _rows(first)

    def test_a_second_reader_reads_unreadable_at_once_never_held_or_refused(
        self, user, workspace, storage, auth_client
    ):
        """While another request reads the archive, the readiness GET answers 200 with the
        pairing marked unreadable just now, which the Run dialog already shows."""
        import hashlib

        from simulate.services.harness_readiness import evidence

        environment = _environment(user, workspace, storage, "rd-busy-reader")
        _certify(environment, storage)
        bundle = _bundle(environment)
        HarnessAssembledBundle._base_manager.filter(id=bundle.id).update(
            certification_files=None
        )
        cache.clear()
        reading = (
            f"harness-readiness-certification:v{evidence._FILES_VERSION}:"
            + hashlib.sha256(bundle.object_key.encode()).hexdigest()
            + ":reading"
        )
        cache.add(reading, 1)
        try:
            with patch.object(evidence.archives, "stream_members") as streamed:
                response = auth_client.get(
                    f"/simulate/api/harness-environments/{environment.id}/capabilities/"
                )
        finally:
            cache.delete(reading)

        streamed.assert_not_called()
        assert response.status_code == 200, response.content
        body = response.json()
        body = body.get("result", body)
        assert body["pairing"]["evidence_unreadable"] is True

    def test_recheck_needs_build_usage_unless_already_certified(
        self, user, workspace, storage, auth_client
    ):
        from ee.usage.exceptions import UsageLimitExceeded
        from ee.usage.schemas.events import CheckResult

        environment, a2 = _with_a2(user, workspace, storage, "rd-api-usage")
        jobs = HostedHarnessJob.no_workspace_objects.count()
        refusal = UsageLimitExceeded(
            CheckResult(
                allowed=False, reason="out of credits", error_code="BUDGET_PAUSED"
            )
        )

        with patch(
            "simulate.services.harness_usage._require_harness_action",
            side_effect=refusal,
        ) as usage:
            refused = _recheck(auth_client, environment.id, agent_version_id=str(a2.id))
            ready = _recheck(auth_client, environment.id)

        assert refused.status_code == 402, refused.content
        assert usage.call_args.args == (
            str(environment.organization_id),
            "harness_authoring",
        )
        assert ready.status_code == 202, ready.content
        assert ready.json()["validation"]["state"] == "ready"
        assert HostedHarnessJob.no_workspace_objects.count() == jobs

    def test_another_workspace_cannot_read_or_recheck_the_environment(
        self, user, workspace, storage, auth_client
    ):
        from accounts.models import Workspace

        environment = _environment(user, workspace, storage, "rd-api-tenant")
        elsewhere = Workspace.objects.create(
            name="Other workspace",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        other_agent = AgentVersion.no_workspace_objects.create(
            agent_definition=_a1(environment).agent_definition,
            organization=environment.organization,
            workspace=elsewhere,
            description="elsewhere",
            commit_message="elsewhere",
            status="active",
        )

        picked = _get(auth_client, environment.id, agent_version_id=other_agent.id)
        auth_client.set_workspace(elsewhere)
        read = _get(auth_client, environment.id)
        rechecked = _recheck(auth_client, environment.id)

        assert picked.status_code == 422, picked.content
        assert picked.json()["error"] == "version_not_pickable"
        assert (read.status_code, rechecked.status_code) == (404, 404)


FAILED_PROBE = [
    {"action": "lookup_order", "status": "passed", "reason": ""},
    {"action": "issue_refund", "status": "failed", "reason": "no world"},
]
REJECTED_TOOL = [
    {"tool": "lookup_order", "availability": "certified", "reason": ""},
    {"tool": "issue_refund", "availability": "rejected", "reason": ""},
]


class TestRepairKinds:
    @pytest.mark.parametrize(
        ("row", "certificate", "fix_type", "category"),
        [
            (
                "start",
                {"checks": {**PASSED, "processes": "failed"}},
                "start",
                "startup",
            ),
            (
                "message",
                {"checks": {**PASSED, "chat_ingress": "failed"}},
                "message",
                "message_mapping",
            ),
            (
                "tool_discovery",
                {"checks": {**PASSED, "tool_contract": "1/2"}, "tools": REJECTED_TOOL},
                "tool_discovery",
                "tool_routing",
            ),
            (
                "tool_routing",
                {
                    "checks": {**PASSED, "action_behavior": "1/2"},
                    "actions": FAILED_PROBE,
                },
                "tool_routing",
                "tool_routing",
            ),
            (
                "state",
                {"checks": {**PASSED, "schema_and_seed": "failed"}},
                "state",
                "evidence",
            ),
            (
                "reset",
                {"checks": {**PASSED, "reset_equivalence": "failed"}},
                "reset",
                "evidence",
            ),
            (
                "message",
                {"checks": {**PASSED, "processes": "failed"}},
                "gate",
                "startup",
            ),
            (
                "tool_routing",
                {"checks": {**PASSED, "tool_contract": "1/2"}, "tools": REJECTED_TOOL},
                "gate",
                "tool_routing",
            ),
        ],
    )
    def test_fix_category_per_row(
        self, user, workspace, storage, row, certificate, fix_type, category
    ):
        environment = _environment(
            user, workspace, storage, f"rd-kind-{row[:6]}-{fix_type[:4]}"
        )
        _certify(environment, storage, **certificate)

        fix = _rows(_report(environment))[row]["fix"]

        assert (fix["type"], fix["category"]) == (fix_type, category)

    def test_preflight_fix_is_startup_and_recheck_has_no_kind(
        self, user, workspace, storage
    ):
        environment, a2 = _with_a2(user, workspace, storage, "rd-kind-preflight")
        _built(environment)
        HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=a2).update(
            preflight_status="pending"
        )

        rows = _rows(_report(environment, a2))

        assert (rows["start"]["fix"]["type"], rows["start"]["fix"]["category"]) == (
            "preflight",
            "startup",
        )
        assert (rows["message"]["fix"]["type"], rows["message"]["fix"]["category"]) == (
            "recheck",
            None,
        )


class TestConsequence:
    def test_every_row_has_a_consequence(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "rd-consequence")
        _certify(
            environment,
            storage,
            checks={**PASSED, "action_behavior": "1/2"},
            actions=FAILED_PROBE,
        )

        report = _report(environment)

        rows = _rows(report)
        assert all(row["consequence"] for row in report["rows"])
        assert rows["tool_routing"]["consequence"] == (
            "Cases that use issue_refund cannot run until it is routed to the test world"
        )
        assert rows["reset"]["consequence"] == (
            "Every trial starts from the same starting point, agent included"
        )
        assert rows["audio"]["consequence"] == (
            "Audio checks do not apply to a chat connection"
        )
        assert rows["browser"]["consequence"].startswith("No check measures this yet")
        assert report["rules_version"] == catalogue_module.RULES_VERSION
        HarnessCapabilityReportSerializer(data=report).is_valid(raise_exception=True)

    @pytest.mark.parametrize(
        ("where", "consequence"),
        [
            (
                "sandbox",
                "The agent starts in the test sandbox, so every case can begin",
            ),
            (
                "remote",
                "The agent runs on its own side and its start checks passed, so every"
                " case can begin",
            ),
            (
                "provider",
                "The agent runs on its own side and its start checks passed, so every"
                " case can begin",
            ),
        ],
    )
    def test_start_consequence_by_connection(
        self, user, workspace, storage, where, consequence
    ):
        environment, a2 = _with_a2(user, workspace, storage, f"rd-start-{where}")
        runtimes = HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version=a2
        )
        if where == "provider":
            runtimes.update(source_kind="provider")
        elif where == "remote":
            runtime = runtimes.get()
            runtime.agent_payload = {
                **(runtime.agent_payload or {}),
                "source_access": {"kind": "remote"},
            }
            runtime.save(update_fields=["agent_payload"])
        _certify(environment, storage, agent=a2)

        start = _rows(_report(environment, a2))["start"]

        assert start["status"] == "supported"
        assert start["consequence"] == consequence

    def test_an_agent_without_a_side_row_starts_in_our_sandbox(self):
        from simulate.services.harness_readiness.rules import consequence

        row = {
            "id": "start",
            "measured": True,
            "status": "supported",
            "reason_code": None,
        }
        assert consequence({**row, "targets": []}, None) == (
            "The agent starts in the test sandbox, so every case can begin"
        )

    def test_reset_consequence_by_connection(self, user, workspace, storage):
        environment, a2 = _with_a2(user, workspace, storage, "rd-consequence-reset")
        HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=a2).update(
            source_kind="provider"
        )
        _certify(environment, storage, agent=a2)
        rows = _rows(_report(environment, a2))
        assert rows["reset"]["consequence"] == (
            "World resets: the agent may remember earlier attempts"
        )

        _certify(
            environment,
            storage,
            agent=a2,
            checks={
                **PASSED,
                "schema_and_seed": "not_applicable",
                "reset_equivalence": "not_applicable",
                "world_isolation": "not_applicable",
            },
        )
        reset = _rows(_report(environment, a2))["reset"]
        assert reset["status"] == "unavailable"
        assert reset["consequence"] == (
            "No starting records of ours to reset for this connection"
        )


def _stopped(
    environment, *, key, verified=True, agent=None, certify_only=False, sandbox=True
):
    """A run of the defaults (or a validation job) that was stopped after its sandbox
    started; ``verified`` when our cleanup saw the sandbox gone."""
    from django.utils import timezone

    from simulate.models import HostedHarnessAttempt
    from simulate.services.hosted_harness import register_attempt

    job = _run(environment, key=key)
    payload = dict(job.payload)
    if certify_only:
        payload["metadata"] = {**(payload.get("metadata") or {}), "certify_only": True}
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        agent_version=agent or environment.agent_version,
        payload=payload,
        cancel_requested_at=timezone.now(),
        cancel_reason="user_canceled",
    )
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example"
    ).attempt
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        provider_ref=f"sandbox-{key}" if sandbox else "",
        cleanup_verified_at=timezone.now() if verified else None,
    )
    return job


class TestCancel:
    def test_a_sandboxed_agent_stopped_and_cleaned_up_is_supported(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "rd-cancel-sandbox")
        _certify(environment, storage)
        _stopped(environment, key="stop")

        cancel = _rows(_report(environment))["cancel"]

        assert (cancel["status"], cancel["reason_code"]) == ("supported", None)
        assert [one["check"] for one in cancel["evidence"]] == [
            "stop_requested",
            "sandbox_absent",
        ]
        assert cancel["checked_at"] and cancel["fix"] is None
        assert cancel["consequence"].startswith("A Stop ends the agent")

    @pytest.mark.parametrize(
        ("access", "where"),
        [({"source_access": {"kind": "remote"}}, "remote"), (None, "provider")],
    )
    def test_an_agent_outside_our_sandbox_stays_partial_after_a_stop(
        self, user, workspace, storage, access, where
    ):
        environment, a2 = _with_a2(user, workspace, storage, f"rd-cancel-{where}")
        if access is None:
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version=a2
            ).update(source_kind="provider")
        else:
            runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
                agent_version=a2
            )
            runtime.agent_payload = {**(runtime.agent_payload or {}), **access}
            runtime.save(update_fields=["agent_payload"])
        _certify(environment, storage, agent=a2)
        _stopped(environment, key="stop", agent=a2)

        report = _report(environment, a2)
        cancel = _rows(report)["cancel"]

        assert (cancel["status"], cancel["reason_code"]) == (
            "partial",
            "stop_unconfirmed",
        )
        expected = {
            "remote": "Stopping ends our side; the agent may keep running on its own side",
            "provider": "Stopping ends our side of the call; the provider may keep the"
            " call open and charge for it",
        }[where]
        assert cancel["consequence"] == expected
        assert report["answer"]["kind"] == "ready"
        assert report["answer"]["worst"] == "partial"

    def test_a_provider_agent_whose_call_ended_after_a_stop_is_supported(
        self, user, workspace, storage
    ):
        from simulate.services.harness_cancel import record_confirmation

        environment, a2 = _with_a2(user, workspace, storage, "rd-cancel-ended")
        HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=a2).update(
            source_kind="provider"
        )
        _certify(environment, storage, agent=a2)
        job = _stopped(environment, key="stop", agent=a2)
        record_confirmation(
            job.id, HostedHarnessJob.CancelConfirmation.PROVIDER_CALL_ENDED
        )

        cancel = _rows(_report(environment, a2))["cancel"]

        assert (cancel["status"], cancel["reason_code"]) == ("supported", None)
        assert [one["check"] for one in cancel["evidence"]] == [
            "stop_requested",
            "sandbox_absent",
            "provider_call_ended",
        ]
        assert cancel["consequence"] == (
            "A Stop ends the provider's call too, so a stopped run spends nothing more"
        )

    def test_a_stop_whose_cleanup_failed_is_partial_with_its_own_consequence(
        self, user, workspace, storage
    ):
        from simulate.services.harness_cancel import record_confirmation

        environment = _environment(user, workspace, storage, "rd-cancel-failed")
        _certify(environment, storage)
        job = _stopped(environment, key="stop", verified=False)
        record_confirmation(job.id, HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED)

        cancel = _rows(_report(environment))["cancel"]

        assert (cancel["status"], cancel["reason_code"]) == (
            "partial",
            "cleanup_failed",
        )
        assert [one["check"] for one in cancel["evidence"]] == [
            "stop_requested",
            "cleanup_failed",
        ]
        assert cancel["consequence"] == (
            "The last stop wasn't confirmed (cleanup failed); the agent may keep running"
        )

    def _provider_agent(self, user, workspace, storage, key, **payload):
        environment, a2 = _with_a2(user, workspace, storage, key)
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=a2)
        runtime.source_kind = "provider"
        runtime.agent_payload = {**(runtime.agent_payload or {}), **payload}
        runtime.save(update_fields=["source_kind", "agent_payload"])
        _certify(environment, storage, agent=a2)
        return environment, a2

    @pytest.mark.parametrize("recorded", ["unchecked_no_key", "provider_unchecked"])
    def test_a_stop_the_provider_could_not_be_checked_on_stays_untested(
        self, user, workspace, storage, recorded
    ):
        from simulate.services.harness_cancel import record_confirmation

        environment, a2 = self._provider_agent(
            user, workspace, storage, f"rd-cancel-{recorded}", connector="vapi"
        )
        job = _stopped(environment, key="stop", agent=a2)
        record_confirmation(job.id, recorded)

        cancel = _rows(_report(environment, a2))["cancel"]

        assert (cancel["status"], cancel["reason_code"]) == (
            "untested",
            "provider_unchecked",
        )
        assert cancel["consequence"] == (
            "Not measured yet: we couldn't check with Vapi that the last stop's calls"
            " ended"
        )

    def test_a_livekit_agent_stopped_and_confirmed_reads_like_a_code_agent(
        self, user, workspace, storage
    ):
        from simulate.services.harness_cancel import record_confirmation

        environment, a2 = self._provider_agent(
            user, workspace, storage, "rd-cancel-livekit", connector="livekit"
        )
        job = _stopped(environment, key="stop", agent=a2)
        record_confirmation(
            job.id, HostedHarnessJob.CancelConfirmation.PROVIDER_CALL_ENDED
        )

        rows = _rows(_report(environment, a2))

        assert rows["cancel"]["status"] == "supported"
        assert rows["cancel"]["consequence"].startswith(
            "A Stop ends the agent with its test sandbox"
        )
        assert rows["reset"]["status"] == "supported"

    def test_a_connect_only_live_system_cannot_be_reset(self, user, workspace, storage):
        environment, a2 = self._provider_agent(
            user,
            workspace,
            storage,
            "rd-reset-live",
            connector="vapi",
            mode="connect_only",
        )

        reset = _rows(_report(environment, a2))["reset"]

        assert (reset["status"], reset["reason_code"]) == ("unavailable", "live_system")
        assert reset["consequence"] == "A live system isn't assumed resettable"

    def test_a_stop_the_provider_did_not_confirm_is_partial_naming_the_provider(
        self, user, workspace, storage
    ):
        gave_up = "provider_call_open"
        consequence = (
            "On the last stop, Vapi didn't confirm every call ended; an open call"
            " keeps charging"
        )
        from simulate.services.harness_cancel import record_confirmation

        environment, a2 = _with_a2(user, workspace, storage, f"rd-cancel-{gave_up}")
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=a2)
        runtime.source_kind = "provider"
        runtime.agent_payload = {**(runtime.agent_payload or {}), "connector": "vapi"}
        runtime.save(update_fields=["source_kind", "agent_payload"])
        _certify(environment, storage, agent=a2)
        job = _stopped(environment, key="stop", agent=a2)
        record_confirmation(job.id, gave_up)

        cancel = _rows(_report(environment, a2))["cancel"]

        assert (cancel["status"], cancel["reason_code"]) == ("partial", gave_up)
        assert [one["check"] for one in cancel["evidence"]] == [
            "stop_requested",
            "sandbox_absent",
            gave_up,
        ]
        assert cancel["consequence"] == consequence

    def test_a_provider_agent_never_stopped_is_untested_naming_the_provider(
        self, user, workspace, storage
    ):
        environment, a2 = _with_a2(user, workspace, storage, "rd-cancel-untested")
        runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=a2)
        runtime.source_kind = "provider"
        runtime.agent_payload = {**(runtime.agent_payload or {}), "connector": "retell"}
        runtime.save(update_fields=["source_kind", "agent_payload"])
        _certify(environment, storage, agent=a2)

        cancel = _rows(_report(environment, a2))["cancel"]

        assert cancel["status"] == "untested"
        assert cancel["consequence"] == (
            "Not measured until you stop a run; until then a stop may not end the"
            " Retell call"
        )

    def test_no_stop_yet_is_untested_with_the_connection_consequence(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "rd-cancel-none")
        _certify(environment, storage)

        report = _report(environment)
        cancel = _rows(report)["cancel"]

        assert (cancel["status"], cancel["reason_code"]) == (
            "untested",
            "stop_not_observed",
        )
        assert cancel["consequence"].startswith("Stopping ends the agent with its test")
        assert report["answer"] == {
            "kind": "ready",
            "worst": "supported",
            "reason_code": None,
        }

    def test_a_stop_still_cleaning_up_is_partial_never_supported(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "rd-cancel-pending")
        _certify(environment, storage)
        _stopped(environment, key="stop", verified=False)

        cancel = _rows(_report(environment))["cancel"]

        assert (cancel["status"], cancel["reason_code"]) == (
            "partial",
            "stop_unconfirmed",
        )

    def test_a_validation_stop_and_another_versions_stop_are_ignored(
        self, user, workspace, storage
    ):
        environment, a2 = _with_a2(user, workspace, storage, "rd-cancel-ignored")
        _certify(environment, storage)
        _stopped(environment, key="other", agent=a2)
        _stopped(environment, key="check", certify_only=True)

        cancel = _rows(_report(environment))["cancel"]

        assert cancel["status"] == "untested"

    def test_a_stop_before_any_sandbox_proves_nothing(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "rd-cancel-early")
        _certify(environment, storage)
        _stopped(environment, key="early", sandbox=False)

        assert _rows(_report(environment))["cancel"]["status"] == "untested"

    def test_a_stop_with_no_sandbox_ref_recorded_proves_nothing(
        self, user, workspace, storage
    ):
        from simulate.models import HostedHarnessAttempt

        environment = _environment(user, workspace, storage, "rd-cancel-null")
        _certify(environment, storage)
        job = _stopped(environment, key="null")
        HostedHarnessAttempt.no_workspace_objects.filter(job=job).update(
            provider_ref=None
        )

        assert _rows(_report(environment))["cancel"]["status"] == "untested"

    def test_a_stopped_build_of_the_agent_is_not_a_stop_of_a_run(
        self, user, workspace, storage
    ):
        from django.utils import timezone

        from simulate.models import HostedHarnessAttempt
        from simulate.services.hosted_harness import register_attempt

        environment = _environment(user, workspace, storage, "rd-cancel-build")
        _certify(environment, storage)
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            cancel_requested_at=timezone.now(), cancel_reason="user_canceled"
        )
        attempt = register_attempt(
            environment.id, endpoint_base_url="https://platform.example"
        ).attempt
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
            provider_ref="sandbox-build", cleanup_verified_at=timezone.now()
        )

        assert _rows(_report(environment))["cancel"]["status"] == "untested"

    def test_cancel_is_needed_by_no_case(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "rd-cancel-needs")
        _certify(environment, storage)

        report = harness_readiness.selection_report(
            _pairing(environment), keys=None, trials=1
        )

        assert _rows(report)["cancel"]["needed_by"] == 0


WORLD = {
    "tools": [
        {"name": "lookup_order", "args": ["order_id"]},
        {"name": "issue_refund", "args": ["order_id", "amount"]},
    ]
}


def _tool(name, *arguments):
    return {
        "name": name,
        "description": None,
        "kind": "builtin",
        "parameters": {
            "type": "object",
            "properties": {argument: {} for argument in arguments},
            "required": list(arguments),
        },
        "endpoint": None,
    }


SAME_TOOLS = (
    _tool("lookup_order", "order_id"),
    _tool("issue_refund", "order_id", "amount"),
)


class TestAgentGap:
    """A case: E1 built with A1, then A2 brings a tool E1 does not offer."""

    def test_a_tool_the_world_lacks_blocks_before_and_after_a_check(
        self, user, workspace, storage
    ):
        environment, a2 = _with_a2(
            user,
            workspace,
            storage,
            "rd-gap-world",
            tools=(*SAME_TOOLS, _tool("send_email", "to", "body")),
        )
        _built(environment, contract=WORLD)

        for certified in (False, True):
            if certified:
                _certify(environment, storage, agent=a2)
            report = _report(environment, a2)
            discovery = _rows(report)["tool_discovery"]

            assert (discovery["status"], discovery["reason_code"]) == (
                "blocked",
                "tool_not_in_world",
            )
            assert discovery["targets"] == [
                {"kind": "agent_tool", "name": "send_email", "result": "failed"}
            ]
            assert discovery["fix"] == {
                "type": "tool_not_in_world",
                "category": "tool_routing",
                "target": "send_email",
                "action": "Rebuild this environment from this agent version so the"
                " test world has send_email, or test this agent version in an"
                " environment that has it",
                "would": "send_email is simulated in the test world and its check passes",
                "recheck": None,
                "message": None,
            }
            assert discovery["consequence"].startswith(
                "In a run, send_email would reach outside the test world"
            )
            assert report["answer"]["kind"] == "blocked"
            assert report["pairing"]["agent_tools"] == {"read": True, "count": 3}
            HarnessCapabilityReportSerializer(data=report).is_valid(
                raise_exception=True
            )

    def test_a_changed_signature_blocks_routing_on_that_tool(
        self, user, workspace, storage
    ):
        environment, a2 = _with_a2(
            user,
            workspace,
            storage,
            "rd-gap-signature",
            tools=(
                _tool("lookup_order", "order_id"),
                _tool("issue_refund", "order_id", "amount", "reason"),
            ),
        )
        _built(environment, contract=WORLD)
        _certify(environment, storage, agent=a2)

        report = _report(environment, a2)
        rows = _rows(report)

        assert rows["tool_discovery"]["status"] == "supported"
        routing = rows["tool_routing"]
        assert (routing["status"], routing["reason_code"], routing["targets"]) == (
            "blocked",
            "tool_signature_changed",
            [{"kind": "tool", "name": "issue_refund", "result": "failed"}],
        )
        assert (routing["fix"]["type"], routing["fix"]["target"]) == (
            "tool_signature_changed",
            "issue_refund",
        )
        assert report["answer"]["kind"] == "blocked"

    def test_an_extra_optional_argument_is_no_signature_change(
        self, user, workspace, storage
    ):
        refund = _tool("issue_refund", "order_id", "amount", "note")
        refund["parameters"]["required"] = ["order_id", "amount"]
        environment, a2 = _with_a2(
            user,
            workspace,
            storage,
            "rd-gap-optional",
            tools=(_tool("lookup_order", "order_id"), refund),
        )
        _built(environment, contract=WORLD)
        _certify(environment, storage, agent=a2)

        routing = _rows(_report(environment, a2))["tool_routing"]

        assert routing["reason_code"] != "tool_signature_changed"
        assert routing["status"] != "blocked"

    def test_a_world_tool_the_agent_lacks_blocks_the_cases_that_use_it(
        self, user, workspace, storage
    ):
        environment, a2 = _with_a2(
            user,
            workspace,
            storage,
            "rd-gap-agent",
            tools=(_tool("lookup_order", "order_id"),),
        )
        _built(environment, contract=WORLD)
        _certify(environment, storage, agent=a2)

        discovery = _rows(_report(environment, a2))["tool_discovery"]

        assert (discovery["status"], discovery["reason_code"]) == (
            "blocked",
            "tool_not_in_agent",
        )
        assert discovery["targets"] == [
            {"kind": "tool", "name": "issue_refund", "result": "failed"}
        ]
        assert discovery["fix"]["action"] == (
            "Give this agent version issue_refund, or pick an agent version that has it"
        )

    def test_an_unread_version_is_untested_with_a_recheck(
        self, user, workspace, storage
    ):
        environment, a2 = _with_a2(
            user, workspace, storage, "rd-gap-unread", tools=None
        )
        _built(environment, contract=WORLD)
        _certify(environment, storage, agent=a2)

        report = _report(environment, a2)
        discovery = _rows(report)["tool_discovery"]

        assert (discovery["status"], discovery["reason_code"]) == (
            "untested",
            "agent_tools_unread",
        )
        assert discovery["fix"] == {
            "type": "agent_tools_unread",
            "category": "startup",
            "target": None,
            "action": "Re-check to read this agent's tools",
            "would": "This agent's tools are compared with the environment's",
            "recheck": {
                "scope": "pair",
                "method": "POST",
                "path": f"{BASE}/{environment.id}/capabilities/recheck/",
            },
            "message": None,
        }
        assert report["pairing"]["agent_tools"] == {"read": False, "count": 0}
        assert report["answer"]["kind"] == "unchecked"

    def test_an_unread_provider_agent_offers_no_recheck_that_cannot_read_it(
        self, user, workspace, storage
    ):
        environment, a2 = _with_a2(
            user, workspace, storage, "rd-gap-unread-provider", tools=None
        )
        HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=a2).update(
            source_kind="provider"
        )
        _built(environment, contract=WORLD)
        _certify(environment, storage, agent=a2)

        discovery = _rows(_report(environment, a2))["tool_discovery"]

        assert discovery["reason_code"] == "agent_tools_unread"
        assert discovery["fix"] is None

    def test_rechecking_a_certified_unread_version_reads_it_and_is_metered(
        self, user, workspace, storage, auth_client
    ):
        from ee.usage.exceptions import UsageLimitExceeded
        from ee.usage.schemas.events import CheckResult

        environment, a2 = _with_a2(
            user, workspace, storage, "rd-gap-unread-recheck", tools=None
        )
        _built(environment, contract=WORLD)
        _certify(environment, storage, agent=a2)
        refusal = UsageLimitExceeded(
            CheckResult(
                allowed=False, reason="out of credits", error_code="BUDGET_PAUSED"
            )
        )

        with patch(
            "simulate.services.harness_usage._require_harness_action",
            side_effect=refusal,
        ):
            refused = _recheck(auth_client, environment.id, agent_version_id=str(a2.id))
        started = _recheck(auth_client, environment.id, agent_version_id=str(a2.id))

        assert refused.status_code == 402, refused.content
        assert started.status_code == 202, started.content
        validation = started.json()["validation"]
        assert validation["state"] == "validating"
        job = HostedHarnessJob.no_workspace_objects.get(id=validation["job_id"])
        assert job.payload["metadata"]["agent_reading"] == "only"

    def test_a_certified_pair_reads_checking_while_its_tools_are_read(
        self, user, workspace, storage, auth_client
    ):
        environment, a2 = _with_a2(
            user, workspace, storage, "rd-gap-unread-checking", tools=None
        )
        _built(environment, contract=WORLD)
        _certify(environment, storage, agent=a2)
        before = _get(auth_client, environment.id, agent_version_id=str(a2.id)).json()

        started = _recheck(auth_client, environment.id, agent_version_id=str(a2.id))
        during = _get(auth_client, environment.id, agent_version_id=str(a2.id)).json()
        HostedHarnessJob.no_workspace_objects.filter(
            id=started.json()["validation"]["job_id"]
        ).update(state=HostedHarnessJob.State.COMPLETED)
        after = _get(auth_client, environment.id, agent_version_id=str(a2.id)).json()

        assert before["validation"]["state"] == "ready"
        # The run gate refuses the pair while the reading runs; the report says so.
        assert during["validation"]["state"] == "validating"
        assert during["validation"]["job_id"] == started.json()["validation"]["job_id"]
        assert during["answer"]["kind"] == "validating"
        # The cached report is not served once the check ends.
        assert after["validation"]["state"] == "ready"
        assert after["answer"]["kind"] != "validating"

    def test_the_same_tools_leave_the_certificate_reading(
        self, user, workspace, storage
    ):
        environment, a2 = _with_a2(
            user, workspace, storage, "rd-gap-same", tools=SAME_TOOLS
        )
        _built(environment, contract=WORLD)
        _certify(environment, storage, agent=a2)

        report = _report(environment, a2)

        assert {
            row["status"]
            for row in report["rows"]
            if row["measured"] and row["id"] != "cancel"
        } == {"supported"}
        assert report["answer"]["kind"] == "ready"

    def test_the_agent_the_environment_was_built_with_is_not_compared(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "rd-gap-built-with")
        _built(environment, contract=WORLD)
        _certify(environment, storage)

        report = _report(environment)

        assert report["pairing"]["agent_tools"]["read"] is False
        assert _rows(report)["tool_discovery"]["status"] == "supported"

    def test_a_changed_signature_keeps_the_actions_a_failed_pair_named(
        self, user, workspace, storage
    ):
        environment, a2 = _with_a2(
            user,
            workspace,
            storage,
            "rd-gap-named",
            tools=(_tool("lookup_order", "id"), SAME_TOOLS[1]),
        )
        _built(environment, contract=WORLD)
        _certify(environment, storage, agent=a2)
        HarnessAssembledBundle._base_manager.filter(
            id=_bundle(environment, a2).id
        ).update(
            state="failed",
            object_key=None,
            error={
                "code": "authoring_runtime_validation_failed",
                "source": "validation",
                "failed_actions": [{"action": "issue_refund", "reason": "live"}],
            },
        )

        routing = _rows(_report(environment, a2))["tool_routing"]

        assert routing["reason_code"] == "tool_signature_changed"
        assert routing["targets"] == [
            {"kind": "tool", "name": "lookup_order", "result": "failed"},
            {"kind": "action", "name": "issue_refund", "result": "failed"},
        ]
        assert routing["reason"].endswith("failed its check: issue_refund")

    def test_a_measured_failure_naming_no_tool_keeps_the_gap_holding_every_case(self):
        from simulate.services.harness_readiness.catalogue import Reading, targets
        from simulate.services.harness_readiness.rules import _with_measured

        gap = Reading(
            "failed",
            "tool_signature_changed",
            "Takes other arguments in this environment: issue_refund",
            targets("tool", ["issue_refund"], "failed"),
        )
        measured = Reading("failed", "action_failed", "1 of 2 tool checks passed")

        merged = _with_measured(gap, measured)

        assert (merged.finding, merged.reason_code, merged.targets) == (
            "failed",
            "tool_signature_changed",
            [],
        )
        assert merged.reason.endswith("; 1 of 2 tool checks passed")


def _copy_version(version, **fields):
    """A new version of ``version``'s piece after it: ``fields`` override its own."""
    model = type(version)
    copy = model._base_manager.get(id=version.id)
    copy.pk = uuid.uuid4()
    copy.id = copy.pk
    copy.parent_id = version.id
    copy.version_number = (version.version_number or 0) + 1
    copy.hash = "sha256:" + uuid.uuid4().hex * 2
    if hasattr(copy, "certify_hash"):
        # Another scenario set certifies into another pair bundle.
        copy.certify_hash = "sha256:" + uuid.uuid4().hex * 2
    for name, value in fields.items():
        setattr(copy, name, value)
    copy.save()
    return copy


def _with_revisions(version, revisions):
    type(version)._base_manager.filter(id=version.id).update(
        documents={**(version.documents or {}), "authoring_revisions": revisions}
    )
    version.refresh_from_db()
    return version


def _pinned(environment, **versions):
    import dataclasses

    return dataclasses.replace(_pairing(environment), **versions)


class TestStaleVersions:
    """An edit saves a new environment or suite version without certifying it."""

    def _built_once(self, user, workspace, storage, key):
        environment = _environment(user, workspace, storage, key)
        _built(environment)
        _with_revisions(
            environment.environment_version, ["sha256:build", "sha256:edit"]
        )
        _with_revisions(environment.suite_version, ["sha256:build"])
        environment.refresh_from_db()
        return environment

    def test_an_edited_environment_version_reads_its_parents_certificate_as_stale(
        self, user, workspace, storage
    ):
        environment = self._built_once(user, workspace, storage, "rd-stale-env")
        parent = environment.environment_version
        documents = dict(parent.documents)
        documents["stage_outputs"] = []
        edited = _copy_version(parent, documents=documents)

        report = harness_readiness.readiness_report(
            _pinned(environment, environment_version=edited)
        )
        start = _rows(report)["start"]

        assert report["pairing"]["evidence"] == "build_certificate"
        assert (start["status"], start["reason_code"], start["stale_because"]) == (
            "stale",
            "environment_changed",
            "environment_version",
        )
        assert start["was"] == "supported"
        assert start["reason"] == (
            f"Checked with environment version v{parent.version_number}; these versions"
            f" use v{edited.version_number}"
        )
        assert start["fix"]["type"] == "recheck"
        assert report["answer"]["kind"] == "stale"

    def test_an_edited_suite_version_reads_the_build_certificate_as_stale(
        self, user, workspace, storage
    ):
        environment = self._built_once(user, workspace, storage, "rd-stale-suite")
        edited = _copy_version(environment.suite_version)
        _with_revisions(edited, ["sha256:edit"])

        report = harness_readiness.readiness_report(
            _pinned(environment, suite_version=edited)
        )
        reset = _rows(report)["reset"]

        assert (reset["status"], reset["reason_code"], reset["stale_because"]) == (
            "stale",
            "suite_changed",
            "suite_version",
        )
        assert reset["was"] == "supported"
        assert f"suite version v{edited.version_number}" in reset["reason"]

    def test_the_versions_the_certificate_was_made_with_are_not_stale(
        self, user, workspace, storage
    ):
        environment = self._built_once(user, workspace, storage, "rd-stale-none")
        HarnessAssembledBundle._base_manager.filter(job_id=environment.id).delete()

        report = harness_readiness.readiness_report(_pairing(environment))

        assert report["pairing"]["evidence"] == "build_certificate"
        assert not [row for row in report["rows"] if row["status"] == "stale"]

    def test_unrecorded_revisions_never_make_a_suite_stale(
        self, user, workspace, storage
    ):
        environment = self._built_once(user, workspace, storage, "rd-stale-unknown")
        _with_revisions(environment.environment_version, [])
        edited = _copy_version(environment.suite_version)
        _with_revisions(edited, ["sha256:edit"])

        report = harness_readiness.readiness_report(
            _pinned(environment, suite_version=edited)
        )

        assert not [row for row in report["rows"] if row["status"] == "stale"]

    def test_a_pairings_own_certificate_is_never_stale_on_versions(
        self, user, workspace, storage
    ):
        environment = self._built_once(user, workspace, storage, "rd-stale-own")
        _with_revisions(environment.suite_version, ["sha256:other"])

        report = harness_readiness.readiness_report(_pairing(environment))

        assert report["pairing"]["evidence"] == "pair_certificate"
        assert not [row for row in report["rows"] if row["status"] == "stale"]


def _made_by(bundle_filter, **runtime):
    """Record on the matching bundles' certificates what made them."""
    for bundle in HarnessAssembledBundle._base_manager.filter(**bundle_filter):
        certificate = dict(bundle.certificate or {})
        certificate["runtime"] = {
            "validation_attempts": 1,
            **(certificate.get("runtime") or {}),
            **runtime,
        }
        HarnessAssembledBundle._base_manager.filter(id=bundle.id).update(
            certificate=certificate
        )


def _built_by(environment, **runtime):
    """Record on the default environment version's build certificate what made it."""
    version = environment.environment_version
    documents = dict(version.documents or {})
    outputs = []
    for one in documents.get("stage_outputs") or []:
        if one.get("kind") == "certification":
            data = dict(one["data"])
            data["certificate"] = {
                **data["certificate"],
                "runtime": {"validation_attempts": 1, **runtime},
            }
            one = {**one, "data": data}
        outputs.append(one)
    documents["stage_outputs"] = outputs
    HarnessEnvironmentVersion.no_workspace_objects.filter(id=version.id).update(
        documents=documents
    )
    environment.refresh_from_db()


class TestStale:
    """A certificate made by an earlier harness, or with other framework versions."""

    def test_a_harness_release_after_the_check_reads_stale(
        self, user, workspace, storage
    ):
        environment, a2 = _with_a2(user, workspace, storage, "rd-harness")
        _certify(environment, storage)
        _made_by({"job_id": environment.id}, harness_version="0.3.0")
        # A later check, of another agent version, ran on the newer harness.
        _certify(environment, storage, agent=a2)
        _made_by(
            {"job_id": environment.id, "agent_version_id": a2.id},
            harness_version="0.3.1",
        )

        report = _report(environment)
        start = _rows(report)["start"]

        assert report["pairing"]["evidence"] == "pair_certificate"
        assert (start["status"], start["reason_code"], start["stale_because"]) == (
            "stale",
            "harness_changed",
            "harness_version",
        )
        assert start["was"] == "supported"
        assert start["reason"] == "Checked with test release 0.3.0; runs now use 0.3.1"
        # Checking the pairing again certifies it on the harness runs use now.
        assert start["fix"]["type"] == "recheck"
        assert start["fix"]["recheck"]["scope"] == "pair"
        assert report["answer"]["kind"] == "stale"
        assert validation_module.recertifies(_bundle(environment))
        assert not validation_module.recertifies(_bundle(environment, a2))

    @pytest.mark.parametrize("unknown", ["checked", "current"])
    def test_an_unknown_harness_version_is_not_stale(
        self, user, workspace, storage, unknown
    ):
        environment, a2 = _with_a2(user, workspace, storage, f"rd-harness-{unknown}")
        _certify(environment, storage)
        if unknown == "current":
            # The only certificate recording a version is the pairing's own.
            _made_by({"job_id": environment.id}, harness_version="0.3.0")
        else:
            # The pairing's certificate records none; a newer one does.
            _certify(environment, storage, agent=a2)
            _made_by(
                {"job_id": environment.id, "agent_version_id": a2.id},
                harness_version="0.3.1",
            )

        report = _report(environment)

        assert not [row for row in report["rows"] if row["status"] == "stale"]
        assert report["answer"]["kind"] == "ready"

    def test_a_framework_bump_names_the_framework(self, user, workspace, storage):
        environment, a2 = _with_a2(user, workspace, storage, "rd-framework")
        _built(environment)
        _built_by(environment, frameworks={"langchain-core": "0.3.10"})
        # A certificate of the picked agent version, on another environment version.
        HarnessAssembledBundle._base_manager.create(
            organization_id=environment.organization_id,
            job_id=environment.id,
            assembly_key="sha256:" + uuid.uuid4().hex * 2,
            agent_version_id=a2.id,
            environment_version_id=environment.environment_version.id,
            suite_version_id=environment.suite_version.id,
            state="ready",
            object_key=f"harness-sealed/{environment.id}/elsewhere.tar.gz",
            certificate={
                "checks": PASSED,
                "runtime": {
                    "validation_attempts": 1,
                    "frameworks": {"langchain-core": "0.3.12"},
                },
            },
        )

        start = _rows(_report(environment, a2))["start"]

        assert (start["status"], start["stale_because"]) == ("stale", "agent_version")
        assert start["reason_code"] == "framework_changed"
        assert start["reason"] == (
            "Checked with langchain-core 0.3.10; this agent version uses 0.3.12"
        )

    def test_an_unchanged_framework_keeps_the_agent_text(
        self, user, workspace, storage
    ):
        environment, a2 = _with_a2(user, workspace, storage, "rd-framework-same")
        _built(environment)
        _built_by(environment, frameworks={"langchain-core": "0.3.10"})

        start = _rows(_report(environment, a2))["start"]

        assert (start["reason_code"], start["reason"]) == (
            "agent_changed",
            "Checked with the agent version the environment was built with",
        )


def _ran(environment, *, key, turns=None, attempts=(1,), recording=None, agent=None):
    """A run of the defaults whose receipts came on ``attempts``, each call ``turns``
    long, with a ``recording`` artifact of that kind."""
    from simulate.models import (
        HostedHarnessArtifact,
        HostedHarnessReceipt,
        HostedHarnessScenario,
    )
    from simulate.services.hosted_harness import register_attempt

    job = _run(environment, key=key)
    if agent is not None:
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            agent_version=agent
        )
    scenarios = list(
        HostedHarnessScenario.no_workspace_objects.filter(job=environment).order_by(
            "number"
        )
    )
    # One finished case per attempt: an attempt that resumes runs only what is left.
    for scenario, number in zip(scenarios, attempts, strict=False):
        attempt = register_attempt(
            job.id, endpoint_base_url="https://platform.example"
        ).attempt
        HostedHarnessReceipt.no_workspace_objects.create(
            job=job,
            attempt=attempt,
            scenario=scenario,
            attempt_number=number,
            digest="sha256:" + uuid.uuid4().hex * 2,
            status="completed",
            body={"call": {"turns": turns}} if turns is not None else {},
        )
    if recording is not None:
        HostedHarnessArtifact.no_workspace_objects.create(
            job=job,
            sha256=uuid.uuid4().hex * 2,
            kind=recording,
            size=1,
            content_type="audio/wav",
            object_key=f"recordings/{key}.wav",
        )
    return job


def _contract_runtime(environment, **contract):
    version = environment.environment_version
    documents = dict(version.documents or {})
    documents["contract"] = {**(documents.get("contract") or {}), **contract}
    HarnessEnvironmentVersion.no_workspace_objects.filter(id=version.id).update(
        documents=documents
    )
    environment.refresh_from_db()


class TestObservedRows:
    """Rows no check measures, read from this agent's runs; they hold nothing back."""

    def test_nothing_observed_reads_untested_with_a_reason(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "ob-none")
        _certify(environment, storage)

        rows = _rows(_report(environment))

        assert {
            one: (rows[one]["status"], rows[one]["reason_code"])
            for one in ("continuity", "resume", "cost", "files")
        } == {
            "continuity": ("untested", "no_multi_turn_run"),
            "resume": ("untested", "no_interrupted_run"),
            "cost": ("untested", "no_run_measured"),
            "files": ("untested", "files_not_recorded"),
        }

    def test_a_multi_turn_run_reads_continuity_partial(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "ob-turns")
        _certify(environment, storage)
        _ran(environment, key="turns", turns=5)

        report = _report(environment)
        continuity = _rows(report)["continuity"]

        assert (continuity["status"], continuity["reason_code"]) == (
            "partial",
            "turns_observed",
        )
        assert continuity["evidence"] == [{"check": "turns", "result": "5"}]
        assert continuity["checked_at"]
        assert report["answer"]["kind"] == "ready"

    def test_one_turn_runs_and_another_agents_runs_show_nothing(
        self, user, workspace, storage
    ):
        environment, a2 = _with_a2(user, workspace, storage, "ob-other")
        _certify(environment, storage)
        _ran(environment, key="one", turns=1)
        _ran(environment, key="a2", turns=6, agent=a2)

        assert _rows(_report(environment))["continuity"]["status"] == "untested"

    @pytest.mark.parametrize(
        ("contract", "expected"),
        [
            (
                {"runtime": {"interface": {"kind": "http"}}},
                ("unavailable", "whole_replies"),
            ),
            (
                {"runtime": {"interface": {"kind": "websocket"}}},
                ("unavailable", "transport_not_qualified"),
            ),
            ({"modality": "voice"}, ("unavailable", "voice_call")),
            ({"runtime": {}}, ("untested", "interface_not_recorded")),
        ],
    )
    def test_streaming_reads_the_connection(
        self, user, workspace, storage, contract, expected
    ):
        environment = _environment(user, workspace, storage, f"ob-stream-{expected[1]}")
        _certify(environment, storage)
        _contract_runtime(environment, **contract)

        streaming = _rows(_report(environment))["streaming"]

        assert (streaming["status"], streaming["reason_code"]) == expected
        assert not streaming["consequence"].startswith("No check measures")
        if expected[1] == "voice_call":
            assert streaming["consequence"].startswith("Voice cases are heard")

    def test_audio_reads_voice_recordings_only(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "ob-audio")
        _certify(environment, storage)
        _contract_runtime(environment, modality="chat")
        assert _rows(_report(environment))["audio"]["status"] == "unavailable"

        _contract_runtime(environment, modality="voice")
        _ran(environment, key="transcribed", turns=3, recording="transcript")
        assert _rows(_report(environment))["audio"]["reason_code"] == "no_recording"

        _ran(environment, key="call", turns=3, recording="recording_combined")
        audio = _rows(_report(environment))["audio"]

        assert (audio["status"], audio["evidence"]) == (
            "supported",
            [{"check": "recording", "result": "recording_combined"}],
        )

    @pytest.mark.parametrize("connector", ["vapi", "retell", "livekit", "phone"])
    def test_audio_and_streaming_treat_voice_connector_as_voice_when_contract_omits_modality(
        self, user, workspace, storage, connector
    ):
        environment = _environment(user, workspace, storage, f"ob-voice-{connector}")
        _certify(environment, storage)
        version = environment.environment_version
        documents = dict(version.documents or {})
        contract = dict(documents.get("contract") or {})
        contract.pop("modality", None)
        documents["contract"] = contract
        version.documents = documents
        version.save(update_fields=["documents"])
        payload = dict(environment.payload or {})
        payload["agent"] = {**(payload.get("agent") or {}), "connector": connector}
        environment.payload = payload
        environment.save(update_fields=["payload"])
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=environment.agent_version_id
        ).update(agent_payload={"connector": connector})

        rows = _rows(_report(environment))
        assert rows["audio"]["status"] == "untested"
        assert rows["audio"]["reason_code"] == "no_recording"
        assert rows["streaming"]["status"] == "unavailable"
        assert rows["streaming"]["reason_code"] == "voice_call"

        _ran(
            environment,
            key=f"call-{connector}",
            turns=3,
            recording="recording_combined",
        )
        audio = _rows(_report(environment))["audio"]
        assert (audio["status"], audio["evidence"]) == (
            "supported",
            [{"check": "recording", "result": "recording_combined"}],
        )

    def test_a_run_finished_on_a_new_attempt_reads_resume_supported(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "ob-resume")
        _certify(environment, storage)
        _ran(environment, key="first-try", attempts=(1,))
        # A whole retry is not a resume: nothing finished on the first attempt.
        _ran(environment, key="whole-retry", attempts=(2,))
        assert _rows(_report(environment))["resume"]["status"] == "untested"

        _ran(environment, key="resumed", attempts=(1, 2))
        resume = _rows(_report(environment))["resume"]

        assert (resume["status"], resume["evidence"]) == (
            "supported",
            [{"check": "attempt", "result": "2"}],
        )

    @pytest.mark.parametrize(
        ("row_id", "lacks"),
        [
            ("files", "Nothing records the files the agent writes yet"),
            ("browser", "Nothing records the agent's browser yet"),
            ("hidden_material", "Treat its runs as not blind"),
        ],
    )
    def test_each_unmeasured_row_names_what_it_lacks(
        self, user, workspace, storage, row_id, lacks
    ):
        environment = _environment(user, workspace, storage, f"ob-lacks-{row_id}")
        _certify(environment, storage)

        report = _report(environment)
        row = _rows(report)[row_id]

        assert row["status"] == "untested"
        assert lacks in row["reason"]
        assert row["reason"] != "No check measures this yet"
        # Naming what is missing changes no status and holds no case.
        assert report["answer"]["kind"] == "ready"

    @pytest.mark.parametrize(
        ("runtime", "status", "code"),
        [
            (
                {"process_isolation": "per_user", "door_user": "svc-door"},
                "supported",
                None,
            ),
            (
                {"process_isolation": "fixed_user", "door_user": "svc-door"},
                "partial",
                "not_isolated",
            ),
            ({"process_isolation": "fixed_user"}, "partial", "not_isolated"),
            (
                {"process_isolation": "per_user", "door_user": "svc-tools"},
                "partial",
                "door_not_isolated",
            ),
            ({"process_isolation": "per_user"}, "partial", "door_not_isolated"),
            ({"harness_version": "0.3.7"}, "untested", "isolation_not_recorded"),
        ],
        ids=[
            "isolated",
            "fixed_user",
            "fixed_no_door",
            "door_with_tools",
            "no_door_user",
            "old_certificate",
        ],
    )
    def test_hidden_material_reads_the_isolation_the_check_recorded(
        self, user, workspace, storage, runtime, status, code
    ):
        """Supported only when every process ran as its own user and the door apart from the agent's tools; a
        certificate from before the check recorded it reads Untested. It never holds a case back."""
        environment = _environment(user, workspace, storage, f"ob-hidden-{code}")
        _certify(environment, storage)
        bundle = HarnessAssembledBundle._base_manager.get(
            job_id=environment.id, state="ready"
        )
        HarnessAssembledBundle._base_manager.filter(id=bundle.id).update(
            certificate={**bundle.certificate, "runtime": runtime}
        )
        cache.clear()

        report = _report(environment)
        row = _rows(report)["hidden_material"]

        assert (row["status"], row["reason_code"]) == (status, code)
        assert row["status"] != "supported" or runtime.get("door_user") == "svc-door"
        assert report["answer"]["kind"] == "ready"
        if status != "supported":
            assert "not from a blind test" in row["consequence"]

    def test_a_run_nothing_measured_reads_no_cost(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "ob-cost-none")
        _certify(environment, storage)
        _ran(environment, key="unmeasured")

        rows = _rows(_report(environment))
        cost = rows["cost"]

        assert (cost["status"], cost["reason_code"]) == ("untested", "no_run_measured")
        assert rows["files"]["consequence"].startswith(
            "No run records an agent's files"
        )

    def test_cost_says_measured_never_a_number(
        self, user, workspace, storage, monkeypatch
    ):
        environment = _environment(user, workspace, storage, "ob-cost")
        _certify(environment, storage)
        _ran(environment, key="measured")
        monkeypatch.setattr(
            "simulate.services.harness_usage.harness_consumption",
            lambda job: {"text_sim_tokens": 120, "voice_sim_minutes": 0},
        )

        cost = _rows(_report(environment))["cost"]

        assert (cost["status"], cost["reason_code"]) == (
            "partial",
            "agent_model_cost_unmeasured",
        )
        assert not any(character.isdigit() for character in cost["reason"])
        assert "never the agent's own model spend" in cost["consequence"]

    def test_observed_rows_hold_no_case(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "ob-holds")
        _certify(environment, storage)
        _contract_runtime(environment, runtime={"interface": {"kind": "websocket"}})

        report = harness_readiness.selection_report(
            _pairing(environment), keys=None, trials=1
        )

        assert _rows(report)["streaming"]["affected"]["count"] == 0
        assert report["answer"]["kind"] == "ready"


NOT_PROBED = [
    {"action": "lookup_order", "status": "not_run", "reason": ""},
    {"action": "issue_refund", "status": "not_run", "reason": ""},
]


class TestObservedRouting:
    """B1: a tool seen reaching the test world in qualification is routed there."""

    def test_no_probe_and_no_call_reads_untested(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "tr-none")
        _certify(
            environment,
            storage,
            checks={**PASSED, "action_behavior": "0/0"},
            actions=NOT_PROBED,
        )

        routing = _rows(_report(environment))["tool_routing"]

        assert routing["status"] == "untested"

    def test_every_tool_seen_routed_reads_supported(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "tr-all")
        _certify(
            environment,
            storage,
            checks={**PASSED, "action_behavior": "0/0"},
            actions=NOT_PROBED,
            routed=["issue_refund", "lookup_order"],
        )

        report = _report(environment)
        routing = _rows(report)["tool_routing"]

        assert routing["status"] == "supported"
        assert {
            "check": "tools_routed",
            "result": "issue_refund, lookup_order",
        } in routing["evidence"]
        assert report["answer"]["kind"] == "ready"

    def test_a_tool_never_called_stays_unshown_and_holds_only_its_cases(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "tr-some")
        _certify(
            environment,
            storage,
            checks={**PASSED, "action_behavior": "0/0"},
            actions=NOT_PROBED,
            routed=["lookup_order"],
        )

        routing = _rows(_report(environment))["tool_routing"]

        assert (routing["status"], routing["reason_code"]) == (
            "partial",
            "probe_not_run",
        )
        assert [one["name"] for one in routing["targets"]] == ["issue_refund"]
        assert (
            routing["reason"] == "Not yet shown reaching the test world: issue_refund"
        )

    def test_a_failed_probe_still_blocks_a_routed_tool(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "tr-failed")
        _certify(
            environment,
            storage,
            checks={**PASSED, "action_behavior": "1/2"},
            actions=FAILED_PROBE,
            routed=["issue_refund", "lookup_order"],
        )

        routing = _rows(_report(environment))["tool_routing"]

        assert routing["status"] == "blocked"

    def test_production_only_outranks_a_routed_call(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "tr-production")
        _certify(environment, storage, routed=["issue_refund", "lookup_order"])
        _built(environment, contract=PRODUCTION_ONLY)

        routing = _rows(_report(environment))["tool_routing"]

        assert (routing["status"], routing["reason_code"]) == (
            "blocked",
            "production_only",
        )

    def test_a_tool_the_world_never_received_blocks_its_cases(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "tr-not-received")
        _certify(environment, storage)
        HarnessAssembledBundle._base_manager.filter(job_id=environment.id).update(
            certificate={
                "checks": PASSED,
                "tool_routing": {
                    "tools": [
                        {"tool": "lookup_order", "routed": True},
                        {
                            "tool": "issue_refund",
                            "routed": False,
                            "reason": "not_received",
                        },
                    ]
                },
            }
        )

        routing = _rows(_report(environment))["tool_routing"]

        assert (routing["status"], routing["reason_code"]) == (
            "blocked",
            "tool_not_routed",
        )
        assert routing["reason"] == (
            "Called, but the test world never received it: issue_refund"
        )
        assert [one["name"] for one in routing["targets"]] == ["issue_refund"]
        assert routing["fix"]["action"] == "Point issue_refund at the test world"

    def test_a_passed_probe_alone_is_never_routed(self, user, workspace, storage):
        # The harness calling a tool is not the agent's call reaching the world.
        environment = _environment(user, workspace, storage, "tr-probe-only")
        _certify(environment, storage, routed=())

        routing = _rows(_report(environment))["tool_routing"]

        assert (routing["status"], routing["reason_code"]) == (
            "partial",
            "probe_not_run",
        )
        assert routing["reason"] == (
            "Not yet shown reaching the test world: issue_refund (no call of it was"
            " recorded), lookup_order (no call of it was recorded)"
        )

    def test_a_tool_the_agent_runs_itself_reads_partial_with_why(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "tr-in-agent")
        _certify(
            environment,
            storage,
            routed=["lookup_order"],
            unobserved=[{"tool": "issue_refund", "reason": "no_world_record"}],
        )

        routing = _rows(_report(environment))["tool_routing"]

        assert routing["status"] == "partial"
        assert routing["reason"] == (
            "Not yet shown reaching the test world: issue_refund (the agent runs it"
            " itself, so the test world keeps no record of the call)"
        )

    def test_probes_counted_without_names_are_never_routed(self):
        reading = evidence_module._tool_routing(
            evidence_module.Evidence(
                source="pair_certificate",
                checks={"action_behavior": "2/2"},
                tools=[],
                actions=[],
                checked_at=None,
            )
        )

        assert (reading.finding, reading.reason_code) == ("limited", "probe_not_run")

    def test_tools_the_provider_runs_read_unavailable(self, user, workspace, storage):
        environment = _environment(user, workspace, storage, "tr-provider")
        _certify(
            environment,
            storage,
            tools=[
                {
                    "tool": "lookup_order",
                    "availability": "runtime_only",
                    "entrypoint_mode": "provider",
                },
                {
                    "tool": "issue_refund",
                    "availability": "runtime_only",
                    "entrypoint_mode": "provider",
                },
            ],
            actions=NOT_PROBED,
        )

        routing = _rows(_report(environment))["tool_routing"]

        assert (routing["status"], routing["reason_code"]) == (
            "unavailable",
            "tools_in_provider",
        )
        assert routing["reason"] == (
            "The provider runs these tools in its own systems, so their calls never"
            " reach the test world"
        )

    def test_an_unobserved_tool_names_why_it_was_not_shown(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "tr-why")
        _certify(
            environment,
            storage,
            checks={**PASSED, "action_behavior": "0/0"},
            actions=NOT_PROBED,
            routed=["lookup_order"],
            unobserved=[{"tool": "issue_refund", "reason": "reaches_outside"}],
        )

        routing = _rows(_report(environment))["tool_routing"]

        assert routing["reason"] == (
            "Not yet shown reaching the test world: issue_refund (its contract says it"
            " leaves the test world, so it was not asked)"
        )

    def test_a_tool_with_effects_names_why_it_was_not_called(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "tr-effects")
        _certify(
            environment,
            storage,
            checks={**PASSED, "action_behavior": "0/0"},
            actions=NOT_PROBED,
            routed=["lookup_order"],
            unobserved=[{"tool": "issue_refund", "reason": "has_effects"}],
        )

        routing = _rows(_report(environment))["tool_routing"]

        assert routing["reason"] == (
            "Not yet shown reaching the test world: issue_refund (its contract says it"
            " changes something, so the check did not call it)"
        )

    def test_a_tool_left_unasked_reads_partial_with_the_reason(
        self, user, workspace, storage
    ):
        environment = _environment(user, workspace, storage, "tr-not-asked")
        _certify(
            environment,
            storage,
            checks={**PASSED, "action_behavior": "0/0"},
            actions=NOT_PROBED,
            routed=["lookup_order"],
            unobserved=[{"tool": "issue_refund", "reason": "not_asked"}],
        )

        routing = _rows(_report(environment))["tool_routing"]

        assert routing["status"] == "partial"
        assert routing["reason"] == (
            "Not yet shown reaching the test world: issue_refund (not asked: the"
            " check's time for tool requests ran out)"
        )


def _finished_with_trace(environment, *, key, calls, agent=None):
    """A completed run of the defaults whose tool trace holds ``calls``."""
    from simulate.models import HostedHarnessArtifact

    job = _ran(environment, key=key, agent=agent)
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(state="completed")
    trace = "".join(json.dumps(call) + "\n" for call in calls).encode()
    HostedHarnessArtifact.no_workspace_objects.create(
        job=job,
        sha256=uuid.uuid4().hex * 2,
        kind="tool_trace",
        size=len(trace),
        content_type="application/x-ndjson",
        object_key=f"traces/{key}.jsonl",
        scenario_key="s1",
    )
    return job, trace


class TestRouting:
    """A voice check places no call: routing is read from the pairing's runs."""

    def _voice(self, user, workspace, storage, key, **certify):
        environment = _environment(user, workspace, storage, key)
        # A voice check keeps no record of the agent's calls reaching the world.
        _certify(environment, storage, routed=[], **certify)
        _contract_runtime(environment, modality="voice")
        return environment

    def test_a_voice_run_that_reached_the_world_makes_routing_supported(
        self, user, workspace, storage
    ):
        environment = self._voice(user, workspace, storage, "rt-voice")
        before = _rows(_report(environment))["tool_routing"]
        assert (before["status"], before["reason_code"]) == ("partial", "probe_not_run")
        _, trace = _finished_with_trace(
            environment,
            key="voice-call",
            calls=[
                {"name": "lookup_order", "output": "found", "is_error": False},
                {"name": "issue_refund", "output": "", "is_error": True},
            ],
        )
        cache.clear()

        with patch.object(evidence_module, "_read_trace", return_value=trace):
            routing = _rows(_report(environment))["tool_routing"]

        assert routing["status"] == "supported"
        assert {
            "check": "tools_routed_in_run",
            "result": "1: issue_refund, lookup_order",
        } in routing["evidence"]

    def test_a_tool_the_run_never_called_stays_unshown(self, user, workspace, storage):
        environment = self._voice(user, workspace, storage, "rt-voice-some")
        _, trace = _finished_with_trace(
            environment,
            key="voice-some",
            calls=[{"name": "lookup_order", "output": "found", "is_error": False}],
        )
        cache.clear()

        with patch.object(evidence_module, "_read_trace", return_value=trace):
            routing = _rows(_report(environment))["tool_routing"]

        assert (routing["status"], routing["reason_code"]) == (
            "partial",
            "probe_not_run",
        )
        assert routing["reason"].startswith(
            "Not yet shown reaching the test world: issue_refund"
        )

    def test_a_run_of_another_agent_version_is_not_read(self, user, workspace, storage):
        environment, a2 = _with_a2(user, workspace, storage, "rt-voice-other")
        _certify(environment, storage, routed=[])
        _contract_runtime(environment, modality="voice")
        _, trace = _finished_with_trace(
            environment,
            key="voice-a2",
            calls=[
                {"name": "lookup_order", "output": "found", "is_error": False},
                {"name": "issue_refund", "output": "done", "is_error": False},
            ],
            agent=a2,
        )
        cache.clear()

        with patch.object(evidence_module, "_read_trace", return_value=trace):
            routing = _rows(_report(environment))["tool_routing"]

        assert routing["status"] == "partial"
        assert not [
            one for one in routing["evidence"] if one["check"] == "tools_routed_in_run"
        ]

    def test_a_failed_probe_is_never_overridden_by_a_run(
        self, user, workspace, storage
    ):
        environment = self._voice(
            user,
            workspace,
            storage,
            "rt-voice-failed",
            checks={**PASSED, "action_behavior": "1/2"},
            actions=FAILED_PROBE,
        )
        _, trace = _finished_with_trace(
            environment,
            key="voice-failed",
            calls=[
                {"name": "lookup_order", "output": "found", "is_error": False},
                {"name": "issue_refund", "output": "done", "is_error": False},
            ],
        )
        cache.clear()

        with patch.object(evidence_module, "_read_trace", return_value=trace):
            routing = _rows(_report(environment))["tool_routing"]

        assert (routing["status"], routing["reason_code"]) == (
            "blocked",
            "action_failed",
        )


class TestReleaseChecks:
    """B8: a release is Ready only once all five release checks passed."""

    def _version(self, environment, *, checks=None, recorded=None):
        _built(environment, checks=checks)
        version = environment.environment_version
        if recorded is not None:
            HarnessEnvironmentVersion.no_workspace_objects.filter(id=version.id).update(
                documents={**version.documents, "release_checks": recorded}
            )
        return HarnessEnvironmentVersion.no_workspace_objects.get(id=version.id)

    def test_starts_and_resets_from_the_certificate_the_rest_pending(
        self, user, workspace, storage
    ):
        from simulate.services.harness_readiness.release import release_checks

        environment = _environment(user, workspace, storage, "rc-pending")

        found = release_checks(self._version(environment))

        assert found == {
            "status": "checks_pending",
            "checks": {
                "starts": "passed",
                "resets": "passed",
                "reference_passes": "pending",
                "wrong_answer_fails": "pending",
                "hidden_checks_kept": "pending",
            },
        }

    def test_all_five_passed_is_ready_and_one_failed_is_failed(
        self, user, workspace, storage
    ):
        from simulate.services.harness_readiness.release import release_checks

        environment = _environment(user, workspace, storage, "rc-ready")
        passed = dict.fromkeys(
            ("reference_passes", "wrong_answer_fails", "hidden_checks_kept"), "passed"
        )

        assert release_checks(self._version(environment, recorded=passed))[
            "status"
        ] == ("ready")
        failed = {**passed, "hidden_checks_kept": "failed"}
        assert release_checks(self._version(environment, recorded=failed))[
            "status"
        ] == ("failed")
        no_reset = self._version(
            environment,
            checks={**PASSED, "reset_equivalence": "not_run"},
            recorded=passed,
        )
        assert release_checks(no_reset)["status"] == "checks_pending"
        na_reset = self._version(
            environment,
            checks={**PASSED, "reset_equivalence": "not_applicable"},
            recorded=passed,
        )
        assert release_checks(na_reset)["checks"]["resets"] == "not_applicable"
        assert release_checks(na_reset)["status"] == "ready"
        na_reset_with_failure = self._version(
            environment,
            checks={**PASSED, "reset_equivalence": "not_applicable"},
            recorded=failed,
        )
        assert (
            release_checks(na_reset_with_failure)["checks"]["resets"]
            == "not_applicable"
        )
        assert release_checks(na_reset_with_failure)["status"] == "failed"

    def test_the_version_list_carries_them_on_environment_versions_only(
        self, user, workspace, storage, auth_client
    ):
        environment = _environment(user, workspace, storage, "rc-api")
        _built(environment)

        body = auth_client.get(f"{BASE}/{environment.id}/versions/").json()

        assert {one["release_checks"]["status"] for one in body["environment"]} == {
            "checks_pending"
        }
        assert {one["release_checks"] for one in body["suite"]} == {None}


class TestCertifiedPairings:
    """B9: the pairings certified on an environment, with their exact versions."""

    def test_newest_first_with_exact_versions_and_paged(
        self, user, workspace, storage, auth_client, monkeypatch
    ):
        from simulate.services.harness_readiness import release

        environment, a2 = _with_a2(user, workspace, storage, "cp-list")
        _certify(environment, storage, agent=a2)
        monkeypatch.setattr(release, "HISTORY_PAGE", 1)

        first = auth_client.get(f"{BASE}/{environment.id}/capabilities/history/")
        second = auth_client.get(
            f"{BASE}/{environment.id}/capabilities/history/",
            {"cursor": first.json()["next"]},
        )

        assert first.status_code == second.status_code == 200, first.content
        assert first.json()["items"][0]["agent_version"]["id"] == str(a2.id)
        assert first.json()["items"][0]["environment_version"]["id"] == str(
            environment.environment_version_id
        )
        assert first.json()["next"] == "1"
        assert second.json()["items"][0]["agent_version"]["id"] == str(
            environment.agent_version_id
        )
        assert second.json()["next"] is None
        HarnessCertifiedPairingPageSerializer(data=first.json()).is_valid(
            raise_exception=True
        )

    def test_a_failed_or_pending_pairing_is_not_listed(self, user, workspace, storage):
        from simulate.services.harness_readiness.release import certified_pairings

        environment = _environment(user, workspace, storage, "cp-failed")
        HarnessAssembledBundle._base_manager.filter(job_id=environment.id).update(
            state="failed"
        )

        assert certified_pairings(environment, cursor=None)["items"] == []

    def test_another_workspace_cannot_read_the_list(
        self, user, workspace, storage, auth_client
    ):
        from accounts.models import Workspace

        environment = _environment(user, workspace, storage, "cp-tenant")
        elsewhere = Workspace.objects.create(
            name="Other workspace",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        auth_client.set_workspace(elsewhere)

        response = auth_client.get(f"{BASE}/{environment.id}/capabilities/history/")

        assert response.status_code == 404


class TestReportCache:
    def test_a_report_is_read_once_while_nothing_changes(
        self, user, workspace, storage, monkeypatch
    ):
        environment = _environment(user, workspace, storage, "cache-hit")
        _certify(environment, storage)
        computed = []
        real = report_module._computed_report
        monkeypatch.setattr(
            report_module,
            "_computed_report",
            lambda *args: computed.append(1) or real(*args),
        )

        first = _report(environment)
        second = _report(environment)

        assert first == second
        assert len(computed) == 1

    @pytest.mark.parametrize("change", ["bundle", "run", "document", "environment"])
    def test_a_change_it_is_read_from_reads_it_again(
        self, user, workspace, storage, monkeypatch, change
    ):
        environment = _environment(user, workspace, storage, f"cache-{change}")
        _certify(environment, storage)
        computed = []
        real = report_module._computed_report
        monkeypatch.setattr(
            report_module,
            "_computed_report",
            lambda *args: computed.append(1) or real(*args),
        )
        _report(environment)

        if change == "bundle":
            HarnessAssembledBundle._base_manager.filter(job_id=environment.id).update(
                state="failed"
            )
        elif change == "run":
            _run(environment, key="cache-run")
        elif change == "document":
            _read_tools(environment.agent_version, [_tool("lookup_order", "order_id")])
        else:
            _built(environment, contract=PRODUCTION_ONLY)
        _report(environment)

        assert len(computed) == 2


def test_routing_kept_on_the_bundle_is_read(user, workspace, storage):
    environment = _environment(user, workspace, storage, "tr-kept")
    _certify(
        environment,
        storage,
        checks={**PASSED, "action_behavior": "0/0"},
        actions=NOT_PROBED,
    )
    HarnessAssembledBundle._base_manager.filter(job_id=environment.id).update(
        certificate={
            "checks": {**PASSED, "action_behavior": "0/0"},
            "tool_routing": {
                "tools": [
                    {"tool": "lookup_order", "routed": True},
                    {"tool": "issue_refund", "routed": True},
                ]
            },
        }
    )

    assert _rows(_report(environment))["tool_routing"]["status"] == "supported"


def _case(door=frozenset()):
    from simulate.services.harness_scenario_needs import CaseNeeds

    return CaseNeeds(
        key="refund-1",
        number=1,
        name="refund-1",
        persona="",
        rows=frozenset({"start", "message"}),
        tools=frozenset(),
        unknown=False,
        recorded=True,
        grading_gap=None,
        door=frozenset(door),
    )


def _in_process_pairing(entrypoints):
    from types import SimpleNamespace

    contract = {"runtime": {"language": "python"}, "tool_entrypoints": entrypoints}
    return SimpleNamespace(
        environment_version=SimpleNamespace(documents={"contract": contract})
    )


def test_a_scenario_with_an_acting_actor_on_an_in_process_agent_is_held_back():
    from simulate.services.harness_readiness.selection import (
        NO_DOOR_REASON,
        NO_DOOR_ROW,
        _door_reach,
        _needs_a_missing_door,
        _place,
    )
    from simulate.services.harness_scenario_needs import ACTING, door_needs

    acting = door_needs(
        {"actors": [{"id": "dana", "actions": [{"action": "approvals.put"}]}]}
    )
    assert acting == frozenset({ACTING})
    closures = _door_reach(
        _in_process_pairing([{"tool": "issue_refund", "mode": "unreachable"}])
    )
    assert _needs_a_missing_door(_case(acting), closures) is True
    placed = _place(
        _case(acting),
        {},
        view=None,
        voice=False,
        many=False,
        pair_validating=False,
        pair_failed=False,
        no_door=True,
    )
    assert (placed.bucket, placed.by) == ("blocked", [NO_DOOR_ROW])
    assert NO_DOOR_REASON == (
        "Actors cannot act and faults cannot be set here: this agent's tools run inside it. Serve the tools from a "
        "tools service to test this."
    )


def test_a_fault_on_a_tool_behind_a_door_is_not_held_back_and_one_on_a_closure_is():
    from simulate.services.harness_readiness.selection import (
        _door_reach,
        _needs_a_missing_door,
    )
    from simulate.services.harness_scenario_needs import door_needs

    reach = _door_reach(
        _in_process_pairing(
            [
                {
                    "tool": "issue_refund",
                    "mode": "service",
                    "endpoint": "orders/refund",
                },
                {
                    "tool": "lookup",
                    "mode": "import",
                    "module": "agent.tools",
                    "callable": "lookup",
                },
                {"tool": "closure", "mode": "unreachable"},
            ]
        )
    )
    behind = door_needs(
        {"faults": [{"action": "orders.refund", "mode": "unavailable"}]}
    )
    in_process = door_needs({"faults": [{"action": "lookup", "mode": "unavailable"}]})
    closure = door_needs({"faults": [{"action": "closure", "mode": "unavailable"}]})
    assert _needs_a_missing_door(_case(behind), reach) is False
    assert _needs_a_missing_door(_case(in_process), reach) is False
    assert _needs_a_missing_door(_case(closure), reach) is True
    # An acting actor is held back only when no tool is behind a door.
    assert (
        _needs_a_missing_door(
            _case(
                door_needs({"actors": [{"id": "d", "trigger": {"kind": "on_tool"}}]})
            ),
            reach,
        )
        is False
    )


def test_a_fault_on_a_tool_the_build_found_out_of_the_door_s_reach_is_held_back():
    from simulate.services.harness_readiness.selection import (
        _door_reach,
        _needs_a_missing_door,
    )
    from simulate.services.harness_scenario_needs import door_needs

    entry = {
        "tool": "lookup",
        "mode": "import",
        "module": "agent",
        "callable": "lookup",
    }
    fault = _case(door_needs({"faults": [{"action": "lookup", "mode": "unavailable"}]}))
    # An older build's contract carries no word: read by mode, as before.
    assert (
        _needs_a_missing_door(fault, _door_reach(_in_process_pairing([entry]))) is False
    )
    unreached = {**entry, "door_unreached": "the agent is started as a script"}
    assert (
        _needs_a_missing_door(fault, _door_reach(_in_process_pairing([unreached])))
        is True
    )


@pytest.mark.parametrize("moved", ["organization", "agent_definition"])
def test_an_agent_version_of_another_organization_or_agent_is_not_this_environments(
    user, workspace, storage, moved
):
    """Readiness, a run's pick and validation scope a requested agent version by one rule."""
    from accounts.models import Organization
    from simulate.models import AgentDefinition, AgentVersion
    from simulate.services.harness_readiness.report import require_environments_agent
    from simulate.services.harness_versioning.read import agent_in_lineage
    from simulate.services.hosted_harness import agent_version_pickable

    environment, a2 = _with_a2(user, workspace, storage, f"rv-scope-{moved}")
    assert agent_in_lineage(environment, a2.id)
    if moved == "organization":
        other = Organization.objects.create(name="another organization")
        AgentVersion.no_workspace_objects.filter(id=a2.id).update(organization=other)
    else:
        definition = AgentDefinition.no_workspace_objects.get(id=a2.agent_definition_id)
        definition.pk = None
        definition.save()
        AgentVersion.no_workspace_objects.filter(id=a2.id).update(
            agent_definition=definition
        )

    assert not agent_in_lineage(environment, a2.id)
    assert not agent_version_pickable(environment, a2.id)
    with pytest.raises(HostedHarnessError) as refused:
        require_environments_agent(environment, a2.id)
    assert refused.value.code == "version_not_pickable"


@pytest.mark.parametrize(
    "metadata, validation_job",
    [({"certify_only": True}, True), ({}, False), ({"certify_only": None}, False)],
)
def test_one_rule_tells_a_validation_job_apart_in_queries_and_in_memory(
    user, workspace, storage, metadata, validation_job
):
    from simulate.models import HostedHarnessJob
    from simulate.selectors.runs import user_runs, validation_jobs
    from simulate.services.harness_versioning.validation import certify_only

    job = _environment(
        user, workspace, storage, f"kind-{validation_job}-{len(metadata)}"
    )
    payload = {**(job.payload or {}), "metadata": metadata}
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(payload=payload)
    job.refresh_from_db()

    jobs = HostedHarnessJob.no_workspace_objects.filter(id=job.id)
    assert certify_only(job) is validation_job
    assert jobs.filter(validation_jobs()).exists() is validation_job
    assert jobs.filter(~validation_jobs()).exists() is not validation_job
    assert jobs.filter(user_runs()).exists() is not validation_job


def test_a_row_reads_supported_only_from_a_passed_finding(user, workspace, storage):
    """A pairing check, or the agent's own runs for a row no check measures (a voice agent's recorded call for
    audio): Supported always comes with a passed finding, never from metadata."""
    from simulate.services.harness_readiness.catalogue import CATALOGUE, Reading
    from simulate.services.harness_readiness.rules import _row, _status

    audio = next(one for one in CATALOGUE if one.id == "audio")
    recorded = Reading(
        "passed", evidence=[{"check": "recording", "result": "recording_assistant"}]
    )
    row = _row(audio, _status(recorded)[0], reading=recorded)
    assert (row["status"], row["measured"], row["finding"]) == (
        "supported",
        False,
        "passed",
    )
    assert _status(Reading("not_run", "no_recording", "none yet"))[0] == "untested"

    environment = _environment(user, workspace, storage, "rd-supported-from-passed")
    _certify(environment, storage)
    for one in _report(environment)["rows"]:
        if one["status"] == "supported":
            assert one["finding"] == "passed", one["id"]
