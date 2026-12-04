"""Seed real versioned HarnessEnvironments and fake-guest runs for Live View E2E flows.

Runs inside the local backend Python environment (or Docker E2E backend container) against
real Postgres, Redis, and MinIO with HARNESS_GUEST_DRIVER=fake. Prints one JSON line.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from typing import Any


def _authoring_files(
    documents: list[dict[str, Any]],
    *,
    tools: tuple[str, ...],
    multi_agent: bool,
) -> dict[str, bytes]:
    bundle_digest = "sha256:" + "d" * 64
    sub_goals = [
        {
            "name": "policy_held",
            "check": "def check(world, calls):\n    return None\n",
        }
    ]
    contract: dict[str, Any] = {
        "agent": "support",
        "tools": [{"name": tool_name} for tool_name in tools],
    }
    if multi_agent:
        contract["workers"] = [
            {
                "id": "shipping_worker",
                "name": "Shipping Worker",
                "tools": ["create_replacement_shipment"],
                "allowed_tools": ["create_replacement_shipment"],
                "binding": "separate",
                "address_env": "SHIPPING_WORKER_URL",
            },
            {
                "id": "billing_worker",
                "name": "Billing Worker",
                "tools": ["apply_shipping_credit"],
                "allowed_tools": ["apply_shipping_credit"],
                "binding": "separate",
                "address_env": "BILLING_WORKER_URL",
            },
        ]

    files: dict[str, Any] = {
        "contract.json": contract,
        "sub_goals.json": {"sub_goals": sub_goals},
        "scenarios.json": documents,
        "schema.sql": "create table orders(id int);",
        "handlers/lookup.py": "def handle(db):\n    return {}\n",
        "environment-bundle/manifest.json": {
            "files": [{"path": "world.sqlite", "sha256": "a" * 64, "size": 2}],
            "digest": bundle_digest,
            "provenance": {"source_digest": "e" * 64},
        },
        "runtime-validation.json": {
            "status": "passed",
            "compiler": {"bundle_digest": bundle_digest},
            "checks": {
                "static": "passed",
                "processes": "passed",
                "chat_ingress": "passed",
                "schema_and_seed": "passed",
                "tool_contract": f"{len(tools)}/{len(tools)}",
                "action_behavior": f"{len(tools)}/{len(tools)}",
                "reset_equivalence": "passed",
                "world_isolation": "passed",
            },
        },
        "generic-harness/certification.json": {"status": "certified"},
        "generic-harness/tool-certification.json": {
            "tools": [
                {"tool": tool_name, "availability": "certified", "reason": ""}
                for tool_name in tools
            ]
        },
        "generic-harness/action-certification.json": {
            "actions": [
                {"action": tool_name, "status": "passed", "reason": ""}
                for tool_name in tools
            ]
        },
    }
    for document in documents:
        files[f"scenarios/{document['name']}/scenario.json"] = document
        files[f"scenarios/{document['name']}/ready.py"] = (
            "def ready(world):\n    return True\n"
        )
    return {
        path: (value if isinstance(value, str) else json.dumps(value)).encode()
        for path, value in files.items()
    }


def _prove_all(environment: Any, documents: list[dict[str, Any]]) -> None:
    from django.utils import timezone
    from simulate.models import HarnessSuiteValidation
    from simulate.services.harness_versioning.versions import _validation_status

    proved = {
        "format": 2,
        "holds": True,
        "proved": True,
        "assumed": [],
        "blocked_reason": None,
    }
    proofs = {doc["scenario_key"]: proved for doc in documents}
    HarnessSuiteValidation.no_workspace_objects.update_or_create(
        suite_version_id=environment.suite_version_id,
        environment_version_id=environment.environment_version_id,
        defaults={
            "status": _validation_status(
                proofs, [doc["scenario_key"] for doc in documents]
            ),
            "proofs": proofs,
            "proved_at": timezone.now(),
        },
    )


def _seed_script_environment(options: dict[str, Any]) -> dict[str, Any]:
    from accounts.models import Organization
    from accounts.models.workspace import Workspace
    from django.utils import timezone
    from simulate.models import (
        AgentDefinition,
        AgentFixRun,
        AgentVersion,
        HarnessAgentVersionRuntime,
        HostedHarnessJob,
        RunTest,
    )
    from simulate.selectors.live_epoch import live_epoch_url
    from simulate.services.harness_scenarios import index_scenarios
    from simulate.services.harness_versioning import archives
    from simulate.services.harness_versioning.backfill import backfill_environment
    from simulate.services.hosted_harness import (
        create_hosted_job,
        create_selected_harness_run,
        provision_scenarios,
        register_attempt,
    )
    from simulate.services.hosted_harness_gateway import authoring_content_digest
    from simulate.testing.fake_guest import load_script, replay_fake_guest

    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    suffix = os.environ["SEED_SUFFIX"]

    script_name = str(options["script"])
    script = load_script(script_name)
    speed = float(options.get("speed", 4.0))
    scenario_count = int(options.get("scenario_count") or script.scenario_count)
    environment_name = str(options.get("name") or f"e2e-lv-{script_name}-{suffix}")
    multi_agent = bool(options.get("multi_agent", script.multi_agent))
    external_action_tools = list(options.get("external_action_tools") or [])
    blocker_code = options.get("blocker_code")
    shared_agent_definition_id = options.get("agent_definition_id")
    create_run = bool(options.get("create_run", False))
    pre_replay = bool(options.get("pre_replay", False))
    epoch_issue_id = options.get("epoch_issue_id")

    source_kind = str(script.source_kind)
    connector = str(script.agent_connector)
    provider_name = str(script.provider_name) if script.provider_name else None
    modality = str(script.modality)

    if source_kind == "github":
        source_payload: dict[str, Any] = {
            "kind": "github",
            "repository": "future-agi/sample-agent",
            "ref": "main",
            "visibility": "public",
        }
    elif source_kind == "remote":
        source_payload = {
            "kind": "remote",
            "endpoint": "https://agent.example.com",
            "visibility": "public",
        }
    else:
        source_payload = {
            "kind": "provider",
            "provider": provider_name or "vapi",
        }

    agent_config: dict[str, Any] = {}
    if connector == "vapi":
        agent_config["assistant_id"] = f"asst-fake-vapi-{suffix}"
    elif source_kind == "github":
        agent_config["start_command"] = "python -m billing_agent.server"
        agent_config["session_id"] = "session_id"

    tools = ("lookup_order", "issue_refund")
    documents: list[dict[str, Any]] = []
    for index in range(scenario_count):
        scenario_key = f"case-{index + 1:03d}"
        documents.append(
            {
                "name": f"Scenario {index + 1:02d} ({script_name})",
                "scenario_key": scenario_key,
                "persona": {"name": f"Customer {index + 1}"},
                "instruction": f"Run scenario {index + 1} for {script_name}",
                "solution": [{"tool": tools[0], "arguments": {}}],
                "sub_goals": ["policy_held"],
                "max_turns": 8,
            }
        )

    metadata: dict[str, Any] = {
        "name": environment_name,
        "fake_guest_script": script_name,
        "fake_guest_speed": speed,
        "must_pass_scenario_keys": [doc["scenario_key"] for doc in documents[:2]],
    }
    if multi_agent:
        metadata["multi_agent"] = True
        metadata["workers"] = [
            {"id": "shipping_worker", "name": "Shipping Worker"},
            {"id": "billing_worker", "name": "Billing Worker"},
        ]
    if external_action_tools:
        metadata["blocked_tools"] = [
            {
                "status": "blocked",
                "targets": [
                    {"kind": "tool", "name": tool_name}
                    for tool_name in external_action_tools
                ],
            }
        ]

    payload: dict[str, Any] = {
        "schema_version": "futureagi.harness-job.v1",
        "source": source_payload,
        "agent": {
            "connector": connector,
            "config": agent_config,
            "secret_refs": {},
        },
        "scenario_count": scenario_count,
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
            "max_artifact_bytes": 64 * 1024 * 1024,
        },
        "metadata": metadata,
    }

    environment, _ = create_hosted_job(
        organization,
        payload,
        idempotency_key=f"e2e-lv-env-{script_name}-{suffix}",
        workspace=workspace,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://fake-guest.local"
    ).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": f"Suite for {environment_name}",
            "modality": modality,
            "personas": [
                {
                    "scenario_key": doc["scenario_key"],
                    "name": doc["name"],
                    "role": "customer",
                    "situation": doc["instruction"],
                    "outcome": "Follow policy accurately",
                    "persona": doc["persona"],
                }
                for doc in documents
            ],
        },
    )
    index_scenarios(environment, documents)
    authored = _authoring_files(documents, tools=tools, multi_agent=multi_agent)
    archive_bytes = archives.pack_archive(authored)
    object_key = archives.pair_key(organization.id, environment.id, archive_bytes)
    archives.put_archive(object_key, archive_bytes)

    environment.refresh_from_db()
    updated_payload = dict(environment.payload)
    updated_payload["metadata"] = {
        **(updated_payload.get("metadata") or {}),
        "authoring_object_key": object_key,
        "authoring_revision": authoring_content_digest(archive_bytes),
    }
    environment.payload = updated_payload
    environment.name = environment_name
    environment.state = HostedHarnessJob.State.COMPLETED
    environment.current_stage = "completed"
    environment.stage_outputs = [
        {"kind": "contract", "data": json.loads(authored["contract.json"])}
    ]
    environment.save(
        update_fields=[
            "payload",
            "name",
            "state",
            "current_stage",
            "stage_outputs",
            "updated_at",
        ]
    )

    if shared_agent_definition_id:
        definition = AgentDefinition.objects.get(id=shared_agent_definition_id)
    else:
        definition = AgentDefinition.objects.create(
            agent_name=f"e2e-lv-agent-{script_name}-{suffix}",
            agent_type=(
                AgentDefinition.AgentTypeChoices.VOICE
                if modality == "voice"
                else AgentDefinition.AgentTypeChoices.TEXT
            ),
            contact_number="+12345678901" if modality == "voice" else None,
            inbound=True,
            description=f"Live view E2E agent ({script_name})",
            provider=provider_name or ("vapi" if modality == "voice" else "custom"),
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        AgentVersion.no_workspace_objects.create(
            agent_definition=definition,
            organization=organization,
            workspace=workspace,
            description=f"Live view E2E version {suffix}",
            commit_message="live view e2e seed",
            status=AgentVersion.StatusChoices.ACTIVE,
        )

    RunTest.objects.filter(id=environment.run_test_id).update(
        agent_definition=definition, agent_version=None
    )
    backfill_environment(environment.id)
    environment.refresh_from_db()
    _prove_all(environment, documents)

    if blocker_code:
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=environment.agent_version_id
        ).update(
            preflight_status="failed",
            preflight_report={
                "status": "failed",
                "code": blocker_code,
                "message": "No start command found for this repository agent.",
            },
        )

    response: dict[str, Any] = {
        "environmentId": str(environment.id),
        "environmentName": environment_name,
        "agentDefinitionId": str(definition.id),
        "agentVersionId": str(environment.agent_version_id),
        "environmentVersionId": str(environment.environment_version_id),
        "suiteVersionId": str(environment.suite_version_id),
        "scenarioKeys": [doc["scenario_key"] for doc in documents],
    }

    if create_run or pre_replay or epoch_issue_id:
        fix_run = None
        if epoch_issue_id:
            from model_hub.models.ai_model import AIModel
            from simulate.models import AgentFixIssueJob, EvidenceImport
            from simulate.pydantic_schemas.agent_fix import FixRequest, FixStep, Surface
            from tracer.models.project import Project
            from tracer.models.trace_error_analysis import TraceErrorGroup

            fix_request = FixRequest(
                target_scenario_keys=[documents[0]["scenario_key"]],
                failing_sub_goals=["refund_verified"],
                surfaces=[Surface.PROMPT],
                budget_usd=5.0,
                max_minutes=30,
            ).model_dump(mode="json")
            fix_run = AgentFixRun.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                environment=environment,
                base_agent_version_id=environment.agent_version_id,
                suite_version_id=environment.suite_version_id,
                state=AgentFixRun.State.RUNNING,
                step=FixStep.REPRODUCE.value,
                stage="reproducing",
                request=fix_request,
                started_at=timezone.now(),
            )
            project = Project.objects.create(
                name=f"e2e-epoch-project-{suffix}",
                organization=organization,
                workspace=workspace,
                model_type=AIModel.ModelTypes.GENERATIVE_LLM,
                trace_type="observe",
            )
            source_issue = TraceErrorGroup.objects.create(
                project=project,
                cluster_id=str(epoch_issue_id),
                error_type="investigation_finding",
                title=f"Issue {epoch_issue_id}",
                target_type="error_feed",
            )
            evidence_import = EvidenceImport.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                environment=environment,
                project=project,
                source_kind=EvidenceImport.SourceKind.SESSION,
                source_issue=source_issue,
            )
            AgentFixIssueJob.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                environment=environment,
                evidence_import=evidence_import,
                fix_run=fix_run,
            )
            response["fixRunId"] = str(fix_run.id)
            response["epochUrl"] = live_epoch_url(fix_run)

        run_job, _ = create_selected_harness_run(
            environment,
            scenario_keys=[doc["scenario_key"] for doc in documents],
            trials=1,
            idempotency_key=f"e2e-lv-run-{script_name}-{suffix}-{uuid.uuid4().hex[:8]}",
            fix_run=fix_run,
            for_agent_fix=bool(fix_run is not None),
        )
        if fix_run is not None:
            run_job.fix_label = "baseline"
            run_job.save(update_fields=["fix_label", "updated_at"])

        if pre_replay:
            replay_fake_guest(
                run_job,
                script_name,
                speed=0.0,
                cancel_wait_timeout_s=0.0,
                resume_launched=True,
            )
            run_job.refresh_from_db()

        response["jobId"] = str(run_job.id)
        response["runTestId"] = str(run_job.run_test_id)
        response["testExecutionId"] = str(run_job.test_execution_id)

    return response


def _replay_job(options: dict[str, Any]) -> dict[str, Any]:
    from simulate.testing.fake_guest import replay_fake_guest

    report = replay_fake_guest(
        str(options["job_id"]),
        str(options["script"]),
        base_url=options.get("base_url") or None,
        speed=float(options.get("speed", 4.0)),
        cancel_wait_timeout_s=float(options.get("cancel_timeout_s", 60.0)),
        poll_db_cancel=True,
        resume_launched=True,
    )
    return {
        "jobId": str(options["job_id"]),
        "script": report.script_name,
        "finalState": report.final_job_state,
        "events": report.events_sent,
        "receipts": report.receipts_sent,
    }


def _update_job_script(options: dict[str, Any]) -> dict[str, Any]:
    from simulate.models import HostedHarnessJob

    job = HostedHarnessJob.no_workspace_objects.get(id=options["job_id"])
    payload = dict(job.payload or {})
    metadata = dict(payload.get("metadata") or {})
    metadata["fake_guest_script"] = str(options["script"])
    if "speed" in options:
        metadata["fake_guest_speed"] = float(options["speed"])
    payload["metadata"] = metadata
    job.payload = payload
    job.save(update_fields=["payload", "updated_at"])
    return {"jobId": str(job.id), "script": metadata["fake_guest_script"]}


def main() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    import django

    django.setup()
    options = json.loads(os.environ["LIVE_VIEW_SEED_OPTIONS"])
    action = str(options.get("action") or "seed_script_environment")
    if action == "update_job_script":
        result = _update_job_script(options)
    elif action == "replay_job":
        result = _replay_job(options)
    else:
        result = _seed_script_environment(options)
    sys.stdout.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    main()
