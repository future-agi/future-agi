"""trajectory_seen_reset against the test Redis (a private database index)."""

from __future__ import annotations

import ast
import io
import json
import os
import re
import time
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings

from tracer.management.commands import trajectory_seen_reset as reset_command
from tracer.services.trajectory_seen_contract import (
    BUDGET_LEDGER_KEY,
    BUDGET_WITNESS_KEY,
    EMPTY_BUDGET_LEDGER,
    EMPTY_BUDGET_WITNESS,
    EPOCH_KEY,
    STORE_ID_KEY,
    STORE_LAST_KEY,
    STORE_LOCATION_KEY,
)
from tracer.tests.trajectory_ops_support import FakeRedis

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


def _collectors_name(shared, store_id, *, running=True):
    """The collectors named ``store_id``: a fresh field while they run, and
    the last named store, which outlives their shutdown."""
    if running:
        body = {"store": store_id, "written_at": int(time.time())}
        shared.hset(STORE_LOCATION_KEY, "collector-0", json.dumps(body))
    shared.set(STORE_LAST_KEY, store_id)


def test_reset_acts_on_the_seen_stores_own_redis(reset_redis_url, monkeypatch):
    """With FI_TRAJECTORY_SEEN_REDIS_URL the reset clears the store's own
    Redis (the test Redis here) and only reads the collectors' Redis, where
    they name that store."""
    url, client = reset_redis_url
    client.sadd("traj:seen:own:1", "h")
    client.set(EPOCH_KEY, "old-epoch")
    client.set(STORE_ID_KEY, "store-a")
    shared = FakeRedis()
    _collectors_name(shared, "store-a")
    shared.calls.clear()  # only the reset's own calls on the collectors' Redis
    monkeypatch.setattr(reset_command, "open_seen_redis", lambda: shared)
    out = io.StringIO()
    with override_settings(FI_TRAJECTORY_SEEN_REDIS_URL=url):
        call_command("trajectory_seen_reset", stdout=out)
    assert not client.exists("traj:seen:own:1")
    assert client.get(EPOCH_KEY) not in (None, "old-epoch")
    assert client.get(STORE_ID_KEY) == "store-a"
    assert shared.calls == ["hgetall", "get"] and shared.closed
    assert "removed 1 seen-set keys" in out.getvalue()
    assert "db=14 (verified: the running collectors name it)" in out.getvalue()


@pytest.mark.parametrize("running", [True, False])
@pytest.mark.parametrize("separate", [True, False])
def test_reset_refuses_a_store_the_collectors_do_not_use(
    reset_redis_url, monkeypatch, separate, running
):
    """It changes nothing when the collectors name another store: their own
    Redis (no setting here) or another one (a setting here), whether they
    run or are stopped, as the restore runbook has them."""
    url, client = reset_redis_url
    client.sadd("traj:seen:own:1", "h")
    client.set(EPOCH_KEY, "old-epoch")
    client.set(STORE_ID_KEY, "store-a")
    if separate:
        shared = FakeRedis()
        _collectors_name(shared, "store-b", running=running)
        monkeypatch.setattr(reset_command, "open_seen_redis", lambda: shared)
        settings = {"FI_TRAJECTORY_SEEN_REDIS_URL": url}
    else:
        # The collectors' Redis is the one this backend would reset.
        _collectors_name(client, "store-b", running=running)
        settings = {
            "REDIS_URL": url,
            "FI_TRAJECTORY_SEEN_REDIS_DB": 14,
            "FI_TRAJECTORY_SEEN_REDIS_URL": "",
        }
    with (
        override_settings(**settings),
        pytest.raises(CommandError, match="seen_store_location_mismatch"),
    ):
        call_command("trajectory_seen_reset", stdout=io.StringIO())
    assert client.exists("traj:seen:own:1")
    assert client.get(EPOCH_KEY) == "old-epoch"


def test_reset_verified_by_the_last_store_with_the_collectors_stopped(
    reset_redis_url, monkeypatch
):
    """The restore runbook stops the collectors first: the last store they
    named is the one reset."""
    url, client = reset_redis_url
    client.sadd("traj:seen:own:1", "h")
    client.set(STORE_ID_KEY, "store-a")
    shared = FakeRedis()
    _collectors_name(shared, "store-a", running=False)
    monkeypatch.setattr(reset_command, "open_seen_redis", lambda: shared)
    out = io.StringIO()
    with override_settings(FI_TRAJECTORY_SEEN_REDIS_URL=url):
        call_command("trajectory_seen_reset", stdout=out)
    assert not client.exists("traj:seen:own:1")
    assert "(verified: the last store a collector named)" in out.getvalue()


CHECK_SETTING = (
    "check that FI_TRAJECTORY_SEEN_REDIS_URL names the Redis of the collectors' "
    "FI_TRAJECTORY_SEEN_REDIS_ADDR, or unset both, and run it again"
)
GATE_CLOSED = "close the gate (trajectory_store_gate --close)"
# What each refusal must tell the operator, by (code, basis).
REFUSAL_ADVICE = {
    ("seen_store_location_mismatch", "fresh"): ("running collectors", CHECK_SETTING),
    ("seen_store_location_mismatch", "last"): (
        "last named",
        CHECK_SETTING,
        GATE_CLOSED,
    ),
    ("seen_store_has_no_id", "fresh"): (
        "no seen-store id",
        CHECK_SETTING,
        "they name it again within a minute",
    ),
    ("seen_store_has_no_id", "last"): (
        "no seen-store id",
        CHECK_SETTING,
        GATE_CLOSED,
    ),
    ("seen_store_location_unverified", "none"): (
        CHECK_SETTING,
        "trajectory_store_gate --status reports",
        GATE_CLOSED,
    ),
    ("seen_store_location_split", "fresh"): ("repoint in progress",),
    ("seen_store_id_unreadable", "fresh"): ("could not read its own",),
    ("seen_store_location_unreadable", "none"): ("could not be read",),
}


@pytest.mark.parametrize("key", sorted(REFUSAL_ADVICE))
def test_every_refusal_has_its_own_advice(key):
    text = reset_command._refusal(*key)
    for phrase in REFUSAL_ADVICE[key]:
        assert phrase in text, key


def test_every_refusal_text_is_pinned_and_no_other_exists():
    assert set(reset_command._REFUSED) == set(REFUSAL_ADVICE)
    with pytest.raises(KeyError):
        reset_command._refusal("seen_store_location_split", "last")


def test_reset_refuses_an_unusable_store_url(monkeypatch):
    def bad_url():
        raise ValueError("unusable URL")

    shared = FakeRedis()
    monkeypatch.setattr(reset_command, "open_seen_redis", lambda: shared)
    monkeypatch.setattr(reset_command, "open_separate_seen_redis", bad_url)
    with pytest.raises(CommandError, match="FI_TRAJECTORY_SEEN_REDIS_URL is not a"):
        call_command("trajectory_seen_reset", stdout=io.StringIO())
    assert shared.closed and shared.calls == []


@pytest.mark.parametrize(
    ("case", "separate", "running"),
    [
        # The backend has no setting while the collectors use a store of
        # their own: the reset would act on the collectors' Redis.
        ("backend unset", False, True),
        ("backend unset, collectors stopped", False, False),
        # The backend names another Redis, or another database of the
        # collectors' store Redis, after a restore with the collectors down.
        ("another Redis", True, True),
        ("another database", True, False),
    ],
)
def test_reset_on_a_redis_the_collectors_never_used_gives_the_setting_advice(
    reset_redis_url, monkeypatch, case, separate, running
):
    """A Redis the collectors never used holds no store id. The refusal
    leads with the setting to check, never with "start the collectors" alone,
    and changes nothing."""
    url, client = reset_redis_url
    client.sadd("traj:seen:own:1", "h")
    client.set(EPOCH_KEY, "old-epoch")
    if separate:
        shared = FakeRedis()
        _collectors_name(shared, "store-b", running=running)
        monkeypatch.setattr(reset_command, "open_seen_redis", lambda: shared)
        settings = {"FI_TRAJECTORY_SEEN_REDIS_URL": url}
    else:
        _collectors_name(client, "store-b", running=running)
        settings = {
            "REDIS_URL": url,
            "FI_TRAJECTORY_SEEN_REDIS_DB": 14,
            "FI_TRAJECTORY_SEEN_REDIS_URL": "",
        }
    with (
        override_settings(**settings),
        pytest.raises(CommandError) as refused,
    ):
        call_command("trajectory_seen_reset", stdout=io.StringIO())
    message = str(refused.value)
    assert "seen_store_has_no_id" in message, case
    assert CHECK_SETTING in message, case
    # With the collectors stopped, naming the store again takes the gate
    # closed first, or they would write against seen sets not yet reset.
    assert ("trajectory_store_gate --close" in message) is not running, case
    assert client.exists("traj:seen:own:1")
    assert client.get(EPOCH_KEY) == "old-epoch"


@pytest.mark.parametrize(
    ("names", "code", "advice"),
    [
        (("",), "seen_store_id_unreadable", "could not read its own seen store's id"),
        (("store-a", "store-b"), "seen_store_location_split", "repoint in progress"),
    ],
)
def test_reset_refusal_texts_for_running_collectors(
    reset_redis_url, monkeypatch, names, code, advice
):
    url, client = reset_redis_url
    client.sadd("traj:seen:own:1", "h")
    client.set(STORE_ID_KEY, "store-a")
    shared = FakeRedis()
    for n, name in enumerate(names):
        body = {"store": name, "written_at": int(time.time())}
        shared.hset(STORE_LOCATION_KEY, f"collector-{n}", json.dumps(body))
    monkeypatch.setattr(reset_command, "open_seen_redis", lambda: shared)
    with (
        override_settings(FI_TRAJECTORY_SEEN_REDIS_URL=url),
        pytest.raises(CommandError, match=f"{code}: .*{re.escape(advice)}"),
    ):
        call_command("trajectory_seen_reset", stdout=io.StringIO())
    assert client.exists("traj:seen:own:1")


@pytest.mark.parametrize("separate", [True, False])
def test_reset_with_no_store_ever_named(reset_redis_url, monkeypatch, separate):
    """Collectors of an earlier release name no store. A separate Redis is
    then refused, since nothing shows it is theirs; the collectors' own
    Redis is reset, unverified."""
    url, client = reset_redis_url
    client.sadd("traj:seen:own:1", "h")
    out = io.StringIO()
    if separate:
        monkeypatch.setattr(reset_command, "open_seen_redis", FakeRedis)
        settings = {"FI_TRAJECTORY_SEEN_REDIS_URL": url}
    else:
        settings = {
            "REDIS_URL": url,
            "FI_TRAJECTORY_SEEN_REDIS_DB": 14,
            "FI_TRAJECTORY_SEEN_REDIS_URL": "",
        }
    with override_settings(**settings):
        if separate:
            with pytest.raises(CommandError, match="seen_store_location_unverified"):
                call_command("trajectory_seen_reset", stdout=out)
        else:
            call_command("trajectory_seen_reset", stdout=out)
    assert bool(client.exists("traj:seen:own:1")) is separate
    if not separate:
        assert "(unverified: no collector named a store)" in out.getvalue()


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


def test_trajectory_seen_reset_prints_target_without_credentials(reset_redis_url):
    url, _client = reset_redis_url
    output = _run_reset(url)
    assert "redis=" in output
    assert "db=14" in output


def test_trajectory_seen_reset_dry_run_leaves_redis_untouched(reset_redis_url):
    url, client = reset_redis_url
    client.set(EPOCH_KEY, "old-epoch")
    client.sadd("traj:seen:v2:11111111-1111-1111-1111-111111111111:e1:s:1", "h")
    client.sadd("traj:seen:v2:11111111-1111-1111-1111-111111111111:e1:s:2", "h")

    out = io.StringIO()
    with override_settings(REDIS_URL=url, FI_TRAJECTORY_SEEN_REDIS_DB=14):
        call_command("trajectory_seen_reset", "--dry-run", stdout=out)

    text = out.getvalue()
    assert "Dry run" in text
    assert "redis=" in text and "db=14" in text
    assert "remove 2 seen-set keys" in text
    assert client.get(EPOCH_KEY) == "old-epoch"
    assert client.exists("traj:seen:v2:11111111-1111-1111-1111-111111111111:e1:s:1")
    assert client.exists("traj:seen:v2:11111111-1111-1111-1111-111111111111:e1:s:2")
    assert not client.exists(BUDGET_LEDGER_KEY, BUDGET_WITNESS_KEY)
