"""Eager unserved filtering and pre-session tools persistence for built RL environments."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.test import RequestFactory
from structlog.testing import capture_logs

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HarnessLockedVersion,
    HarnessLockedVersionMember,
    HostedHarnessAttempt,
    HostedHarnessJob,
)
from simulate.models.harness_versioning import TaskSplit
from simulate.services import rl_built, rl_sessions
from simulate.services.harness_versioning import archives, assembly
from simulate.services.harness_versioning.locked_versions import lock_version
from simulate.tests.test_rl_front_door import BASE, authored
from simulate.tests.test_rl_front_door import provider as _provider_fixture

pytestmark = pytest.mark.django_db

provider = _provider_fixture

_TOOLS_PAYLOAD = {
    "tools": [
        {
            "name": "lookup_order",
            "description": "Look up an order.",
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        }
    ],
    "speech_tool": "say",
}


def _sealed_payload(
    unserved: dict[str, str], tools: dict | None = None
) -> dict[str, bytes]:
    digest = "sha256:" + "a" * 64
    return {
        assembly.SEALED_MANIFEST: json.dumps({"digest": digest}).encode(),
        assembly.CERTIFICATE: json.dumps(
            {"checks": [], "compiler": {"bundle_digest": digest}}
        ).encode(),
        "rl-serve.json": json.dumps(
            {
                "unserved": unserved,
                "published_tools": tools or _TOOLS_PAYLOAD,
            }
        ).encode(),
    }


def _attach_agent_runtime(
    job: HostedHarnessJob, *, commit: str = "abc123"
) -> HarnessAgentVersionRuntime:
    definition = AgentDefinition.objects.create(
        agent_name=f"agent-{commit}",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+12345678901",
        inbound=True,
        description="test",
        provider="vapi",
        organization_id=job.organization_id,
        workspace_id=job.workspace_id,
        languages=["en"],
    )
    av = AgentVersion.no_workspace_objects.create(
        agent_definition=definition,
        organization_id=job.organization_id,
        workspace_id=job.workspace_id,
        description=f"version {commit}",
        commit_message=commit,
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    job.agent_version = av
    job.save(update_fields=["agent_version", "updated_at"])
    runtime_hash = "sha256:" + hashlib.sha256(commit.encode()).hexdigest()
    return HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=av,
        agent_definition=definition,
        organization_id=job.organization_id,
        workspace_id=job.workspace_id,
        hash=runtime_hash,
        source_kind=HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
        trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
    )


def test_sealed_rl_data_rejects_oversized_and_invalid_shapes():
    assert assembly._sealed_rl_data({}) is None

    oversized = {"rl-serve.json": b"x" * (assembly._MAX_RL_SERVE_BYTES + 1)}
    with capture_logs() as logs:
        assert assembly._sealed_rl_data(oversized) is None
    assert any(entry.get("event") == "rl_serve_rejected" for entry in logs)

    bad_shape = {
        "rl-serve.json": json.dumps(
            {"unserved": {"t1": 123}, "published_tools": _TOOLS_PAYLOAD}
        ).encode()
    }
    with capture_logs() as logs:
        assert assembly._sealed_rl_data(bad_shape) is None
    assert any(entry.get("event") == "rl_serve_rejected" for entry in logs)

    bad_tools = {
        "rl-serve.json": json.dumps(
            {
                "unserved": {},
                "published_tools": {"tools": "not-a-list", "speech_tool": "say"},
            }
        ).encode()
    }
    with capture_logs() as logs:
        assert assembly._sealed_rl_data(bad_tools) is None
    assert any(entry.get("event") == "rl_serve_rejected" for entry in logs)


def test_lock_persists_unserved_from_certify_report(lock, monkeypatch):
    built = authored(lock, "certify-built")
    runtime = _attach_agent_runtime(built.environment, commit="c1")
    built.environment.default_environment_version = built.environment_version
    built.environment.default_suite_version = built.suite_version
    built.environment.save(
        update_fields=[
            "default_environment_version",
            "default_suite_version",
            "updated_at",
        ]
    )
    # Mark existing lock unlocked so lock_version() creates a fresh lock.
    from django.utils import timezone

    built.unlocked_at = timezone.now()
    built.save(update_fields=["unlocked_at"])

    # Pick one train scenario key from the existing lock roster.
    train_key = str(
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=built, split=TaskSplit.TRAIN
        )
        .select_related("scenario")
        .first()
        .scenario.key
    )
    # Create a PENDING bundle row and fill it via fill_bundle (certify-only path).
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    bundle = HarnessAssembledBundle._base_manager.create(
        job=built.environment,
        organization_id=built.environment.organization_id,
        agent_version=runtime.agent_version,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        assembly_key=key,
        state=HarnessAssembledBundle.State.PENDING,
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=built.environment,
        organization_id=built.environment.organization_id,
        workspace_id=built.environment.workspace_id,
        attempt_number=1,
    )
    sealed = _sealed_payload(
        {train_key: "judged_only", "nonexistent_key": "judged_only"}
    )
    monkeypatch.setattr(assembly, "_filled_files", lambda _sbx: sealed)
    monkeypatch.setattr(assembly, "certify_warnings", lambda _sbx: [])
    monkeypatch.setattr(archives, "pack_archive", lambda _files: b"packed")
    monkeypatch.setattr(archives, "put_archive", lambda _k, _b: None)

    assembly.fill_bundle(bundle, attempt, SimpleNamespace())
    bundle.refresh_from_db()
    assert bundle.rl_certify_data == {
        "unserved": {train_key: "judged_only", "nonexistent_key": "judged_only"},
        "published_tools": _TOOLS_PAYLOAD,
    }

    # Locking must not read any archives or boot any sandboxes.
    monkeypatch.setattr(
        archives,
        "get_archive",
        lambda *_a, **_kw: pytest.fail("get_archive must not be called"),
    )
    monkeypatch.setattr(
        archives,
        "stream_members",
        lambda *_a, **_kw: pytest.fail("stream_members must not be called"),
    )
    cache.clear()

    lock_version(
        built.environment,
        environment_version_id=built.environment_version_id,
        suite_version_id=built.suite_version_id,
    )
    new_lock = HarnessLockedVersion.no_workspace_objects.filter(
        environment=built.environment, unlocked_at__isnull=True
    ).latest("locked_at")
    assert new_lock.rl_unserved == {
        "bundle": key,
        "unserved": {train_key: "judged_only"},
    }
    assert new_lock.rl_published_tools == {"bundle": key, **_TOOLS_PAYLOAD}


def test_persist_certify_data_ignores_mismatched_bundle(lock):
    built = authored(lock, "mismatch-built")
    runtime = _attach_agent_runtime(built.environment, commit="m1")
    other_runtime = _attach_agent_runtime(built.environment, commit="m2")
    # Put job back on runtime m1 so _bundle_key(built) is for m1.
    built.environment.agent_version = runtime.agent_version
    built.environment.save(update_fields=["agent_version", "updated_at"])

    other_key = assembly.bundle_key(
        other_runtime, built.environment_version, built.suite_version
    )
    HarnessAssembledBundle._base_manager.create(
        job=built.environment,
        organization_id=built.environment.organization_id,
        agent_version=other_runtime.agent_version,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        assembly_key=other_key,
        state=HarnessAssembledBundle.State.READY,
        rl_certify_data={
            "unserved": {"k1": "judged_only"},
            "published_tools": _TOOLS_PAYLOAD,
        },
    )
    rl_built.persist_certify_data(built)
    built.refresh_from_db()
    assert built.rl_unserved is None
    assert built.rl_published_tools is None


def test_unserved_recomputed_after_agent_move(lock, monkeypatch):
    built = authored(lock, "move-built")
    runtime_a = _attach_agent_runtime(built.environment, commit="agent-a")
    key_a = assembly.bundle_key(
        runtime_a, built.environment_version, built.suite_version
    )
    members = list(
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=built, split=TaskSplit.TRAIN
        ).select_related("scenario")
    )
    k1 = str(members[0].scenario.key)
    k2 = str(members[1].scenario.key)

    built.rl_unserved = {"bundle": key_a, "unserved": {k1: "judged_only"}}
    built.save(update_fields=["rl_unserved"])

    # Move environment to agent B, whose bundle B has its own rl_certify_data.
    runtime_b = _attach_agent_runtime(built.environment, commit="agent-b")
    key_b = assembly.bundle_key(
        runtime_b, built.environment_version, built.suite_version
    )
    HarnessAssembledBundle._base_manager.create(
        job=built.environment,
        organization_id=built.environment.organization_id,
        agent_version=runtime_b.agent_version,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        assembly_key=key_b,
        state=HarnessAssembledBundle.State.READY,
        rl_certify_data={
            "unserved": {k2: "missing_tool", "not_in_lock": "judged_only"},
            "published_tools": _TOOLS_PAYLOAD,
        },
    )
    monkeypatch.setattr(
        archives,
        "get_archive",
        lambda *_a, **_kw: pytest.fail("no archive reads on agent move"),
    )
    cache.clear()

    result = rl_built.unserved(built)
    assert result == {k2: "missing_tool"}
    built.refresh_from_db()
    assert built.rl_unserved == {"bundle": key_b, "unserved": {k2: "missing_tool"}}


def test_seed_from_build_sets_rl_certify_data(lock, monkeypatch):
    built = authored(lock, "seed-built")
    runtime = _attach_agent_runtime(built.environment, commit="seed-1")
    sealed = _sealed_payload({"t1": "judged_only"})
    bundle = assembly.seed_from_build(
        built.environment,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        sealed=sealed,
        object_key="harness-sealed/build.tar.gz",
        sha256="a" * 64,
        size=100,
    )
    assert bundle is not None
    assert bundle.agent_version_id == runtime.agent_version_id
    assert bundle.rl_certify_data == {
        "unserved": {"t1": "judged_only"},
        "published_tools": _TOOLS_PAYLOAD,
    }


def test_lock_after_build_persists_unserved_with_zero_boots(lock, monkeypatch):
    from django.utils import timezone

    built = authored(lock, "lock-after-build")
    runtime = _attach_agent_runtime(built.environment, commit="lab-1")
    built.environment.default_environment_version = built.environment_version
    built.environment.default_suite_version = built.suite_version
    built.environment.save(
        update_fields=[
            "default_environment_version",
            "default_suite_version",
            "updated_at",
        ]
    )
    built.unlocked_at = timezone.now()
    built.save(update_fields=["unlocked_at"])

    train_key = str(
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=built, split=TaskSplit.TRAIN
        )
        .select_related("scenario")
        .first()
        .scenario.key
    )
    sealed = _sealed_payload({train_key: "judged_only"})
    bundle = assembly.seed_from_build(
        built.environment,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        sealed=sealed,
        object_key="harness-sealed/build-lock.tar.gz",
        sha256="b" * 64,
        size=123,
    )
    assert bundle is not None
    monkeypatch.setattr(
        archives,
        "get_archive",
        lambda *_a, **_kw: pytest.fail("get_archive must not be called"),
    )
    monkeypatch.setattr(
        archives,
        "stream_members",
        lambda *_a, **_kw: pytest.fail("stream_members must not be called"),
    )

    lock_version(
        built.environment,
        environment_version_id=built.environment_version_id,
        suite_version_id=built.suite_version_id,
    )
    new_lock = HarnessLockedVersion.no_workspace_objects.filter(
        environment=built.environment, unlocked_at__isnull=True
    ).latest("locked_at")
    key = assembly.bundle_key(
        runtime, new_lock.environment_version, new_lock.suite_version
    )
    assert new_lock.rl_unserved == {
        "bundle": key,
        "unserved": {train_key: "judged_only"},
    }
    assert new_lock.rl_published_tools == {"bundle": key, **_TOOLS_PAYLOAD}


def test_zero_servable_built_lock_excluded_from_list_and_access(
    trainer, lock, monkeypatch
):
    built = authored(lock, "zero-servable")
    runtime = _attach_agent_runtime(built.environment, commit="zs-1")
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    train_keys = [
        str(m.scenario.key)
        for m in HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=built, split=TaskSplit.TRAIN
        ).select_related("scenario")
    ]
    assert len(train_keys) > 0
    built.rl_unserved = {
        "bundle": key,
        "unserved": dict.fromkeys(train_keys, "judged_only"),
    }
    built.save(update_fields=["rl_unserved"])

    monkeypatch.setattr(rl_built, "refusal", lambda _lock: None)
    monkeypatch.setattr(
        archives,
        "stream_members",
        lambda *_a, **_kw: pytest.fail("stream_members must not be called"),
    )
    monkeypatch.setattr(
        archives,
        "get_archive",
        lambda *_a, **_kw: pytest.fail("get_archive must not be called"),
    )

    listed = trainer.get(f"{BASE}/list_environments")
    assert listed.status_code == 200
    assert "zero-servable" not in listed.json()

    req = RequestFactory().get(f"/simulate/api/rl-access/{built.environment_id}/")
    req.user = trainer._user
    req.organization = built.environment.organization
    req.workspace = built.environment.workspace
    access = rl_sessions.rl_access(req, built.environment_id)
    assert access is not None
    assert access["lock"]["servable_train_tasks"] == 0
    assert access["lock"]["unserved_count"] == len(train_keys)
    assert access["lock"]["served_to_trainers"] is False
    assert access["lock"]["env_name"] is None

    # Partially servable lock omits unserved keys from POST /tasks immediately.
    omitted = train_keys[0]
    built.rl_unserved = {"bundle": key, "unserved": {omitted: "judged_only"}}
    built.save(update_fields=["rl_unserved"])
    tasks_resp = trainer.post(
        f"{BASE}/zero-servable/tasks",
        {"split": "train"},
        format="json",
    )
    assert tasks_resp.status_code == 200
    returned = tasks_resp.json()["tasks"]
    assert omitted not in returned
    assert len(returned) == len(train_keys) - 1


def test_zero_train_lock_still_evaluable(trainer, lock, monkeypatch, settings):
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    built = authored(lock, "zero-train-eval")
    runtime = _attach_agent_runtime(built.environment, commit="zte-1")
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    train_keys = [
        str(m.scenario.key)
        for m in HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=built, split=TaskSplit.TRAIN
        ).select_related("scenario")
    ]
    test_keys = [
        str(m.scenario.key)
        for m in HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=built, split=TaskSplit.TEST
        ).select_related("scenario")
    ]
    assert len(train_keys) > 0 and len(test_keys) > 0

    built.rl_unserved = {
        "bundle": key,
        "unserved": dict.fromkeys(train_keys, "judged_only"),
    }
    built.save(update_fields=["rl_unserved"])
    monkeypatch.setattr(rl_built, "refusal", lambda _lock: None)

    listed = trainer.get(f"{BASE}/list_environments")
    assert listed.status_code == 200
    assert "zero-train-eval" not in listed.json()

    # #7209 POST /evaluations still resolves and accepts the lock on the test split.
    from simulate.services import rl_evaluations

    monkeypatch.setattr(rl_evaluations, "_start_run", lambda _eid: None)
    resp = trainer.post(
        f"{BASE}/evaluations",
        {
            "env_name": "zero-train-eval",
            "mode": "policy_only",
            "checkpoint": {
                "base_url": "https://checkpoint.example.com/v1",
                "api_key": "sk-test-1234",
                "model": "my-policy",
            },
        },
        format="json",
    )
    assert resp.status_code in (200, 201), resp.json()


def test_legacy_lock_without_certify_data_lists_and_uses_redis(
    trainer, lock, monkeypatch
):
    built = authored(lock, "legacy-built")
    runtime = _attach_agent_runtime(built.environment, commit="leg-1")
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    train_key = str(
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=built, split=TaskSplit.TRAIN
        )
        .select_related("scenario")
        .first()
        .scenario.key
    )
    assert built.rl_unserved is None
    assert built.rl_published_tools is None

    cache.clear()
    cache.set(
        f"{rl_built._UNSERVED_CACHE}{built.id}:{key}", {train_key: "judged_only"}, 300
    )
    monkeypatch.setattr(rl_built, "refusal", lambda _lock: None)
    monkeypatch.setattr(
        archives,
        "get_archive",
        lambda *_a, **_kw: pytest.fail("get_archive must not be called"),
    )
    monkeypatch.setattr(
        archives,
        "stream_members",
        lambda *_a, **_kw: pytest.fail("stream_members must not be called"),
    )

    assert rl_built.unserved(built) == {train_key: "judged_only"}

    listed = trainer.get(f"{BASE}/list_environments")
    assert listed.status_code == 200
    assert "legacy-built" in listed.json()

    tasks_resp = trainer.post(
        f"{BASE}/legacy-built/tasks",
        {"split": "train"},
        format="json",
    )
    assert tasks_resp.status_code == 200
    assert train_key not in tasks_resp.json()["tasks"]

    tools_resp = trainer.get(f"{BASE}/legacy-built/tools")
    assert tools_resp.status_code == 409
    assert tools_resp.json()["code"] == "tools_not_cached"
