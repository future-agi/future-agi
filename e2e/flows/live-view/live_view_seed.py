"""Seed real versioned HarnessEnvironments and fake-guest runs for Live View E2E flows.

Runs inside the local backend Python environment (or Docker E2E backend container) against
real Postgres, Redis, and MinIO with HARNESS_GUEST_DRIVER=fake. Prints one JSON line.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

T17_CAPABILITY_KEYS = frozenset(
    {
        "listen_url",
        "listenurl",
        "livekit_token",
        "livekittoken",
        "livekit_api_key",
        "livekitapikey",
        "livekit_api_secret",
        "livekitapisecret",
        "monitor_url",
        "monitorurl",
        "control_url",
        "controlurl",
        "call_monitor_url",
        "callmonitorurl",
    }
)
T17_KEY_NORMALIZE_RE = re.compile(r"[^a-z0-9]")
T17_JWT_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9_-])([A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{2,})(?![A-Za-z0-9_-])"
)


def _normalize_capability_key(key: str) -> str:
    return T17_KEY_NORMALIZE_RE.sub("", key.strip().lower())


def _decode_base64url_json_dict(segment: str) -> dict[str, Any] | None:
    padded = segment + "=" * (-len(segment) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        decoded = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return decoded if isinstance(decoded, dict) else None


def _contains_jwt(text: str) -> bool:
    for match in T17_JWT_CANDIDATE_RE.finditer(text):
        header_seg, payload_seg, _sig = match.group(1).split(".")
        header = _decode_base64url_json_dict(header_seg)
        payload = _decode_base64url_json_dict(payload_seg)
        if (
            header is not None
            and payload is not None
            and isinstance(header.get("alg"), str)
            and header["alg"].strip()
        ):
            return True
    return False


T17_CAPABILITY_URL_RE = re.compile(
    r"(?:"
    r"wss?://[^\s\"'`<>]*(?:listen|monitor|control|livekit|vapi|[?&](?:token|access_token|auth|sig)=)[^\s\"'`<>]*"
    r"|"
    r"https?://[^\s\"'`<>]*(?:/(?:listen|monitor|control)(?=[/?#\"'`\s<>\]\)\},;]|$)|(?:listen|monitor|control)\.[a-z0-9.-]+/|[?&](?:listen_url|monitor_url|control_url|livekit_token|access_token|sig)=)[^\s\"'`<>]*"
    r")",
    re.IGNORECASE,
)
T17_CAPABILITY_KEY_TEXT_RE = re.compile(
    r"(?:^|[\s{\"',])(?:"
    r"listen_?url|livekit_?token|livekit_?api_?key|livekit_?api_?secret|"
    r"monitor_?url|control_?url|call_?monitor_?url"
    r")(?:[\"']?\s*[:=])",
    re.IGNORECASE,
)


def find_capability_leaks_in_value(
    value: Any,
    *,
    sentinels: tuple[str, ...] = (),
    path: str = "$",
) -> list[str]:
    """Recursively detect capability keys (snake/camel), capability WS/HTTPS URLs, JWTs, and explicit sentinels."""
    findings: list[str] = []
    if isinstance(value, dict):
        for raw_key, nested in value.items():
            key_str = str(raw_key)
            nested_path = f"{path}.{key_str}"
            if _normalize_capability_key(key_str) in T17_CAPABILITY_KEYS:
                findings.append(f"forbidden_key:{nested_path}")
            findings.extend(
                find_capability_leaks_in_value(
                    nested, sentinels=sentinels, path=nested_path
                )
            )
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            findings.extend(
                find_capability_leaks_in_value(
                    nested, sentinels=sentinels, path=f"{path}[{index}]"
                )
            )
    elif isinstance(value, str):
        for sentinel in sentinels:
            if sentinel and sentinel in value:
                findings.append(f"sentinel:{path}")
        if T17_CAPABILITY_URL_RE.search(value):
            findings.append(f"capability_url:{path}")
        if _contains_jwt(value):
            findings.append(f"jwt:{path}")
    return findings


def find_capability_leaks_in_text(
    text: str,
    *,
    sentinels: tuple[str, ...] = (),
) -> list[str]:
    """Scan raw log text line-by-line for sentinels, capability keys, capability URLs, and JWTs."""
    findings: list[str] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for sentinel in sentinels:
            if sentinel and sentinel in line:
                findings.append(f"sentinel:line:{line_number}")
        if T17_CAPABILITY_KEY_TEXT_RE.search(line):
            findings.append(f"capability_key:line:{line_number}")
        if T17_CAPABILITY_URL_RE.search(line):
            findings.append(f"capability_url:line:{line_number}")
        if _contains_jwt(line):
            findings.append(f"jwt:line:{line_number}")
    return findings


def inspect_log_file_for_leaks(
    log_path: str | Path,
    *,
    sentinels: tuple[str, ...] = (),
    required_execution_id: str | None = None,
    required_any_of: tuple[str, ...] = (),
    log_label: str = "backend",
) -> tuple[int, list[str]]:
    """Require a readable, non-empty log file covering this execution and scan it for T17 leaks."""
    path_obj = Path(log_path)
    if not path_obj.is_file():
        raise RuntimeError(
            f"T17 audit requires readable {log_label} log file: {path_obj}"
        )
    raw_bytes = path_obj.read_bytes()
    if not raw_bytes or not raw_bytes.strip():
        raise RuntimeError(
            f"T17 audit requires non-empty {log_label} log file: {path_obj}"
        )
    text = raw_bytes.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if required_execution_id and not any(
        required_execution_id in line for line in lines
    ):
        raise RuntimeError(
            f"T17 audit {log_label} log file {path_obj} does not contain any lines referencing execution_id={required_execution_id}"
        )
    required_tokens = tuple(token for token in required_any_of if token)
    if required_tokens and not any(
        any(token in line for token in required_tokens) for line in lines
    ):
        raise RuntimeError(
            f"T17 audit {log_label} log file {path_obj} does not contain any lines referencing {required_tokens}"
        )
    return len(raw_bytes), find_capability_leaks_in_text(text, sentinels=sentinels)


def _authoring_files(
    documents: list[dict[str, Any]],
    *,
    tools: tuple[str, ...],
    multi_agent: bool,
    modality: str = "text",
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
        "modality": modality,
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
        folder = document["name"]
        files[f"scenarios/{folder}/scenario.json"] = document
        files[f"scenarios/{folder}/ready.py"] = "def ready(world):\n    return True\n"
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
    from simulate.testing.fake_guest import (
        load_script,
        replay_fake_guest,
        set_fake_guest_listen_url_override,
    )

    organization = Organization.objects.get(id=os.environ["SEED_ORG_ID"])
    workspace = Workspace.objects.get(id=os.environ["SEED_WORKSPACE_ID"])
    if bool(options.get("seed_pricing", False)):
        from ee.usage.models.usage import PlanPricing

        PlanPricing.no_workspace_objects.filter(
            dimension__in=("voice_sim_minutes", "text_sim_tokens"),
            organization=organization,
        ).delete()
        PlanPricing.no_workspace_objects.bulk_create(
            [
                PlanPricing(
                    dimension="voice_sim_minutes",
                    tier_start=Decimal(0),
                    tier_end=None,
                    price_per_unit=Decimal("0.08"),
                    display_unit="minutes",
                    organization=organization,
                ),
                PlanPricing(
                    dimension="text_sim_tokens",
                    tier_start=Decimal(0),
                    tier_end=None,
                    price_per_unit=Decimal("0.0001"),
                    display_unit="tokens",
                    organization=organization,
                ),
            ]
        )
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
    epoch_review_issue_id = options.get("epoch_review_issue_id")
    unproved = bool(options.get("unproved", False))
    pre_terminal_delay_s = float(options.get("pre_terminal_delay_s") or 0.0)
    post_cancel_delay_s = float(options.get("post_cancel_delay_s") or 0.0)
    listen_url_sentinel = options.get("listen_url_sentinel")
    cleaned_listen_url_sentinel = (
        listen_url_sentinel.strip()
        if isinstance(listen_url_sentinel, str) and listen_url_sentinel.strip()
        else None
    )
    dispatch_faults = list(options.get("dispatch_faults") or [])
    trial_active_delay_s = float(options.get("trial_active_delay_s") or 0.0)
    trial_active_delay_ref = options.get("trial_active_delay_ref")
    trial_grading_delay_s = float(options.get("trial_grading_delay_s") or 0.0)
    trial_grading_delay_ref = options.get("trial_grading_delay_ref")
    emit_usage_report = bool(options.get("emit_usage_report", False))

    source_kind = str(options.get("source_kind_override") or script.source_kind)
    connector = str(options.get("connector_override") or script.agent_connector)
    provider_name = (
        str(options["provider_override"])
        if options.get("provider_override")
        else (str(script.provider_name) if script.provider_name else None)
    )
    modality = str(options.get("modality_override") or script.modality)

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
    elif source_kind == "github" and blocker_code != "runtime_native_command_missing":
        agent_config["start_command"] = "python -m billing_agent.server"
        if blocker_code != "continuity_session_id_missing":
            agent_config["session_id"] = "session_id"

    tools = ("lookup_order", "issue_refund")
    script_human_titles: dict[str, tuple[str, ...]] = {
        "sandbox_stop_cleanup_ok": (
            "List active plans for account",
            "Update workspace seat count",
            "Deliver billing receipt",
            "Refuse expired refund request",
        ),
    }
    human_titles = script_human_titles.get(script_name, ())
    documents: list[dict[str, Any]] = []
    for index in range(scenario_count):
        scenario_key = f"case-{index + 1:03d}"
        scenario_title = (
            human_titles[index]
            if index < len(human_titles)
            else f"Scenario {index + 1:02d} ({script_name})"
        )
        documents.append(
            {
                "name": scenario_title,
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
    if pre_terminal_delay_s > 0:
        metadata["fake_guest_pre_terminal_delay_s"] = pre_terminal_delay_s
    if post_cancel_delay_s > 0:
        metadata["fake_guest_post_cancel_delay_s"] = post_cancel_delay_s
    if dispatch_faults:
        metadata["fake_guest_dispatch_faults"] = [str(item) for item in dispatch_faults]
    if trial_active_delay_s > 0:
        metadata["fake_guest_trial_active_delay_s"] = trial_active_delay_s
    if trial_active_delay_ref is not None:
        metadata["fake_guest_trial_active_delay_ref"] = int(trial_active_delay_ref)
    if trial_grading_delay_s > 0:
        metadata["fake_guest_trial_grading_delay_s"] = trial_grading_delay_s
    if trial_grading_delay_ref is not None:
        metadata["fake_guest_trial_grading_delay_ref"] = int(trial_grading_delay_ref)
    if emit_usage_report:
        metadata["fake_guest_emit_usage_report"] = True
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
    if cleaned_listen_url_sentinel:
        set_fake_guest_listen_url_override(environment.id, cleaned_listen_url_sentinel)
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
    authored = _authoring_files(
        documents, tools=tools, multi_agent=multi_agent, modality=modality
    )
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
    if not unproved:
        _prove_all(environment, documents)

    if blocker_code:
        blocker_message = (
            "No start command found for this repository agent."
            if blocker_code == "runtime_native_command_missing"
            else "Session ID field is required to keep multi-turn continuity."
        )
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=environment.agent_version_id
        ).update(
            preflight_status="failed",
            preflight_report={
                "error": blocker_code,
                "checks": [
                    {
                        "id": "packaging",
                        "label": "Packaging",
                        "status": "failed",
                        "code": blocker_code,
                        "message": blocker_message,
                    }
                ],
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
        "scenarioNames": [doc["name"] for doc in documents],
    }

    if epoch_review_issue_id:
        from model_hub.models.ai_model import AIModel
        from simulate.models import (
            AgentFixIssueJob,
            EvidenceImport,
            EvidenceImportCase,
        )
        from simulate.services.evidence_drafts import scenario_key_for
        from tracer.models.project import Project
        from tracer.models.trace_error_analysis import TraceErrorGroup

        project = Project.objects.create(
            name=f"e2e-epoch-project-{suffix}",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        definition.production_project = project
        definition.save(update_fields=["production_project", "updated_at"])

        issue_title = f"Duplicate refund on retry ({epoch_review_issue_id})"
        source_issue = TraceErrorGroup.objects.create(
            project=project,
            cluster_id=str(epoch_review_issue_id),
            error_type="investigation_finding",
            title=issue_title,
            target_type="error_feed",
        )
        from simulate.pydantic_schemas.evidence_import import (
            StoredRedaction,
            StoredTranscript,
            StoredTurn,
        )

        evidence_import = EvidenceImport.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=environment,
            project=None,
            source_kind=EvidenceImport.SourceKind.TRANSCRIPT,
            source_issue=source_issue,
            redaction=StoredRedaction(method="basic", reason="", total=0).model_dump(
                mode="json"
            ),
        )
        drafted_case_ids: list[str] = []
        drafted_docs: list[dict[str, Any]] = []
        epoch_scenario_titles = (
            "Prevent duplicate refund on retry",
            "Detect already-refunded order on retry",
            "Preserve single ledger entry after timeout retry",
            "Return idempotent refund confirmation on retry",
        )
        for idx in range(4):
            stored = StoredTranscript(
                name=f"Issue {epoch_review_issue_id} trace {idx + 1}",
                turns=[
                    StoredTurn(
                        role="user",
                        text="I was charged twice on my refund retry.",
                        truncated=False,
                    ),
                    StoredTurn(
                        role="agent",
                        text="I issued another refund on that order.",
                        truncated=False,
                    ),
                ],
                turns_truncated=False,
                turns_omitted=0,
                left_out=0,
            ).model_dump(mode="json")
            case = EvidenceImportCase.objects.create(
                evidence_import=evidence_import,
                position=idx,
                source_id=f"transcript-epoch-{suffix}-{idx + 1}",
                source_ref=f"Transcript {idx + 1}",
                shows=EvidenceImportCase.Shows.FAILURE,
                status=EvidenceImportCase.Status.PENDING,
                transcript=stored,
            )
            key = scenario_key_for(case)
            epoch_title = epoch_scenario_titles[idx % len(epoch_scenario_titles)]
            drafted_doc = {
                "name": key,
                "title": epoch_title,
                "scenario_key": key,
                "persona": {"name": f"Affected customer {idx + 1}"},
                "instruction": f"Reproduce {epoch_review_issue_id} failure #{idx + 1}",
                "solution": [{"tool": tools[0], "arguments": {}}],
                "sub_goals": ["policy_held"],
                "max_turns": 8,
            }
            drafted_docs.append(drafted_doc)
            proposal_bytes = archives.pack_archive(
                {
                    f"scenarios/{key}/scenario.json": json.dumps(
                        drafted_doc, indent=2
                    ).encode(),
                    f"scenarios/{key}/ready.py": b"def ready(world):\n    return True\n",
                }
            )
            proposal_key = archives.suite_key(
                organization.id, environment.id, proposal_bytes
            )
            archives.put_archive(proposal_key, proposal_bytes)
            EvidenceImportCase.objects.filter(id=case.id).update(
                status=EvidenceImportCase.Status.DRAFTED,
                scenario_key=key,
                scenario_name=drafted_doc["name"],
                proposal_object_key=proposal_key,
                environment_hash=environment.environment_version.hash,
            )
            drafted_case_ids.append(str(case.id))

        issue_job = AgentFixIssueJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            environment=environment,
            evidence_import=evidence_import,
        )
        response["projectId"] = str(project.id)
        response["clusterId"] = str(epoch_review_issue_id)
        response["issueTitle"] = issue_title
        response["issueJobId"] = str(issue_job.id)
        response["draftedCaseIds"] = drafted_case_ids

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
                listen_url_override=cleaned_listen_url_sentinel,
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
        pre_terminal_delay_s=float(options.get("pre_terminal_delay_s") or 0.0),
        post_cancel_delay_s=float(options.get("post_cancel_delay_s") or 0.0),
        listen_url_override=options.get("listen_url_override") or None,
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


def _set_org_live_view_disabled(options: dict[str, Any]) -> dict[str, Any]:
    from django.conf import settings
    from django.core.cache import cache
    from simulate.services import live_view_flag

    org_id = str(options["organization_id"])
    disabled = bool(options.get("disabled", True))
    global_disabled_opt = options.get("global_disabled")
    cache_key = f"e2e:live_view_disabled_org:{org_id}"
    global_key = "e2e:live_view_global_disabled"
    if disabled:
        cache.set(cache_key, True, timeout=3600)
    else:
        cache.delete(cache_key)
    if global_disabled_opt is True:
        cache.set(global_key, org_id, timeout=3600)
    elif global_disabled_opt is False:
        if cache.get(global_key) in (org_id, True):
            cache.delete(global_key)
    elif not disabled and cache.get(global_key) == org_id:
        cache.delete(global_key)
    return {
        "organizationId": org_id,
        "disabled": disabled,
        "globalDisabled": bool(cache.get(global_key)),
        "liveViewFlagUnpatched": (
            live_view_flag.live_view_enabled.__module__
            == "simulate.services.live_view_flag"
        ),
        "settingsEnabled": bool(getattr(settings, "SIMULATE_LIVE_VIEW_ENABLED", False)),
        "effectiveAllowed": bool(live_view_flag.live_view_enabled(org=org_id)),
    }


def _set_org_live_view_enabled(options: dict[str, Any]) -> dict[str, Any]:
    from django.conf import settings
    from django.core.cache import cache
    from simulate.services import live_view_flag

    org_id = str(options["organization_id"])
    enabled = bool(options.get("enabled", True))
    enabled_key = f"e2e:live_view_enabled_org:{org_id}"
    disabled_key = f"e2e:live_view_disabled_org:{org_id}"
    if enabled:
        cache.delete(disabled_key)
        cache.set(enabled_key, True, timeout=7200)
    else:
        cache.delete(enabled_key)
    return {
        "organizationId": org_id,
        "disabled": not enabled,
        "globalDisabled": False,
        "liveViewFlagUnpatched": (
            live_view_flag.live_view_enabled.__module__
            == "simulate.services.live_view_flag"
        ),
        "settingsEnabled": bool(getattr(settings, "SIMULATE_LIVE_VIEW_ENABLED", False)),
        "effectiveAllowed": bool(live_view_flag.live_view_enabled(org=org_id)),
    }


def _count_env_runs(options: dict[str, Any]) -> dict[str, Any]:
    from simulate.models import (
        CallExecution,
        HostedHarnessAttempt,
        HostedHarnessExecution,
        HostedHarnessJob,
        TestExecution,
    )

    env_id = str(options["environment_id"])
    jobs = HostedHarnessJob.no_workspace_objects.filter(environment_id=env_id)
    job_ids = list(jobs.values_list("id", flat=True))
    exec_ids = list(
        jobs.filter(test_execution_id__isnull=False).values_list(
            "test_execution_id", flat=True
        )
    )
    return {
        "environmentId": env_id,
        "jobs": len(job_ids),
        "executions": TestExecution.no_workspace_objects.filter(
            id__in=exec_ids
        ).count(),
        "attempts": HostedHarnessAttempt.objects.filter(job_id__in=job_ids).count(),
        "receipts": HostedHarnessExecution.objects.filter(job_id__in=job_ids).count(),
        "calls": CallExecution.no_workspace_objects.filter(
            test_execution_id__in=exec_ids
        ).count(),
    }


def _settle_blocker_preflight(options: dict[str, Any]) -> dict[str, Any]:
    from simulate.models import (
        HarnessAgentVersionRuntime,
        HostedHarnessJob,
    )

    env_id = str(options["environment_id"])
    next_status = str(options["preflight_status"])
    next_blocker_code = options.get("next_blocker_code")
    environment = HostedHarnessJob.no_workspace_objects.select_related("run_test").get(
        id=env_id
    )
    definition_id = environment.run_test.agent_definition_id
    latest_runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=definition_id,
            deleted=False,
        )
        .order_by("-created_at")
        .first()
    )
    if latest_runtime is None:
        raise RuntimeError(f"No runtime found for environment {env_id}")
    if next_status == "passed":
        report = {
            "checks": [
                {
                    "id": "packaging",
                    "label": "Packaging",
                    "status": "passed",
                }
            ]
        }
    else:
        blocker_code = str(next_blocker_code or "continuity_session_id_missing")
        report = {
            "error": blocker_code,
            "checks": [
                {
                    "id": "packaging",
                    "label": "Packaging",
                    "status": "failed",
                    "code": blocker_code,
                    "message": "Session ID field is required to keep multi-turn continuity.",
                }
            ],
        }
    latest_runtime.preflight_status = next_status
    latest_runtime.preflight_report = report
    latest_runtime.save(
        update_fields=["preflight_status", "preflight_report", "updated_at"]
    )
    if environment.agent_version_id != latest_runtime.agent_version_id:
        environment.agent_version_id = latest_runtime.agent_version_id
        environment.save(update_fields=["agent_version", "updated_at"])
    if next_status == "passed":
        from simulate.models import HarnessAssembledBundle
        from simulate.services.harness_versioning.assembly import bundle_key

        # Complete any open validation jobs so readiness transitions out of "validating".
        HostedHarnessJob.no_workspace_objects.filter(
            environment_id=environment.id,
            state__in=[
                HostedHarnessJob.State.RECEIVED,
                HostedHarnessJob.State.QUEUED,
                HostedHarnessJob.State.ADMITTED,
                HostedHarnessJob.State.PROVISIONING,
                HostedHarnessJob.State.RUNNING,
            ],
        ).update(state=HostedHarnessJob.State.COMPLETED, current_stage="completed")

        # Mark or create a READY HarnessAssembledBundle for the promoted agent version.
        template_bundle = (
            HarnessAssembledBundle.no_workspace_objects.filter(
                job_id=environment.id,
                state=HarnessAssembledBundle.State.READY,
                object_key__isnull=False,
            )
            .exclude(object_key="")
            .order_by("-created_at")
            .first()
        )
        assembly_key = bundle_key(
            latest_runtime,
            environment.environment_version,
            environment.suite_version,
        )
        fallback_obj_key = (
            template_bundle.object_key
            if template_bundle is not None
            else str(
                ((environment.payload or {}).get("metadata") or {}).get(
                    "authoring_object_key"
                )
                or "e2e/bundle.tar.gz"
            )
        )
        fallback_digest = (
            template_bundle.bundle_digest
            if template_bundle is not None
            else f"sha256:{'a' * 64}"
        )
        HarnessAssembledBundle.no_workspace_objects.update_or_create(
            job_id=environment.id,
            assembly_key=assembly_key,
            defaults={
                "organization_id": environment.organization_id,
                "agent_version_id": latest_runtime.agent_version_id,
                "environment_version_id": environment.environment_version_id,
                "suite_version_id": environment.suite_version_id,
                "state": HarnessAssembledBundle.State.READY,
                "bundle_digest": fallback_digest,
                "object_key": fallback_obj_key,
                "sha256": template_bundle.sha256 if template_bundle else "a" * 64,
                "size": template_bundle.size if template_bundle else 1024,
                "certificate": (
                    template_bundle.certificate
                    if template_bundle and template_bundle.certificate
                    else {"status": "certified"}
                ),
                "error": None,
            },
        )
    return {
        "environmentId": env_id,
        "agentVersionId": str(latest_runtime.agent_version_id),
        "preflightStatus": next_status,
    }


def _inspect_t17_leaks(options: dict[str, Any]) -> dict[str, Any]:
    import time
    import urllib.error
    import urllib.request

    from simulate.models import CallExecution, HostedHarnessEvent, HostedHarnessJob

    execution_id = str(options["execution_id"])
    trial_id = str(options["trial_id"])
    sentinel = str(options["sentinel"])
    base_url = str(
        options.get("base_url")
        or os.environ.get("HARNESS_FAKE_GUEST_BASE_URL")
        or "http://127.0.0.1:8000"
    ).rstrip("/")
    backend_log_path = str(
        options.get("backend_log_path")
        or options.get("log_path")
        or os.environ.get("LIVE_VIEW_BACKEND_LOG_PATH")
        or ""
    ).strip()
    if not backend_log_path:
        raise RuntimeError(
            "T17 audit requires backend_log_path or LIVE_VIEW_BACKEND_LOG_PATH env var"
        )
    worker_log_path = str(
        options.get("worker_log_path")
        or os.environ.get("LIVE_VIEW_WORKER_LOG_PATH")
        or ""
    ).strip()
    require_worker_log = bool(options.get("require_worker_log", False))

    sentinels = (sentinel,)
    persisted_events = list(
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt__job__test_execution_id=execution_id
        ).values("event_id", "event_type", "payload")
    )
    leaked_event_ids: list[str] = []
    event_findings: list[str] = []
    for row in persisted_events:
        row_findings = find_capability_leaks_in_value(
            row["payload"],
            sentinels=sentinels,
            path=f"event[{row['event_id']}]",
        )
        if row_findings:
            leaked_event_ids.append(str(row["event_id"]))
            event_findings.extend(row_findings)

    log_bytes, log_findings = inspect_log_file_for_leaks(
        backend_log_path,
        sentinels=sentinels,
        required_execution_id=execution_id,
        log_label="backend",
    )
    log_leaks = len(log_findings)

    job_id = (
        HostedHarnessJob.no_workspace_objects.filter(test_execution_id=execution_id)
        .values_list("id", flat=True)
        .first()
    )
    worker_log_checked = False
    worker_log_bytes = 0
    worker_log_findings: list[str] = []
    if worker_log_path:
        worker_path_obj = Path(worker_log_path)
        if require_worker_log or (
            worker_path_obj.is_file() and worker_path_obj.stat().st_size > 0
        ):
            call_execution_ids = tuple(
                str(call_id)
                for call_id in CallExecution.no_workspace_objects.filter(
                    test_execution_id=execution_id
                ).values_list("id", flat=True)
            )
            required_worker_tokens = (
                tuple(
                    dict.fromkeys(
                        token
                        for token in (
                            execution_id,
                            str(job_id) if job_id else "",
                            trial_id,
                            *call_execution_ids,
                        )
                        if token
                    )
                )
                if require_worker_log
                else ()
            )
            if require_worker_log and required_worker_tokens:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if worker_path_obj.is_file() and worker_path_obj.stat().st_size > 0:
                        raw_worker_log = worker_path_obj.read_text(
                            encoding="utf-8", errors="replace"
                        )
                        if any(
                            token in raw_worker_log for token in required_worker_tokens
                        ):
                            break
                    time.sleep(0.1)
            worker_log_bytes, worker_log_findings = inspect_log_file_for_leaks(
                worker_path_obj,
                sentinels=sentinels,
                required_any_of=required_worker_tokens,
                log_label="worker",
            )
            worker_log_checked = True
    worker_log_leaks = len(worker_log_findings)

    trial_url = (
        f"{base_url}/simulate/v3/test-executions/{execution_id}/live/trials/{trial_id}/"
    )

    def _http_get(headers: dict[str, str]) -> tuple[int, str]:
        req = urllib.request.Request(trial_url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode("utf-8", errors="replace")

    def _http_json(
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req_headers = {"Content-Type": "application/json", **(headers or {})}
        req = urllib.request.Request(
            f"{base_url}{path}", data=data, headers=req_headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode("utf-8", errors="replace")

    anon_status, anon_body = _http_get({})

    suffix = uuid.uuid4().hex[:10]
    outsider_email = f"e2e-t17-outsider-{suffix}@futureagi.com"
    outsider_password = f"E2e-t17-{suffix}!"
    signup_status, signup_body = _http_json(
        "POST",
        "/accounts/e2e/clean-signup/",
        {
            "email": outsider_email,
            "password": outsider_password,
            "full_name": "E2E T17 Outsider",
        },
    )
    if signup_status >= 400:
        raise RuntimeError(f"clean-signup failed ({signup_status}): {signup_body}")

    token_status, token_body = _http_json(
        "POST",
        "/accounts/token/",
        {"email": outsider_email, "password": outsider_password, "remember_me": True},
    )
    if token_status >= 400:
        raise RuntimeError(f"token login failed ({token_status}): {token_body}")
    access_token = str(json.loads(token_body)["access"])

    info_status, info_body = _http_json(
        "GET",
        "/accounts/user-info/",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if info_status >= 400:
        raise RuntimeError(f"user-info failed ({info_status}): {info_body}")
    info_json = json.loads(info_body)
    outsider_org_id = str(info_json["organization"]["id"])
    outsider_ws_id = str(info_json["default_workspace_id"])

    from django.core.cache import cache as _cache

    _outsider_flag_key = f"e2e:live_view_enabled_org:{outsider_org_id}"
    _cache.set(_outsider_flag_key, True, timeout=300)
    try:
        cross_org_status, cross_org_body = _http_get(
            {
                "Authorization": f"Bearer {access_token}",
                "X-Organization-Id": outsider_org_id,
                "X-Workspace-Id": outsider_ws_id,
            }
        )
    finally:
        _cache.delete(_outsider_flag_key)

    return {
        "persistedEventsCount": len(persisted_events),
        "leakedEventIds": leaked_event_ids,
        "eventFindings": event_findings,
        "logFileChecked": True,
        "logBytes": log_bytes,
        "logLeaks": log_leaks,
        "logFindings": log_findings,
        "backendLogPath": backend_log_path,
        "workerLogChecked": worker_log_checked,
        "workerLogBytes": worker_log_bytes,
        "workerLogLeaks": worker_log_leaks,
        "workerLogFindings": worker_log_findings,
        "workerLogPath": worker_log_path or None,
        "anonymousStatus": anon_status,
        "anonymousContainsSentinel": sentinel in anon_body,
        "crossOrgStatus": cross_org_status,
        "crossOrgContainsSentinel": sentinel in cross_org_body,
    }


def _get_issue_job_baseline_run(options: dict[str, Any]) -> dict[str, Any]:
    from simulate.models import AgentFixIssueJob
    from simulate.selectors.live_epoch import live_epoch_url

    issue_job = AgentFixIssueJob.no_workspace_objects.select_related(
        "baseline_run__test_execution", "fix_run"
    ).get(id=options["issue_job_id"])
    baseline = issue_job.baseline_run
    fix_run = issue_job.fix_run
    test_execution = (
        baseline.test_execution if baseline and baseline.test_execution_id else None
    )
    return {
        "issueJobId": str(issue_job.id),
        "jobId": str(baseline.id) if baseline else None,
        "runTestId": (
            str(test_execution.run_test_id)
            if test_execution and test_execution.run_test_id
            else None
        ),
        "testExecutionId": (
            str(baseline.test_execution_id)
            if baseline and baseline.test_execution_id
            else None
        ),
        "fixRunId": str(fix_run.id) if fix_run else None,
        "epochUrl": live_epoch_url(fix_run) if fix_run else None,
    }


def _set_job_external_tools(options: dict[str, Any]) -> dict[str, Any]:
    from simulate.models import HostedHarnessJob

    job = HostedHarnessJob.no_workspace_objects.get(id=options["job_id"])
    tools = [str(name) for name in (options.get("tools") or []) if str(name).strip()]
    job.capability_snapshot = {
        "rows": [
            {
                "reason_code": "production_only",
                "targets": [{"kind": "tool", "name": name} for name in tools],
            }
        ]
    }
    job.save(update_fields=["capability_snapshot", "updated_at"])
    return {"jobId": str(job.id), "tools": tools}


def _inspect_run_receipts(options: dict[str, Any]) -> dict[str, Any]:
    from simulate.models import HostedHarnessAttempt, HostedHarnessReceipt

    job_id = str(options["job_id"])
    rows = (
        HostedHarnessReceipt.no_workspace_objects.filter(job_id=job_id)
        .select_related("attempt", "scenario", "execution__source_scenario")
        .order_by("attempt_number", "created_at", "id")
    )
    receipts: list[dict[str, Any]] = []
    for row in rows:
        scenario_key = (
            row.execution.source_scenario.scenario_key
            if row.execution_id and row.execution.source_scenario_id
            else (row.scenario.scenario_key if row.scenario_id else "")
        )
        execution_key = (
            row.execution.execution_key
            if row.execution_id
            else (row.scenario.scenario_key if row.scenario_id else "")
        )
        call_execution_id = (
            str(row.execution.call_execution_id)
            if row.execution_id and row.execution.call_execution_id
            else (
                str(row.scenario.call_execution_id)
                if row.scenario_id and row.scenario.call_execution_id
                else None
            )
        )
        receipts.append(
            {
                "id": str(row.id),
                "attemptId": str(row.attempt_id),
                "attemptNumber": int(row.attempt_number),
                "scenarioKey": scenario_key,
                "executionKey": execution_key,
                "callExecutionId": call_execution_id,
                "digest": str(row.digest),
                "status": str(row.status),
                "createdAt": row.created_at.isoformat(),
            }
        )
    usage_records: list[dict[str, Any]] = []
    attempts = HostedHarnessAttempt.no_workspace_objects.filter(job_id=job_id).order_by(
        "attempt_number", "created_at", "id"
    )
    for attempt in attempts:
        report = attempt.usage_report if isinstance(attempt.usage_report, dict) else {}
        for record in report.get("records") or []:
            if not isinstance(record, dict):
                continue
            usage_records.append(
                {
                    "id": str(record.get("id") or ""),
                    "attemptId": str(attempt.id),
                    "attemptNumber": int(attempt.attempt_number),
                    "executionKey": str(record.get("scenario_key") or ""),
                    "action": str(record.get("action") or ""),
                    "amount": float(record.get("amount") or 0.0),
                    "occurredAt": str(record.get("occurred_at") or ""),
                }
            )
    return {"jobId": job_id, "receipts": receipts, "usageRecords": usage_records}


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
    elif action == "set_org_live_view_disabled":
        result = _set_org_live_view_disabled(options)
    elif action == "set_org_live_view_enabled":
        result = _set_org_live_view_enabled(options)
    elif action == "count_env_runs":
        result = _count_env_runs(options)
    elif action == "settle_blocker_preflight":
        result = _settle_blocker_preflight(options)
    elif action == "inspect_t17_leaks":
        result = _inspect_t17_leaks(options)
    elif action == "get_issue_job_baseline_run":
        result = _get_issue_job_baseline_run(options)
    elif action == "set_job_external_tools":
        result = _set_job_external_tools(options)
    elif action == "inspect_run_receipts":
        result = _inspect_run_receipts(options)
    else:
        result = _seed_script_environment(options)
    sys.stdout.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    main()
