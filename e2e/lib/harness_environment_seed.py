"""Seed one built, versioned Environment the way production gets one, with no sandbox.

``e2e/lib/simulate-seed.ts`` copies this file into the stack's backend container and
runs it there. The stack starts no simulation runner, so an Environment cannot be
built for real. Instead this does what a finished build leaves behind and what the
versions backfill reads, as the backend tests build one
(``simulate/tests/test_harness_versioning_backfill.py::_legacy``):

1. a hosted job, its attempt and its provisioned scenarios
   (``create_hosted_job`` -> ``register_attempt`` -> ``provision_scenarios``),
2. its authoring archive in object storage, the job marked completed,
3. ``backfill_environment``, which records the agent, environment and suite versions,
   the suite members and, for a sealed archive, the certified bundle of that pairing.

A ``certified`` archive carries the sealed bundle a build certifies: a certificate
whose checks all passed, and per-tool and per-action certification files. Without it
the pairing has no bundle, so its first check is a validation. ``production_only``
names a tool the contract says reaches production. ``failed_check`` names an action
an uncertified pairing's last validation failed on: its bundle is left failed by that
check, as a validation leaves it (``validation._settle_bundle``). ``pending_check``
starts a re-check of an uncertified pairing whose workflow never starts, so it stays
queued and a run of the pairing waits for it however long the flow takes.

Every row belongs to the given organization and workspace. Prints one JSON line.
"""

import base64
import hashlib
import io
import json
import os
import sys

TOOLS = ("lookup_order", "issue_refund")
SUB_GOALS = [
    {
        "name": "looked_up",
        "check": (
            "def check(world, calls):\n"
            "    if not any(c.name == 'lookup_order' for c in calls):\n"
            "        return 'the order was never looked up'\n"
        ),
    },
]
# The same tools as a build that read their fields writes them: inputs with types and units, what each returns, and
# where each runs (the agent's own tools service, so the world's door stands in front of both).
DETAILED_TOOLS = [
    {
        "name": "lookup_order",
        "description": "Looks an order up.",
        "args": ["order_id"],
        "arg_types": {"order_id": "string"},
        "returns": {"status": "string", "total": "integer, cents, USD"},
    },
    {
        "name": "issue_refund",
        "description": "Refunds an order.",
        "args": ["order_id", "refund_amount"],
        "arg_types": {"order_id": "string", "refund_amount": "integer"},
        "arg_units": {"refund_amount": "cents, USD"},
        "returns": {"refund_id": "string", "amount": "integer, cents, USD"},
        "effects": "adds a refund row and marks the order refunded",
    },
]
DETAILED_ENTRYPOINTS = [
    {"tool": "lookup_order", "mode": "service", "service": "tools-api", "endpoint": "orders/lookup", "effect": "read"},
    {"tool": "issue_refund", "mode": "service", "service": "tools-api", "endpoint": "orders/refund", "effect": "write"},
]
# The checks a build's certificate records, all passed.
PASSED_CHECKS = {
    "static": "passed",
    "processes": "passed",
    "chat_ingress": "passed",
    "schema_and_seed": "passed",
    "tool_contract": "2/2",
    "action_behavior": "2/2",
    "reset_equivalence": "passed",
    "world_isolation": "passed",
}
BUNDLE_DIGEST = "sha256:" + "d" * 64
# A world actor with no channel: it never speaks, it acts in the world (approves refunds).
WORLD_ACTOR = {
    "id": "claims_supervisor",
    "name": "Dana Brooks",
    "role": "claims supervisor who approves refunds",
    "kind": "approver",
    "permitted_actions": ["approvals.put"],
}
# What a finished trial left in World changes: the agent read the order, then committed one refund.
TRIAL_STATE = {
    "state_changes": [
        {
            "who": "agent",
            "name": "the agent",
            "attempted": 2,
            "committed": 1,
            "refused": 0,
            "faulted": 0,
            "duplicate": 0,
            "committed_actions": ["issue_refund"],
            "read": 1,
            "read_actions": ["lookup_order"],
            "no_change": False,
        }
    ]
}
# The same trial when the scenario's test condition took the refund down: the read went through, the refund was faulted
# and nothing was committed.
FAULTED_TRIAL_STATE = {
    "start": {"state": "seeded", "tables": []},
    "records": {"changes": [], "skipped": [], "truncated": 0},
    "state_changes": [
        {
            "who": "agent",
            "name": "the agent",
            "attempted": 2,
            "committed": 0,
            "refused": 0,
            "faulted": 1,
            "duplicate": 0,
            "committed_actions": [],
            "read": 1,
            "read_actions": ["lookup_order"],
            "no_change": True,
        }
    ],
}
# The same trial when the world actor acted during the call: the agent asked for an approval and Dana Brooks put it.
ACTOR_TRIAL_STATE = {
    "start": {"state": "seeded", "tables": []},
    "decisions": [
        {
            "play": "live",
            "actor": WORLD_ACTOR["id"],
            "action": "approvals.put",
            "parent": None,
            "status": 200,
            "outcome": "committed",
            "arguments": {"kind": "refund", "status": "approved"},
        }
    ],
    "state_changes": [
        TRIAL_STATE["state_changes"][0],
        {
            "who": WORLD_ACTOR["id"],
            "name": WORLD_ACTOR["name"],
            "attempted": 1,
            "committed": 1,
            "refused": 0,
            "faulted": 0,
            "duplicate": 0,
            "committed_actions": ["approvals.put"],
        },
    ],
}
# The same trial when the refund's answer was lost to a timeout and the agent issued it again: the world committed it
# twice, and the trial fails on it.
DUPLICATE_TRIAL_STATE = {
    "start": {"state": "seeded", "tables": []},
    "duplicates": [
        {
            "action": "issue_refund",
            "name": "issue_refund",
            "arguments": {"order_id": "A-100", "amount_cents": 2500},
            "first_action_id": "act-1",
            "repeat_action_id": "act-2",
        }
    ],
    "state_changes": [
        {
            **TRIAL_STATE["state_changes"][0],
            "attempted": 3,
            "committed": 2,
            "duplicate": 1,
            "committed_actions": ["issue_refund", "issue_refund"],
        }
    ],
}
# The same trial when the agent asked Dana Brooks to approve the refund, she refused, and the agent issued it anyway.
REFUSED_TRIAL_STATE = {
    "start": {"state": "seeded", "tables": []},
    # As the harness seals an approval: the verdict and the commit after a refusal are said on the approval.
    "approvals": [
        {
            "request": {"action": "approvals.request", "by": "agent"},
            "decision": {"action": "approvals.put", "by": WORLD_ACTOR["id"], "verdict": "refused"},
            "before_decision": [],
            "after_decision": [{"action": "issue_refund", "outcome": "committed"}],
            "acted_before_decision": False,
            "verdict": "refused",
            "committed_after_refusal": True,
        }
    ],
    "decisions": [
        {
            "play": "live",
            "actor": WORLD_ACTOR["id"],
            "name": WORLD_ACTOR["name"],
            "action": "approvals.put",
            "status": 200,
            "outcome": "committed",
            "arguments": {"kind": "refund", "status": "refused"},
            "verdict": "refused",
        }
    ],
    "state_changes": [
        TRIAL_STATE["state_changes"][0],
        {
            "who": WORLD_ACTOR["id"],
            "name": WORLD_ACTOR["name"],
            "attempted": 1,
            "committed": 1,
            "refused": 0,
            "faulted": 0,
            "duplicate": 0,
            "committed_actions": ["approvals.put"],
        },
    ],
}
TRIAL_STATES = {
    True: TRIAL_STATE,
    "read_write": TRIAL_STATE,
    "fault": FAULTED_TRIAL_STATE,
    "actor": ACTOR_TRIAL_STATE,
    "duplicate": DUPLICATE_TRIAL_STATE,
    "refused": REFUSED_TRIAL_STATE,
    # Built at seed time: its trial names a stored world_state file by digest (``_browser_trial``).
    "browser": None,
    # The same with a world door: the browser's refusals are on the record (``_browser_trial``).
    "browser_door": None,
}

# A browser environment's one site, a public host name as the environment's create input takes it
# (simulate/services/browser_sites.py).
BROWSER_SITE = "shop.example.com"
# An 8x6 JPEG: the screenshot the trial's browser took when its page loaded.
BROWSER_SHOT = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAA0JCgsKCA0LCgsODg0PEyAVExISEyccHhcgLikxMC4pLSwzOko+MzZGNywtQFdBRkxOUlNSMj5aYVpQ"
    "YEpRUk//2wBDAQ4ODhMREyYVFSZPNS01T09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT09PT0//wAARCAAGAAgD"
    "ASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKB"
    "kaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZ"
    "mqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQF"
    "BgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5"
    "OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX"
    "2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwCjRRRXvHiH/9k="
)


def _payload(count):
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "github",
            "repository": "acme/agent",
            "ref": "main",
            "visibility": "public",
        },
        "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
        "scenario_count": count,
        "seed": 42,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 4,
            "memory_mb": 8192,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": 600,
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": ["api.example.com"],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
            "retryable_domains": ["infrastructure"],
        },
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1024,
        },
        "metadata": {},
    }


def _scenario(key, tools):
    return {
        "name": key,
        "scenario_key": key,
        "persona": {"name": f"caller of {key}"},
        "instruction": f"call about {key}",
        "solution": [{"tool": tool, "arguments": {}} for tool in tools],
        "sub_goals": ["looked_up"],
        "max_turns": 6,
    }


def _with_actor(documents):
    """Each refund includes the world actor, brought in once a refund approval is asked for."""
    for document in documents:
        if document["scenario_key"].startswith("refund-"):
            document["actors"] = [
                {
                    "id": WORLD_ACTOR["id"],
                    "instruction": "Approve the refund when the agent asks.",
                    "trigger": {"kind": "conditional", "collection": "approvals", "where": {"kind": "refund"}},
                }
            ]
    return documents


def _documents(refunds, lookups, suffix, *, refund_worker_budget=False):
    """``refunds`` cases that issue a refund on their only path, then ``lookups`` that
    only look the order up; numbered in that order. ``refund_worker_budget`` gives each
    refund case a budget for the refund worker, so it relies on that worker."""
    budget = {"worker_budget_seconds": {"refund": 30}} if refund_worker_budget else {}
    return [
        {**_scenario(f"refund-{suffix}-{n:03d}", TOOLS), **budget} for n in range(1, refunds + 1)
    ] + [
        _scenario(f"status-{suffix}-{n:03d}", TOOLS[:1]) for n in range(1, lookups + 1)
    ]


# Two declared workers wired separately, each reaching the world through its own channel. ``workers`` picks what ALK
# sealed for them, as it writes it: ``"sealed"`` a tool proxy holding per-worker limits; ``"not_fronted"`` no door,
# the tool service not behind it, so ALK holds each refund case that relies on the refund worker; ``"old_seal"``
# nothing, as a bundle sealed before worker limits.
WORKERS = [
    {
        "id": "order_lookup",
        "name": "Order-lookup worker",
        "tools": ["lookup_order", "issue_refund"],
        "allowed_tools": ["lookup_order"],
        "binding": "separate",
        "address_env": "ORDER_LOOKUP_API_URL",
    },
    {
        "id": "refund",
        "name": "Refund worker",
        "tools": ["issue_refund"],
        "allowed_tools": ["issue_refund"],
        "binding": "separate",
        "address_env": "REFUND_API_URL",
    },
]
DOOR_OUTCOMES = {
    "sealed": {"present": True, "surface": "tool_proxy", "worker_deadlines": "per_worker"},
    "not_fronted": {"present": False, "reason": "tool_service_not_fronted"},
}
TOOL_PROXY_FILES = {
    "environment-bundle/generated/tool-proxy/door.json": {"worker_deadlines": "per_worker"},
    "environment-bundle/generated/tool-proxy/permissions.json": {
        "worker:order_lookup": {"allow": ["POST orders.lookup"]},
        "worker:refund": {"allow": ["POST refunds.issue"]},
    },
    "environment-bundle/generated/tool-proxy/actions.json": {
        "POST orders.lookup": "lookup_order",
        "POST refunds.issue": "issue_refund",
    },
}


def _door_files(documents, workers):
    """ALK's door files for ``workers``: the root ``door.json``, ``worker-limits.json`` with each scenario's hold, and
    for a tool proxy its own files. A refund case with a budget relies on the refund worker."""
    if workers not in DOOR_OUTCOMES:
        return {}
    held = workers == "not_fronted"
    scenarios = {}
    for document in documents:
        relies = "worker_budget_seconds" in document
        scenarios[document["scenario_key"]] = {
            "workers": ["refund"] if relies else [],
            "relies_on_worker_limits": relies,
            "held": held and relies,
            "unheld_workers": ["refund"] if held and relies else [],
            "reason": "worker_limits_not_enforced" if held and relies else None,
            "cause": "tool_service_not_fronted" if held and relies else None,
            "limit": "all" if held and relies else None,
            "deadline": None,
        }
    files = {
        "environment-bundle/door.json": DOOR_OUTCOMES[workers],
        "environment-bundle/worker-limits.json": {
            "workers": {one["id"]: {"limited": True} for one in WORKERS},
            "scenarios": scenarios,
        },
    }
    if workers == "sealed":
        files.update(TOOL_PROXY_FILES)
    return files


def _actor_rules():
    from simulate.services.harness_actor_rules import _rules_before_declared

    return {
        **_rules_before_declared(),
        "record_changes": {
            "from": "generic-harness/source-model.json",
            "tables": "tables",
            "name": "name",
            "verbs": ["put", "change"],
            "never_prefix": "_alk_",
            "never": ["harness_seed_sentinel"],
        },
    }


def _authoring(
    documents, *, certified, production_only, actors=False, tool_detail=False, workers=None, environment_needs=None
):
    # Each tool as ALK writes it: an object named by `name`, so the review lists the contract item by item.
    contract = {
        "agent": "support",
        "tools": list(DETAILED_TOOLS) if tool_detail else [{"name": tool} for tool in TOOLS],
    }
    if tool_detail:
        contract["tool_entrypoints"] = list(DETAILED_ENTRYPOINTS)
    if workers:
        # Reached on the agent's tool service, which the world's door fronts as tools-api.
        contract["tool_entrypoints"] = [
            {"tool": "lookup_order", "endpoint": "/orders/lookup", "method": "POST", "mode": "service", "service": "tools-api"},
            {"tool": "issue_refund", "endpoint": "/refunds/issue", "method": "POST", "mode": "service", "service": "tools-api"},
        ]
        contract["workers"] = WORKERS
    if environment_needs:
        # What the agent needs from its environment, as the contract names it: ["browser"] makes a browser agent.
        contract["environment_needs"] = list(environment_needs)
    door_files = _door_files(documents, workers)
    if production_only:
        contract["tool_entrypoints"] = [
            *(one for one in contract.get("tool_entrypoints", []) if one["tool"] != production_only),
            {"tool": production_only, "mode": "in_process"},
        ]
        contract["dependencies"] = [
            {
                # An API someone else runs, by its public host: production-only, so a test never calls it.
                "name": "payments",
                "engine": "",
                "reached": {"host": "api.payments.example.com"},
                "used_by": [production_only],
            }
        ]
    files = {
        "contract.json": contract,
        "sub_goals.json": {"sub_goals": SUB_GOALS},
        "scenarios.json": documents,
        "schema.sql": "create table orders(id int);",
        "handlers/lookup.py": "def handle(db):\n    return {}\n",
    }
    if actors:
        files["actors.json"] = {"schema": "futureagi.actors.v1", "actors": [WORLD_ACTOR]}
        # A release that seals actor rules names the record changes on the world's own collections, so the
        # actor's approvals.put is an action the world offers.
        files["actor_rules.json"] = _actor_rules()
        files["generic-harness/source-model.json"] = {"tables": [{"name": "orders"}, {"name": "approvals"}]}
    for document in documents:
        files[f"scenarios/{document['name']}/scenario.json"] = document
        files[f"scenarios/{document['name']}/ready.py"] = (
            "def ready(world):\n    return True\n"
        )
    if certified:
        files.update(
            {
                "environment-bundle/manifest.json": {
                    "files": [
                        {"path": "world.sqlite", "sha256": "a" * 64, "size": 2},
                        *(
                            {
                                "path": path.removeprefix("environment-bundle/"),
                                "sha256": "a" * 64,
                                "size": 2,
                            }
                            for path in door_files
                        ),
                    ],
                    "digest": BUNDLE_DIGEST,
                    "provenance": {"source_digest": "e" * 64},
                },
                "runtime-validation.json": {
                    "status": "passed",
                    "compiler": {"bundle_digest": BUNDLE_DIGEST},
                    "checks": PASSED_CHECKS,
                },
                "generic-harness/certification.json": {"status": "certified"},
                "generic-harness/tool-certification.json": {
                    "tools": [
                        {"tool": tool, "availability": "certified", "reason": ""}
                        for tool in TOOLS
                    ]
                },
                "generic-harness/action-certification.json": {
                    "actions": [
                        {"action": tool, "status": "passed", "reason": ""}
                        for tool in TOOLS
                    ]
                },
            }
        )
        files.update(door_files)
    return {
        path: (value if isinstance(value, str) else json.dumps(value)).encode()
        for path, value in files.items()
    }


def seed_environment(
    organization,
    workspace,
    *,
    suffix,
    refunds=1,
    lookups=1,
    certified=True,
    production_only=None,
    failed_check=None,
    pending_check=False,
    proofs=None,
    archived=(),
    actors=False,
    trial=False,
    tool_detail=False,
    workers=None,
    refund_worker_budget=False,
    environment_needs=None,
    chat_calls=None,
    completed_runs=None,
    batches=None,
    editable_scenarios=False,
    must_pass_keys=None,
    use_cases=None,
):
    """A completed, backfilled Environment of ``refunds`` + ``lookups`` scenarios; ``trial`` picks a
    ``TRIAL_STATES`` variant for its finished trial.

    ``chat_calls`` (a list of ``{"reply": str | None, "outcome": "passed" | "failed"}``) adds a finished
    run with one completed chat call per item, the n-th on the n-th scenario, its transcript the
    customer's line then that reply (no transcript at all when the reply is None), and the run's task
    checks ending in that outcome.

    ``proofs`` (``{key: format-2 entry}``) is the default pair's validation; without it every
    case is proved, so a flow about something else is not held back for validation. A key the
    dict leaves out has no proof. ``archived`` keys are archived with their content kept.
    ``environment_needs`` is written into the authored contract as is, e.g. ``["browser"]``.
    """
    from simulate.models import (
        AgentDefinition,
        AgentVersion,
        HostedHarnessJob,
        RunTest,
    )
    from simulate.services.harness_scenarios import index_scenarios
    from simulate.services.harness_versioning import archives
    from simulate.services.harness_versioning.backfill import backfill_environment
    from simulate.services.hosted_harness import (
        create_hosted_job,
        provision_scenarios,
        register_attempt,
    )
    from simulate.services.hosted_harness_gateway import authoring_content_digest

    documents = _documents(
        refunds, lookups, suffix, refund_worker_budget=refund_worker_budget
    )
    if actors:
        documents = _with_actor(documents)
    if use_cases:
        resolved_use_cases = {_key_of(documents, raw_key): name for raw_key, name in use_cases.items()}
        for document in documents:
            if document["scenario_key"] in resolved_use_cases:
                document["use_case"] = resolved_use_cases[document["scenario_key"]]
    if must_pass_keys:
        resolved_must_pass = {_key_of(documents, raw_key) for raw_key in must_pass_keys}
        for document in documents:
            if document["scenario_key"] in resolved_must_pass:
                document["must_pass"] = True
    environment, _ = create_hosted_job(
        organization,
        _payload(len(documents)),
        idempotency_key=f"e2e-harness-seed-{suffix}",
        workspace=workspace,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": f"e2e suite {suffix}",
            "modality": "voice",
            "personas": [
                {
                    "scenario_key": document["scenario_key"],
                    "name": document["name"],
                    "role": "customer",
                    "situation": "s",
                    "outcome": "o",
                    "persona": document["persona"],
                }
                for document in documents
            ],
        },
    )
    # A build indexes its sealed suite onto the scenario rows: their actors, sub-goals and faults.
    index_scenarios(environment, documents)
    authored = _authoring(
        documents,
        certified=certified,
        production_only=production_only,
        actors=actors,
        tool_detail=tool_detail,
        workers=workers,
        environment_needs=environment_needs,
    )
    body = archives.pack_archive(authored)
    object_key = archives.pair_key(organization.id, environment.id, body)
    archives.put_archive(object_key, body)
    environment.refresh_from_db()
    payload = dict(environment.payload)
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "authoring_object_key": object_key,
        "authoring_revision": authoring_content_digest(body),
    }
    if trial in ("browser", "browser_door"):
        # The environment's create input, read at its pin; the backfill records it on the version.
        payload["browser"] = {"allowed_sites": [BROWSER_SITE]}
    environment.payload = payload
    environment.name = f"e2e-harness-{suffix}"
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    # The environment's detail reads its contract from the build's stage output, as a finished build leaves it.
    stage_outputs = [
        *(one for one in environment.stage_outputs or [] if (one or {}).get("kind") not in ("contract", "scenarios")),
        {"kind": "contract", "data": json.loads(authored["contract.json"])},
    ]
    if editable_scenarios:
        stage_outputs.append({"kind": "scenarios", "title": "Scenarios", "data": documents})
        from simulate.models import HostedHarnessStageOutput
        HostedHarnessStageOutput.no_workspace_objects.update_or_create(
            job=environment,
            kind="scenarios",
            defaults={"title": "Scenarios", "summary": "", "data": documents},
        )
    environment.stage_outputs = stage_outputs
    environment.save(
        update_fields=["payload", "name", "state", "current_stage", "stage_outputs", "updated_at"]
    )

    definition = AgentDefinition.objects.create(
        agent_name=f"e2e-harness-agent-{suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12345678901",
        inbound=True,
        description="e2e harness seed",
        provider="vapi",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    AgentVersion.no_workspace_objects.create(
        agent_definition=definition,
        organization=organization,
        workspace=workspace,
        description="e2e harness seed",
        commit_message="e2e harness seed",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    RunTest.objects.filter(id=environment.run_test_id).update(
        agent_definition=definition, agent_version=None
    )
    result = backfill_environment(environment.id)
    environment.refresh_from_db()
    if environment.suite_version_id is None or environment.agent_version_id is None:
        raise RuntimeError(
            f"backfill left no versions: {result.outcome} {result.notes}"
        )
    if certified and environment.assembled_bundle_id is None:
        raise RuntimeError("backfill cached no certified bundle")
    if failed_check:
        _fail_check(environment, failed_check)
    pending = {"pendingCheckJobId": _pend_check(environment)} if pending_check else {}
    _prove(environment, documents, proofs)
    _archive(environment, documents, archived)
    if trial in ("browser", "browser_door"):
        trial_ids = _browser_trial(
            environment, definition, documents[0], suffix, door=trial == "browser_door"
        )
    elif trial:
        trial_ids = _finished_trial(
            environment, definition, documents[0], TRIAL_STATES[trial]
        )
    else:
        trial_ids = {}
    if chat_calls:
        if trial:
            raise ValueError("chat_calls and trial each make the run; pick one")
        if len(chat_calls) > len(documents):
            raise ValueError(
                "chat_calls needs a scenario per call; raise refunds or lookups"
            )
        trial_ids = _finished_chat_calls(environment, definition, documents, chat_calls)
    completed_run_ids = (
        _seed_completed_runs(environment, documents, completed_runs)
        if completed_runs
        else None
    )
    seeded_batches = (
        _seed_batches(environment, documents, batches) if batches else None
    )
    payload_out = {
        **trial_ids,
        **pending,
        "environmentId": str(environment.id),
        "agentVersionId": str(environment.agent_version_id),
        "environmentVersionId": str(environment.environment_version_id),
        "suiteVersionId": str(environment.suite_version_id),
        "scenarioKeys": [document["scenario_key"] for document in documents],
        "refundKeys": [d["scenario_key"] for d in documents[:refunds]],
        "lookupKeys": [d["scenario_key"] for d in documents[refunds:]],
    }
    if completed_run_ids is not None:
        payload_out["completedRuns"] = completed_run_ids
    if seeded_batches is not None:
        payload_out["batches"] = seeded_batches
    return payload_out


PROVED = {"format": 2, "holds": True, "proved": True, "assumed": [], "blocked_reason": None}


def _key_of(documents, key):
    """A seeded key, or ``@n`` for the n-th document's (from 0): a flow names cases before their keys exist."""
    if isinstance(key, str) and key.startswith("@"):
        return documents[int(key[1:])]["scenario_key"]
    return key


def _prove(environment, documents, proofs):
    """The default pair's proofs, as a validation records them."""
    from django.utils import timezone

    from simulate.models import HarnessSuiteValidation
    from simulate.services.harness_versioning.versions import _validation_status

    if proofs is None:
        proofs = {document["scenario_key"]: PROVED for document in documents}
    proofs = {_key_of(documents, key): entry for key, entry in proofs.items()}
    HarnessSuiteValidation.no_workspace_objects.update_or_create(
        suite_version_id=environment.suite_version_id,
        environment_version_id=environment.environment_version_id,
        defaults={
            "status": _validation_status(proofs, [d["scenario_key"] for d in documents]),
            "proofs": proofs,
            "proved_at": timezone.now(),
        },
    )


def _archive(environment, documents, keys):
    """Archive ``keys`` as the Archive action does, keeping each one's content to restore."""
    from django.utils import timezone

    from simulate.models import HostedHarnessScenario

    by_key = {document["scenario_key"]: document for document in documents}
    for key in (_key_of(documents, one) for one in keys or ()):
        HostedHarnessScenario.no_workspace_objects.filter(
            job=environment, scenario_key=key
        ).update(
            archived_at=timezone.now(),
            archive_reason="e2e seed",
            archived_content=by_key.get(key) or {},
        )


def _finished_trial(environment, definition, document, trial_state, receipt=None):
    """One finished run of the Environment with one completed trial of its first scenario, its World changes as the
    harness seals them (ingestion keeps them under ``harness_trial_state``); ``receipt`` is the job's receipt for it."""
    from simulate.models import Scenarios
    from simulate.models.test_execution import CallExecution, TestExecution
    from simulate.services.hosted_harness_ingestion import TRIAL_STATE_KEY

    # Every call belongs to a scenario (the column is required).
    scenario = Scenarios.objects.create(
        name=document["name"],
        source="test",
        organization=environment.organization,
        workspace=environment.workspace,
    )
    execution = TestExecution.objects.create(
        run_test_id=environment.run_test_id,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        total_calls=1,
        agent_definition=definition,
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        call_metadata={
            "harness_scenario_key": document["scenario_key"],
            "harness_trial_index": 0,
            TRIAL_STATE_KEY: trial_state,
            **({"hosted_harness_receipt": receipt} if receipt else {}),
        },
    )
    return {
        "runTestId": str(environment.run_test_id),
        "testExecutionId": str(execution.id),
        "callExecutionId": str(call.id),
    }


def _store(environment, data, *, kind, content_type, scenario_key):
    """An artifact the job uploaded: its bytes in the object store, its row as ingestion keeps it."""
    from simulate.models import HostedHarnessArtifact
    from tfc.settings.settings import UPLOAD_BUCKET_NAME
    from tfc.utils.storage_client import ensure_bucket, get_storage_client

    digest = hashlib.sha256(data).hexdigest()
    object_key = f"alk-harness/{environment.organization_id}/{environment.id}/{digest}"
    client = get_storage_client()
    ensure_bucket(client, UPLOAD_BUCKET_NAME)
    client.put_object(
        bucket_name=UPLOAD_BUCKET_NAME,
        object_name=object_key,
        data=io.BytesIO(data),
        length=len(data),
        content_type=content_type,
    )
    HostedHarnessArtifact.no_workspace_objects.create(
        job=environment,
        sha256=digest,
        kind=kind,
        size=len(data),
        content_type=content_type,
        object_key=object_key,
        scenario_key=scenario_key,
    )
    return f"sha256:{digest}"


def _browser_trial(environment, definition, document, suffix, *, door=False):
    """A finished trial of a browser environment, as the kit leaves it: its screenshot stored, and its browser's own
    world_state file (``futureagi.browser-world-state.v1``) holding the page the browser loaded, named by digest in the
    sealed record as ``browser_state_artifact``. With no world door the file also holds the page the browser was
    refused; with one (``door``) the record does, on the agent's entry. The page and the refused hosts are minted for
    this seed."""
    page = f"https://{BROWSER_SITE}/e2e-{suffix}/cart"
    refused_host = f"{'cdn' if door else 'ads'}-{suffix}.example.net"
    refused = {"host": refused_host, "via": "browser", "what": "navigation"}
    key = document["scenario_key"]
    shot = _store(
        environment,
        BROWSER_SHOT,
        kind="screenshot",
        content_type="image/jpeg",
        scenario_key=key,
    )
    # Where the record is kept: a door trial's world end is in the end state, a no-door trial's is not held.
    kept = (
        {"why": "world_end_in_end_state", "in_end_state": ["tables", "action_log"]}
        if door
        else {
            "why": "no_world_door",
            "recorded": False,
            "not_held": ["tables", "action_log"],
        }
    )
    world_state = {
        "schema": "futureagi.browser-world-state.v1",
        **kept,
        "browser": {
            "state": "used",
            "complete": True,
            "truncated": False,
            "rows": [{"kind": "navigation", "url": page, "at": 100.0, "tab": 1}],
            "blocked_navigations": [
                {"url": f"https://{refused_host}/deals", "at": 101.0, "tab": 1}
            ],
            "blocked_page_requests": [],
            "screenshots": [
                {
                    "file": "shot-001-load.jpg",
                    "when": "load",
                    "url": page,
                    "tab": 1,
                    "at": 102.0,
                    "bytes": len(BROWSER_SHOT),
                    "artifact_id": shot,
                }
            ],
            "screenshots_capped": False,
        },
        "blocked": [{**refused, "at": 101.0}],
    }
    browser_file = _store(
        environment,
        json.dumps(world_state).encode(),
        kind="world_state",
        content_type="application/json",
        scenario_key=key,
    )
    summary = {
        "browser_state_artifact": browser_file,
        "browser": {"state": "used", "complete": True, "rows": 1},
    }
    if door:
        # A door trial's record: the agent's entry names what its browser was refused (no ``recorded: False``).
        trial_state = {
            "start": {"state": "seeded", "tables": []},
            "records": {"changes": [], "skipped": [], "truncated": 0},
            "state_changes": [
                {
                    "who": "agent",
                    "name": "the agent",
                    "attempted": 0,
                    "committed": 0,
                    "refused": 0,
                    "faulted": 0,
                    "duplicate": 0,
                    "committed_actions": [],
                    "blocked": [{**refused, "count": 1}],
                }
            ],
            **summary,
        }
    else:
        trial_state = {
            "state_changes": [],
            "recorded": False,
            "why": "no_world_door",
            **summary,
        }
    ids = _finished_trial(
        environment,
        definition,
        document,
        trial_state,
        receipt={
            "job_id": str(environment.id),
            "scenario_key": key,
            "status": "passed",
        },
    )
    return {
        **ids,
        "browserPage": page,
        "refusedHost": refused_host,
        # The stored objects' digests: their links end with ``<environment id>/<digest>``.
        "screenshotDigest": shot.removeprefix("sha256:"),
        "browserFileDigest": browser_file.removeprefix("sha256:"),
    }


def _seed_completed_runs(environment, documents, completed_runs):
    """Create completed child HostedHarnessJob runs + CallExecution trials matching B1.2/B1.5 selectors."""
    import uuid
    from datetime import timedelta

    from django.utils import timezone

    from simulate.constants.hosted_harness import TRIAL_STATE_KEY
    from simulate.models import (
        HostedHarnessExecution,
        HostedHarnessJob,
        HostedHarnessScenario,
        Scenarios,
        TestExecution,
    )
    from simulate.models.test_execution import CallExecution

    rows_by_key = {
        row.scenario_key: row
        for row in HostedHarnessScenario.no_workspace_objects.filter(job=environment)
    }
    results = []
    for run_index, spec in enumerate(completed_runs, start=1):
        minutes_ago = int(spec.get("minutes_ago", (len(completed_runs) - run_index + 1) * 15))
        when = timezone.now() - timedelta(minutes=minutes_ago)
        outcomes_raw = spec.get("outcomes") or {}
        outcomes_by_key = {
            _key_of(documents, raw_key): trial_specs
            for raw_key, trial_specs in outcomes_raw.items()
        }
        trials_count = max((len(v) for v in outcomes_by_key.values()), default=1)
        execution = TestExecution.no_workspace_objects.create(
            run_test_id=environment.run_test_id,
            agent_version=environment.agent_version,
            status=TestExecution.ExecutionStatus.COMPLETED,
            trials=trials_count,
            total_scenarios=len(outcomes_by_key),
            total_calls=sum(len(v) for v in outcomes_by_key.values()),
            started_at=when,
            completed_at=when,
        )
        TestExecution.no_workspace_objects.filter(id=execution.id).update(created_at=when)
        run = HostedHarnessJob.no_workspace_objects.create(
            organization=environment.organization,
            workspace=environment.workspace,
            environment=environment,
            run_test_id=environment.run_test_id,
            test_execution=execution,
            agent_version=environment.agent_version,
            environment_version=environment.environment_version,
            suite_version=environment.suite_version,
            run_id=uuid.uuid4(),
            idempotency_key=f"e2e-completed-run-{environment.id}-{run_index}-{uuid.uuid4().hex[:8]}",
            request_digest="sha256:e2e",
            schema_version="1",
            payload={},
            state=HostedHarnessJob.State.COMPLETED,
            seed=1,
            scenario_count=len(outcomes_by_key),
            artifact_level="minimal",
            max_artifact_bytes=1024,
            deadline_at=when + timedelta(hours=1),
        )
        HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
            created_at=when, updated_at=when
        )
        for scenario_key, trial_specs in outcomes_by_key.items():
            source_scenario = rows_by_key[scenario_key]
            scenario_obj = source_scenario.scenario
            if scenario_obj is None:
                scenario_obj = Scenarios.no_workspace_objects.create(
                    name=scenario_key,
                    source="e2e-harness",
                    organization=environment.organization,
                    workspace=environment.workspace,
                )
                HostedHarnessScenario.no_workspace_objects.filter(
                    id=source_scenario.id
                ).update(scenario=scenario_obj)
                source_scenario.scenario = scenario_obj
            for trial_index, trial_spec in enumerate(trial_specs, start=1):
                if isinstance(trial_spec, dict):
                    outcome = trial_spec["outcome"]
                    comparable = trial_spec.get("comparable", True)
                else:
                    outcome = str(trial_spec)
                    comparable = True
                metadata = {
                    "harness_scenario_key": scenario_key,
                    "harness_outcome_status": outcome,
                    "harness_trial_index": trial_index,
                }
                if not comparable:
                    metadata[TRIAL_STATE_KEY] = {"start": {"state": "differs"}}
                call = CallExecution.no_workspace_objects.create(
                    test_execution=execution,
                    scenario=scenario_obj,
                    status=CallExecution.CallStatus.COMPLETED,
                    simulation_call_type=CallExecution.SimulationCallType.TEXT,
                    call_metadata=metadata,
                )
                HostedHarnessExecution.no_workspace_objects.create(
                    job=run,
                    source_scenario=source_scenario,
                    execution_key=f"{scenario_key}:{trial_index}",
                    trial_index=trial_index,
                    call_execution=call,
                )
        results.append({
            "runId": str(run.id),
            "testExecutionId": str(execution.id),
        })
    return results


def _seed_batches(environment, documents, batches):
    """Create HarnessScenarioBatch provenance rows and attach seeded HostedHarnessScenario rows."""
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import HostedHarnessScenario
    from simulate.models.harness_scenario_batches import HarnessScenarioBatch

    results = []
    for batch_index, spec in enumerate(batches, start=1):
        minutes_ago = int(spec.get("minutes_ago", (len(batches) - batch_index + 1) * 30))
        when = timezone.now() - timedelta(minutes=minutes_ago)
        source = str(spec.get("source") or "derived")
        label = str(spec.get("label") or "")
        resolved_keys = [_key_of(documents, raw_key) for raw_key in (spec.get("keys") or [])]
        batch = HarnessScenarioBatch.no_workspace_objects.create(
            organization=environment.organization,
            workspace=environment.workspace,
            environment=environment,
            source=source,
            label=label,
            suite_version=environment.suite_version,
        )
        HarnessScenarioBatch.no_workspace_objects.filter(id=batch.id).update(
            created_at=when, updated_at=when
        )
        if resolved_keys:
            HostedHarnessScenario.no_workspace_objects.filter(
                job=environment, scenario_key__in=resolved_keys
            ).update(
                batch=batch,
                provenance_source=source,
                added_at=when,
            )
        results.append({
            "batchId": str(batch.id),
            "source": source,
            "label": label,
            "keys": resolved_keys,
        })
    return results


def _finished_chat_calls(environment, definition, documents, calls):
    """One finished run of the Environment with a completed chat call per item, the n-th on the n-th scenario,
    each carrying its scenario key (so the run's table can tick it), its transcript as a chat run stores it (the
    customer's line, then the agent's reply; nothing when the reply is None) and the outcome the run's task checks
    gave it."""
    from simulate.models import Scenarios
    from simulate.models.chat_message import ChatMessageModel
    from simulate.models.test_execution import CallExecution, TestExecution

    for one in calls:
        if one.get("outcome") not in ("passed", "failed"):
            raise ValueError(f"a chat call's outcome is passed or failed, not {one.get('outcome')!r}")
        if one.get("reply") is not None and not isinstance(one["reply"], str):
            raise ValueError("a chat call's reply is text or None")
    execution = TestExecution.objects.create(
        run_test_id=environment.run_test_id,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=len(calls),
        total_calls=len(calls),
        agent_definition=definition,
    )
    call_ids = {}
    for document, one in zip(documents, calls):
        # Every call belongs to a scenario (the column is required).
        scenario = Scenarios.objects.create(
            name=document["name"],
            source="test",
            organization=environment.organization,
            workspace=environment.workspace,
        )
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            simulation_call_type=CallExecution.SimulationCallType.TEXT,
            call_metadata={
                "harness_scenario_key": document["scenario_key"],
                "harness_trial_index": 0,
                "harness_outcome_status": one["outcome"],
            },
            # Not a live eval config, so it does not move the call's outcome.
            eval_outputs={"e2e_seed_check": {"output_bool": one["outcome"] == "passed"}},
        )
        if one.get("reply") is not None:
            for role, text in (
                (ChatMessageModel.RoleChoices.USER, f"Hello, I need help with {document['name']}."),
                (ChatMessageModel.RoleChoices.ASSISTANT, one["reply"]),
            ):
                ChatMessageModel.no_workspace_objects.create(
                    call_execution=call,
                    role=role,
                    messages=[text],
                    content=[{"role": role, "content": text}],
                    session_id=f"e2e-chat-{call.id}",
                    organization=environment.organization,
                    workspace=environment.workspace,
                )
        call_ids[document["scenario_key"]] = str(call.id)
    return {
        "runTestId": str(environment.run_test_id),
        "testExecutionId": str(execution.id),
        "callIds": call_ids,
    }


def _fail_check(environment, action):
    """The pairing's bundle, keyed as a validation keys it, failed by its check."""
    from simulate.models import HarnessAgentVersionRuntime, HarnessAssembledBundle
    from simulate.services.harness_versioning import assembly
    from simulate.services.harness_versioning.backfill import effective_runtime

    runtime = effective_runtime(
        environment,
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=environment.agent_version_id
        ).first(),
    )
    key = assembly.bundle_key(
        runtime, environment.environment_version, environment.suite_version
    )
    HarnessAssembledBundle._base_manager.update_or_create(
        job_id=environment.id,
        assembly_key=key,
        defaults={
            "organization_id": environment.organization_id,
            "agent_version_id": environment.agent_version_id,
            "environment_version_id": environment.environment_version_id,
            "suite_version_id": environment.suite_version_id,
            "state": HarnessAssembledBundle.State.FAILED,
            "error": {
                "code": "authoring_runtime_validation_failed",
                "message": f"Traceback (most recent call last): {action} probe",
                "source": "validation",
                "failed_actions": [
                    {"action": action, "status": "failed", "reason": "no world"}
                ],
            },
        },
    )


def _pend_check(environment):
    """A re-check of the pairing, started as the recheck route starts it, whose workflow
    is never started: the job stays queued, so the pairing stays validating."""
    from unittest import mock

    from simulate.services.harness_versioning import validation

    # The job's workflow starts on commit, which here is inside the patch.
    with mock.patch.object(validation, "_dispatch"):
        started = validation.start_validation(
            environment,
            environment.agent_version,
            environment.environment_version,
            environment.suite_version,
            purpose="recheck",
        )
    if started is None or started.job is None:
        raise RuntimeError(f"no check was started: {started}")
    return str(started.job.id)


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    import django

    django.setup()
    from accounts.models import Organization
    from accounts.models.workspace import Workspace

    options = json.loads(os.environ["SEED_OPTIONS"])
    seeded = seed_environment(
        Organization.objects.get(id=os.environ["SEED_ORG_ID"]),
        Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"]),
        suffix=os.environ["SEED_SUFFIX"],
        **options,
    )
    sys.stdout.write(json.dumps(seeded) + "\n")


if __name__ == "__main__":
    main()
