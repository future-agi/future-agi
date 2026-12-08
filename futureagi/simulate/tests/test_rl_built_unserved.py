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


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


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
        source={"commit": commit},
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


def test_lock_persists_unserved_from_certify_report(
    lock, monkeypatch, django_capture_on_commit_callbacks
):
    from datetime import timedelta

    from django.utils import timezone

    built = authored(lock, "certify-built")
    runtime = _attach_agent_runtime(built.environment, commit="c1")
    # Mark existing lock unlocked so lock_version() creates a fresh lock.
    built.unlocked_at = timezone.now()
    built.save(update_fields=["unlocked_at"])

    # Pick one train scenario key from the existing lock roster.
    train_key = sorted(
        k
        for k, split in rl_sessions.Playable.of(built).roster.items()
        if split == TaskSplit.TRAIN
    )[0]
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
        attempt_number=99,
        expires_at=timezone.now() + timedelta(hours=1),
    )
    sealed = _sealed_payload(
        {train_key: "judged_only", "nonexistent_key": "judged_only"}
    )
    monkeypatch.setattr(archives, "read_archive", lambda _b: sealed)
    monkeypatch.setattr(assembly, "_filled_files", lambda _files, _paths: sealed)
    monkeypatch.setattr(assembly, "certify_warnings", lambda _sbx: [])
    monkeypatch.setattr(archives, "pack_archive", lambda _files: b"packed")
    monkeypatch.setattr(archives, "put_archive", lambda _k, _b: None)

    fake_sandbox = SimpleNamespace(
        process=SimpleNamespace(exec=lambda *_a, **_kw: SimpleNamespace(exit_code=0)),
        fs=SimpleNamespace(
            upload_file=lambda *_a, **_kw: None,
            download_file=lambda *_a, **_kw: b"tar",
        ),
    )
    built.environment.assembled_bundle = bundle
    built.environment.save(update_fields=["assembled_bundle", "updated_at"])
    assembly.fill_bundle(
        built.environment,
        attempt,
        fake_sandbox,
        manifest={"digest": "sha256:" + "a" * 64, "files": []},
    )
    bundle.refresh_from_db()
    assert bundle.rl_certify_data == {
        "unserved": {train_key: "judged_only", "nonexistent_key": "judged_only"},
        "published_tools": _TOOLS_PAYLOAD,
    }

    # Locking must not read any archives or boot any sandboxes.
    from simulate.services import hosted_sandbox

    monkeypatch.setattr(
        hosted_sandbox,
        "get_sandbox_provider",
        lambda *_a, **_kw: pytest.fail("sandbox provider must not be called"),
    )
    cache.clear()

    with django_capture_on_commit_callbacks(execute=True):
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
    built.rl_unserved = None
    built.rl_published_tools = None
    built.save(update_fields=["rl_unserved", "rl_published_tools"])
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
    train_keys = sorted(
        k
        for k, split in rl_sessions.Playable.of(built).roster.items()
        if split == TaskSplit.TRAIN
    )
    k1, k2 = train_keys[0], train_keys[1]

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


def test_lock_after_build_persists_unserved_with_zero_boots(
    lock, monkeypatch, django_capture_on_commit_callbacks
):
    from django.utils import timezone

    built = authored(lock, "lock-after-build")
    runtime = _attach_agent_runtime(built.environment, commit="lab-1")
    built.unlocked_at = timezone.now()
    built.save(update_fields=["unlocked_at"])

    train_key = sorted(
        k
        for k, split in rl_sessions.Playable.of(built).roster.items()
        if split == TaskSplit.TRAIN
    )[0]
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
    from simulate.services import hosted_sandbox

    monkeypatch.setattr(
        hosted_sandbox,
        "get_sandbox_provider",
        lambda *_a, **_kw: pytest.fail("sandbox provider must not be called"),
    )

    with django_capture_on_commit_callbacks(execute=True):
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
    trainer, user, lock, monkeypatch
):
    built = authored(lock, "zero-servable")
    runtime = _attach_agent_runtime(built.environment, commit="zs-1")
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    train_keys = sorted(
        k
        for k, split in rl_sessions.Playable.of(built).roster.items()
        if split == TaskSplit.TRAIN
    )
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
    req.user = user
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
    roster = rl_sessions.Playable.of(built).roster
    train_keys = sorted(k for k, split in roster.items() if split == TaskSplit.TRAIN)
    test_keys = sorted(k for k, split in roster.items() if split == TaskSplit.TEST)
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

    from simulate.services import rl_test_trials

    monkeypatch.setattr(rl_test_trials, "_dispatch", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "requests.post",
        lambda *_a, **_kw: SimpleNamespace(
            status_code=200, headers={}, close=lambda: None
        ),
    )
    resp = trainer.post(
        f"{BASE}/evaluations",
        {
            "env_name": "zero-train-eval",
            "mode": "policy_only",
            "checkpoint_id": "ckpt-1",
            "policy": {
                "base_url": "https://checkpoint.example.com/v1",
                "api_key": "sk-test-1234",
                "model": "my-policy",
            },
        },
        format="json",
    )
    assert resp.status_code in (200, 201, 202), resp.content


def test_legacy_lock_without_certify_data_lists_and_uses_redis(
    trainer, lock, monkeypatch
):
    built = authored(lock, "legacy-built")
    runtime = _attach_agent_runtime(built.environment, commit="leg-1")
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    train_key = sorted(
        k
        for k, split in rl_sessions.Playable.of(built).roster.items()
        if split == TaskSplit.TRAIN
    )[0]
    built.rl_unserved = None
    built.rl_published_tools = None
    built.save(update_fields=["rl_unserved", "rl_published_tools"])

    cache.clear()
    cache.set(
        f"{rl_built._UNSERVED_CACHE}{built.id}:{key}", {train_key: "judged_only"}, 300
    )
    monkeypatch.setattr(rl_built, "refusal", lambda _lock: None)
    from simulate.services import hosted_sandbox

    monkeypatch.setattr(
        hosted_sandbox,
        "get_sandbox_provider",
        lambda *_a, **_kw: pytest.fail("sandbox provider must not be called"),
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
    assert tools_resp.json()["error"] == "tools_not_cached"


def test_pin_check_accepts_uppercase_lock_id_and_refuses_invalid_or_mismatched(lock):
    import uuid

    from simulate.services.hosted_harness import HostedHarnessError

    built = authored(lock, "pin-built")
    playable = rl_sessions.Playable.of(built)
    record = playable.release_record
    env_digest = record["environment"]["digest"]
    suite_digest = record["suite"]["digest"]

    req = RequestFactory().get(
        "/tools",
        HTTP_X_LOCK_ID=str(built.id).upper(),
        HTTP_X_RELEASE_DIGEST=f"{env_digest}:{suite_digest}",
    )
    lock_id, release_digest = rl_sessions.pin_from_request(req)
    assert lock_id == str(built.id).lower()
    rl_sessions.verify_playable_pin(
        playable, lock_id=lock_id, release_digest=release_digest
    )
    for digest_form in (env_digest, suite_digest, f"{env_digest}:{suite_digest}"):
        rl_sessions.verify_playable_pin(
            playable, lock_id=str(built.id).upper(), release_digest=digest_form
        )

    bad_req = RequestFactory().get("/tools", HTTP_X_LOCK_ID="not-a-uuid")
    with pytest.raises(HostedHarnessError) as exc_info:
        rl_sessions.pin_from_request(bad_req)
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "lock_mismatch"

    with pytest.raises(HostedHarnessError) as exc_info:
        rl_sessions.verify_playable_pin(playable, lock_id=str(uuid.uuid4()))
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "lock_mismatch"

    with pytest.raises(HostedHarnessError) as exc_info:
        rl_sessions.verify_playable_pin(playable, release_digest="sha256:" + "0" * 64)
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "lock_mismatch"


def test_session_call_and_ready_tools_enforce_pin_headers(
    trainer, lock, provider, monkeypatch
):
    import uuid

    from simulate.models import RlSession

    built = authored(lock, "pin-session")
    runtime = _attach_agent_runtime(built.environment, commit="pin-1")
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    built.rl_unserved = {"bundle": key, "unserved": {}}
    built.rl_published_tools = {"bundle": key, **_TOOLS_PAYLOAD}
    built.save(update_fields=["rl_unserved", "rl_published_tools"])
    monkeypatch.setattr(rl_built, "refusal", lambda _lock: None)

    from simulate.tests.test_rl_front_door import STREAM, FakeSandbox, _content, _events

    opened = trainer.post(
        f"{BASE}/create_session",
        {},
        format="json",
        HTTP_X_DEPLOYMENT="pin-session",
        HTTP_X_LOCK_ID=str(built.id).upper(),
        **STREAM,
    )
    assert opened.status_code == 200, _content(opened)
    sid = dict(_events(_content(opened)))["task_id"]

    # Pre-READY GET /tools uses Platform listing and enforces pin headers.
    pre_ok = trainer.get(
        f"{BASE}/pin-session/tools",
        HTTP_X_SESSION_ID=sid,
        HTTP_X_LOCK_ID=str(built.id).upper(),
    )
    assert pre_ok.status_code == 200
    assert [t["name"] for t in pre_ok.json()["tools"]] == ["lookup_order", "say"]

    pre_session_mismatch = trainer.get(
        f"{BASE}/pin-session/tools",
        HTTP_X_SESSION_ID=sid,
        HTTP_X_LOCK_ID=str(uuid.uuid4()),
    )
    assert pre_session_mismatch.status_code == 409
    assert pre_session_mismatch.json()["error"] == "lock_mismatch"

    pre_env_mismatch = trainer.get(
        f"{BASE}/pin-session/tools",
        HTTP_X_LOCK_ID=str(uuid.uuid4()),
    )
    assert pre_env_mismatch.status_code == 409
    assert pre_env_mismatch.json()["error"] == "lock_mismatch"

    # Mark session READY with a fake sandbox server and check READY /tools + /tasks pins.
    server = FakeSandbox("tok-pin")
    provider.server = server
    RlSession.no_workspace_objects.filter(id=sid).update(
        state=RlSession.State.READY,
        provider_ref="sbx-pin-1",
    )
    rl_sessions._PREVIEWS["sbx-pin-1"] = SimpleNamespace(url=server.URL)

    ready_mismatch = trainer.get(
        f"{BASE}/pin-session/tools",
        HTTP_X_SESSION_ID=sid,
        HTTP_X_LOCK_ID=str(uuid.uuid4()),
    )
    assert ready_mismatch.status_code == 409
    assert ready_mismatch.json()["error"] == "lock_mismatch"

    tasks_mismatch = trainer.post(
        f"{BASE}/pin-session/tasks",
        {"split": "train"},
        format="json",
        HTTP_X_SESSION_ID=sid,
        HTTP_X_LOCK_ID=str(uuid.uuid4()),
    )
    assert tasks_mismatch.status_code == 409
    assert tasks_mismatch.json()["error"] == "lock_mismatch"

    tasks_ok = trainer.post(
        f"{BASE}/pin-session/tasks",
        {"split": "train"},
        format="json",
        HTTP_X_SESSION_ID=sid,
        HTTP_X_LOCK_ID=str(built.id).upper(),
    )
    assert tasks_ok.status_code == 200


def test_built_lock_tools_listing_formats_match_contract(lock, monkeypatch):
    built = authored(lock, "tools-parity")
    runtime = _attach_agent_runtime(built.environment, commit="tp-1")
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    built_tools = {
        "tools": [
            {
                "name": "lookup.order",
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
    built.rl_published_tools = {"bundle": key, **built_tools}
    built.save(update_fields=["rl_published_tools"])
    monkeypatch.setattr(rl_built, "refusal", lambda _lock: None)

    expected_terminal_desc = rl_sessions._TERMINAL_DESCRIPTION
    expected_speech_desc = rl_sessions._SPEECH_DESCRIPTION
    expected_speech_schema = rl_sessions._SPEECH_SCHEMA
    target_playable = rl_sessions.Playable.of(built)

    ors_out = rl_sessions.tools_listing(target_playable, "ors")
    assert ors_out == {
        "tools": [
            {
                "name": "lookup.order",
                "description": "Look up an order.",
                "input_schema": {
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
            },
            {
                "name": "say",
                "description": expected_speech_desc,
                "input_schema": expected_speech_schema,
            },
        ],
        "terminal_tool": {
            "name": "end_conversation",
            "arg": None,
            "description": expected_terminal_desc,
        },
    }

    openai_out = rl_sessions.tools_listing(target_playable, "openai")
    assert openai_out["format"] == "openai"
    assert [t["function"]["name"] for t in openai_out["tools"]] == [
        "lookup_order",
        "say",
        "end_conversation",
    ]
    assert openai_out["terminal_tool"]["name"] == "end_conversation"

    anthropic_out = rl_sessions.tools_listing(target_playable, "anthropic")
    assert anthropic_out["format"] == "anthropic"
    assert [t["name"] for t in anthropic_out["tools"]] == [
        "lookup_order",
        "say",
        "end_conversation",
    ]

    mcp_out = rl_sessions.tools_listing(target_playable, "mcp")
    assert mcp_out["format"] == "mcp"
    assert [t["name"] for t in mcp_out["tools"]] == [
        "lookup.order",
        "say",
        "end_conversation",
    ]
    assert "inputSchema" in mcp_out["tools"][0]


def test_ready_release_tools_keeps_pure_relay_behavior_before_ready(
    trainer, lock, provider
):
    from simulate.models import RlSession
    from simulate.tests.test_rl_front_door import (
        ENV,
        STREAM,
        FakeSandbox,
        _content,
        _events,
    )

    # No session header -> same missing-session error as pure relay.
    no_sid = trainer.get(f"{BASE}/{ENV}/tools")
    assert no_sid.status_code == 400

    opened = trainer.post(
        f"{BASE}/create_session",
        {},
        format="json",
        HTTP_X_DEPLOYMENT=ENV,
        **STREAM,
    )
    assert opened.status_code == 200, _content(opened)
    sid = dict(_events(_content(opened)))["task_id"]

    # OPEN -> 400 episode_missing (never builds a platform list from release.tools).
    open_resp = trainer.get(f"{BASE}/{ENV}/tools", HTTP_X_SESSION_ID=sid)
    assert open_resp.status_code == 400
    assert open_resp.json()["error"] == "episode_missing"

    # STARTING -> 503 starting_response.
    RlSession.no_workspace_objects.filter(id=sid).update(state=RlSession.State.STARTING)
    starting_resp = trainer.get(f"{BASE}/{ENV}/tools", HTTP_X_SESSION_ID=sid)
    assert starting_resp.status_code == 503
    assert starting_resp.get("X-Backend-State") == "starting"

    # READY -> relays to sandbox.
    import time

    from agentcc.services.credential_manager import encrypt_token

    server = FakeSandbox("tok-rel")
    provider.server = server
    RlSession.no_workspace_objects.filter(id=sid).update(
        state=RlSession.State.READY,
        provider_ref="sbx-rel-1",
        sandbox_token=encrypt_token("tok-rel"),
    )
    rl_sessions._PREVIEWS["sbx-rel-1"] = (
        SimpleNamespace(url=server.URL, headers={}),
        time.monotonic(),
    )
    ready_resp = trainer.get(f"{BASE}/{ENV}/tools", HTTP_X_SESSION_ID=sid)
    assert f"{ENV}/tools" in server.paths
    # FakeSandbox only stubs task_tools; 404 confirms the GET reached the sandbox.
    assert ready_resp.status_code == 404


def test_is_retryable_boot_error_and_boot_retry_loop(lock, monkeypatch):
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import RlSession
    from simulate.services import hosted_sandbox
    from simulate.services.hosted_harness import HostedHarnessError

    assert rl_sessions._is_retryable_boot_error(
        hosted_sandbox.SandboxProviderError("transient", status_code=503),
        has_provider_ref=False,
    )
    assert not rl_sessions._is_retryable_boot_error(
        hosted_sandbox.SandboxProviderError("bad", status_code=400),
        has_provider_ref=True,
    )
    assert rl_sessions._is_retryable_boot_error(
        rl_sessions._BootTimedOut("boot_timeout", "timed out"),
        has_provider_ref=False,
    )
    assert not rl_sessions._is_retryable_boot_error(
        HostedHarnessError("bad", "400", status_code=400), has_provider_ref=True
    )
    assert rl_sessions._is_retryable_boot_error(
        TimeoutError("t"), has_provider_ref=True
    )
    assert not rl_sessions._is_retryable_boot_error(
        TimeoutError("t"), has_provider_ref=False
    )

    built = authored(lock, "retry-built")
    session = RlSession.no_workspace_objects.create(
        organization_id=built.environment.organization_id,
        workspace_id=built.environment.workspace_id,
        locked_version=built,
        state=RlSession.State.STARTING,
        boot_started_at=timezone.now() - timedelta(seconds=1),
        last_seen_at=timezone.now(),
        expires_at=timezone.now() + timedelta(hours=1),
        provider_ref="sbx-retry-1",
    )
    attempts = {"count": 0}
    sleeps = []

    def fake_boot(sess, _prov):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise hosted_sandbox.SandboxProviderError("busy", status_code=503)
        RlSession.no_workspace_objects.filter(id=sess.id).update(
            state=RlSession.State.READY
        )

    monkeypatch.setattr(rl_sessions, "_boot", fake_boot)
    monkeypatch.setattr(
        rl_sessions.hosted_sandbox,
        "get_sandbox_provider",
        lambda: SimpleNamespace(create_timeout_seconds=30),
    )
    monkeypatch.setattr(rl_sessions, "_forget_sandbox_for_retry", lambda _sid: True)
    monkeypatch.setattr(rl_sessions.time, "sleep", lambda secs: sleeps.append(secs))

    rl_sessions.boot(session.id)
    session.refresh_from_db()
    assert attempts["count"] == 2
    assert sleeps == [rl_sessions._TRANSIENT_BOOT_BACKOFF_SECONDS[0]]
    assert session.state == RlSession.State.READY


def test_boot_retry_stops_when_budget_exhausted(lock, monkeypatch):
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import RlSession
    from simulate.services import hosted_sandbox

    built = authored(lock, "budget-exhausted")
    session = RlSession.no_workspace_objects.create(
        organization_id=built.environment.organization_id,
        workspace_id=built.environment.workspace_id,
        locked_version=built,
        state=RlSession.State.STARTING,
        boot_started_at=timezone.now()
        - timedelta(seconds=rl_sessions.BOOT_SECONDS - 5),
        last_seen_at=timezone.now(),
        expires_at=timezone.now() + timedelta(hours=1),
        provider_ref="sbx-budget-1",
    )
    attempts = {"count": 0}
    sleeps = []

    def fake_boot(_sess, _prov):
        attempts["count"] += 1
        raise hosted_sandbox.SandboxProviderError("busy", status_code=503)

    monkeypatch.setattr(rl_sessions, "_boot", fake_boot)
    monkeypatch.setattr(
        rl_sessions.hosted_sandbox,
        "get_sandbox_provider",
        lambda: SimpleNamespace(
            create_timeout_seconds=30, delete=lambda *_a, **_kw: True
        ),
    )
    monkeypatch.setattr(rl_sessions.time, "sleep", lambda secs: sleeps.append(secs))

    rl_sessions.boot(session.id)
    session.refresh_from_db()
    assert attempts["count"] == 1
    assert sleeps == []
    assert session.state == RlSession.State.FAILED


def test_remember_unserved_validates_caps_and_filters_without_raising(lock):
    built = authored(lock, "rem-unserved")
    runtime = _attach_agent_runtime(built.environment, commit="ru-1")
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    k1 = sorted(
        k
        for k, split in rl_sessions.Playable.of(built).roster.items()
        if split == TaskSplit.TRAIN
    )[0]
    cache.clear()

    # Non-mapping or non-string entries are ignored without raising.
    rl_built.remember_unserved(built, ["not-a-dict"])  # type: ignore[arg-type]
    rl_built.remember_unserved(built, {k1: 123})
    assert rl_built.unserved(built) == {}

    # Oversized payload (> 1 MiB) is rejected without raising.
    rl_built.remember_unserved(built, {k1: "x" * (rl_built._MAX_UNSERVED_BYTES + 1)})
    assert rl_built.unserved(built) == {}

    # Valid payload filters out keys not in the lock.
    rl_built.remember_unserved(built, {k1: "judged_only", "unknown_key": "judged_only"})
    assert rl_built.unserved(built) == {k1: "judged_only"}
    built.refresh_from_db()
    assert built.rl_unserved == {"bundle": key, "unserved": {k1: "judged_only"}}


def test_is_alk_ors_error_detects_header_and_detail_fallback():
    def _resp(headers=None, body=b""):
        return SimpleNamespace(
            headers=headers or {},
            content=body,
            json=lambda: json.loads(body),
        )

    assert rl_sessions._is_alk_ors_error(_resp(headers={"X-ORS-Server": "alk"}))
    assert rl_sessions._is_alk_ors_error(
        _resp(
            headers={"Content-Type": "application/json"},
            body=b'{"detail": "session_busy: try again"}',
        )
    )
    assert not rl_sessions._is_alk_ors_error(
        _resp(
            headers={"Content-Type": "application/json"},
            body=b'{"error": "gateway"}',
        )
    )
    assert not rl_sessions._is_alk_ors_error(_resp(body=b"Service Unavailable"))


def test_live_remember_unserved_overrides_certify_data(lock, monkeypatch):
    built = authored(lock, "live-override")
    runtime = _attach_agent_runtime(built.environment, commit="lo-1")
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    k1 = sorted(
        k
        for k, split in rl_sessions.Playable.of(built).roster.items()
        if split == TaskSplit.TRAIN
    )[0]

    HarnessAssembledBundle._base_manager.create(
        job=built.environment,
        organization_id=built.environment.organization_id,
        agent_version=runtime.agent_version,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        assembly_key=key,
        state=HarnessAssembledBundle.State.READY,
        rl_certify_data={"unserved": {}, "published_tools": _TOOLS_PAYLOAD},
    )
    built.rl_unserved = {"bundle": key, "unserved": {}}
    built.save(update_fields=["rl_unserved"])
    cache.clear()

    assert rl_built.unserved(built) == {}
    rl_built.remember_unserved(built, {k1: "live_refused"})
    assert rl_built.unserved(built) == {k1: "live_refused"}

    cache.clear()
    built.refresh_from_db()
    assert rl_built.unserved(built) == {k1: "live_refused"}
