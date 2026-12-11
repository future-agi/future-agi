"""trajectory_seen_reset against the test Redis (a private database index)."""

from __future__ import annotations

import ast
import io
import os
import re
from pathlib import Path

import pytest
from django.core.management import call_command
from django.test import override_settings

from tracer.services.trajectory_seen_contract import (
    BUDGET_LEDGER_KEY,
    BUDGET_WITNESS_KEY,
    EMPTY_BUDGET_LEDGER,
    EMPTY_BUDGET_WITNESS,
    EPOCH_KEY,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
# Written by collectors that enforce the reuse bound; not a seen set.
CONTRACT_KEY = "traj:contract:v2"


@pytest.fixture
def reset_redis_url():
    import redis

    base = os.environ.get("REDIS_URL", "redis://localhost:16379/0")
    url = base.rsplit("/", 1)[0] + "/14"
    client = redis.Redis.from_url(url, decode_responses=True, socket_timeout=5)
    try:
        client.ping()
    except Exception as exc:
        pytest.skip(f"test Redis unavailable: {exc!r}")
    client.flushdb()
    try:
        yield url, client
    finally:
        client.flushdb()
        client.close()


def test_trajectory_seen_reset_changes_epoch_and_removes_only_traj_seen_keys(
    reset_redis_url,
):
    url, client = reset_redis_url
    seen = [
        "traj:seen:v2:11111111-1111-1111-1111-111111111111:e1:sess:7",
        "traj:seen:22222222-2222-2222-2222-222222222222:__project__",
    ] + [f"traj:seen:bulk:{n}" for n in range(1200)]
    for key in seen:
        client.sadd(key, "h")
    client.set(EPOCH_KEY, "old-epoch")
    client.set(CONTRACT_KEY, "1")
    client.set("usage:events:marker", "keep")
    client.set("traj:other", "keep")

    out = io.StringIO()
    # The command always uses FI_TRAJECTORY_SEEN_REDIS_DB, not REDIS_URL's.
    with override_settings(REDIS_URL=url, FI_TRAJECTORY_SEEN_REDIS_DB=14):
        call_command("trajectory_seen_reset", stdout=out)

    assert not any(client.exists(key) for key in seen)
    epoch = client.get(EPOCH_KEY)
    assert epoch and epoch != "old-epoch"
    assert client.get(CONTRACT_KEY) == "1"
    assert client.get("usage:events:marker") == "keep"
    assert client.get("traj:other") == "keep"
    assert f"removed {len(seen)} seen-set keys" in out.getvalue()
    # Counts only: no key name or epoch token is printed.
    assert "traj:" not in out.getvalue() and epoch not in out.getvalue()


def test_reset_acts_on_the_seen_stores_own_redis(reset_redis_url):
    """With FI_TRAJECTORY_SEEN_REDIS_URL the reset clears the store's own
    Redis and leaves the collectors' shared Redis alone."""
    import redis

    url, client = reset_redis_url
    shared_url = url.rsplit("/", 1)[0] + "/15"
    shared = redis.Redis.from_url(shared_url, decode_responses=True, socket_timeout=5)
    shared.flushdb()
    try:
        client.sadd("traj:seen:own:1", "h")
        client.set(EPOCH_KEY, "old-epoch")
        shared.sadd("traj:seen:shared:1", "h")
        shared.set(EPOCH_KEY, "shared-epoch")
        out = io.StringIO()
        with override_settings(
            REDIS_URL=shared_url,
            FI_TRAJECTORY_SEEN_REDIS_DB=15,
            FI_TRAJECTORY_SEEN_REDIS_URL=url,
        ):
            call_command("trajectory_seen_reset", stdout=out)
        assert not client.exists("traj:seen:own:1")
        assert client.get(EPOCH_KEY) not in (None, "old-epoch")
        assert shared.exists("traj:seen:shared:1")
        assert shared.get(EPOCH_KEY) == "shared-epoch"
        assert "removed 1 seen-set keys" in out.getvalue()
    finally:
        shared.flushdb()
        shared.close()


def _run_reset(url):
    out = io.StringIO()
    with override_settings(REDIS_URL=url, FI_TRAJECTORY_SEEN_REDIS_DB=14):
        call_command("trajectory_seen_reset", stdout=out)
    return out.getvalue()


def test_reset_on_empty_redis_creates_the_epoch_with_an_empty_ledger(
    reset_redis_url,
):
    """Without the ledger a collector refuses every shared seen write."""
    url, client = reset_redis_url
    _run_reset(url)
    assert client.get(EPOCH_KEY)
    assert client.get(BUDGET_LEDGER_KEY) == EMPTY_BUDGET_LEDGER
    assert client.get(BUDGET_WITNESS_KEY) == EMPTY_BUDGET_WITNESS
    # The collector rejects a ledger record that carries a TTL.
    assert client.ttl(BUDGET_LEDGER_KEY) == -1
    assert client.ttl(BUDGET_WITNESS_KEY) == -1


def test_reset_keeps_an_existing_ledger(reset_redis_url):
    """Reservations of writes in flight survive the epoch change."""
    url, client = reset_redis_url
    client.set(EPOCH_KEY, "old-epoch")
    client.set(BUDGET_LEDGER_KEY, "1;30000:704")
    client.set(BUDGET_WITNESS_KEY, "704")
    _run_reset(url)
    epoch = client.get(EPOCH_KEY)
    assert epoch and epoch != "old-epoch"
    assert client.get(BUDGET_LEDGER_KEY) == "1;30000:704"
    assert client.get(BUDGET_WITNESS_KEY) == "704"


def test_reset_never_creates_a_ledger_beside_an_existing_epoch(reset_redis_url):
    """A ledger missing beside a live epoch is not re-created by the reset.

    Writers may hold reservations the lost ledger recorded, so an empty ledger
    would grant headroom they already use. Collectors keep refusing shared
    writes until the whole namespace is cleared (fi-collector/config/
    seen-budget.md).
    """
    url, client = reset_redis_url
    client.set(EPOCH_KEY, "old-epoch")
    _run_reset(url)
    assert client.get(EPOCH_KEY) != "old-epoch"
    assert not client.exists(BUDGET_LEDGER_KEY, BUDGET_WITNESS_KEY)


def test_standalone_restore_needs_no_seen_reset():
    """The updater's Standalone restore does not call trajectory_seen_reset.

    That is safe only while Standalone Redis keeps nothing on disk (a restart
    empties the seen sets), Redis is not a restored domain, and the restore
    runs with the app container stopped. If any of these changes, the restore
    path must call the reset.
    """
    start = (REPO_ROOT / "deploy/standalone/bin/start").read_text()
    redis_conf = re.search(r"redis\.conf <<EOF\n(.*?)\nEOF", start, re.S)
    assert redis_conf, "standalone start no longer writes redis.conf inline"
    lines = {line.strip() for line in redis_conf.group(1).splitlines()}
    assert 'save ""' in lines and "appendonly no" in lines

    contracts = (REPO_ROOT / "deploy/update/contracts.py").read_text()
    domains = re.search(r"PERSISTENT_DOMAINS = \(([^)]*)\)", contracts)
    assert domains and "redis" not in domains.group(1)

    restore = (REPO_ROOT / "deploy/update/standalone_restore.py").read_text()
    # The restore stops every recorded container, then checks that nothing
    # still uses a volume, before it writes any volume back.
    methods = {
        node.name: node
        for cls in ast.parse(restore).body
        if isinstance(cls, ast.ClassDef) and cls.name == "StandaloneRestore"
        for node in cls.body
        if isinstance(node, ast.FunctionDef)
    }

    def calls(name):
        return {
            node.func.attr
            for node in ast.walk(methods[name])
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }

    assert {"command", "assert_no_running_consumers"} <= calls("quiesce_attempt")
    assert "'stop'" in ast.get_source_segment(restore, methods["quiesce_attempt"])
    assert "assert_no_running_consumers" in calls("restore_volumes")
