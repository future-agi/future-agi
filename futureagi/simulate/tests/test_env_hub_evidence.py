"""Tests for Environment Hub evidence publishing, preview, and withdrawal."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import (
    _admin_client,
    _jwt_client,
    _make_workspace_user,
    _member_client,
    _viewer_client,
)
from omega_hub.auth import TOKEN_HEADER, hash_token, new_token
from omega_hub.models import HubToken, Publisher
from omega_hub.permissions import maintainer_permission
from omega_hub.services.refs import semver_key
from simulate.models import (
    AgentDefinition,
    CallExecution,
    EnvHubEntry,
    EnvHubEvalCard,
    EnvHubReplay,
    EnvHubVersion,
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
    HostedHarnessArtifact,
    HostedHarnessAttempt,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RlEvaluation,
    RlEvaluationTrial,
    RlSession,
    RlTrainingRun,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVisibility,
)
from simulate.models.harness_versioning import TaskSplit
from simulate.serializers.env_hub import validate_catalog_entry
from simulate.services import harness_storage, rl_sessions
from simulate.services.env_hub.evidence import (
    BOOTSTRAP_SAMPLES,
    BOOTSTRAP_SEED,
    EVAL_CARD_COVERAGE_KEYS,
    EVAL_CARD_MODEL_KEYS,
    EVAL_CARD_PROVENANCE_KEYS,
    EVAL_CARD_SCHEMA_VERSION,
    EVAL_CARD_TOP_LEVEL_KEYS,
    HUB_REPLAY_MEDIA_DIR,
    MAX_REPLAY_DOCUMENT_BYTES,
    MIN_COMPLETE_COVERAGE,
    CoverageStatus,
    EvidenceAction,
    EvidenceErrorCode,
    PublicExposure,
    bootstrap_mean_ci95,
)
from simulate.services.env_hub.preview import PreviewSplit
from simulate.services.rl_reward_definitions import (
    REWARD_DEFINITION,
    WEIGHTED_REWARD_V1,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

EVIDENCE_URL = "/simulate/api/hub/evidence/"
PUBLIC_BASE_URL = "/simulate/api/hub/public/environments/"

ENV_DIGEST = "sha256:" + ("1" * 64)
SUITE_DIGEST = "sha256:" + ("2" * 64)
OTHER_SUITE_DIGEST = "sha256:" + ("3" * 64)
OTHER_ENV_DIGEST = "sha256:" + ("4" * 64)


def _create_org_and_workspace(
    suffix: str | None = None,
) -> tuple[Organization, Workspace]:
    tag = suffix or uuid.uuid4().hex[:8]
    organization = Organization.objects.create(
        name=f"EvHubOrg-{tag}",
        display_name=f"EvHub Org {tag}",
    )
    workspace = Workspace.objects.create(
        name=f"EvHubWs-{tag}",
        organization=organization,
    )
    return organization, workspace


def _create_publisher(
    organization: Organization,
    *,
    handle: str | None = None,
    tier: str = Publisher.Tier.COMMUNITY,
    display_name: str = "Acme RL Labs",
    website: str = "https://acme.example.com",
) -> Publisher:
    resolved_handle = handle or f"pub-{uuid.uuid4().hex[:8]}"
    return Publisher.objects.create(
        handle=resolved_handle,
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=organization,
        display_name=display_name,
        website=website,
        tier=tier,
    )


def _create_hub_version(
    publisher: Publisher,
    *,
    name: str | None = None,
    version: str = "1.0.0",
    environment_digest: str = ENV_DIGEST,
    suite_digest: str = SUITE_DIGEST,
    answer_exposure: str = EnvHubAnswerExposure.WITHHELD,
    environment_release: HarnessEnvironmentRelease | None = None,
    suite_release: HarnessSuiteRelease | None = None,
    modalities: list[str] | None = None,
    runtime_kind: str = "postgres_world",
) -> EnvHubVersion:
    now = timezone.now()
    entry = EnvHubEntry.objects.create(
        publisher=publisher,
        name=name or f"env-{uuid.uuid4().hex[:8]}",
        visibility=EnvHubVisibility.PUBLIC,
        title="Retail Support Benchmark",
        summary="Customer support over a live database.",
        status=EnvHubEntryStatus.LISTED,
    )
    hub_version = EnvHubVersion.objects.create(
        entry=entry,
        version=version,
        semver_key=semver_key(version),
        packaging_kind=EnvHubPackaging.RELEASE_PAIR,
        runtime_kind=runtime_kind,
        license_spdx="Apache-2.0",
        license_notice="Licensed under Apache-2.0.",
        data_licenses=[],
        commercial_safe=True,
        byo_only=False,
        domain="retail",
        modalities=modalities if modalities is not None else ["text", "tools"],
        task_count=40,
        split_counts={"train": 30, "test": 10},
        certification_status=EnvHubCertification.CERTIFIED,
        certified_at=now - timedelta(hours=1),
        environment_release=environment_release,
        suite_release=suite_release,
        environment_digest=environment_digest,
        suite_digest=suite_digest,
        answer_exposure=answer_exposure,
        withheld_globs=["tests/heldout/*"],
        preview={"tasks": []},
        published_at=now,
    )
    entry.latest_version = hub_version
    entry.save(update_fields=["latest_version"])
    return hub_version


def _create_evaluation(
    organization: Organization,
    workspace: Workspace,
    *,
    mode: str = RlEvaluation.Mode.POLICY_ONLY,
    state: str = RlEvaluation.State.COMPLETED,
    environment_digest: str = ENV_DIGEST,
    suite_digest: str = SUITE_DIGEST,
    test_tasks: int = 10,
    trials: int = 1,
    total: int = 10,
    harnesses: list[str] | None = None,
    policy_model: str = "qwen3-8b-rl",
    training_run: RlTrainingRun | None = None,
    run: HostedHarnessJob | None = None,
    **overrides: Any,
) -> RlEvaluation:
    defaults: dict[str, Any] = {
        "organization": organization,
        "workspace": workspace,
        "mode": mode,
        "state": state,
        "checkpoint_id": "SECRET_CHECKPOINT_ID_999",
        "env_name": "retail@retail_base",
        "target_key": "release:retail-suite",
        "policy_base_url": "https://SECRET_POLICY_HOST_999.internal/v1",
        "policy_model": policy_model,
        "policy_secret": "SECRET_POLICY_REF_999",
        "agent_prompt": "SECRET_AGENT_PROMPT_999",
        "trials": trials,
        "test_tasks": test_tasks,
        "total": total,
        "graded": total,
        "passed": total,
        "failed": 0,
        "request_digest": uuid.uuid4().hex,
        "release": {
            "environment": {"name": "retail", "digest": environment_digest},
            "suite": {"name": "retail_base", "digest": suite_digest},
        },
        "harnesses": harnesses if harnesses is not None else [],
        "training_run": training_run,
        "run": run,
        "ended_at": datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC),
    }
    defaults.update(overrides)
    return RlEvaluation.no_workspace_objects.create(**defaults)


def _create_trial(
    evaluation: RlEvaluation,
    *,
    task: str,
    trial_index: int = 1,
    state: str = RlEvaluationTrial.State.GRADED,
    reward: float | None = 1.0,
    ungraded_code: str = "",
    session: RlSession | None = None,
) -> RlEvaluationTrial:
    return RlEvaluationTrial.no_workspace_objects.create(
        evaluation=evaluation,
        task=task,
        trial_index=trial_index,
        state=state,
        reward=reward,
        ungraded_code=ungraded_code,
        session=session,
    )


def _create_session(
    organization: Organization,
    workspace: Workspace,
    *,
    task: str = "train-001",
    split: str = PreviewSplit.TRAIN.value,
    state: str = RlSession.State.CLOSED,
    finished: bool = True,
    graded: bool = True,
    ended: str = "complete",
    reward: float | None = 1.0,
    environment_digest: str = ENV_DIGEST,
    suite_digest: str = SUITE_DIGEST,
    test_evaluation: RlEvaluation | None = None,
    training_run: RlTrainingRun | None = None,
    weighted_reward: str = "",
    first_message: str = "Hi, I was charged twice for order #1042.",
    speech_tool: str = "say",
    moves: list[dict[str, Any]] | None = None,
) -> RlSession:
    now = timezone.now()
    default_moves = [
        {
            "tool": "lookup_order",
            "arguments": {"order_id": "1042"},
            "ok": True,
            "error": None,
            "reason": None,
            "output": {"status": "duplicate_charge", "amount": 42.0},
            "at": "2026-12-22T10:00:01Z",
        },
        {
            "tool": "say",
            "arguments": {
                "message": "I found the duplicate charge and issued a refund."
            },
            "ok": True,
            "output": {"customer": "Thank you!"},
            "at": "2026-12-22T10:00:02Z",
        },
    ]
    return RlSession.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        sandbox_token="tok-replay-secret-do-not-expose",
        last_seen_at=now,
        expires_at=now + timedelta(minutes=15),
        state=state,
        task=task,
        split=split,
        release={
            "environment": {"name": "retail", "digest": environment_digest},
            "suite": {"name": "retail_base", "digest": suite_digest},
        },
        finished_at=now if finished else None,
        reward=reward,
        grading={"graded": graded, "ended": ended} if finished else None,
        first_message=first_message,
        speech_tool=speech_tool,
        moves=default_moves if moves is None else moves,
        test_evaluation=test_evaluation,
        training_run=training_run,
        weighted_reward=weighted_reward,
    )


def _create_hosted_job(
    organization: Organization,
    workspace: Workspace,
    *,
    state: str = HostedHarnessJob.State.COMPLETED,
    payload: dict[str, Any] | None = None,
    split: str | None = TaskSplit.TRAIN,
) -> HostedHarnessJob:
    now = timezone.now()
    return HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"idem-{uuid.uuid4().hex[:12]}",
        request_digest=f"sha256:{uuid.uuid4().hex}{uuid.uuid4().hex}",
        schema_version="1.0",
        payload=payload if payload is not None else {"metadata": {}},
        state=state,
        seed=42,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=10 * 1024 * 1024,
        deadline_at=now + timedelta(hours=1),
        split=split,
    )


def _create_hosted_eval_execution(
    job: HostedHarnessJob,
    attempt: HostedHarnessAttempt,
    organization: Organization,
    workspace: Workspace,
    test_execution: TestExecution,
    base_scenario: Scenarios,
    *,
    scenario_key: str,
    trial_index: int,
    receipt_status: str | None,
    failure_domain: str | None = None,
    policy_calls: int = 2,
) -> HostedHarnessExecution:
    scenario, _ = HostedHarnessScenario.no_workspace_objects.get_or_create(
        job=job,
        scenario_key=scenario_key,
        defaults={
            "name": scenario_key,
            "instruction": "Run held-out task",
            "scenario": base_scenario,
        },
    )
    call = CallExecution.no_workspace_objects.create(
        test_execution=test_execution,
        scenario=base_scenario,
        simulation_call_type=AgentDefinition.AgentTypeChoices.TEXT,
    )
    execution = HostedHarnessExecution.no_workspace_objects.create(
        job=job,
        source_scenario=scenario,
        execution_key=f"{scenario_key}__t{trial_index}",
        trial_index=trial_index,
        call_execution=call,
    )
    if receipt_status is not None:
        body: dict[str, Any] = {
            "status": receipt_status,
            "call": {
                "policy_calls": policy_calls,
                "reward_definition": REWARD_DEFINITION,
            },
        }
        if failure_domain is not None:
            body["failure"] = {"domain": failure_domain}
        HostedHarnessReceipt.no_workspace_objects.create(
            job=job,
            attempt=attempt,
            scenario=scenario,
            execution=execution,
            attempt_number=attempt.attempt_number,
            digest=f"sha256:{hashlib.sha256(f'{scenario_key}:{trial_index}'.encode()).hexdigest()}",
            status=receipt_status,
            body=body,
        )
    return execution


def _create_video_artifact(
    job: HostedHarnessJob,
    *,
    video_bytes: bytes = b"\x00\x00\x00\x18ftypmp42fake-video-data",
    scenario_key: str | None = "train-001",
    content_type: str = "video/mp4",
    kind: str = "recording_video",
) -> HostedHarnessArtifact:
    digest = hashlib.sha256(video_bytes).hexdigest()
    object_key = f"harness-trial-media/{job.organization_id}/{job.id}/{digest}.mp4"
    harness_storage.put_private(object_key, video_bytes, content_type)
    return HostedHarnessArtifact.no_workspace_objects.create(
        job=job,
        sha256=digest,
        kind=kind,
        size=len(video_bytes),
        content_type=content_type,
        object_key=object_key,
        scenario_key=scenario_key,
    )


def _create_hub_token_client(user: Any, publisher: Publisher) -> APIClient:
    raw_token = new_token()
    HubToken.objects.create(
        user=user,
        publisher=publisher,
        name="evidence-test-token",
        token_hash=hash_token(raw_token),
        prefix=raw_token[:8],
        expires_at=timezone.now() + timedelta(hours=1),
    )
    client = APIClient()
    client.credentials(**{f"HTTP_{TOKEN_HEADER.upper().replace('-', '_')}": raw_token})
    return client


# --- 1. Eval card schema, server-side build, bootstrap, coverage, secrets --------------------


def test_publish_eval_card_closed_schema_deterministic_bootstrap_and_zero_secret_leaks():
    organization, workspace = _create_org_and_workspace("card-happy")
    publisher = _create_publisher(organization, handle="acme-evals")
    hub_version = _create_hub_version(publisher, name="retail-eval")
    admin_client = _admin_client(organization, workspace)

    evaluation = _create_evaluation(
        organization,
        workspace,
        test_tasks=10,
        trials=1,
        total=10,
        harnesses=["opencode", "codex"],
    )
    rewards = [1.0, 1.0, 0.0, 1.0, 0.5, 1.0, 0.0, 1.0, 1.0, 0.5]
    for idx, reward in enumerate(rewards, start=1):
        _create_trial(
            evaluation,
            task=f"HELDOUT_SECRET_TASK_{idx:03d}",
            trial_index=1,
            state=RlEvaluationTrial.State.GRADED,
            reward=reward,
        )

    response = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(hub_version.id),
            "evaluation_id": str(evaluation.id),
            "model_label": "acme-qwen3-8b",
            "authors": ["Acme Eval Team"],
            "links": {"report": "https://acme.example.com/report"},
        },
        format="json",
    )
    assert response.status_code == 201, response.content
    body = response.json()
    assert body["action"] == EvidenceAction.PUBLISH_EVAL_CARD.value

    card_payload = body["eval_card"]
    doc = card_payload["document"]

    # Pin ALL 4 closed key sets strictly
    assert set(doc.keys()) == EVAL_CARD_TOP_LEVEL_KEYS
    assert len(EVAL_CARD_TOP_LEVEL_KEYS) == 14
    assert set(doc["provenance"].keys()) == EVAL_CARD_PROVENANCE_KEYS
    assert len(EVAL_CARD_PROVENANCE_KEYS) == 7
    assert set(doc["coverage"].keys()) == EVAL_CARD_COVERAGE_KEYS
    assert len(EVAL_CARD_COVERAGE_KEYS) == 6
    assert len(doc["models"]) == 1
    assert set(doc["models"][0].keys()) == EVAL_CARD_MODEL_KEYS
    assert len(EVAL_CARD_MODEL_KEYS) == 4

    assert MIN_COMPLETE_COVERAGE == 0.90
    assert doc["schema_version"] == EVAL_CARD_SCHEMA_VERSION
    assert doc["env"] == f"@{publisher.handle}/{hub_version.entry.name}"
    assert doc["version"] == hub_version.version
    assert doc["authors"] == ["Acme Eval Team"]
    assert doc["harness"] == "opencode, codex"
    assert doc["date"] == "2026-12-22"
    assert doc["baselines"] == []
    assert doc["links"] == {"report": "https://acme.example.com/report"}

    provenance = doc["provenance"]
    assert provenance["environment_digest"] == ENV_DIGEST
    assert provenance["suite_digest"] == SUITE_DIGEST
    assert provenance["reward_definition"] == rl_sessions.REWARD_VERSION
    assert provenance["weighted_reward_definition"] == ""
    assert provenance["public_exposure"] == PublicExposure.HELD_OUT_PRIVATE.value
    assert provenance["seeds"] == [BOOTSTRAP_SEED]
    assert provenance["verifier_id"]

    coverage = doc["coverage"]
    assert coverage == {
        "planned": 10,
        "graded": 10,
        "coverage_rate": 1.0,
        "complete": True,
        "status": CoverageStatus.COMPLETE.value,
        "ungraded": {},
    }

    expected_mean, expected_low, expected_high = bootstrap_mean_ci95(
        rewards, seed=BOOTSTRAP_SEED, samples=BOOTSTRAP_SAMPLES
    )
    assert card_payload["mean"] == expected_mean
    assert card_payload["ci95_low"] == expected_low
    assert card_payload["ci95_high"] == expected_high
    assert doc["models"][0] == {
        "name": "acme-qwen3-8b",
        "runs": 10,
        "mean": expected_mean,
        "ci95": [expected_low, expected_high],
    }

    # Determinism check: a second bootstrap call produces bit-for-bit identical CI
    assert bootstrap_mean_ci95(rewards) == (expected_mean, expected_low, expected_high)

    # Zero leakage of private/internal/held-out fields
    serialized_response = json.dumps(body)
    for forbidden in (
        "SECRET_CHECKPOINT_ID_999",
        "SECRET_POLICY_HOST_999",
        "SECRET_POLICY_REF_999",
        "SECRET_AGENT_PROMPT_999",
        "HELDOUT_SECRET_TASK_",
        organization.name,
        str(organization.id),
        workspace.name,
        str(workspace.id),
        "policy_base_url",
        "policy_secret",
        "api_key",
        "checkpoint_id",
        "agent_prompt",
    ):
        assert forbidden not in serialized_response


@pytest.mark.parametrize(
    "forbidden_field,forbidden_value",
    [
        ("document", {"schema_version": "futureagi.eval-card.v1", "models": []}),
        ("mean", 0.99),
        ("ci95", [0.95, 1.0]),
        ("ci95_low", 0.95),
        ("ci95_high", 1.0),
        ("delta", 0.5),
        ("delta_low", 0.4),
        ("delta_high", 0.6),
        ("graded", 100),
        ("planned", 100),
        ("coverage", {"complete": True}),
        ("provenance", {"suite_digest": SUITE_DIGEST}),
        ("models", [{"name": "fake", "runs": 10, "mean": 1.0, "ci95": [1.0, 1.0]}]),
    ],
)
def test_publish_eval_card_rejects_client_supplied_documents_and_metrics(
    forbidden_field: str, forbidden_value: Any
):
    organization, workspace = _create_org_and_workspace("card-reject-client")
    publisher = _create_publisher(organization)
    hub_version = _create_hub_version(publisher)
    admin_client = _admin_client(organization, workspace)
    evaluation = _create_evaluation(organization, workspace, test_tasks=2, total=2)
    _create_trial(evaluation, task="t1", reward=1.0)
    _create_trial(evaluation, task="t2", reward=0.0)

    response = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(hub_version.id),
            "evaluation_id": str(evaluation.id),
            "model_label": "candidate",
            forbidden_field: forbidden_value,
        },
        format="json",
    )
    assert response.status_code == 400
    assert (
        response.json()["error"]["code"]
        == EvidenceErrorCode.CLIENT_CARD_FORBIDDEN.value
    )
    assert EnvHubEvalCard.no_workspace_objects.filter(version=hub_version).count() == 0


def test_publish_eval_card_requires_completed_evaluation_and_matching_digests():
    organization, workspace = _create_org_and_workspace("card-verify")
    publisher = _create_publisher(organization)
    hub_version = _create_hub_version(publisher)
    admin_client = _admin_client(organization, workspace)

    for bad_state in (
        RlEvaluation.State.PENDING,
        RlEvaluation.State.RUNNING,
        RlEvaluation.State.FAILED,
        RlEvaluation.State.CANCELED,
    ):
        eval_row = _create_evaluation(
            organization, workspace, state=bad_state, test_tasks=1, total=1
        )
        _create_trial(eval_row, task="t1", reward=1.0)
        resp = admin_client.post(
            EVIDENCE_URL,
            {
                "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
                "version_id": str(hub_version.id),
                "evaluation_id": str(eval_row.id),
                "model_label": "m",
            },
            format="json",
        )
        assert resp.status_code == 400
        assert (
            resp.json()["error"]["code"]
            == EvidenceErrorCode.EVALUATION_NOT_COMPLETED.value
        )

    wrong_suite = _create_evaluation(
        organization, workspace, suite_digest=OTHER_SUITE_DIGEST, test_tasks=1, total=1
    )
    _create_trial(wrong_suite, task="t1", reward=1.0)
    resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(hub_version.id),
            "evaluation_id": str(wrong_suite.id),
            "model_label": "m",
        },
        format="json",
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == EvidenceErrorCode.DIGEST_MISMATCH.value

    wrong_env = _create_evaluation(
        organization,
        workspace,
        environment_digest=OTHER_ENV_DIGEST,
        test_tasks=1,
        total=1,
    )
    _create_trial(wrong_env, task="t1", reward=1.0)
    resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(hub_version.id),
            "evaluation_id": str(wrong_env.id),
            "model_label": "m",
        },
        format="json",
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == EvidenceErrorCode.DIGEST_MISMATCH.value


def test_publish_eval_card_hosted_agent_reads_scenario_executions():
    organization, workspace = _create_org_and_workspace("hosted-eval")
    publisher = _create_publisher(organization)
    hub_version = _create_hub_version(publisher)
    admin_client = _admin_client(organization, workspace)

    agent = AgentDefinition.no_workspace_objects.create(
        agent_name="Hosted Eval Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Hosted eval agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    base_scenario = Scenarios.no_workspace_objects.create(
        name="Hosted Eval Scenario",
        source="{}",
        organization=organization,
        workspace=workspace,
    )
    run_test = RunTest.no_workspace_objects.create(
        name="Hosted Eval Test",
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
    )
    test_execution = TestExecution.no_workspace_objects.create(
        run_test=run_test,
    )
    job = _create_hosted_job(organization, workspace, split=TaskSplit.TEST)
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        token_hash="a" * 64,
        fence_hash="b" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessAttempt.State.COMPLETED,
    )

    # 9 passed/failed (graded), 1 platform failure (ungraded) -> 9/10 = 0.90 complete
    statuses = [
        ("passed", None),
        ("passed", None),
        ("passed", None),
        ("failed", None),
        ("passed", None),
        ("passed", None),
        ("failed", None),
        ("passed", None),
        ("passed", None),
        ("errored", "infrastructure"),
    ]
    for idx, (receipt_status, fail_domain) in enumerate(statuses, start=1):
        _create_hosted_eval_execution(
            job,
            attempt,
            organization,
            workspace,
            test_execution,
            base_scenario,
            scenario_key=f"heldout-hosted-{idx}",
            trial_index=1,
            receipt_status=receipt_status,
            failure_domain=fail_domain,
        )

    evaluation = _create_evaluation(
        organization,
        workspace,
        mode=RlEvaluation.Mode.HOSTED_AGENT,
        run=job,
        test_tasks=10,
        trials=1,
        total=10,
        harnesses=["claude-code"],
    )

    resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(hub_version.id),
            "evaluation_id": str(evaluation.id),
            "model_label": "claude-hosted",
        },
        format="json",
    )
    assert resp.status_code == 201, resp.content
    card = resp.json()["eval_card"]
    doc = card["document"]
    assert set(doc.keys()) == EVAL_CARD_TOP_LEVEL_KEYS
    assert doc["provenance"]["reward_definition"] == REWARD_DEFINITION
    assert doc["harness"] == "claude-code"
    assert doc["coverage"] == {
        "planned": 10,
        "graded": 9,
        "coverage_rate": 0.9,
        "complete": True,
        "status": CoverageStatus.COMPLETE.value,
        "ungraded": {"sandbox_failed": 1},
    }
    assert card["graded"] == 9
    assert card["planned"] == 10
    assert card["mean"] == round(7 / 9, 4)
    assert "heldout-hosted-" not in json.dumps(card)


def test_publish_eval_card_ungraded_never_zero_and_zero_graded_yields_none():
    organization, workspace = _create_org_and_workspace("card-ungraded")
    publisher = _create_publisher(organization)
    hub_version = _create_hub_version(publisher)
    admin_client = _admin_client(organization, workspace)

    # Case 1: 3 graded with reward 1.0, 2 ungraded -> mean must be 1.0 (NOT 0.6), incomplete
    partial_eval = _create_evaluation(
        organization, workspace, test_tasks=5, trials=1, total=5
    )
    for idx in range(1, 4):
        _create_trial(
            partial_eval,
            task=f"t{idx}",
            state=RlEvaluationTrial.State.GRADED,
            reward=1.0,
        )
    _create_trial(
        partial_eval,
        task="t4",
        state=RlEvaluationTrial.State.UNGRADED,
        reward=None,
        ungraded_code="timeout",
    )
    _create_trial(
        partial_eval,
        task="t5",
        state=RlEvaluationTrial.State.UNGRADED,
        reward=None,
        ungraded_code="",
    )

    partial_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(hub_version.id),
            "evaluation_id": str(partial_eval.id),
            "model_label": "partial-model",
        },
        format="json",
    )
    assert partial_resp.status_code == 201, partial_resp.content
    partial_card = partial_resp.json()["eval_card"]
    assert partial_card["mean"] == 1.0
    assert partial_card["graded"] == 3
    assert partial_card["planned"] == 5
    assert partial_card["document"]["coverage"] == {
        "planned": 5,
        "graded": 3,
        "coverage_rate": 0.6,
        "complete": False,
        "status": CoverageStatus.INCOMPLETE.value,
        "ungraded": {"not_graded": 1, "timeout": 1},
    }

    # Case 2: 0 graded out of 4 planned -> mean and ci95 MUST be None, NEVER 0.0
    zero_eval = _create_evaluation(
        organization, workspace, test_tasks=4, trials=1, total=4, graded=0, passed=0
    )
    for idx in range(1, 5):
        _create_trial(
            zero_eval,
            task=f"z{idx}",
            state=RlEvaluationTrial.State.UNGRADED,
            reward=None,
            ungraded_code="sandbox_failed",
        )

    zero_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(hub_version.id),
            "evaluation_id": str(zero_eval.id),
            "model_label": "zero-graded-model",
        },
        format="json",
    )
    assert zero_resp.status_code == 201, zero_resp.content
    zero_card = zero_resp.json()["eval_card"]
    assert zero_card["mean"] is None
    assert zero_card["ci95_low"] is None
    assert zero_card["ci95_high"] is None
    assert zero_card["document"]["models"][0] == {
        "name": "zero-graded-model",
        "runs": 0,
        "mean": None,
        "ci95": None,
    }
    assert zero_card["document"]["coverage"]["complete"] is False
    assert (
        zero_card["document"]["coverage"]["status"] == CoverageStatus.INCOMPLETE.value
    )


def test_publish_eval_card_paired_baseline_positive_flat_negative_and_mismatch_guards():
    organization, workspace = _create_org_and_workspace("card-paired")
    publisher = _create_publisher(organization)
    hub_version = _create_hub_version(publisher)
    admin_client = _admin_client(organization, workspace)

    # Baseline: tasks t1..t6 (t6 ungraded, t5 only in baseline)
    base_eval = _create_evaluation(organization, workspace, test_tasks=6, total=6)
    base_scores = {"t1": 0.2, "t2": 0.4, "t3": 0.6, "t4": 0.8, "t5": 1.0}
    for task_id, reward in base_scores.items():
        _create_trial(base_eval, task=task_id, trial_index=1, reward=reward)
    _create_trial(
        base_eval,
        task="t6",
        trial_index=1,
        state=RlEvaluationTrial.State.UNGRADED,
        reward=None,
        ungraded_code="timeout",
    )

    base_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(hub_version.id),
            "evaluation_id": str(base_eval.id),
            "model_label": "base-model",
        },
        format="json",
    )
    assert base_resp.status_code == 201
    base_card_id = base_resp.json()["eval_card"]["id"]

    # 1. Positive delta over exact (task, trial_index) intersection {t1, t2, t3, t4}
    # t7 is candidate-only; t6 is ungraded in base -> must not enter paired intersection!
    improved_eval = _create_evaluation(organization, workspace, test_tasks=6, total=6)
    improved_scores = {"t1": 0.5, "t2": 0.7, "t3": 0.8, "t4": 1.0, "t6": 1.0, "t7": 1.0}
    for task_id, reward in improved_scores.items():
        _create_trial(improved_eval, task=task_id, trial_index=1, reward=reward)

    pos_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(hub_version.id),
            "evaluation_id": str(improved_eval.id),
            "model_label": "trained-positive",
            "baseline_card_id": base_card_id,
        },
        format="json",
    )
    assert pos_resp.status_code == 201, pos_resp.content
    pos_card = pos_resp.json()["eval_card"]
    expected_diffs = [0.5 - 0.2, 0.7 - 0.4, 0.8 - 0.6, 1.0 - 0.8]
    exp_delta, exp_lo, exp_hi = bootstrap_mean_ci95(expected_diffs)
    assert pos_card["delta"] == exp_delta
    assert pos_card["delta_low"] == exp_lo
    assert pos_card["delta_high"] == exp_hi
    assert pos_card["document"]["baselines"][0]["paired_trials"] == 4
    assert pos_card["document"]["baselines"][0]["delta"] == exp_delta

    # 2. Flat delta (0.0) kept as-is
    flat_eval = _create_evaluation(organization, workspace, test_tasks=4, total=4)
    for task_id in ("t1", "t2", "t3", "t4"):
        _create_trial(
            flat_eval, task=task_id, trial_index=1, reward=base_scores[task_id]
        )
    flat_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(hub_version.id),
            "evaluation_id": str(flat_eval.id),
            "model_label": "trained-flat",
            "baseline_card_id": base_card_id,
        },
        format="json",
    )
    assert flat_resp.status_code == 201
    assert flat_resp.json()["eval_card"]["delta"] == 0.0
    assert flat_resp.json()["eval_card"]["delta_low"] == 0.0
    assert flat_resp.json()["eval_card"]["delta_high"] == 0.0

    # 3. Negative delta kept as-is (never clamped or dropped)
    regressed_eval = _create_evaluation(organization, workspace, test_tasks=4, total=4)
    for task_id in ("t1", "t2", "t3", "t4"):
        _create_trial(
            regressed_eval,
            task=task_id,
            trial_index=1,
            reward=max(0.0, base_scores[task_id] - 0.2),
        )
    neg_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(hub_version.id),
            "evaluation_id": str(regressed_eval.id),
            "model_label": "trained-regressed",
            "baseline_card_id": base_card_id,
        },
        format="json",
    )
    assert neg_resp.status_code == 201
    assert neg_resp.json()["eval_card"]["delta"] == -0.2
    assert neg_resp.json()["eval_card"]["delta_low"] <= -0.2
    assert neg_resp.json()["eval_card"]["delta_high"] <= 0.0

    # 4. Disjoint tasks -> 400 NO_PAIRED_TRIALS
    disjoint_eval = _create_evaluation(organization, workspace, test_tasks=2, total=2)
    _create_trial(disjoint_eval, task="other-a", trial_index=1, reward=1.0)
    _create_trial(disjoint_eval, task="other-b", trial_index=1, reward=1.0)
    disjoint_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(hub_version.id),
            "evaluation_id": str(disjoint_eval.id),
            "model_label": "disjoint",
            "baseline_card_id": base_card_id,
        },
        format="json",
    )
    assert disjoint_resp.status_code == 400
    assert (
        disjoint_resp.json()["error"]["code"]
        == EvidenceErrorCode.NO_PAIRED_TRIALS.value
    )

    # 5. Incompatible weighted_reward_definition vs baseline -> 400 BASELINE_INCOMPATIBLE
    weighted_session = _create_session(
        organization,
        workspace,
        weighted_reward=WEIGHTED_REWARD_V1,
    )
    weighted_eval = _create_evaluation(organization, workspace, test_tasks=4, total=4)
    for task_id in ("t1", "t2", "t3", "t4"):
        _create_trial(
            weighted_eval,
            task=task_id,
            trial_index=1,
            reward=1.0,
            session=weighted_session if task_id == "t1" else None,
        )
    incompat_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(hub_version.id),
            "evaluation_id": str(weighted_eval.id),
            "model_label": "weighted-candidate",
            "baseline_card_id": base_card_id,
        },
        format="json",
    )
    assert incompat_resp.status_code == 400
    assert (
        incompat_resp.json()["error"]["code"]
        == EvidenceErrorCode.BASELINE_INCOMPATIBLE.value
    )


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_weighted_reward_validation_separate_rankings_incomplete_exclusion_and_withdrawal():
    organization, workspace = _create_org_and_workspace("card-rankings")
    publisher = _create_publisher(organization, handle="rank-lab")
    hub_version = _create_hub_version(publisher, name="rank-env")
    admin_client = _admin_client(organization, workspace)
    anon_client = APIClient()

    # Unknown weighted reward -> refused 400
    bad_session = _create_session(
        organization, workspace, weighted_reward="futureagi.reward.weighted_bogus.v99"
    )
    bad_eval = _create_evaluation(organization, workspace, test_tasks=1, total=1)
    _create_trial(bad_eval, task="t1", reward=1.0, session=bad_session)
    bad_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(hub_version.id),
            "evaluation_id": str(bad_eval.id),
            "model_label": "bad-weighted",
        },
        format="json",
    )
    assert bad_resp.status_code == 400
    assert (
        bad_resp.json()["error"]["code"]
        == EvidenceErrorCode.UNKNOWN_WEIGHTED_REWARD.value
    )

    # Group 1: (v2, "") — two complete cards (mean 0.70 and 0.90) + one incomplete (8/10, mean 1.0)
    def _publish_policy_eval(
        label: str,
        graded_rewards: list[float],
        ungraded_count: int = 0,
        *,
        training_run: RlTrainingRun | None = None,
    ) -> str:
        total = len(graded_rewards) + ungraded_count
        ev = _create_evaluation(
            organization,
            workspace,
            test_tasks=total,
            trials=1,
            total=total,
            training_run=training_run,
        )
        for i, rew in enumerate(graded_rewards, start=1):
            _create_trial(ev, task=f"t{i}", reward=rew)
        for j in range(1, ungraded_count + 1):
            _create_trial(
                ev,
                task=f"u{j}",
                state=RlEvaluationTrial.State.UNGRADED,
                reward=None,
                ungraded_code="timeout",
            )
        r = admin_client.post(
            EVIDENCE_URL,
            {
                "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
                "version_id": str(hub_version.id),
                "evaluation_id": str(ev.id),
                "model_label": label,
            },
            format="json",
        )
        assert r.status_code == 201, r.content
        return r.json()["eval_card"]["id"]

    card_v2_low = _publish_policy_eval("v2-low", [1.0] * 7 + [0.0] * 3)
    card_v2_high = _publish_policy_eval("v2-high", [1.0] * 9 + [0.0] * 1)
    card_v2_incomplete = _publish_policy_eval(
        "v2-incomplete", [1.0] * 8, ungraded_count=2
    )

    # Group 2: (v2, WEIGHTED_REWARD_V1) via training_run session
    training_run = RlTrainingRun.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        target_key="release:retail-suite",
        name="weighted-run-1",
    )
    _create_session(
        organization,
        workspace,
        training_run=training_run,
        weighted_reward=WEIGHTED_REWARD_V1,
    )
    card_v2_weighted = _publish_policy_eval(
        "v2-weighted", [1.0] * 10, training_run=training_run
    )
    weighted_row = EnvHubEvalCard.no_workspace_objects.get(id=card_v2_weighted)
    assert (
        weighted_row.document["provenance"]["reward_definition"]
        == rl_sessions.REWARD_VERSION
    )
    assert (
        weighted_row.document["provenance"]["weighted_reward_definition"]
        == WEIGHTED_REWARD_V1
    )

    # Check public detail API: entry stays valid against catalog schema; rankings are grouped & exclude incomplete!
    detail_resp = anon_client.get(
        f"{PUBLIC_BASE_URL}{publisher.handle}/{hub_version.entry.name}/"
    )
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    validate_catalog_entry(detail["entry"])

    rankings = detail["eval_card_rankings"]
    by_group = {
        (group["reward_definition"], group["weighted_reward_definition"]): group[
            "entries"
        ]
        for group in rankings
    }
    assert set(by_group.keys()) == {
        (rl_sessions.REWARD_VERSION, ""),
        (rl_sessions.REWARD_VERSION, WEIGHTED_REWARD_V1),
    }

    plain_group = by_group[(rl_sessions.REWARD_VERSION, "")]
    assert [row["card_id"] for row in plain_group] == [card_v2_high, card_v2_low]
    assert [row["rank"] for row in plain_group] == [1, 2]
    # Incomplete card (< 0.90) MUST NOT be in any ranking group
    all_ranked_ids = {row["card_id"] for group in rankings for row in group["entries"]}
    assert card_v2_incomplete not in all_ranked_ids
    assert card_v2_weighted in {
        row["card_id"]
        for row in by_group[(rl_sessions.REWARD_VERSION, WEIGHTED_REWARD_V1)]
    }

    # Withdraw v2-high -> immediately disappears from public detail and rankings
    withdraw_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.WITHDRAW_EVAL_CARD.value,
            "card_id": card_v2_high,
        },
        format="json",
    )
    assert withdraw_resp.status_code == 200, withdraw_resp.content
    assert withdraw_resp.json()["withdrawn_at"] is not None

    refreshed_detail = anon_client.get(
        f"{PUBLIC_BASE_URL}{publisher.handle}/{hub_version.entry.name}/"
    ).json()
    assert card_v2_high not in {c["id"] for c in refreshed_detail["eval_cards"]}
    assert card_v2_high not in {
        row["card_id"]
        for group in refreshed_detail["eval_card_rankings"]
        for row in group["entries"]
    }


# --- 2. Replays: eligibility, allowlist, 256 KiB cap, secret scan, preview/confirm, video ----


def test_replay_eligibility_refuses_test_eval_non_train_unfinished_ungraded_and_digest_mismatch():
    organization, workspace = _create_org_and_workspace("replay-elig")
    publisher = _create_publisher(organization)
    hub_version = _create_hub_version(publisher)
    admin_client = _admin_client(organization, workspace)
    test_eval = _create_evaluation(organization, workspace)

    cases = [
        (
            "test_evaluation_linked",
            _create_session(organization, workspace, test_evaluation=test_eval),
            EvidenceErrorCode.SESSION_NOT_ELIGIBLE,
        ),
        (
            "non_train_split",
            _create_session(organization, workspace, split="test"),
            EvidenceErrorCode.SESSION_NOT_ELIGIBLE,
        ),
        (
            "unfinished",
            _create_session(organization, workspace, finished=False, reward=None),
            EvidenceErrorCode.SESSION_NOT_ELIGIBLE,
        ),
        (
            "ungraded",
            _create_session(organization, workspace, graded=False, reward=None),
            EvidenceErrorCode.SESSION_NOT_ELIGIBLE,
        ),
        (
            "suite_digest_mismatch",
            _create_session(organization, workspace, suite_digest=OTHER_SUITE_DIGEST),
            EvidenceErrorCode.DIGEST_MISMATCH,
        ),
    ]

    for label, session, expected_code in cases:
        resp = admin_client.post(
            EVIDENCE_URL,
            {
                "action": EvidenceAction.PREVIEW_REPLAY.value,
                "version_id": str(hub_version.id),
                "session_id": str(session.id),
            },
            format="json",
        )
        assert resp.status_code == 400, f"{label}: {resp.content}"
        assert resp.json()["error"]["code"] == expected_code.value, label


def test_replay_allowlist_projection_drops_unknown_keys_and_enforces_256kib_cap():
    organization, workspace = _create_org_and_workspace("replay-proj")
    publisher = _create_publisher(organization)
    hub_version = _create_hub_version(publisher)
    admin_client = _admin_client(organization, workspace)

    session = _create_session(
        organization,
        workspace,
        moves=[
            {
                "tool": "lookup_order",
                "arguments": {"order_id": "1042"},
                "ok": True,
                "output": {"status": "ok"},
                "at": "2026-12-22T10:00:01Z",
                # Unknown / internal keys that MUST be stripped by allowlist projection:
                "sandbox_token": "DO_NOT_KEEP_SANDBOX_TOKEN",
                "headers": {"X-Internal": "DO_NOT_KEEP_HEADER"},
                "screenshot_digest": "DO_NOT_KEEP_SCREENSHOT_DIGEST",
                "rlds_digest": "DO_NOT_KEEP_RLDS_DIGEST",
                "media": [{"mimeType": "image/png", "sha256": "abc", "bytes": 100}],
                "internal_debug": "DO_NOT_KEEP_DEBUG",
            }
        ],
    )
    resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PREVIEW_REPLAY.value,
            "version_id": str(hub_version.id),
            "session_id": str(session.id),
        },
        format="json",
    )
    assert resp.status_code == 200, resp.content
    raw = resp.content.decode("utf-8")
    for dropped in (
        "DO_NOT_KEEP_SANDBOX_TOKEN",
        "DO_NOT_KEEP_HEADER",
        "DO_NOT_KEEP_SCREENSHOT_DIGEST",
        "DO_NOT_KEEP_RLDS_DIGEST",
        "DO_NOT_KEEP_DEBUG",
        "screenshot_digest",
        "rlds_digest",
    ):
        assert dropped not in raw
    assert resp.json()["can_publish"] is True

    # Oversized > 256 KiB replay rejected
    huge_text = "x" * (MAX_REPLAY_DOCUMENT_BYTES + 2048)
    oversized_session = _create_session(
        organization,
        workspace,
        first_message=huge_text,
        moves=[],
    )
    oversized_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PREVIEW_REPLAY.value,
            "version_id": str(hub_version.id),
            "session_id": str(oversized_session.id),
        },
        format="json",
    )
    assert oversized_resp.status_code == 400
    assert (
        oversized_resp.json()["error"]["code"]
        == EvidenceErrorCode.REPLAY_TOO_LARGE.value
    )


@pytest.mark.parametrize(
    "secret_label,secret_payload",
    [
        ("openai_key", "Use sk-proj1234567890abcdef1234567890 to authenticate"),
        ("aws_key", "Access key AKIAIOSFODNN7EXAMPLE leaked"),
        ("github_token", "ghp_1234567890abcdefghij1234567890abcdef"),
        (
            "pem_key",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA1234567890\n-----END RSA PRIVATE KEY-----",
        ),
        # A random value in a test ID breaks pytest-xdist collection.
        pytest.param("hub_token", f"token={new_token()}", id="hub_token"),
        ("bearer_token", "Authorization: Bearer supersecretbearertoken123456"),
    ],
)
def test_replay_secret_scan_blocks_publish_and_never_echoes_raw_secret(
    secret_label: str, secret_payload: str
):
    organization, workspace = _create_org_and_workspace(f"sec-{secret_label}")
    publisher = _create_publisher(organization)
    hub_version = _create_hub_version(publisher)
    admin_client = _admin_client(organization, workspace)

    session = _create_session(
        organization,
        workspace,
        first_message="Hello",
        moves=[
            {
                "tool": "say",
                "arguments": {"message": secret_payload},
                "ok": True,
                "output": {"customer": "ok"},
                "at": "2026-12-22T10:00:01Z",
            }
        ],
    )

    preview_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PREVIEW_REPLAY.value,
            "version_id": str(hub_version.id),
            "session_id": str(session.id),
        },
        format="json",
    )
    assert preview_resp.status_code == 200, preview_resp.content
    preview_body = preview_resp.json()
    assert preview_body["can_publish"] is False
    assert len(preview_body["findings"]) >= 1
    assert secret_payload not in preview_resp.content.decode("utf-8")
    # Also ensure specific token substring never echoed
    for token_part in (
        "sk-proj1234567890abcdef1234567890",
        "AKIAIOSFODNN7EXAMPLE",
        "ghp_1234567890abcdefghij1234567890abcdef",
        "MIIEowIBAAKCAQEA1234567890",
        "supersecretbearertoken123456",
        "ohp_",
    ):
        assert token_part not in preview_resp.content.decode("utf-8")

    publish_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_REPLAY.value,
            "version_id": str(hub_version.id),
            "session_id": str(session.id),
            "confirm": True,
            "preview_digest": preview_body["preview_digest"],
        },
        format="json",
    )
    assert publish_resp.status_code == 400
    assert (
        publish_resp.json()["error"]["code"]
        == EvidenceErrorCode.REPLAY_SECRETS_FOUND.value
    )
    assert secret_payload not in publish_resp.content.decode("utf-8")
    assert EnvHubReplay.no_workspace_objects.filter(version=hub_version).count() == 0


@override_settings(ENV_HUB_PUBLIC_API=True)
def test_replay_two_step_preview_confirm_video_copy_signed_url_and_withdrawal(
    storage, monkeypatch
):
    organization, workspace = _create_org_and_workspace("replay-flow")
    publisher = _create_publisher(organization, handle="replay-lab")
    hub_version = _create_hub_version(publisher, name="replay-env")
    admin_client = _admin_client(organization, workspace)
    anon_client = APIClient()

    session = _create_session(organization, workspace, task="train-001")
    job = _create_hosted_job(organization, workspace, split=TaskSplit.TRAIN)
    video_bytes = b"\x00\x00\x00\x18ftypmp42replay-video-payload"
    artifact = _create_video_artifact(
        job, video_bytes=video_bytes, scenario_key="train-001"
    )
    expected_sha = hashlib.sha256(video_bytes).hexdigest()

    # Monkeypatch presigner so we can inspect exact expiry, bucketed request_date, and key
    presign_calls: list[dict[str, Any]] = []

    def _fake_presigner(bucket_name: str, object_key: str, **kwargs: Any) -> str:
        presign_calls.append({"bucket": bucket_name, "key": object_key, **kwargs})
        expires_sec = int(kwargs["expires"].total_seconds())
        req_date = kwargs.get("request_date")
        date_tag = req_date.strftime("%Y%m%dT%H%M%SZ") if req_date else "none"
        return (
            f"https://cdn.example/{bucket_name}/{object_key}"
            f"?X-Amz-Date={date_tag}&X-Amz-Expires={expires_sec}&X-Amz-Signature=deadbeef"
        )

    monkeypatch.setattr(
        "simulate.services.env_hub.evidence.get_presigned_object_url",
        _fake_presigner,
    )

    # Step 1: Preview — ZERO DB writes and ZERO copied objects in storage
    preview_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PREVIEW_REPLAY.value,
            "version_id": str(hub_version.id),
            "session_id": str(session.id),
            "media_artifact_id": str(artifact.id),
        },
        format="json",
    )
    assert preview_resp.status_code == 200, preview_resp.content
    preview_data = preview_resp.json()
    assert preview_data["can_publish"] is True
    assert preview_data["findings"] == []
    assert preview_data["has_media"] is True
    assert preview_data["preview_digest"].startswith("sha256:")
    assert EnvHubReplay.no_workspace_objects.filter(version=hub_version).count() == 0
    assert not any(k.startswith(HUB_REPLAY_MEDIA_DIR) for k in storage.objects)

    # Confirm refused without confirm=True (bool) or with wrong digest
    for bad_payload, expected_code in (
        (
            {
                "confirm": False,
                "preview_digest": preview_data["preview_digest"],
            },
            EvidenceErrorCode.REPLAY_CONFIRM_REQUIRED,
        ),
        (
            {
                "confirm": "true",
                "preview_digest": preview_data["preview_digest"],
            },
            EvidenceErrorCode.REPLAY_CONFIRM_REQUIRED,
        ),
        (
            {
                "confirm": True,
                "preview_digest": "sha256:" + ("0" * 64),
            },
            EvidenceErrorCode.PREVIEW_DIGEST_MISMATCH,
        ),
    ):
        bad_confirm = admin_client.post(
            EVIDENCE_URL,
            {
                "action": EvidenceAction.PUBLISH_REPLAY.value,
                "version_id": str(hub_version.id),
                "session_id": str(session.id),
                "media_artifact_id": str(artifact.id),
                **bad_payload,
            },
            format="json",
        )
        assert bad_confirm.status_code == 400
        assert bad_confirm.json()["error"]["code"] == expected_code.value
    assert EnvHubReplay.no_workspace_objects.filter(version=hub_version).count() == 0

    # Step 2: Confirm with matching preview_digest copies object and persists replay
    publish_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_REPLAY.value,
            "version_id": str(hub_version.id),
            "session_id": str(session.id),
            "media_artifact_id": str(artifact.id),
            "confirm": True,
            "preview_digest": preview_data["preview_digest"],
        },
        format="json",
    )
    assert publish_resp.status_code == 201, publish_resp.content
    published_replay = publish_resp.json()["replay"]
    replay_row = EnvHubReplay.no_workspace_objects.get(id=published_replay["id"])

    expected_dest_key = f"harness-releases/env-hub/replays/{hub_version.id}/{replay_row.id}/{expected_sha}.mp4"
    assert replay_row.media_key == expected_dest_key
    assert not replay_row.media_key.startswith(harness_storage.TRIAL_MEDIA_PREFIX)
    assert storage.objects[expected_dest_key] == video_bytes
    assert replay_row.document == preview_data["preview"]

    # Public replay API returns signed media_url with TTL > 300s s-maxage and stable bucketed ETag
    fixed_t1 = datetime(2026, 12, 22, 12, 0, 10, tzinfo=UTC)
    fixed_t2 = datetime(2026, 12, 22, 12, 0, 55, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: fixed_t1)

    list_resp = anon_client.get(
        f"{PUBLIC_BASE_URL}{publisher.handle}/{hub_version.entry.name}/replays/"
    )
    assert list_resp.status_code == 200
    list_item = list_resp.json()["replays"][0]
    assert "media_key" not in list_item
    assert "harness-trial-media/" not in list_resp.content.decode("utf-8")
    media_url = list_item["media_url"]
    parsed = urlsplit(media_url)
    query = parse_qs(parsed.query)
    assert int(query["X-Amz-Expires"][0]) > 300
    assert query["X-Amz-Date"][0] == "20261222T120000Z"

    # Within the same 5-minute window, ETag is identical -> 304 Not Modified
    monkeypatch.setattr(timezone, "now", lambda: fixed_t2)
    not_mod = anon_client.get(
        f"{PUBLIC_BASE_URL}{publisher.handle}/{hub_version.entry.name}/replays/",
        HTTP_IF_NONE_MATCH=list_resp["ETag"],
    )
    assert not_mod.status_code == 304

    # Single replay fetch also returns signed media_url and never raw media_key
    single_resp = anon_client.get(
        f"{PUBLIC_BASE_URL}{publisher.handle}/{hub_version.entry.name}/replays/?id={replay_row.id}"
    )
    assert single_resp.status_code == 200
    assert "media_key" not in single_resp.json()["replay"]
    assert single_resp.json()["replay"]["media_url"] == media_url

    # Withdraw replay -> immediately disappears from public reads
    withdraw_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.WITHDRAW_REPLAY.value,
            "replay_id": str(replay_row.id),
        },
        format="json",
    )
    assert withdraw_resp.status_code == 200
    assert (
        anon_client.get(
            f"{PUBLIC_BASE_URL}{publisher.handle}/{hub_version.entry.name}/replays/"
        ).json()["replays"]
        == []
    )
    assert (
        anon_client.get(
            f"{PUBLIC_BASE_URL}{publisher.handle}/{hub_version.entry.name}/replays/?id={replay_row.id}"
        ).status_code
        == 404
    )


def test_replay_media_ownership_prefix_and_cua_replica_restrictions(storage):
    organization, workspace = _create_org_and_workspace("replay-cua")
    other_org, other_ws = _create_org_and_workspace("replay-other")
    publisher = _create_publisher(organization)
    admin_client = _admin_client(organization, workspace)

    # 1. Cross-org artifact & invalid key prefix refused
    plain_version = _create_hub_version(publisher, name="plain-env")
    session = _create_session(organization, workspace, task="train-001")
    other_job = _create_hosted_job(other_org, other_ws, split=TaskSplit.TRAIN)
    other_artifact = _create_video_artifact(other_job, scenario_key="train-001")

    cross_org_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PREVIEW_REPLAY.value,
            "version_id": str(plain_version.id),
            "session_id": str(session.id),
            "media_artifact_id": str(other_artifact.id),
        },
        format="json",
    )
    assert cross_org_resp.status_code in (403, 404)

    bad_prefix_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PREVIEW_REPLAY.value,
            "version_id": str(plain_version.id),
            "session_id": str(session.id),
            "media_key": "harness-releases/other/secret.mp4",
        },
        format="json",
    )
    assert bad_prefix_resp.status_code == 400
    assert (
        bad_prefix_resp.json()["error"]["code"]
        == EvidenceErrorCode.MEDIA_NOT_ALLOWED.value
    )

    # 2. CUA with live site -> REFUSED
    live_env_release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        digest=ENV_DIGEST,
        name="cua-live",
        object_key="harness-releases/test/cua-live.tar.gz",
        manifest={
            "name": "cua-live",
            "metadata": {
                "surface_works_by": "page",
                "browser_allowed_sites": ["shop.example.com"],
            },
        },
    )
    live_version = _create_hub_version(
        publisher,
        name="cua-live-env",
        environment_release=live_env_release,
        modalities=["browser", "text"],
        runtime_kind="browser_cua",
    )
    live_job = _create_hosted_job(
        organization,
        workspace,
        payload={
            "metadata": {
                "surface_works_by": "page",
                "browser_allowed_sites": ["shop.example.com"],
            }
        },
        split=TaskSplit.TRAIN,
    )
    live_artifact = _create_video_artifact(live_job, scenario_key="train-001")
    live_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PREVIEW_REPLAY.value,
            "version_id": str(live_version.id),
            "session_id": str(session.id),
            "media_artifact_id": str(live_artifact.id),
        },
        format="json",
    )
    assert live_resp.status_code == 400
    assert (
        live_resp.json()["error"]["code"]
        == EvidenceErrorCode.MEDIA_LIVE_SITE_FORBIDDEN.value
    )

    # 3. CUA with replica/local-world sites only -> ALLOWED
    replica_env_release = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        digest=OTHER_ENV_DIGEST,
        name="cua-replica",
        object_key="harness-releases/test/cua-replica.tar.gz",
        manifest={
            "name": "cua-replica",
            "metadata": {
                "surface_works_by": "page",
                "browser_local_world": True,
                "simulated_sites": [{"host": "shop.replica.local"}],
                "browser_allowed_sites": ["shop.replica.local"],
            },
        },
    )
    replica_version = _create_hub_version(
        publisher,
        name="cua-replica-env",
        environment_release=replica_env_release,
        environment_digest=OTHER_ENV_DIGEST,
        modalities=["browser", "text"],
        runtime_kind="browser_cua",
    )
    replica_session = _create_session(
        organization,
        workspace,
        task="train-001",
        environment_digest=OTHER_ENV_DIGEST,
    )
    replica_job = _create_hosted_job(
        organization,
        workspace,
        payload={
            "metadata": {
                "surface_works_by": "page",
                "browser_local_world": True,
                "simulated_sites": [{"host": "shop.replica.local"}],
                "browser_allowed_sites": ["shop.replica.local"],
            }
        },
        split=TaskSplit.TRAIN,
    )
    replica_artifact = _create_video_artifact(replica_job, scenario_key="train-001")
    replica_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PREVIEW_REPLAY.value,
            "version_id": str(replica_version.id),
            "session_id": str(replica_session.id),
            "media_artifact_id": str(replica_artifact.id),
        },
        format="json",
    )
    assert replica_resp.status_code == 200, replica_resp.content
    assert replica_resp.json()["can_publish"] is True
    assert replica_resp.json()["has_media"] is True


# --- 3. Auth & Authorization Matrix ---------------------------------------------------------


def test_evidence_endpoint_enforces_org_admin_and_refuses_viewers_members_ws_admins_and_api_keys(
    settings,
):
    organization, workspace = _create_org_and_workspace("auth-matrix")
    other_org, other_ws = _create_org_and_workspace("auth-other")
    publisher = _create_publisher(organization, handle="auth-pub")
    other_publisher = _create_publisher(other_org, handle="other-pub")
    hub_version = _create_hub_version(publisher, name="auth-env")

    evaluation = _create_evaluation(organization, workspace, test_tasks=2, total=2)
    _create_trial(evaluation, task="t1", reward=1.0)
    _create_trial(evaluation, task="t2", reward=0.5)

    payload = {
        "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
        "version_id": str(hub_version.id),
        "evaluation_id": str(evaluation.id),
        "model_label": "auth-check-model",
    }

    # Create the org Admin first so system OrgApiKey resolves to an Admin (not a viewer).
    org_admin_user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="real-org-admin",
    )

    # 1. Anonymous -> 401
    assert APIClient().post(EVIDENCE_URL, payload, format="json").status_code == 401

    # 2. Viewer (real JWT) -> 403 viewer_read_only
    viewer_resp = _viewer_client(organization, workspace).post(
        EVIDENCE_URL, payload, format="json"
    )
    assert viewer_resp.status_code == 403
    assert viewer_resp.json()["code"] == "viewer_read_only"

    # 3. Regular Org Member -> 403
    member_resp = _member_client(organization, workspace).post(
        EVIDENCE_URL, payload, format="json"
    )
    assert member_resp.status_code == 403

    # 4. Workspace-only Admin (org Level.MEMBER, workspace Level.WORKSPACE_ADMIN) -> MUST be 403!
    ws_only_admin_user = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="ws-only-admin",
    )
    ws_only_admin_resp = _jwt_client(ws_only_admin_user, organization, workspace).post(
        EVIDENCE_URL, payload, format="json"
    )
    assert ws_only_admin_resp.status_code == 403

    # 5. Org API keys (system and user) -> 403 ORG_API_KEY_FORBIDDEN
    for key_type in ("system", "user"):
        api_key = OrgApiKey.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            user=org_admin_user if key_type == "user" else None,
            name=f"org-key-{key_type}",
            type=key_type,
        )
        key_client = APIClient()
        key_client.credentials(
            HTTP_X_API_KEY=api_key.api_key,
            HTTP_X_SECRET_KEY=api_key.secret_key,
        )
        key_resp = key_client.post(EVIDENCE_URL, payload, format="json")
        assert key_resp.status_code == 403
        assert (
            key_resp.json()["error"]["code"]
            == EvidenceErrorCode.ORG_API_KEY_FORBIDDEN.value
        )

    # 6. Admin of ANOTHER org -> 403
    other_admin_resp = _admin_client(other_org, other_ws).post(
        EVIDENCE_URL, payload, format="json"
    )
    assert other_admin_resp.status_code == 403

    # 7. Hub Token for wrong publisher -> 403
    other_admin_user = _make_workspace_user(
        other_org,
        other_ws,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="other-token-admin",
    )
    wrong_token_resp = _create_hub_token_client(other_admin_user, other_publisher).post(
        EVIDENCE_URL, payload, format="json"
    )
    assert wrong_token_resp.status_code == 403

    # 8. Org Admin (real JWT) -> 201 Created
    admin_resp = _jwt_client(org_admin_user, organization, workspace).post(
        EVIDENCE_URL, payload, format="json"
    )
    assert admin_resp.status_code == 201, admin_resp.content

    # 9. Hub Token for matching publisher with org Admin user -> 201 Created
    token_resp = _create_hub_token_client(org_admin_user, publisher).post(
        EVIDENCE_URL, payload, format="json"
    )
    assert token_resp.status_code == 201, token_resp.content
    created_card_id = token_resp.json()["eval_card"]["id"]

    # 10. Hub Maintainer can withdraw any published card
    maintainer_org, maintainer_ws = _create_org_and_workspace("maint-org")
    settings.OMEGA_HUB_MAINTAINER_ORG_ID = str(maintainer_org.id)
    maint_user = _make_workspace_user(
        maintainer_org,
        maintainer_ws,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="hub-maint",
    )
    maint_user.user_permissions.add(maintainer_permission())
    maint_resp = _jwt_client(maint_user, maintainer_org, maintainer_ws).post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.WITHDRAW_EVAL_CARD.value,
            "card_id": created_card_id,
        },
        format="json",
    )
    assert maint_resp.status_code == 200, maint_resp.content


def test_hub_token_errors_return_structured_401_and_403_never_500():
    organization, workspace = _create_org_and_workspace("hub-token-errs")
    publisher = _create_publisher(organization, handle="tok-pub")
    hub_version = _create_hub_version(publisher, name="tok-env")
    evaluation = _create_evaluation(organization, workspace, test_tasks=1, total=1)
    _create_trial(evaluation, task="t1", reward=1.0)
    org_admin = _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="tok-admin",
    )
    payload = {
        "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
        "version_id": str(hub_version.id),
        "evaluation_id": str(evaluation.id),
        "model_label": "tok-model",
    }
    header_name = f"HTTP_{TOKEN_HEADER.upper().replace('-', '_')}"

    # Malformed token -> 401
    malformed_client = APIClient()
    malformed_client.credentials(**{header_name: "not-a-hub-token"})
    malformed_resp = malformed_client.post(EVIDENCE_URL, payload, format="json")
    assert malformed_resp.status_code == 401
    assert malformed_resp.json()["error"]["code"] == "OMEGA_HUB_UNAUTHENTICATED"

    # Expired token -> 401
    expired_raw = new_token()
    HubToken.objects.create(
        user=org_admin,
        publisher=publisher,
        name="expired-tok",
        token_hash=hash_token(expired_raw),
        prefix=expired_raw[:8],
        expires_at=timezone.now() - timedelta(minutes=5),
    )
    expired_client = APIClient()
    expired_client.credentials(**{header_name: expired_raw})
    expired_resp = expired_client.post(EVIDENCE_URL, payload, format="json")
    assert expired_resp.status_code == 401
    assert expired_resp.json()["error"]["code"] == "OMEGA_HUB_UNAUTHENTICATED"

    # Revoked token -> 401
    revoked_raw = new_token()
    HubToken.objects.create(
        user=org_admin,
        publisher=publisher,
        name="revoked-tok",
        token_hash=hash_token(revoked_raw),
        prefix=revoked_raw[:8],
        expires_at=timezone.now() + timedelta(hours=1),
        revoked_at=timezone.now(),
    )
    revoked_client = APIClient()
    revoked_client.credentials(**{header_name: revoked_raw})
    revoked_resp = revoked_client.post(EVIDENCE_URL, payload, format="json")
    assert revoked_resp.status_code == 401
    assert revoked_resp.json()["error"]["code"] == "OMEGA_HUB_UNAUTHENTICATED"

    # Suspended publisher token -> 403
    active_raw = new_token()
    HubToken.objects.create(
        user=org_admin,
        publisher=publisher,
        name="suspended-pub-tok",
        token_hash=hash_token(active_raw),
        prefix=active_raw[:8],
        expires_at=timezone.now() + timedelta(hours=1),
    )
    publisher.suspended_at = timezone.now()
    publisher.save(update_fields=["suspended_at"])
    suspended_client = APIClient()
    suspended_client.credentials(**{header_name: active_raw})
    suspended_resp = suspended_client.post(EVIDENCE_URL, payload, format="json")
    assert suspended_resp.status_code == 403
    assert suspended_resp.json()["error"]["code"] == "OMEGA_HUB_PUBLISHER_SUSPENDED"


def test_publish_refuses_inactive_publishers_removed_quarantined_yanked_and_cross_org_private_entries(
    settings,
):
    org_a, ws_a = _create_org_and_workspace("pub-state-a")
    org_b, ws_b = _create_org_and_workspace("pub-state-b")
    dual_admin = _make_workspace_user(
        org_a,
        ws_a,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="dual-org-admin",
    )
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership

    org_b_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=dual_admin,
        organization=org_b,
        defaults={
            "role": OrganizationRoles.ADMIN,
            "level": Level.ADMIN,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=dual_admin,
        workspace=ws_b,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "organization_membership": org_b_membership,
            "is_active": True,
        },
    )
    client_a = _jwt_client(dual_admin, org_a, ws_a)

    eval_a = _create_evaluation(org_a, ws_a, test_tasks=1, total=1)
    _create_trial(eval_a, task="t1", reward=1.0)
    session_a = _create_session(org_a, ws_a, task="train-001")

    # 1. Suspended publisher via JWT -> 403 PUBLISHER_INACTIVE
    suspended_pub = _create_publisher(org_a, handle="susp-pub")
    suspended_ver = _create_hub_version(suspended_pub, name="susp-env")
    # Publish a card before suspension so we also verify withdrawal remains allowed!
    pre_resp = client_a.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(suspended_ver.id),
            "evaluation_id": str(eval_a.id),
            "model_label": "before-suspend",
        },
        format="json",
    )
    assert pre_resp.status_code == 201
    pre_card_id = pre_resp.json()["eval_card"]["id"]

    suspended_pub.suspended_at = timezone.now()
    suspended_pub.save(update_fields=["suspended_at"])
    for action_payload in (
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(suspended_ver.id),
            "evaluation_id": str(eval_a.id),
            "model_label": "after-suspend",
        },
        {
            "action": EvidenceAction.PREVIEW_REPLAY.value,
            "version_id": str(suspended_ver.id),
            "session_id": str(session_a.id),
        },
    ):
        resp = client_a.post(EVIDENCE_URL, action_payload, format="json")
        assert resp.status_code == 403
        assert (
            resp.json()["error"]["code"] == EvidenceErrorCode.PUBLISHER_INACTIVE.value
        )

    # Withdrawal MUST still succeed on a suspended publisher / yanked version
    withdraw_resp = client_a.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.WITHDRAW_EVAL_CARD.value,
            "card_id": pre_card_id,
        },
        format="json",
    )
    assert withdraw_resp.status_code == 200

    # 2. Erased publisher via JWT (even by a maintainer) -> 403 PUBLISHER_INACTIVE
    settings.OMEGA_HUB_MAINTAINER_ORG_ID = str(org_a.id)
    dual_admin.user_permissions.add(maintainer_permission())
    erased_pub = Publisher.objects.create(
        handle="erased-pub-check",
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=None,
        display_name="Erased Pub",
        erased_at=timezone.now(),
    )
    erased_ver = _create_hub_version(erased_pub, name="erased-env")
    erased_resp = client_a.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(erased_ver.id),
            "evaluation_id": str(eval_a.id),
            "model_label": "erased-model",
        },
        format="json",
    )
    assert erased_resp.status_code == 403
    assert (
        erased_resp.json()["error"]["code"]
        == EvidenceErrorCode.PUBLISHER_INACTIVE.value
    )

    # 3. Removed & Quarantined entries -> 403 ENTRY_NOT_PUBLISHABLE
    active_pub = _create_publisher(org_a, handle="active-state-pub")
    for blocked_status in (EnvHubEntryStatus.REMOVED, EnvHubEntryStatus.QUARANTINED):
        ver = _create_hub_version(active_pub, name=f"env-{blocked_status.value}")
        ver.entry.status = blocked_status
        ver.entry.save(update_fields=["status"])
        resp = client_a.post(
            EVIDENCE_URL,
            {
                "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
                "version_id": str(ver.id),
                "evaluation_id": str(eval_a.id),
                "model_label": "blocked-status",
            },
            format="json",
        )
        assert resp.status_code == 403
        assert (
            resp.json()["error"]["code"]
            == EvidenceErrorCode.ENTRY_NOT_PUBLISHABLE.value
        )

    # 4. Yanked version -> 400 VERSION_YANKED
    yanked_ver = _create_hub_version(active_pub, name="yanked-env")
    yanked_ver.yanked_at = timezone.now()
    yanked_ver.save(update_fields=["yanked_at"])
    yanked_resp = client_a.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(yanked_ver.id),
            "evaluation_id": str(eval_a.id),
            "model_label": "yanked-model",
        },
        format="json",
    )
    assert yanked_resp.status_code == 400
    assert yanked_resp.json()["error"]["code"] == EvidenceErrorCode.VERSION_YANKED.value

    # 5. Cross-org PRIVATE entry: dual-org admin of Org A & Org B cannot attach Org B eval/session to Org A private entry!
    private_entry = EnvHubEntry.objects.create(
        publisher=active_pub,
        name="private-org-a-env",
        visibility=EnvHubVisibility.PRIVATE,
        owner_org=org_a,
        title="Private Org A Env",
        status=EnvHubEntryStatus.LISTED,
    )
    private_ver = EnvHubVersion.objects.create(
        entry=private_entry,
        version="1.0.0",
        semver_key=semver_key("1.0.0"),
        packaging_kind=EnvHubPackaging.RELEASE_PAIR,
        runtime_kind="postgres_world",
        license_spdx="Apache-2.0",
        commercial_safe=True,
        byo_only=False,
        domain="retail",
        modalities=["text"],
        environment_digest=ENV_DIGEST,
        suite_digest=SUITE_DIGEST,
        answer_exposure=EnvHubAnswerExposure.WITHHELD,
        published_at=timezone.now(),
    )
    eval_b = _create_evaluation(org_b, ws_b, test_tasks=1, total=1)
    _create_trial(eval_b, task="t1", reward=1.0)
    session_b = _create_session(org_b, ws_b, task="train-001")

    for cross_payload in (
        {
            "action": EvidenceAction.PUBLISH_EVAL_CARD.value,
            "version_id": str(private_ver.id),
            "evaluation_id": str(eval_b.id),
            "model_label": "cross-org-card",
        },
        {
            "action": EvidenceAction.PREVIEW_REPLAY.value,
            "version_id": str(private_ver.id),
            "session_id": str(session_b.id),
        },
    ):
        cross_resp = client_a.post(EVIDENCE_URL, cross_payload, format="json")
        assert cross_resp.status_code == 403
        assert cross_resp.json()["error"]["code"] == EvidenceErrorCode.FORBIDDEN.value


def test_replay_media_fails_closed_on_unsplit_verify_of_deleted_job_and_unbound_scenario(
    storage,
):
    organization, workspace = _create_org_and_workspace("replay-media-failclosed")
    publisher = _create_publisher(organization)
    hub_version = _create_hub_version(publisher)
    admin_client = _admin_client(organization, workspace)
    session = _create_session(organization, workspace, task="train-001")

    # 1. split=None job -> refused 400 MEDIA_NOT_ALLOWED
    unsplit_job = _create_hosted_job(organization, workspace, split=None)
    unsplit_artifact = _create_video_artifact(unsplit_job, scenario_key="train-001")
    unsplit_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PREVIEW_REPLAY.value,
            "version_id": str(hub_version.id),
            "session_id": str(session.id),
            "media_artifact_id": str(unsplit_artifact.id),
        },
        format="json",
    )
    assert unsplit_resp.status_code == 400
    assert (
        unsplit_resp.json()["error"]["code"]
        == EvidenceErrorCode.MEDIA_NOT_ALLOWED.value
    )

    # 2. verify_of job (even if split=TRAIN!) -> refused 400 MEDIA_NOT_ALLOWED
    parent_job = _create_hosted_job(organization, workspace, split=TaskSplit.TRAIN)
    verify_job = _create_hosted_job(organization, workspace, split=TaskSplit.TRAIN)
    verify_job.verify_of = parent_job
    verify_job.save(update_fields=["verify_of"])
    verify_artifact = _create_video_artifact(verify_job, scenario_key="train-001")
    verify_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PREVIEW_REPLAY.value,
            "version_id": str(hub_version.id),
            "session_id": str(session.id),
            "media_artifact_id": str(verify_artifact.id),
        },
        format="json",
    )
    assert verify_resp.status_code == 400
    assert (
        verify_resp.json()["error"]["code"] == EvidenceErrorCode.MEDIA_NOT_ALLOWED.value
    )

    # 3. scenario_key=None (task-unbound artifact) -> refused 400 MEDIA_NOT_ALLOWED
    train_job = _create_hosted_job(organization, workspace, split=TaskSplit.TRAIN)
    unbound_artifact = _create_video_artifact(train_job, scenario_key=None)
    unbound_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PREVIEW_REPLAY.value,
            "version_id": str(hub_version.id),
            "session_id": str(session.id),
            "media_artifact_id": str(unbound_artifact.id),
        },
        format="json",
    )
    assert unbound_resp.status_code == 400
    assert (
        unbound_resp.json()["error"]["code"]
        == EvidenceErrorCode.MEDIA_NOT_ALLOWED.value
    )

    # 4. soft-deleted job -> refused 404 MEDIA_NOT_FOUND
    deleted_job = _create_hosted_job(organization, workspace, split=TaskSplit.TRAIN)
    deleted_artifact = _create_video_artifact(deleted_job, scenario_key="train-001")
    deleted_job.deleted = True
    deleted_job.save(update_fields=["deleted"])
    deleted_resp = admin_client.post(
        EVIDENCE_URL,
        {
            "action": EvidenceAction.PREVIEW_REPLAY.value,
            "version_id": str(hub_version.id),
            "session_id": str(session.id),
            "media_artifact_id": str(deleted_artifact.id),
        },
        format="json",
    )
    assert deleted_resp.status_code == 404
    assert (
        deleted_resp.json()["error"]["code"] == EvidenceErrorCode.MEDIA_NOT_FOUND.value
    )
