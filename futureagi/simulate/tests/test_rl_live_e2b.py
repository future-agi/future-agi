"""Live: an outside trainer trains on a copy of a sealed environment, on real E2B sandboxes.

Opt-in and costly: set RL_LIVE_E2B=1, the E2B and AgentCC settings, ALK_HOSTED_SOURCE_OVERLAY
(the ALK `src` the sandbox runs), RL_LIVE_SEALED (a sealed environment: `environment/` and
`suite/`), RL_LIVE_ALK_PYTHON + RL_LIVE_TRAINER (the trainer's interpreter and script), and
optionally RL_LIVE_SCALE (episodes run at once). Nothing is faked between the trainer and the
sandbox: Platform serves over HTTP, and the boot Temporal would run runs on a thread here.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path

import pytest
from django.core.servers.basehttp import ThreadedWSGIServer
from django.db import connection

from simulate.models import HarnessLockedVersion, RlSession
from simulate.services import rl_sessions
from simulate.services.harness_releases import (
    create_hosted_agent_composition,
    register_release,
)
from simulate.services.harness_versioning.locked_versions import (
    lock_version,
    locked_version_splits,
)
from simulate.services.harness_versioning.versions import default_pair
from simulate.tests.test_rl_front_door import _key

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("RL_LIVE_E2B") != "1", reason="live: spends E2B and model calls"
    ),
    pytest.mark.django_db(transaction=True),
]

ROOT = "/simulate/api/rl/v1"

# The test server queues 5 connections by default, too few for 20 trainers opening at once; a
# deployment's server is not this one.
ThreadedWSGIServer.request_queue_size = 64


@pytest.fixture
def served(settings, storage, user, workspace, monkeypatch):
    """A copy of the sealed environment, locked, as an organization trains on it."""
    assert settings.HOSTED_SANDBOX_PROVIDER == "e2b"
    settings.HARNESS_VERSIONING_ENABLED = True
    sealed = Path(os.environ["RL_LIVE_SEALED"])
    environment, suite = register_release(
        sealed / "environment", sealed / "suite", organization=None
    )
    copy = create_hosted_agent_composition(
        workspace.organization,
        workspace,
        suite=suite,
        name="Desk",
        instructions="Help customers.",
        model="vertex_ai/gemini-3.7-flash",
        idempotency_key="rl-live",
    )
    pair = default_pair(copy)
    lock_version(
        copy,
        environment_version_id=pair.environment.id,
        suite_version_id=pair.suite.id,
        user=user,
    )

    def boot(session_id):
        try:
            rl_sessions.boot(session_id)
        finally:
            connection.close()

    monkeypatch.setattr(
        "simulate.tasks.rl_sessions.boot_rl_session.apply_async",
        lambda args, **_: threading.Thread(
            target=boot, args=(args[0],), daemon=True
        ).start(),
    )
    return environment, HarnessLockedVersion.no_workspace_objects.get(environment=copy)


def _train(live_server, environment, key, runs, parallel):
    job = {
        "base": live_server.url + ROOT,
        "env": environment.name,
        "key": key.api_key,
        "secret": key.secret_key,
        "parallel": parallel,
        "runs": runs,
    }
    done = subprocess.run(
        [os.environ["RL_LIVE_ALK_PYTHON"], os.environ["RL_LIVE_TRAINER"]],
        input=json.dumps(job),
        capture_output=True,
        text=True,
        timeout=3600,
        env={**os.environ, "PYTHONPATH": os.environ["ALK_HOSTED_SOURCE_OVERLAY"]},
    )
    lines = [json.loads(line) for line in done.stdout.splitlines() if line.strip()]
    assert lines, done.stderr[-2000:]
    return lines


def test_a_trainer_trains_on_real_sandboxes(live_server, served, user, workspace):
    environment, lock = served
    key = _key(workspace.organization, workspace, user, "rl_trainer")
    train = sorted(
        name
        for name, split in locked_version_splits(lock.id).splits.items()
        if split == "train"
    )
    sealed = Path(os.environ["RL_LIVE_SEALED"])
    solution = json.loads(
        (
            sealed
            / "suite"
            / "scenarios"
            / train[0].replace("-", "_")
            / "scenario.json"
        ).read_text()
    )["solution"]

    scale = int(os.environ.get("RL_LIVE_SCALE") or 0)
    runs = [{"index": 0, "solution": solution}]
    runs += [{"index": index % len(train)} for index in range(1, scale)]
    lines = _train(live_server, environment, key, runs, parallel=max(1, scale))

    report = {
        "environment": environment.name,
        "train_tasks": len(train),
        "first_task": train[0],
        "episodes": lines,
        "sweep": rl_sessions.sweep_sessions(),
        "sessions": list(
            RlSession.no_workspace_objects.values(
                "state",
                "failure",
                "created_at",
                "boot_started_at",
                "ended_at",
                "expires_at",
                "provider_ref",
            )
        ),
        "sandboxes_left": RlSession.no_workspace_objects.filter(
            sandbox_deleted_at__isnull=True
        )
        .exclude(provider_ref="")
        .count(),
    }
    out = os.environ.get("RL_LIVE_OUT")
    if out:
        Path(out).write_text(json.dumps(report, indent=2, default=str))
    summary = lines[-1]
    assert summary["errors"] == 0, report
    assert summary["graded"] >= 1, report
