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
    unserved: dict[str, str],
    tools: dict | None = None,
    *,
    bundle_digest: str | None = None,
) -> dict[str, bytes]:
    digest = "sha256:" + "a" * 64
    return {
        assembly.SEALED_MANIFEST: json.dumps({"digest": digest}).encode(),
        assembly.CERTIFICATE: json.dumps(
            {"checks": [], "compiler": {"bundle_digest": digest}}
        ).encode(),
        "rl-serve.json": json.dumps(
            {
                "version": 1,
                "bundle_digest": bundle_digest if bundle_digest is not None else digest,
                "unserved": unserved,
                "published_tools": tools or _TOOLS_PAYLOAD,
            }
        ).encode(),
    }


def _attach_agent_runtime(
    job: HostedHarnessJob,
    *,
    commit: str = "abc123",
    lock: HarnessLockedVersion | None = None,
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
    if lock is not None:
        lock.agent_version = av
        lock.save(update_fields=["agent_version", "updated_at"])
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
                "version": 1,
                "bundle_digest": "sha256:" + "a" * 64,
                "unserved": {},
                "published_tools": {"tools": "not-a-list", "speech_tool": "say"},
            }
        ).encode()
    }
    with capture_logs() as logs:
        assert assembly._sealed_rl_data(bad_tools) is None
    assert any(entry.get("event") == "rl_serve_rejected" for entry in logs)

    # Non-dict tool entry or missing/non-string name/description/input_schema is rejected.
    for bad_item in (
        "not-a-dict",
        {"name": "", "description": "d", "input_schema": {}},
        {"name": "t", "description": 123, "input_schema": {}},
        {"name": "t", "description": "d", "input_schema": "not-a-dict"},
    ):
        payload = {
            "rl-serve.json": json.dumps(
                {
                    "version": 1,
                    "bundle_digest": "sha256:" + "a" * 64,
                    "unserved": {},
                    "published_tools": {"tools": [bad_item], "speech_tool": "say"},
                }
            ).encode()
        }
        assert assembly._sealed_rl_data(payload) is None

    # Unsupported or missing version or mismatched bundle_digest is rejected cleanly.
    for ver_payload in (
        {
            "bundle_digest": "sha256:" + "a" * 64,
            "unserved": {},
            "published_tools": _TOOLS_PAYLOAD,
        },
        {
            "version": 2,
            "bundle_digest": "sha256:" + "a" * 64,
            "unserved": {},
            "published_tools": _TOOLS_PAYLOAD,
        },
    ):
        assert (
            assembly._sealed_rl_data(
                {"rl-serve.json": json.dumps(ver_payload).encode()}
            )
            is None
        )

    mismatched_digest = _sealed_payload(
        {"t1": "judged_only"}, bundle_digest="sha256:" + "f" * 64
    )
    with capture_logs() as logs:
        assert (
            assembly._sealed_rl_data(
                mismatched_digest, expected_bundle_digest="sha256:" + "a" * 64
            )
            is None
        )
    assert any(
        entry.get("event") == "rl_serve_rejected"
        and entry.get("reason") == "bundle_digest_mismatch"
        for entry in logs
    )


def test_lock_persists_unserved_from_certify_report(
    lock, monkeypatch, django_capture_on_commit_callbacks
):
    from datetime import timedelta

    from django.utils import timezone

    built = authored(lock, "certify-built")
    runtime = _attach_agent_runtime(built.environment, commit="c1", lock=built)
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
            download_file_stream=lambda *_a, **_kw: iter([b"tar"]),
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
        "bundle_digest": "sha256:" + "a" * 64,
        "unserved": {train_key: "judged_only", "nonexistent_key": "judged_only"},
        "published_tools": _TOOLS_PAYLOAD,
    }

    # Locking and reading unserved/tools must not read archives, boot sandboxes, or write DB on GET.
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
    monkeypatch.setattr(
        archives,
        "get_archive",
        lambda *_a, **_kw: pytest.fail("archives must not be read"),
    )
    # The lock read the certify report: the scenario it cannot serve got no split, so
    # nothing of the lock's own is left unserved.
    assert train_key not in rl_sessions.Playable.of(new_lock).roster
    assert rl_built.unserved(new_lock) == {}
    assert rl_built.published_tools(new_lock) == _TOOLS_PAYLOAD
    new_lock.refresh_from_db()
    assert new_lock.rl_unserved is None


def test_certify_data_ignores_mismatched_bundle(lock):
    built = authored(lock, "mismatch-built")
    runtime = _attach_agent_runtime(built.environment, commit="m1", lock=built)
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
        bundle_digest="sha256:" + "b" * 64,
        state=HarnessAssembledBundle.State.READY,
        rl_certify_data={
            "unserved": {"k1": "judged_only"},
            "published_tools": _TOOLS_PAYLOAD,
        },
    )
    cache.clear()
    assert rl_built.unserved(built) == {}


def test_unserved_recomputed_after_agent_move(lock, monkeypatch):
    built = authored(lock, "move-built")
    # Unpinned lock follows the environment's default agent when moved.
    built.agent_version = None
    built.save(update_fields=["agent_version", "updated_at"])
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

    built.rl_unserved = {"bundle_digest": key_a, "unserved": {k1: "judged_only"}}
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
        bundle_digest="sha256:" + "b" * 64,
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
    assert built.rl_unserved == {
        "bundle_digest": key_a,
        "unserved": {k1: "judged_only"},
    }


def test_seed_from_build_sets_rl_certify_data(lock, monkeypatch):
    built = authored(lock, "seed-built")
    runtime = _attach_agent_runtime(built.environment, commit="seed-1", lock=built)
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
        "bundle_digest": "sha256:" + "a" * 64,
        "unserved": {"t1": "judged_only"},
        "published_tools": _TOOLS_PAYLOAD,
    }


def test_snapshot_taken_before_rl_serve_is_written_learns_it_from_the_next(lock):
    """A build writes rl-serve.json after its certificate, so its first snapshot seeds the
    bundle row without it. The next snapshot of the same bundle must fill it in, or every
    unservable train task stays listed until a first sandbox has booted."""
    built = authored(lock, "late-rl-serve")
    _attach_agent_runtime(built.environment, commit="late-1", lock=built)
    train_key = sorted(
        k
        for k, split in rl_sessions.Playable.of(built).roster.items()
        if split == TaskSplit.TRAIN
    )[0]
    late = _sealed_payload({train_key: "kept as written for policy_conflict"})
    early = {path: body for path, body in late.items() if path != "rl-serve.json"}

    first = assembly.seed_from_build(
        built.environment,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        sealed=early,
        object_key="harness-sealed/early.tar.gz",
        sha256="c" * 64,
        size=10,
    )
    assert first is not None and first.rl_certify_data is None
    cache.clear()
    assert rl_built.unserved(built) == {}
    assert train_key in rl_sessions.Playable.of(built).train_tasks()

    second = assembly.seed_from_build(
        built.environment,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        sealed=late,
        object_key="harness-sealed/late.tar.gz",
        sha256="d" * 64,
        size=20,
    )
    assert second is not None and second.id == first.id
    # The bundle is the same one: only what it serves is new.
    assert second.object_key == "harness-sealed/early.tar.gz"
    assert rl_built.unserved(built) == {
        train_key: "kept as written for policy_conflict"
    }
    assert train_key not in rl_sessions.Playable.of(built).train_tasks()


def test_lock_after_build_serves_unserved_with_zero_boots(
    lock, monkeypatch, django_capture_on_commit_callbacks
):
    from django.utils import timezone

    built = authored(lock, "lock-after-build")
    _attach_agent_runtime(built.environment, commit="lab-1", lock=built)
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
    # With zero boots the lock already left the unservable scenario out of its roster.
    assert train_key not in rl_sessions.Playable.of(new_lock).roster
    assert train_key not in rl_sessions.Playable.of(new_lock).train_tasks()
    assert rl_built.unserved(new_lock) == {}
    assert rl_built.published_tools(new_lock) == _TOOLS_PAYLOAD


def _relock_with_unserved(built, unserved, commit):
    """Unlock ``built``, seal a bundle for its pair that lists ``unserved``, and lock again."""
    from django.utils import timezone

    _attach_agent_runtime(built.environment, commit=commit)
    built.unlocked_at = timezone.now()
    built.save(update_fields=["unlocked_at"])
    assert assembly.seed_from_build(
        built.environment,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        sealed=_sealed_payload(unserved),
        object_key=f"harness-sealed/{commit}.tar.gz",
        sha256="e" * 64,
        size=10,
    )
    cache.clear()
    lock_version(
        built.environment,
        environment_version_id=built.environment_version_id,
        suite_version_id=built.suite_version_id,
    )
    return HarnessLockedVersion.no_workspace_objects.filter(
        environment=built.environment, unlocked_at__isnull=True
    ).latest("locked_at")


def test_lock_splits_only_the_scenarios_the_bundle_serves(
    trainer, lock, monkeypatch, settings
):
    """A lock over a bundle that lists unservable scenarios gives them no split, so the
    train list opens every task it names and a held-out total is the served test count."""
    from simulate.models import RlEvaluation
    from simulate.services import rl_test_trials
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    built = authored(lock, "servable-only")
    roster = rl_sessions.Playable.of(built).roster
    train_keys = sorted(k for k, split in roster.items() if split == TaskSplit.TRAIN)
    test_keys = sorted(k for k, split in roster.items() if split == TaskSplit.TEST)
    unserved = {
        train_keys[0]: "kept as written for policy_conflict",
        test_keys[0]: "not proved: negative_control_passed",
    }

    new_lock = _relock_with_unserved(built, unserved, "so-1")

    splits = locked_version_splits(new_lock.id)
    assert sorted(splits.train_keys) == train_keys[1:]
    assert sorted(splits.test_keys) == test_keys[1:]
    assert (new_lock.train_count, new_lock.test_count) == (
        len(train_keys) - 1,
        len(test_keys) - 1,
    )
    playable = rl_sessions.Playable.of(new_lock)
    assert playable.train_tasks() == train_keys[1:]
    assert playable.unserved == {}

    monkeypatch.setattr(rl_built, "refusal", lambda _lock: None)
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
            "env_name": "servable-only",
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
    evaluation = RlEvaluation.no_workspace_objects.get(id=resp.json()["evaluation_id"])
    assert evaluation.locked_version_id == new_lock.id
    assert evaluation.test_tasks == len(test_keys) - 1
    assert evaluation.total == evaluation.test_tasks * evaluation.trials


def test_lock_refusal_says_how_many_scenarios_the_sandbox_serves(lock):
    """Too few servable test tasks refuses the lock, and the refusal counts them."""
    from simulate.services.hosted_harness import HostedHarnessError

    built = authored(lock, "too-few-served")
    roster = rl_sessions.Playable.of(built).roster
    test_keys = sorted(k for k, split in roster.items() if split == TaskSplit.TEST)
    # Leave one test task fewer than a test split needs.
    left_out = test_keys[3:]
    assert left_out

    with pytest.raises(HostedHarnessError) as refused:
        _relock_with_unserved(
            built, dict.fromkeys(left_out, "kept as written for judged_only"), "tf-1"
        )

    assert refused.value.code == "lock_too_few_test"
    assert refused.value.details["test"] == 3
    assert refused.value.details["unservable"] == len(left_out)
    assert refused.value.details["runnable"] == len(roster) - len(left_out)
    assert (
        f"can serve only {len(roster) - len(left_out)} of these scenarios"
        f" ({len(left_out)} can't be served), which leaves 3 for the test split"
    ) in refused.value.message


@pytest.mark.parametrize("same_bundle", [True, False])
def test_relock_takes_what_an_earlier_locks_sandbox_reported(lock, same_bundle):
    """A bundle sealed without rl-serve.json says nothing of what it serves: its row keeps
    ``rl_certify_data`` null however many sandboxes boot, and their report lands on the
    lock. Locking the pair again must leave those scenarios out, but only while the pair
    still runs the bundle the report was about."""
    from django.utils import timezone

    built = authored(lock, f"relock-reported-{same_bundle}")
    _attach_agent_runtime(built.environment, commit=f"rr-{same_bundle}", lock=built)
    sealed = {
        path: body
        for path, body in _sealed_payload({}).items()
        if path != "rl-serve.json"
    }
    row = assembly.seed_from_build(
        built.environment,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        sealed=sealed,
        object_key="harness-sealed/no-rl-serve.tar.gz",
        sha256="f" * 64,
        size=10,
    )
    assert row is not None and row.rl_certify_data is None
    cache.clear()
    roster = rl_sessions.Playable.of(built).roster
    train_key = sorted(k for k, s in roster.items() if s == TaskSplit.TRAIN)[0]
    test_key = sorted(k for k, s in roster.items() if s == TaskSplit.TEST)[0]
    reported = {
        train_key: "kept as written for policy_conflict",
        test_key: "not proved: negative_control_passed",
    }
    # The first sandbox of the first lock reports; the bundle row still says nothing.
    rl_built.remember_unserved(
        built, reported, bundle_digest=None if same_bundle else "sha256:" + "b" * 64
    )
    row.refresh_from_db()
    assert row.rl_certify_data is None

    built.unlocked_at = timezone.now()
    built.save(update_fields=["unlocked_at"])
    cache.clear()
    lock_version(
        built.environment,
        environment_version_id=built.environment_version_id,
        suite_version_id=built.suite_version_id,
    )
    new_lock = HarnessLockedVersion.no_workspace_objects.filter(
        environment=built.environment, unlocked_at__isnull=True
    ).latest("locked_at")

    new_roster = rl_sessions.Playable.of(new_lock).roster
    if same_bundle:
        assert set(new_roster) == set(roster) - set(reported)
        assert (new_lock.train_count + new_lock.test_count) == len(roster) - 2
    else:
        assert set(new_roster) == set(roster)


def test_zero_servable_built_lock_excluded_from_list_and_access(
    trainer, user, lock, monkeypatch
):
    built = authored(lock, "zero-servable")
    runtime = _attach_agent_runtime(built.environment, commit="zs-1", lock=built)
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    train_keys = sorted(
        k
        for k, split in rl_sessions.Playable.of(built).roster.items()
        if split == TaskSplit.TRAIN
    )
    assert len(train_keys) > 0
    built.rl_unserved = {
        "bundle_digest": key,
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
    built.rl_unserved = {"bundle_digest": key, "unserved": {omitted: "judged_only"}}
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
    runtime = _attach_agent_runtime(built.environment, commit="zte-1", lock=built)
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    roster = rl_sessions.Playable.of(built).roster
    train_keys = sorted(k for k, split in roster.items() if split == TaskSplit.TRAIN)
    test_keys = sorted(k for k, split in roster.items() if split == TaskSplit.TEST)
    assert len(train_keys) > 0 and len(test_keys) > 0

    built.rl_unserved = {
        "bundle_digest": key,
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
    runtime = _attach_agent_runtime(built.environment, commit="leg-1", lock=built)
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    train_key = sorted(
        k
        for k, split in rl_sessions.Playable.of(built).roster.items()
        if split == TaskSplit.TRAIN
    )[0]
    built.rl_unserved = None
    built.save(update_fields=["rl_unserved"])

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

    monkeypatch.setattr(rl_sessions, "_start_boot", lambda _sid: None)
    monkeypatch.setattr(rl_sessions, "_start_tools_discovery", lambda *_a, **_kw: None)
    tools_resp = trainer.get(f"{BASE}/legacy-built/tools")
    assert tools_resp.status_code == 503
    assert tools_resp["X-Backend-State"] == "starting"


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
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "invalid_lock_id"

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
    runtime = _attach_agent_runtime(built.environment, commit="pin-1", lock=built)
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    built.rl_unserved = {"bundle_digest": key, "unserved": {}}
    built.save(update_fields=["rl_unserved"])
    HarnessAssembledBundle._base_manager.create(
        job=built.environment,
        organization_id=built.environment.organization_id,
        agent_version=runtime.agent_version,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        assembly_key=key,
        state=HarnessAssembledBundle.State.READY,
        object_key="harness-sealed/pin-1.tar.gz",
        bundle_digest=key,
        rl_certify_data={
            "bundle_digest": key,
            "unserved": {},
            "published_tools": _TOOLS_PAYLOAD,
        },
    )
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
    runtime = _attach_agent_runtime(built.environment, commit="tp-1", lock=built)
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
    HarnessAssembledBundle._base_manager.create(
        job=built.environment,
        organization_id=built.environment.organization_id,
        agent_version=runtime.agent_version,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        assembly_key=key,
        state=HarnessAssembledBundle.State.READY,
        object_key="harness-sealed/tp-1.tar.gz",
        bundle_digest=key,
        rl_certify_data={
            "bundle_digest": key,
            "unserved": {},
            "published_tools": built_tools,
        },
    )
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
    trainer, lock, provider, monkeypatch
):
    from simulate.models import RlSession
    from simulate.tests.test_rl_front_door import (
        ENV,
        STREAM,
        FakeSandbox,
        _content,
        _events,
    )

    monkeypatch.setattr(rl_sessions, "_start_boot", lambda _sid: None)
    monkeypatch.setattr(rl_sessions, "_start_tools_discovery", lambda *_a, **_kw: None)

    # No session header -> ORS pre-session discovery (503 starting on cold cache).
    no_sid = trainer.get(f"{BASE}/{ENV}/tools")
    assert no_sid.status_code == 503
    assert no_sid.get("X-Backend-State") == "starting"

    opened = trainer.post(
        f"{BASE}/create_session",
        {},
        format="json",
        HTTP_X_DEPLOYMENT=ENV,
        **STREAM,
    )
    assert opened.status_code == 200, _content(opened)
    sid = dict(_events(_content(opened)))["task_id"]

    # OPEN -> ensure_booting starts the session's sandbox and returns 503 starting.
    open_resp = trainer.get(f"{BASE}/{ENV}/tools", HTTP_X_SESSION_ID=sid)
    assert open_resp.status_code == 503
    assert open_resp.get("X-Backend-State") == "starting"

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
    runtime = _attach_agent_runtime(built.environment, commit="ru-1", lock=built)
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
    assert built.rl_unserved == {"bundle_digest": key, "unserved": {k1: "judged_only"}}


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
    runtime = _attach_agent_runtime(built.environment, commit="lo-1", lock=built)
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    k1 = sorted(
        k
        for k, split in rl_sessions.Playable.of(built).roster.items()
        if split == TaskSplit.TRAIN
    )[0]

    digest_lo = "sha256:" + "d" * 64
    HarnessAssembledBundle._base_manager.create(
        job=built.environment,
        organization_id=built.environment.organization_id,
        agent_version=runtime.agent_version,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        assembly_key=key,
        bundle_digest=digest_lo,
        state=HarnessAssembledBundle.State.READY,
        rl_certify_data={"unserved": {}, "published_tools": _TOOLS_PAYLOAD},
    )
    built.rl_unserved = {"bundle_digest": digest_lo, "unserved": {}}
    built.save(update_fields=["rl_unserved"])
    cache.clear()

    assert rl_built.unserved(built) == {}
    rl_built.remember_unserved(built, {k1: "live_refused"})
    assert rl_built.unserved(built) == {k1: "live_refused"}

    cache.clear()
    built.refresh_from_db()
    assert rl_built.unserved(built) == {k1: "live_refused"}


def test_boot_retry_with_prod_create_timeout_300(lock, monkeypatch):
    """Built-lock boot retry must fit inside real BOOT_SECONDS=900 with prod create_timeout_seconds=300."""
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import RlSession
    from simulate.services import hosted_sandbox

    built = authored(lock, "prod-budget-built")
    t0 = timezone.now()
    clock = {"now": t0}
    sleeps = []
    attempts = {"count": 0}

    session = RlSession.no_workspace_objects.create(
        organization_id=built.environment.organization_id,
        workspace_id=built.environment.workspace_id,
        locked_version=built,
        state=RlSession.State.STARTING,
        boot_started_at=t0,
        last_seen_at=t0,
        expires_at=t0 + timedelta(hours=1),
        provider_ref="sbx-prod-300",
    )

    def fake_boot(sess, _prov):
        attempts["count"] += 1
        if attempts["count"] == 1:
            # Simulate a full 300s create() timeout before failing.
            clock["now"] = clock["now"] + timedelta(seconds=300)
            raise hosted_sandbox.SandboxProviderError("transient", status_code=503)
        RlSession.no_workspace_objects.filter(id=sess.id).update(
            state=RlSession.State.READY
        )

    monkeypatch.setattr(rl_sessions, "_boot", fake_boot)
    monkeypatch.setattr(
        rl_sessions.hosted_sandbox,
        "get_sandbox_provider",
        lambda: SimpleNamespace(
            create_timeout_seconds=300, delete=lambda *_a, **_kw: True
        ),
    )
    monkeypatch.setattr(rl_sessions, "_forget_sandbox_for_retry", lambda _sid: True)
    monkeypatch.setattr(rl_sessions.timezone, "now", lambda: clock["now"])
    monkeypatch.setattr(
        rl_sessions.time,
        "sleep",
        lambda secs: (
            sleeps.append(secs),
            clock.__setitem__("now", clock["now"] + timedelta(seconds=secs)),
        ),
    )

    rl_sessions.boot(session.id)
    session.refresh_from_db()
    assert attempts["count"] == 2
    assert sleeps == [rl_sessions._TRANSIENT_BOOT_BACKOFF_SECONDS[0]]
    assert session.state == RlSession.State.READY


def test_same_assembly_key_rebuild_invalidates_certify_caches(lock):
    built = authored(lock, "rebuild-digest")
    _attach_agent_runtime(built.environment, commit="rb-1", lock=built)
    train_keys = sorted(
        k
        for k, split in rl_sessions.Playable.of(built).roster.items()
        if split == TaskSplit.TRAIN
    )
    k1, k2 = train_keys[0], train_keys[1]

    digest_1 = "sha256:" + "1" * 64
    tools_1 = _TOOLS_PAYLOAD
    sealed_1 = {
        assembly.SEALED_MANIFEST: json.dumps({"digest": digest_1}).encode(),
        assembly.CERTIFICATE: json.dumps(
            {"checks": [], "compiler": {"bundle_digest": digest_1}}
        ).encode(),
        "rl-serve.json": json.dumps(
            {
                "version": 1,
                "bundle_digest": digest_1,
                "unserved": {k1: "judged_only"},
                "published_tools": tools_1,
            }
        ).encode(),
    }
    b1 = assembly.seed_from_build(
        built.environment,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        sealed=sealed_1,
        object_key="harness-sealed/rb-1.tar.gz",
        sha256="1" * 64,
        size=10,
    )
    assert b1 is not None
    cache.clear()
    assert rl_built.unserved(built) == {k1: "judged_only"}
    assert rl_built.published_tools(built) == tools_1

    # Rebuild in place under the same assembly_key with a new bundle_digest and new tools.
    digest_2 = "sha256:" + "2" * 64
    tools_2 = {
        "tools": [
            {
                "name": "refund_order",
                "description": "Refund an order.",
                "input_schema": {"type": "object", "properties": {}},
            }
        ],
        "speech_tool": "say",
    }
    sealed_2 = {
        assembly.SEALED_MANIFEST: json.dumps({"digest": digest_2}).encode(),
        assembly.CERTIFICATE: json.dumps(
            {"checks": [], "compiler": {"bundle_digest": digest_2}}
        ).encode(),
        "rl-serve.json": json.dumps(
            {
                "version": 1,
                "bundle_digest": digest_2,
                "unserved": {k2: "missing_tool"},
                "published_tools": tools_2,
            }
        ).encode(),
    }
    b2 = assembly.seed_from_build(
        built.environment,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        sealed=sealed_2,
        object_key="harness-sealed/rb-2.tar.gz",
        sha256="2" * 64,
        size=20,
    )
    assert b2 is not None
    assert b2.id == b1.id
    assert b2.bundle_digest == digest_2
    assert rl_built.unserved(built) == {k2: "missing_tool"}
    assert rl_built.published_tools(built) == tools_2


def test_unserved_and_published_tools_do_not_write_db_on_get(
    lock, django_assert_num_queries
):
    built = authored(lock, "no-get-writes")
    runtime = _attach_agent_runtime(built.environment, commit="ngw-1", lock=built)
    key = assembly.bundle_key(runtime, built.environment_version, built.suite_version)
    digest = "sha256:" + "3" * 64
    HarnessAssembledBundle._base_manager.create(
        job=built.environment,
        organization_id=built.environment.organization_id,
        agent_version=runtime.agent_version,
        environment_version=built.environment_version,
        suite_version=built.suite_version,
        assembly_key=key,
        bundle_digest=digest,
        state=HarnessAssembledBundle.State.READY,
        rl_certify_data={
            "bundle_digest": digest,
            "unserved": {},
            "published_tools": _TOOLS_PAYLOAD,
        },
    )
    cache.clear()
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as ctx:
        assert rl_built.unserved(built) == {}
        assert rl_built.published_tools(built) == _TOOLS_PAYLOAD
    sqls = [q["sql"].upper() for q in ctx.captured_queries]
    assert not any("UPDATE " in s or "INSERT " in s for s in sqls), sqls


def test_create_time_500_502_504_gated_on_provider_ref():
    from simulate.services import hosted_sandbox

    for code in (429, 503):
        err = hosted_sandbox.SandboxProviderError("transient", status_code=code)
        assert rl_sessions._is_retryable_boot_error(err, has_provider_ref=False)
        assert rl_sessions._is_retryable_boot_error(err, has_provider_ref=True)

    for code in (500, 502, 504):
        err = hosted_sandbox.SandboxProviderError("ambiguous", status_code=code)
        assert not rl_sessions._is_retryable_boot_error(err, has_provider_ref=False)
        assert rl_sessions._is_retryable_boot_error(err, has_provider_ref=True)


def test_sandbox_gone_503_504_and_body_cap_and_502_preview_pop(lock, monkeypatch):
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import RlSession

    built = authored(lock, "gone-503")
    session = RlSession.no_workspace_objects.create(
        organization_id=built.environment.organization_id,
        workspace_id=built.environment.workspace_id,
        locked_version=built,
        state=RlSession.State.READY,
        boot_started_at=timezone.now(),
        last_seen_at=timezone.now(),
        expires_at=timezone.now() + timedelta(hours=1),
        provider_ref="sbx-503-check",
        sandbox_session_id="sbx-sid-1",
    )

    # 503/504 health probe must NOT treat 503/504/429 as gone, only 404/502.
    monkeypatch.setattr(
        rl_sessions,
        "sandbox_preview",
        lambda *_a, **_kw: SimpleNamespace(url="http://sbx.local", headers={}),
    )
    for transient_code in (429, 503, 504):
        monkeypatch.setattr(
            rl_sessions.requests,
            "get",
            lambda *_a, code=transient_code, **_kw: SimpleNamespace(status_code=code),
        )
        assert not rl_sessions._sandbox_gone(
            session, gone_statuses=frozenset({404, 502})
        )
    for gone_code in (404, 502):
        monkeypatch.setattr(
            rl_sessions.requests,
            "get",
            lambda *_a, code=gone_code, **_kw: SimpleNamespace(status_code=code),
        )
        assert rl_sessions._sandbox_gone(session, gone_statuses=frozenset({404, 502}))

    # _inspect_alk_ors_error caps body reads at _ALK_ERROR_INSPECT_MAX_BYTES and keeps
    # already-read bytes so streamed 503/504 relays do not truncate.
    chunk_a = b"x" * (rl_sessions._ALK_ERROR_INSPECT_MAX_BYTES + 1)
    chunk_b = b"tail-bytes"
    oversized_iter = iter([chunk_a, chunk_b])
    oversized_resp = SimpleNamespace(
        headers={"Content-Type": "application/json"},
        _content_consumed=False,
        iter_content=lambda chunk_size=8192: oversized_iter,
    )
    is_alk, pre_read, stream_eof = rl_sessions._inspect_alk_ors_error(oversized_resp)
    assert not is_alk
    assert not stream_eof
    assert pre_read == chunk_a
    assert list(oversized_iter) == [chunk_b]

    # 502 from upstream pops _PREVIEWS even when _sandbox_gone returns False.
    rl_sessions._PREVIEWS[session.provider_ref] = (
        SimpleNamespace(url="http://stale.local", headers={}),
        1e18,
    )
    monkeypatch.setattr(
        rl_sessions.requests,
        "request",
        lambda *_a, **_kw: SimpleNamespace(
            status_code=502, headers={}, close=lambda: None
        ),
    )
    monkeypatch.setattr(rl_sessions, "_sandbox_gone", lambda *_a, **_kw: False)
    resp = rl_sessions._upstream(session, "GET", "ping", b"", stream=True)
    assert resp.status_code == 502
    assert session.provider_ref not in rl_sessions._PREVIEWS


def test_legacy_built_lock_with_live_session_tools_falls_back_to_relay_semantics(
    trainer, lock, monkeypatch
):
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import RlSession

    built = authored(lock, "legacy-tools-relay")
    monkeypatch.setattr(rl_built, "refusal", lambda _lock: None)
    cache.clear()

    open_sess = RlSession.no_workspace_objects.create(
        organization_id=built.environment.organization_id,
        workspace_id=built.environment.workspace_id,
        locked_version=built,
        state=RlSession.State.OPEN,
        last_seen_at=timezone.now(),
        expires_at=timezone.now() + timedelta(hours=1),
    )
    monkeypatch.setattr(rl_sessions, "_start_boot", lambda _sid: None)
    monkeypatch.setattr(rl_sessions, "_start_tools_discovery", lambda *_a, **_kw: None)
    resp_open = trainer.get(f"{BASE}/tools", HTTP_X_SESSION_ID=str(open_sess.id))
    assert resp_open.status_code == 503
    assert resp_open.get("X-Backend-State") == "starting"

    starting_sess = RlSession.no_workspace_objects.create(
        organization_id=built.environment.organization_id,
        workspace_id=built.environment.workspace_id,
        locked_version=built,
        state=RlSession.State.STARTING,
        boot_started_at=timezone.now(),
        last_seen_at=timezone.now(),
        expires_at=timezone.now() + timedelta(hours=1),
    )
    resp_starting = trainer.get(
        f"{BASE}/tools", HTTP_X_SESSION_ID=str(starting_sess.id)
    )
    assert resp_starting.status_code == 503
    assert resp_starting.headers["X-Backend-State"] == "starting"


def test_runs_and_session_episode_routes_enforce_pin_headers(
    trainer, lock, monkeypatch
):
    import uuid
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import RlSession

    built = authored(lock, "pin-routes")
    wrong_lock_id = str(uuid.uuid4())
    session = RlSession.no_workspace_objects.create(
        organization_id=built.environment.organization_id,
        workspace_id=built.environment.workspace_id,
        locked_version=built,
        state=RlSession.State.OPEN,
        last_seen_at=timezone.now(),
        expires_at=timezone.now() + timedelta(hours=1),
    )
    for route in ("create", "ping", "call"):
        resp = trainer.post(
            f"{BASE}/{route}",
            data=json.dumps({}),
            content_type="application/json",
            HTTP_X_SESSION_ID=str(session.id),
            HTTP_X_LOCK_ID=wrong_lock_id,
        )
        assert resp.status_code == 409, f"{route} returned {resp.status_code}"
        assert resp.json()["error"] == "lock_mismatch"

    # Teardown (/delete and /delete_session) must succeed even with a stale pin.
    for teardown_route in ("delete", "delete_session"):
        resp = trainer.post(
            f"{BASE}/{teardown_route}",
            data=json.dumps({}),
            content_type="application/json",
            HTTP_X_SESSION_ID=str(session.id),
            HTTP_X_LOCK_ID=wrong_lock_id,
        )
        assert resp.status_code == 200, f"{teardown_route} returned {resp.status_code}"

    # POST /runs/ enforces X-Lock-Id via rl_runs._authored_lock.
    run_resp = trainer.post(
        f"{BASE}/runs/",
        data=json.dumps(
            {
                "env_name": "pin-routes",
                "policy": {
                    "base_url": "https://api.example.com/v1",
                    "api_key": "sk-test",
                },
            }
        ),
        content_type="application/json",
        HTTP_X_LOCK_ID=wrong_lock_id,
    )
    assert run_resp.status_code == 409
    assert run_resp.json()["error"] == "lock_mismatch"


def test_pair_unserved_falls_back_to_validation_proofs_and_keeps_judged_only(
    lock, monkeypatch
):
    """When rl_certify_data lacks 'unserved', pair_unserved classifies every suite key via
    harness_scenario_lifecycle (RUNNABLE_STATES): proved and judged-only ('kept as written')
    scenarios stay servable, while failed, unservable, other-agent, and missing-proof keys
    are dropped into unserved, strictly scoped to the job's org and workspace."""
    import uuid

    from django.utils import timezone

    from simulate.models.harness_versioning import (
        HarnessSuiteMember,
        HarnessSuiteValidation,
    )

    built = authored(lock, "p3-fallback")
    job = built.environment
    env_v = built.environment_version
    suite_v = built.suite_version
    runtime = _attach_agent_runtime(job, commit="p3-fallback", lock=built)
    key = assembly.bundle_key(runtime, env_v, suite_v)

    suite_keys = sorted(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version=suite_v
        ).values_list("scenario_key", flat=True)
    )
    assert len(suite_keys) >= 6
    k_proved, k_judged, k_failed, k_unservable, k_other_agent = suite_keys[:5]
    k_missing = suite_keys[5:]

    HarnessAssembledBundle._base_manager.create(
        job=job,
        organization_id=job.organization_id,
        agent_version=runtime.agent_version,
        environment_version=env_v,
        suite_version=suite_v,
        assembly_key=key,
        state=HarnessAssembledBundle.State.READY,
        bundle_digest="sha256:" + "b" * 64,
        rl_certify_data=None,
    )
    HarnessSuiteValidation.no_workspace_objects.update_or_create(
        suite_version=suite_v,
        environment_version=env_v,
        defaults={
            "status": HarnessSuiteValidation.Status.PARTIAL,
            "proved_at": timezone.now(),
            "proofs": {
                k_proved: {
                    "format": 2,
                    "proved": True,
                    "kept_as_written": False,
                    "blocked_reason": None,
                },
                k_judged: {
                    "format": 2,
                    "proved": False,
                    "kept_as_written": True,
                    "blocked_reason": "judged_only",
                },
                k_failed: {
                    "format": 2,
                    "proved": False,
                    "kept_as_written": False,
                    "blocked_reason": "not_solvable",
                },
                k_unservable: {
                    "format": 2,
                    "proved": False,
                    "kept_as_written": False,
                    "blocked_reason": "tool_not_on_agent",
                },
                k_other_agent: {
                    "format": 2,
                    "proved": True,
                    "kept_as_written": False,
                    "blocked_reason": None,
                    "agent_version_id": str(uuid.uuid4()),
                },
            },
        },
    )

    from simulate.services.harness_versioning import validation

    monkeypatch.setattr(validation, "can_validate", lambda *_a, **_kw: True)
    found = rl_built.pair_unserved(job, env_v, suite_v)
    assert k_proved not in found
    assert k_judged not in found
    assert k_failed in found
    assert k_unservable in found
    assert k_other_agent in found
    assert set(k_missing).issubset(found)


def test_pair_unserved_works_when_job_workspace_id_is_none(lock):
    """Org-wide jobs with workspace_id=None still compute pair_unserved from validation
    proofs."""
    from django.utils import timezone

    from simulate.models.harness_versioning import (
        HarnessSuiteMember,
        HarnessSuiteValidation,
    )

    built = authored(lock, "p3-ws-none")
    job = built.environment
    env_v = built.environment_version
    suite_v = built.suite_version
    runtime = _attach_agent_runtime(job, commit="p3-ws-none", lock=built)
    key = assembly.bundle_key(runtime, env_v, suite_v)

    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(workspace_id=None)
    job.workspace_id = None

    suite_keys = sorted(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version=suite_v
        ).values_list("scenario_key", flat=True)
    )
    k_proved, k_judged, k_failed = suite_keys[:3]

    HarnessAssembledBundle._base_manager.create(
        job=job,
        organization_id=job.organization_id,
        agent_version=runtime.agent_version,
        environment_version=env_v,
        suite_version=suite_v,
        assembly_key=key,
        state=HarnessAssembledBundle.State.READY,
        bundle_digest="sha256:" + "c" * 64,
        rl_certify_data=None,
    )
    HarnessSuiteValidation.no_workspace_objects.update_or_create(
        suite_version=suite_v,
        environment_version=env_v,
        defaults={
            "status": HarnessSuiteValidation.Status.PARTIAL,
            "proved_at": timezone.now(),
            "proofs": {
                k_proved: {
                    "format": 2,
                    "proved": True,
                    "kept_as_written": False,
                    "blocked_reason": None,
                },
                k_judged: {
                    "format": 2,
                    "proved": False,
                    "kept_as_written": True,
                    "blocked_reason": "judged_only",
                },
                k_failed: {
                    "format": 2,
                    "proved": False,
                    "kept_as_written": False,
                    "blocked_reason": "not_solvable",
                },
            },
        },
    )

    found = rl_built.pair_unserved(job, env_v, suite_v)
    assert k_failed in found
    assert k_proved not in found
    assert k_judged not in found


def test_validation_unserved_keeps_validation_unavailable_and_raises_on_unreadable(
    lock, monkeypatch
):
    from django.utils import timezone

    from simulate.models.harness_versioning import HarnessSuiteValidation
    from simulate.services import harness_scenario_lifecycle

    built = authored(lock, "val-unreadable")
    job = built.environment
    env_v, suite_v = built.environment_version, built.suite_version
    HarnessSuiteValidation.no_workspace_objects.update_or_create(
        suite_version=suite_v,
        environment_version=env_v,
        defaults={
            "status": HarnessSuiteValidation.Status.PARTIAL,
            "proved_at": timezone.now(),
        },
    )

    monkeypatch.setattr(
        harness_scenario_lifecycle,
        "scenario_lifecycle",
        lambda *_a, **_kw: {
            "s_unavail": {"state": "draft", "reason": "validation_unavailable"},
            "s_other": {"state": "draft", "reason": "not_proved"},
        },
    )
    found = rl_built._validation_unserved(job, env_v, suite_v)
    assert "s_unavail" not in found
    assert found["s_other"] == "not_proved"

    monkeypatch.setattr(
        harness_scenario_lifecycle,
        "scenario_lifecycle",
        lambda *_a, **_kw: {
            "s_temp": {"state": "draft", "reason": "storage_unreadable"},
        },
    )
    with pytest.raises(rl_built.HostedHarnessError) as exc_info:
        rl_built._validation_unserved(job, env_v, suite_v)
    assert exc_info.value.status_code == 503
    assert exc_info.value.retryable is True

    monkeypatch.setattr(
        harness_scenario_lifecycle,
        "scenario_lifecycle",
        lambda *_a, **_kw: {
            "s_unread": {"state": "draft", "reason": "proofs_unread"},
        },
    )
    unread = rl_built._validation_unserved(job, env_v, suite_v)
    assert unread["s_unread"] == "proofs_unread"
