"""Locked versions pin the environment's agent version at lock time."""

import importlib
import json

import pytest
from django.db import migrations
from django.db.models import RestrictedError

from simulate.models import (
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessLockedVersion,
    HostedHarnessJob,
    RlEvaluation,
)
from simulate.models.harness_versioning import HashKind
from simulate.services import rl_built
from simulate.services.harness_versioning import archives, assembly
from simulate.services.harness_versioning.locked_versions import lock_version
from simulate.tests.test_rl_front_door import BASE, ENV
from simulate.tests.test_rl_path_b import POLICY, _chat
from simulate.tests.test_rl_path_b import started as _started_fixture
from simulate.tests.test_rl_ready_releases import ready as _ready_fixture

pytestmark = pytest.mark.django_db

ready = _ready_fixture
started = _started_fixture


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True


def _add_agent_version(environment, *, label: str, tag: str):
    agent = environment.run_test.agent_definition
    version = agent.create_version(
        description=label, commit_message=label, status="active"
    )
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=agent,
        organization=environment.organization,
        workspace=environment.workspace,
        hash=f"sha256:{tag * 64}",
        source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        agent_payload={"connector": "auto", "config": {"model": label}},
    )
    return version, runtime


@pytest.fixture
def env_with_two_agents(user, workspace, trainer, storage, ready, monkeypatch):
    from simulate.tests.test_rl_front_door import _environment, _scenarios, _suite

    monkeypatch.setattr(
        "simulate.services.rl_sessions.require_rl_usage", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        "simulate.services.harness_usage.resolve_run_limit",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.harness_versioning.validation.can_validate",
        lambda *_a, **_kw: False,
    )
    monkeypatch.setattr(
        "simulate.services.harness_versioning.assembly.bundle_ready",
        lambda *_a, **_kw: True,
    )
    environment = _environment(user, workspace, storage)
    _suite(environment, _scenarios(20))
    agent_a, runtime_a = _add_agent_version(environment, label="agent-a", tag="a")
    agent_b, runtime_b = _add_agent_version(environment, label="agent-b", tag="b")

    environment.agent_version = agent_a
    environment.save(update_fields=["agent_version", "updated_at"])

    env_version = environment.environment_version
    env_version.agent_version = agent_a
    env_version.save(update_fields=["agent_version", "updated_at"])

    return {
        "user": user,
        "workspace": workspace,
        "environment": environment,
        "agent_a": agent_a,
        "runtime_a": runtime_a,
        "agent_b": agent_b,
        "runtime_b": runtime_b,
        "client": trainer,
    }


def _lock_env(environment, user):
    lock_version(
        environment,
        environment_version_id=environment.environment_version_id,
        suite_version_id=environment.suite_version_id,
        user=user,
    )
    return HarnessLockedVersion.no_workspace_objects.filter(
        environment=environment, unlocked_at__isnull=True
    ).latest("locked_at")


def test_lock_version_records_agent_version_at_lock_time(env_with_two_agents):
    env = env_with_two_agents["environment"]
    user = env_with_two_agents["user"]
    agent_a = env_with_two_agents["agent_a"]

    lock = _lock_env(env, user)

    assert lock.agent_version_id == agent_a.id


def test_start_run_on_old_lock_plays_locked_agent_after_default_changes(
    env_with_two_agents, started
):
    env = env_with_two_agents["environment"]
    user = env_with_two_agents["user"]
    agent_a = env_with_two_agents["agent_a"]
    agent_b = env_with_two_agents["agent_b"]
    client = env_with_two_agents["client"]

    lock = _lock_env(env, user)
    _chat(lock, ENV)

    # Switch the environment's default agent after locking.
    env.agent_version = agent_b
    env.save(update_fields=["agent_version", "updated_at"])

    response = client.post(
        f"{BASE}/runs",
        json.dumps({"env_name": ENV, "policy": POLICY}),
        content_type="application/json",
    )

    assert response.status_code == 201, response.content
    run_id = response.json()["run_id"]
    run = HostedHarnessJob.no_workspace_objects.get(id=run_id)
    assert run.agent_version_id == agent_a.id
    assert len(started) == 1


def test_evaluation_on_old_lock_plays_locked_agent_after_default_changes(
    env_with_two_agents, started
):
    env = env_with_two_agents["environment"]
    user = env_with_two_agents["user"]
    agent_a = env_with_two_agents["agent_a"]
    agent_b = env_with_two_agents["agent_b"]
    client = env_with_two_agents["client"]

    lock = _lock_env(env, user)
    for version in (lock.environment_version, lock.suite_version):
        version.hash_kind = HashKind.TREE_V1
        version.save(update_fields=["hash_kind"])
    _chat(lock, ENV)

    env.agent_version = agent_b
    env.save(update_fields=["agent_version", "updated_at"])

    response = client.post(
        f"{BASE}/evaluations",
        json.dumps(
            {
                "env_name": ENV,
                "checkpoint_id": "ckpt-1",
                "mode": "hosted_agent",
                "policy": POLICY,
            }
        ),
        content_type="application/json",
    )

    assert response.status_code == 202, response.content
    evaluation = RlEvaluation.no_workspace_objects.get(
        id=response.json()["evaluation_id"]
    )
    assert evaluation.run.agent_version_id == agent_a.id


def test_built_lock_bundle_key_and_sealed_pair_use_locked_agent_after_default_changes(
    env_with_two_agents, storage
):
    env = env_with_two_agents["environment"]
    user = env_with_two_agents["user"]
    runtime_a = env_with_two_agents["runtime_a"]
    runtime_b = env_with_two_agents["runtime_b"]
    agent_b = env_with_two_agents["agent_b"]

    lock = _lock_env(env, user)
    for version in (lock.environment_version, lock.suite_version):
        version.hash_kind = HashKind.TREE_V1
        version.save(update_fields=["hash_kind"])

    # Give runtime_a a ready assembled bundle and record a kept pair for agent_a.
    key_a = assembly.bundle_key(
        runtime_a, lock.environment_version, lock.suite_version
    )
    key_b = assembly.bundle_key(
        runtime_b, lock.environment_version, lock.suite_version
    )
    assert key_a != key_b

    pair_key = archives.pair_key(env.organization_id, env.id, b"pair-bytes")
    storage.objects[pair_key] = b"pair-bytes"
    pair_name = f"{lock.environment_version_id}:{lock.suite_version_id}"
    env.payload = {
        **(env.payload or {}),
        "metadata": {
            **((env.payload or {}).get("metadata") or {}),
            "default_pairs": {
                pair_name: {
                    "key": pair_key,
                    "sealed": True,
                    "agent_version_id": str(lock.agent_version_id),
                }
            },
        },
    }
    env.agent_version = agent_b
    env.save(update_fields=["payload", "agent_version", "updated_at"])

    assert rl_built._bundle_key(lock) == key_a
    pair = rl_built.sealed_pair(lock)
    assert pair is not None
    assert pair.key == pair_key


def test_old_lock_with_null_agent_version_falls_back_to_environment_default(
    env_with_two_agents, started
):
    env = env_with_two_agents["environment"]
    user = env_with_two_agents["user"]
    agent_b = env_with_two_agents["agent_b"]
    runtime_b = env_with_two_agents["runtime_b"]
    client = env_with_two_agents["client"]

    lock = _lock_env(env, user)
    _chat(lock, ENV)

    # Simulate an older lock with agent_version=None.
    HarnessLockedVersion.no_workspace_objects.filter(id=lock.id).update(
        agent_version=None
    )
    lock.refresh_from_db()
    assert lock.agent_version_id is None

    env.agent_version = agent_b
    env.save(update_fields=["agent_version", "updated_at"])

    assert rl_built._bundle_key(lock) == assembly.bundle_key(
        runtime_b, lock.environment_version, lock.suite_version
    )

    response = client.post(
        f"{BASE}/runs",
        json.dumps({"env_name": ENV, "policy": POLICY}),
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    run_id = response.json()["run_id"]
    run = HostedHarnessJob.no_workspace_objects.get(id=run_id)
    assert run.agent_version_id == agent_b.id


def test_migration_0167_leaves_existing_locks_null_and_working(
    env_with_two_agents, started
):
    env = env_with_two_agents["environment"]
    user = env_with_two_agents["user"]
    agent_b = env_with_two_agents["agent_b"]
    runtime_b = env_with_two_agents["runtime_b"]
    client = env_with_two_agents["client"]

    migration_mod = importlib.import_module(
        "simulate.migrations.0167_harness_locked_version_agent_version"
    )
    assert not hasattr(migration_mod, "backfill_locked_agent_version")
    assert len(migration_mod.Migration.operations) == 1
    op = migration_mod.Migration.operations[0]
    assert isinstance(op, migrations.AddField)
    assert op.model_name == "harnesslockedversion"
    assert op.name == "agent_version"
    assert op.field.null is True

    # Existing locks created before 0167 remain null and fall back to env.agent_version.
    lock = _lock_env(env, user)
    _chat(lock, ENV)
    HarnessLockedVersion.no_workspace_objects.filter(id=lock.id).update(
        agent_version=None
    )
    lock.refresh_from_db()
    assert lock.agent_version_id is None

    env.agent_version = agent_b
    env.save(update_fields=["agent_version", "updated_at"])

    assert rl_built._bundle_key(lock) == assembly.bundle_key(
        runtime_b, lock.environment_version, lock.suite_version
    )
    response = client.post(
        f"{BASE}/runs",
        json.dumps({"env_name": ENV, "policy": POLICY}),
        content_type="application/json",
    )
    assert response.status_code == 201, response.content
    run = HostedHarnessJob.no_workspace_objects.get(id=response.json()["run_id"])
    assert run.agent_version_id == agent_b.id


def test_serve_secrets_uses_locked_agent_version_after_default_changes(
    env_with_two_agents, monkeypatch
):
    env = env_with_two_agents["environment"]
    user = env_with_two_agents["user"]
    agent_a = env_with_two_agents["agent_a"]
    runtime_a = env_with_two_agents["runtime_a"]
    agent_b = env_with_two_agents["agent_b"]

    runtime_a.credential_names = ["OPENAI_API_KEY"]
    runtime_a.save(update_fields=["credential_names", "updated_at"])

    payload = dict(env.payload or {})
    agent_payload = dict(payload.get("agent") or {})
    agent_payload["secret_refs"] = {
        "OPENAI_API_KEY": {
            "manager": "platform-vault",
            "key": "agent-version:OPENAI_API_KEY",
            "purpose": "target_provider",
        },
    }
    payload["agent"] = agent_payload
    env.payload = payload
    env.save(update_fields=["payload", "updated_at"])

    lock = _lock_env(env, user)

    env.agent_version = agent_b
    env.save(update_fields=["agent_version", "updated_at"])

    monkeypatch.setattr(
        "simulate.services.harness_agent_versions._version_values",
        lambda _org_id, version_id: {
            "OPENAI_API_KEY": f"secret-for-{version_id}",
        },
    )

    assert rl_built.serve_secrets(lock) == {
        "OPENAI_API_KEY": {
            "purpose": "target_provider",
            "value": f"secret-for-{agent_a.id}",
        }
    }

    # Unpinned (older null) lock falls back to the environment's current default.
    HarnessLockedVersion.no_workspace_objects.filter(id=lock.id).update(
        agent_version=None
    )
    lock.refresh_from_db()
    assert rl_built.serve_secrets(lock) == {
        "OPENAI_API_KEY": {
            "purpose": "target_provider",
            "value": f"secret-for-{agent_b.id}",
        }
    }


def test_serve_secrets_uses_pinned_agent_aliases_when_alias_sets_disjoint(
    env_with_two_agents, monkeypatch
):
    env = env_with_two_agents["environment"]
    user = env_with_two_agents["user"]
    agent_a = env_with_two_agents["agent_a"]
    runtime_a = env_with_two_agents["runtime_a"]
    agent_b = env_with_two_agents["agent_b"]
    runtime_b = env_with_two_agents["runtime_b"]

    runtime_a.credential_names = ["PINNED_ONLY_KEY", "SHARED_KEY"]
    runtime_a.save(update_fields=["credential_names", "updated_at"])
    runtime_b.credential_names = ["DEFAULT_ONLY_KEY", "SHARED_KEY"]
    runtime_b.save(update_fields=["credential_names", "updated_at"])

    lock = _lock_env(env, user)

    # Move the environment's default agent and payload secret_refs to agent_b.
    payload = dict(env.payload or {})
    agent_payload = dict(payload.get("agent") or {})
    agent_payload["secret_refs"] = {
        "DEFAULT_ONLY_KEY": {
            "manager": "platform-vault",
            "key": "agent-version:DEFAULT_ONLY_KEY",
            "purpose": "target_provider",
        },
        "SHARED_KEY": {
            "manager": "platform-vault",
            "key": "agent-version:SHARED_KEY",
            "purpose": "target_provider",
        },
    }
    payload["agent"] = agent_payload
    env.payload = payload
    env.agent_version = agent_b
    env.save(update_fields=["payload", "agent_version", "updated_at"])

    def _fake_version_values(_org_id, version_id):
        if version_id == agent_a.id:
            return {
                "PINNED_ONLY_KEY": "pinned-only-val",
                "SHARED_KEY": "shared-pinned-val",
            }
        return {
            "DEFAULT_ONLY_KEY": "default-only-val",
            "SHARED_KEY": "shared-default-val",
        }

    monkeypatch.setattr(
        "simulate.services.harness_agent_versions._version_values",
        _fake_version_values,
    )

    assert rl_built.serve_secrets(lock) == {
        "PINNED_ONLY_KEY": {
            "purpose": "target_provider",
            "value": "pinned-only-val",
        },
        "SHARED_KEY": {
            "purpose": "target_provider",
            "value": "shared-pinned-val",
        },
    }


def test_deleting_locked_agent_version_is_restricted(env_with_two_agents):
    env = env_with_two_agents["environment"]
    user = env_with_two_agents["user"]
    agent_a = env_with_two_agents["agent_a"]

    _lock_env(env, user)

    with pytest.raises(RestrictedError):
        AgentVersion._base_manager.filter(id=agent_a.id).delete()


def test_deleting_environment_with_pinned_lock_cascades(env_with_two_agents):
    env = env_with_two_agents["environment"]
    user = env_with_two_agents["user"]

    lock = _lock_env(env, user)

    HostedHarnessJob._base_manager.filter(environment=env).delete()
    HostedHarnessJob._base_manager.filter(id=env.id).delete()

    assert not HarnessLockedVersion._base_manager.filter(id=lock.id).exists()


def test_deleting_organization_with_pinned_lock_cascades(env_with_two_agents):
    from accounts.models import AuditLog, Organization

    env = env_with_two_agents["environment"]
    user = env_with_two_agents["user"]
    org_id = env.organization_id

    lock = _lock_env(env, user)

    Organization.objects.filter(id=org_id).delete()
    # Signal handlers may emit an audit-log row referencing the deleted org;
    # clear it so deferred FK constraint checks at test teardown pass.
    AuditLog._base_manager.filter(organization_id=org_id).delete()

    assert not HarnessLockedVersion._base_manager.filter(id=lock.id).exists()
