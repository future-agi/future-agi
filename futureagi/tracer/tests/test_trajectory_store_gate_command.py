"""``manage.py trajectory_store_gate``: the operator key collectors dedup on.

The two named proofs run on a private ClickHouse 25.3 database probed on its
own client (the readers' probe): before 040, ``--open`` refuses and writes no
key; with 040, ``--open`` sets the key and ``--close`` deletes it. The other
cases script the probe and Redis: they pin each precondition and show that
``--close`` needs nothing but Redis.
"""

from __future__ import annotations

import io
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings

from tracer.management.commands import trajectory_store_gate as command
from tracer.services import trajectory_gate
from tracer.services.clickhouse.v2.trajectory_hydration import (
    client_read_state_probe,
    reset_read_state_cache,
)
from tracer.services.trajectory_gate import CONTRACT_KEY
from tracer.services.trajectory_seen_contract import (
    STORE_ID_KEY,
    STORE_LAST_KEY,
    STORE_LOCATION_KEY,
)
from tracer.tests.trajectory_ops_support import (
    FakeRedis,
    contract_field,
    owned_schema_database,
)
from tracer.tests.trajectory_read_state_support import SchemaProbe

GATE_KEY = "fi:trajectory:dedup_allowed"


@pytest.fixture(autouse=True)
def _clean_state():
    # CI pins the read flag to false for the rest of the suite; these cases
    # start from the default (auto) and set it themselves where it matters.
    reset_read_state_cache()
    with override_settings(FI_TRAJECTORY_STORE_READ_ENABLED=None):
        yield
    reset_read_state_cache()


def _redis_with_writers(*writers: tuple[str, dict]) -> FakeRedis:
    redis = FakeRedis()
    for name, kwargs in writers:
        redis.hset(CONTRACT_KEY, name, contract_field(name, **kwargs))
    return redis


def _run(monkeypatch, redis, probe, *args) -> dict:
    monkeypatch.setattr(command, "open_seen_redis", lambda: redis)
    monkeypatch.setattr(trajectory_gate, "backend_read_probe", lambda: probe)
    monkeypatch.setattr(command, "_hosted_production", lambda: False)
    out = io.StringIO()
    try:
        call_command("trajectory_store_gate", *args, stdout=out)
    finally:
        output = out.getvalue().strip()
    return json.loads(output.splitlines()[-1]) if output else {}


def _refused(monkeypatch, redis, probe, *args) -> dict:
    out = io.StringIO()
    monkeypatch.setattr(command, "open_seen_redis", lambda: redis)
    monkeypatch.setattr(trajectory_gate, "backend_read_probe", lambda: probe)
    monkeypatch.setattr(command, "_hosted_production", lambda: False)
    with pytest.raises(CommandError, match="not opened"):
        call_command("trajectory_store_gate", *args, stdout=out)
    assert GATE_KEY not in redis.strings, "a refused --open must not write the key"
    return json.loads(out.getvalue().strip().splitlines()[-1])


# --------------------------------------------------------------------------- #
# Live ClickHouse: the readers' own probe decides.
# --------------------------------------------------------------------------- #


@pytest.mark.integration
def test_open_refused_when_read_state_not_ready(monkeypatch):
    """Pre-040 database, fresh contract writers: refused, no key."""
    with owned_schema_database("test_traj_gate_pre_", with_040=False) as (db, http, _):
        probe = client_read_state_probe(http, endpoint=db)
        redis = _redis_with_writers(("collector-0", {}), ("collector-1", {}))
        report = _refused(
            monkeypatch, redis, probe, "--open", "--expect-collectors", "2"
        )
    assert "read_state_not_ready" in report["refusals"]
    assert report["detail"]["columns_exact"] == []
    assert report["detail"]["trajectory_items_present"] is False


@pytest.mark.integration
def test_open_and_close_toggle_key(monkeypatch):
    """040 applied, two fresh writers: --open sets the key, --close deletes
    it, and a second --close is harmless."""
    with owned_schema_database("test_traj_gate_040_", with_040=True) as (db, http, _):
        probe = client_read_state_probe(http, endpoint=db)
        redis = _redis_with_writers(
            ("collector-0", {}), ("collector-1", {"age_s": 3500})
        )
        opened = _run(monkeypatch, redis, probe, "--open", "--expect-collectors", "2")
        assert opened["status"] == "opened", opened
        assert GATE_KEY in redis.strings
        assert json.loads(redis.strings[GATE_KEY])["read_endpoint"] == db

        status = _run(monkeypatch, redis, probe, "--status")
        assert status["detail"]["gate_open"] is True
        assert status["detail"]["read_state_ready"] is True

        closed = _run(monkeypatch, redis, probe, "--close")
        assert closed["status"] == "closed"
        assert closed["detail"] == {"was_open": True, "effective_within_s": 60}
        assert GATE_KEY not in redis.strings
        again = _run(monkeypatch, redis, probe, "--close")
        assert again["detail"]["was_open"] is False


# --------------------------------------------------------------------------- #
# Scripted probe and Redis: each precondition on its own.
# --------------------------------------------------------------------------- #


def test_close_needs_no_clickhouse(monkeypatch):
    """The stop button reads nothing: no probe is built, no ClickHouse call."""
    redis = FakeRedis()
    redis.set(GATE_KEY, "{}")
    redis.calls.clear()

    def no_probe():
        raise AssertionError("--close must not build a ClickHouse probe")

    monkeypatch.setattr(command, "open_seen_redis", lambda: redis)
    monkeypatch.setattr(trajectory_gate, "backend_read_probe", no_probe)
    out = io.StringIO()
    call_command("trajectory_store_gate", "--close", stdout=out)
    assert GATE_KEY not in redis.strings
    assert redis.calls == ["delete"]
    assert redis.closed


def test_open_requires_expect_collectors(monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(command, "open_seen_redis", lambda: redis)
    with pytest.raises(CommandError, match="--expect-collectors"):
        call_command("trajectory_store_gate", "--open")
    with pytest.raises(CommandError, match="at least 1"):
        call_command("trajectory_store_gate", "--open", "--expect-collectors", "0")
    assert not redis.calls


def test_open_refused_when_too_few_or_stale_writers(monkeypatch):
    probe = SchemaProbe().probe
    # One fresh writer of the three pods.
    redis = _redis_with_writers(("collector-0", {}))
    report = _refused(monkeypatch, redis, probe, "--open", "--expect-collectors", "3")
    assert report["refusals"] == ["too_few_contract_writers"]
    # A writer that missed its hourly refresh (75 minutes of slack).
    redis = _redis_with_writers(
        ("collector-0", {}), ("collector-1", {"age_s": 76 * 60})
    )
    report = _refused(monkeypatch, redis, probe, "--open", "--expect-collectors", "1")
    assert report["refusals"] == ["contract_writers_not_valid"]
    stale = [w for w in report["detail"]["contract_writers"] if w["problem"]]
    assert [(w["writer"], w["problem"]) for w in stale] == [("collector-1", "stale")]
    # No contract at all (dedup mode still off on every collector).
    report = _refused(
        monkeypatch, FakeRedis(), probe, "--open", "--expect-collectors", "1"
    )
    assert report["refusals"] == ["too_few_contract_writers"]


def test_open_refused_on_bad_contract_fields(monkeypatch):
    probe = SchemaProbe().probe
    for kwargs, problem in (
        ({"version": 1}, "version"),
        ({"max_reuse_age_s": 49 * 3600}, "reuse_age_out_of_bound"),
    ):
        redis = _redis_with_writers(("collector-0", {}), ("collector-1", kwargs))
        report = _refused(
            monkeypatch, redis, probe, "--open", "--expect-collectors", "1"
        )
        assert report["refusals"] == ["contract_writers_not_valid"]
        assert report["detail"]["contract_writers"][1]["problem"] == problem
    redis = FakeRedis()
    redis.hset(CONTRACT_KEY, "collector-0", "not json")
    report = _refused(monkeypatch, redis, probe, "--open", "--expect-collectors", "1")
    assert "contract_writers_not_valid" in report["refusals"]


def test_open_refused_when_contract_key_is_a_string(monkeypatch):
    """Older fixtures and hand edits set the key to "1": not a contract."""
    redis = FakeRedis()
    redis.set(CONTRACT_KEY, "1")
    report = _refused(
        monkeypatch, redis, SchemaProbe().probe, "--open", "--expect-collectors", "1"
    )
    assert report["refusals"] == ["contract_key_not_a_hash"]


def test_open_refused_with_legacy_seen_keys(monkeypatch):
    """A legacy-layout collector has an unbounded reuse age."""
    redis = _redis_with_writers(("collector-0", {}))
    redis.set("traj:seen:11111111-1111-4111-8111-111111111111:sess", "x")
    report = _refused(
        monkeypatch, redis, SchemaProbe().probe, "--open", "--expect-collectors", "1"
    )
    assert report["refusals"] == ["legacy_seen_keys_present"]


def test_open_refused_on_partial_schema_and_probe_failure(monkeypatch):
    redis = _redis_with_writers(("collector-0", {}))
    partial = SchemaProbe(columns=("input_item_hashes", "output_item_hashes")).probe
    report = _refused(monkeypatch, redis, partial, "--open", "--expect-collectors", "1")
    assert report["refusals"] == ["read_state_not_ready"]
    # The readers' existence-only fallback would answer here; the gate does
    # not use it.
    failing = SchemaProbe(system_error=RuntimeError("no grant")).probe
    report = _refused(monkeypatch, redis, failing, "--open", "--expect-collectors", "1")
    assert report["refusals"] == ["read_probe_failed"]


def test_open_refused_when_readers_are_switched_off(monkeypatch):
    redis = _redis_with_writers(("collector-0", {}))
    probe = SchemaProbe().probe
    with override_settings(FI_TRAJECTORY_STORE_READ_ENABLED=False):
        report = _refused(
            monkeypatch, redis, probe, "--open", "--expect-collectors", "1"
        )
    assert report["refusals"] == ["read_flag_false"]
    with override_settings(FI_TRAJECTORY_HYDRATION_KILL=True):
        report = _refused(
            monkeypatch, redis, probe, "--open", "--expect-collectors", "1"
        )
    assert report["refusals"] == ["hydration_kill_switch_on"]


def test_open_on_hosted_production_needs_the_probe_cluster(monkeypatch):
    redis = _redis_with_writers(("collector-0", {}))
    probe = SchemaProbe().probe
    monkeypatch.setattr(command, "open_seen_redis", lambda: redis)
    monkeypatch.setattr(trajectory_gate, "backend_read_probe", lambda: probe)
    monkeypatch.setattr(command, "_hosted_production", lambda: True)
    out = io.StringIO()
    with override_settings(FI_TRAJECTORY_READ_PROBE_CLUSTER=""):
        with pytest.raises(CommandError, match="probe_cluster_required"):
            call_command(
                "trajectory_store_gate",
                "--open",
                "--expect-collectors",
                "1",
                stdout=out,
            )
    assert GATE_KEY not in redis.strings


def test_open_with_scripted_ready_schema_sets_key(monkeypatch):
    redis = _redis_with_writers(("collector-0", {}))
    report = _run(
        monkeypatch, redis, SchemaProbe().probe, "--open", "--expect-collectors", "1"
    )
    assert report["status"] == "opened"
    body = json.loads(redis.strings[GATE_KEY])
    assert set(body) == {"opened_at", "opened_by", "read_endpoint", "contract_writers"}


# --------------------------------------------------------------------------- #
# A seen store with a Redis of its own (FI_TRAJECTORY_SEEN_REDIS_URL): its
# contract is read there; the gate key stays on the collectors' Redis, so
# --close never depends on the new setting. The collectors name their store
# (traj:store:location on their Redis) and --open refuses any other.
# --------------------------------------------------------------------------- #
def _locate(shared, store, *names, store_id="store-a", age_s=0):
    """``store`` holds ``store_id``; each of ``names`` is one collector's
    location field on ``shared``, ``age_s`` old, and the last one is also
    the last store a collector named, as the collectors write them."""
    if store_id is not None:
        store.set(STORE_ID_KEY, store_id)
    for n, name in enumerate(names):
        body = {"store": name, "written_at": int(time.time()) - age_s}
        shared.hset(STORE_LOCATION_KEY, f"collector-{n}", json.dumps(body))
        shared.set(STORE_LAST_KEY, name)


def test_open_with_a_separate_seen_redis_reads_the_contract_there(monkeypatch):
    shared, store = FakeRedis(), _redis_with_writers(("collector-0", {}))
    _locate(shared, store, "store-a")
    monkeypatch.setattr(command, "open_separate_seen_redis", lambda: store)
    report = _run(
        monkeypatch, shared, SchemaProbe().probe, "--open", "--expect-collectors", "1"
    )
    assert report["status"] == "opened"
    assert report["detail"]["fresh_location_writers"] == 1
    assert GATE_KEY in shared.strings and GATE_KEY not in store.strings
    assert "seen_redis_target" in report and "redis_target" in report
    assert shared.closed and store.closed


def test_open_with_a_separate_seen_redis_ignores_a_contract_left_on_the_shared_one(
    monkeypatch,
):
    """Contract entries written before the store moved do not count."""
    shared, store = _redis_with_writers(("collector-0", {})), FakeRedis()
    _locate(shared, store, "store-a")
    monkeypatch.setattr(command, "open_separate_seen_redis", lambda: store)
    report = _refused(
        monkeypatch, shared, SchemaProbe().probe, "--open", "--expect-collectors", "1"
    )
    assert report["refusals"] == ["too_few_contract_writers"]


@pytest.mark.parametrize("where", ["store", "shared"])
def test_legacy_keys_on_either_redis_refuse_open(monkeypatch, where):
    """A legacy collector writes to its own Redis, whatever the others use."""
    shared, store = FakeRedis(), _redis_with_writers(("collector-0", {}))
    _locate(shared, store, "store-a")
    legacy = "traj:seen:11111111-1111-4111-8111-111111111111:sess"
    (store if where == "store" else shared).set(legacy, "x")
    monkeypatch.setattr(command, "open_separate_seen_redis", lambda: store)
    report = _refused(
        monkeypatch, shared, SchemaProbe().probe, "--open", "--expect-collectors", "1"
    )
    assert report["refusals"] == ["legacy_seen_keys_present"]


@pytest.mark.parametrize(
    ("separate", "names", "refusal"),
    [
        # Collectors on their own store; this backend has no setting.
        (False, ("store-b",), "seen_store_location_mismatch"),
        # This backend names a store the collectors do not use.
        (True, ("store-b",), "seen_store_location_mismatch"),
        # Collectors split between two stores (a repoint in progress).
        (True, ("store-a", "store-b"), "seen_store_location_split"),
    ],
)
def test_open_refused_when_the_collectors_name_another_store(
    monkeypatch, separate, names, refusal
):
    store = _redis_with_writers(("collector-0", {}))
    shared = FakeRedis() if separate else store
    _locate(shared, store, *names)
    monkeypatch.setattr(
        command, "open_separate_seen_redis", lambda: store if separate else None
    )
    report = _refused(
        monkeypatch, shared, SchemaProbe().probe, "--open", "--expect-collectors", "1"
    )
    assert report["refusals"] == [refusal]


@pytest.mark.parametrize(("last", "opened"), [("store-a", True), ("store-b", False)])
def test_open_with_stopped_collectors_compares_the_last_named_store(
    monkeypatch, last, opened
):
    """Their fields are stale or removed; the last store they named stays."""
    shared, store = FakeRedis(), _redis_with_writers(("collector-0", {}))
    _locate(shared, store, last, age_s=6 * 60)
    monkeypatch.setattr(command, "open_separate_seen_redis", lambda: store)
    args = (SchemaProbe().probe, "--open", "--expect-collectors", "1")
    if opened:
        report = _run(monkeypatch, shared, *args)
        assert report["status"] == "opened"
    else:
        report = _refused(monkeypatch, shared, *args)
        assert report["refusals"] == ["seen_store_location_mismatch"]
    assert report["detail"]["location_basis"] == "last"
    assert report["detail"]["fresh_location_writers"] == 0


def test_open_closes_the_collectors_redis_when_the_store_cannot_be_opened(monkeypatch):
    shared = FakeRedis()

    def bad_url():
        raise ValueError("unusable FI_TRAJECTORY_SEEN_REDIS_URL")

    monkeypatch.setattr(command, "open_seen_redis", lambda: shared)
    monkeypatch.setattr(command, "open_separate_seen_redis", bad_url)
    with pytest.raises(ValueError):
        call_command(
            "trajectory_store_gate",
            "--open",
            "--expect-collectors",
            "1",
            stdout=io.StringIO(),
        )
    assert shared.closed and GATE_KEY not in shared.strings


def test_close_never_opens_the_seen_stores_redis(monkeypatch):
    """Not even a setting redis-py cannot parse stops the stop button."""
    shared = FakeRedis()
    shared.set(GATE_KEY, "{}")
    shared.calls.clear()

    def no_store():
        raise AssertionError("--close must not open the seen store's Redis")

    def no_probe():
        raise AssertionError("--close must not build a ClickHouse probe")

    monkeypatch.setattr(command, "open_seen_redis", lambda: shared)
    monkeypatch.setattr(command, "open_separate_seen_redis", no_store)
    monkeypatch.setattr(trajectory_gate, "backend_read_probe", no_probe)
    out = io.StringIO()
    call_command("trajectory_store_gate", "--close", stdout=out)
    assert GATE_KEY not in shared.strings
    assert shared.calls == ["delete"] and shared.closed
    assert "seen_redis_target" not in json.loads(out.getvalue())


def test_status_with_a_separate_seen_redis_reads_each_key_where_it_lives(monkeypatch):
    shared, store = FakeRedis(), _redis_with_writers(("collector-0", {}))
    shared.set(GATE_KEY, "{}")
    _locate(shared, store, "store-a")
    monkeypatch.setattr(command, "open_separate_seen_redis", lambda: store)
    report = _run(monkeypatch, shared, SchemaProbe().probe, "--status")
    writers = [w["writer"] for w in report["detail"]["contract_writers"]]
    assert report["detail"]["gate_open"] is True
    assert writers == ["collector-0"]
    assert report["detail"]["legacy_seen_keys_present"] is False
    assert report["detail"]["seen_store_location"] == "verified"


def test_status_says_unverified_when_no_collector_named_a_store(monkeypatch):
    shared = _redis_with_writers(("collector-0", {}))
    monkeypatch.setattr(command, "open_separate_seen_redis", lambda: None)
    report = _run(monkeypatch, shared, SchemaProbe().probe, "--status")
    assert report["detail"]["seen_store_location"] == "unverified"
    assert report["detail"]["location_basis"] == "none"


@pytest.mark.parametrize(
    ("names", "store_id", "code"),
    [
        # A Redis the collectors never used holds no store id.
        (("store-b",), None, "seen_store_has_no_id"),
        # A running collector could not read its own store's id.
        (("",), "store-a", "seen_store_id_unreadable"),
    ],
)
def test_open_and_status_report_a_missing_or_unreadable_store_id(
    monkeypatch, names, store_id, code
):
    shared, store = FakeRedis(), _redis_with_writers(("collector-0", {}))
    _locate(shared, store, *names, store_id=store_id)
    monkeypatch.setattr(command, "open_separate_seen_redis", lambda: store)
    report = _refused(
        monkeypatch, shared, SchemaProbe().probe, "--open", "--expect-collectors", "1"
    )
    assert report["refusals"] == [code]
    status = _run(monkeypatch, shared, SchemaProbe().probe, "--status")
    assert status["detail"]["seen_store_location"] == code


REPO_ROOT = Path(__file__).resolve().parents[3]


def test_gate_key_is_the_collectors_key():
    """The backend sets the key the collector gate checks: one name in both."""
    gate_go = (REPO_ROOT / "fi-collector/pkg/trajectory/gate.go").read_text()
    declared = re.search(r'DefaultGateKey\s*=\s*"([^"]+)"', gate_go)
    assert declared, "DefaultGateKey not found in gate.go"
    assert declared.group(1) == trajectory_gate.GATE_KEY == GATE_KEY


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (
            {
                "host": "redis.internal",
                "port": 6380,
                "db": 3,
                "username": "gate-user",
                "password": "s3cret-pw",
            },
            "redis=redis.internal:6380 db=3",
        ),
        (
            {"path": "/run/redis.sock", "db": 2, "password": "s3cret-pw"},
            "redis=unix:/run/redis.sock db=2",
        ),
    ],
)
def test_redis_target_names_the_redis_without_credentials(kwargs, expected):
    client = SimpleNamespace(connection_pool=SimpleNamespace(connection_kwargs=kwargs))
    target = command.redis_target(client)
    assert target == expected
    assert "s3cret-pw" not in target
    assert "gate-user" not in target


def test_close_refused_on_seen_store_location_mismatch(monkeypatch):
    redis = FakeRedis()
    redis.connection_pool = SimpleNamespace(
        connection_kwargs={"host": "backend-redis", "port": 6379, "db": 0}
    )
    redis.set(GATE_KEY, "{}")
    redis.calls.clear()
    monkeypatch.setenv("FI_AUTH_REDIS_ADDR", "collector-redis:6379")
    monkeypatch.setattr(command, "open_seen_redis", lambda: redis)

    out = io.StringIO()
    with pytest.raises(CommandError, match="not closed.*seen_store_location_mismatch"):
        call_command("trajectory_store_gate", "--close", stdout=out)

    report = json.loads(out.getvalue().strip().splitlines()[-1])
    assert report["status"] == "refused"
    assert report["refusals"] == ["seen_store_location_mismatch"]
    assert report["detail"]["collector_redis_addr"] == "collector-redis:6379"
    assert report["detail"]["backend_redis_addr"] == "backend-redis:6379"
    assert GATE_KEY in redis.strings
    assert redis.calls == []


def test_open_refused_on_seen_store_location_mismatch(monkeypatch):
    redis = _redis_with_writers(("collector-0", {}))
    redis.connection_pool = SimpleNamespace(
        connection_kwargs={"host": "backend-redis", "port": 6379, "db": 1}
    )
    monkeypatch.setenv("FI_AUTH_REDIS_ADDR", "backend-redis:6379")
    monkeypatch.setenv("FI_AUTH_REDIS_DB", "0")

    report = _refused(
        monkeypatch, redis, SchemaProbe().probe, "--open", "--expect-collectors", "1"
    )
    assert "seen_store_location_mismatch" in report["refusals"]
    assert report["detail"]["collector_redis_db"] == "0"
    assert report["detail"]["backend_redis_db"] == 1


def test_location_mismatch_redacts_credentials_and_handles_ipv6_and_unix(monkeypatch):
    redis = FakeRedis()
    redis.connection_pool = SimpleNamespace(
        connection_kwargs={"host": "backend-redis", "port": 6379, "db": 0}
    )
    redis.set(GATE_KEY, "{}")
    redis.calls.clear()
    monkeypatch.setenv(
        "FI_AUTH_REDIS_ADDR",
        "rediss://gate-user:super-secret-token@collector-redis:6380/0",
    )
    monkeypatch.setattr(command, "open_seen_redis", lambda: redis)

    out = io.StringIO()
    with pytest.raises(CommandError, match="not closed.*seen_store_location_mismatch"):
        call_command("trajectory_store_gate", "--close", stdout=out)

    raw_output = out.getvalue()
    assert "super-secret-token" not in raw_output
    assert "gate-user" not in raw_output
    report = json.loads(raw_output.strip().splitlines()[-1])
    assert report["detail"]["collector_redis_addr"] == "collector-redis:6380"

    # Matching bare IPv6 and Unix socket clients pass location check cleanly.
    ipv6_redis = FakeRedis()
    ipv6_redis.connection_pool = SimpleNamespace(
        connection_kwargs={"host": "::1", "port": 6379, "db": 0}
    )
    ipv6_redis.set(GATE_KEY, "{}")
    monkeypatch.setenv("FI_AUTH_REDIS_ADDR", "::1")
    monkeypatch.setattr(command, "open_seen_redis", lambda: ipv6_redis)
    out_v6 = io.StringIO()
    call_command("trajectory_store_gate", "--close", stdout=out_v6)
    assert json.loads(out_v6.getvalue().strip().splitlines()[-1])["status"] == "closed"

    unix_redis = FakeRedis()
    unix_redis.connection_pool = SimpleNamespace(
        connection_kwargs={"path": "/run/redis.sock", "db": 0}
    )
    unix_redis.set(GATE_KEY, "{}")
    monkeypatch.setenv("FI_AUTH_REDIS_ADDR", "unix:/run/redis.sock")
    monkeypatch.setattr(command, "open_seen_redis", lambda: unix_redis)
    out_ux = io.StringIO()
    call_command("trajectory_store_gate", "--close", stdout=out_ux)
    assert json.loads(out_ux.getvalue().strip().splitlines()[-1])["status"] == "closed"
