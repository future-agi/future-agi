"""Tests for the unified org-config lock order across all config write paths."""

from __future__ import annotations

import ast
import copy
import pathlib
import threading
import uuid
from unittest.mock import MagicMock, patch

import pytest
from django.db import close_old_connections, connection, transaction
from django.db.models import Max

from accounts.models import Organization
from agentcc.models import AgentccOrgConfig
from agentcc.org_config_defaults import default_cost_tracking_config
from agentcc.services import (
    config_push,
    guardrail_sync,
    mcp_revisions,
    org_config_writer,
)

AGENTCC_ROOT = pathlib.Path(__file__).resolve().parents[1]
JOIN_TIMEOUT = 15.0

_LOCK_RANKS = {
    "lock_org": 1,
    "write_config_version": 1,
    "write_config_version_with": 1,
    "lock_org_payload": 2,
    "lock_org_config_writer": 3,
    "lock_active_org_config": 3,
}


def test_lock_org_acquires_locks_in_canonical_order() -> None:
    """lock_org acquires organization row -> payload lock -> writer lock."""
    org_id = uuid.uuid4()
    order: list[tuple[str, object]] = []

    qs = MagicMock()
    qs.only.return_value = qs
    qs.get.side_effect = lambda *, pk: order.append(("org_row", pk))

    with (
        patch.object(
            org_config_writer.Organization.objects,
            "select_for_update",
            return_value=qs,
        ) as select_mock,
        patch.object(
            config_push,
            "lock_org_payload",
            side_effect=lambda oid: order.append(("payload", oid)),
        ),
        patch.object(
            guardrail_sync,
            "lock_org_config_writer",
            side_effect=lambda oid: order.append(("writer", oid)),
        ),
    ):
        org_config_writer.lock_org(org_id)

    select_mock.assert_called_once_with(no_key=True)
    assert order == [
        ("org_row", org_id),
        ("payload", org_id),
        ("writer", org_id),
    ]


def test_single_lock_org_definition_in_agentcc_services() -> None:
    """Only org_config_writer defines lock_org under agentcc/services."""
    services_dir = AGENTCC_ROOT / "services"
    definers: list[str] = []
    for path in sorted(services_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "lock_org":
                definers.append(path.name)
    assert definers == ["org_config_writer.py"]


def test_no_agentcc_path_inverts_config_lock_order() -> None:
    """No non-test function under agentcc acquires a lower-rank lock after a
    higher-rank lock (org row < payload < writer/active)."""
    inversions: list[str] = []
    for path in sorted(AGENTCC_ROOT.rglob("*.py")):
        if "tests" in path.parts or "migrations" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls: list[tuple[int, int, str]] = []
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Call):
                    continue
                name: str | None = None
                if isinstance(sub.func, ast.Name):
                    name = sub.func.id
                elif isinstance(sub.func, ast.Attribute):
                    name = sub.func.attr
                if name in _LOCK_RANKS:
                    calls.append((sub.lineno, _LOCK_RANKS[name], name))
            calls.sort()
            held_ranks: set[int] = set()
            max_rank = 0
            max_name = ""
            for lineno, rank, name in calls:
                if rank not in held_ranks and rank < max_rank:
                    rel = path.relative_to(AGENTCC_ROOT)
                    inversions.append(
                        f"{rel}:{lineno} {node.name} calls {name} after {max_name}"
                    )
                held_ranks.add(rank)
                if rank >= max_rank:
                    max_rank = rank
                    max_name = name
    assert inversions == []


def _run_in_thread(fn, results: dict[str, tuple[str, object]], key: str):
    def target():
        close_old_connections()
        try:
            results[key] = ("ok", fn())
        except BaseException as exc:  # noqa: BLE001
            results[key] = ("err", exc)
        finally:
            close_old_connections()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


def _seed_org(tag: str) -> Organization:
    org = Organization.objects.create(name=f"LockOrderOrg-{tag}-{uuid.uuid4().hex[:6]}")
    AgentccOrgConfig.no_workspace_objects.create(
        organization=org,
        version=1,
        is_active=True,
        cost_tracking=default_cost_tracking_config(),
        mcp={"enabled": True, "servers": {}},
    )
    return org


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("first", ["shared", "payload"])
def test_shared_writer_and_payload_locked_writer_serialize_in_both_orders(
    first: str,
) -> None:
    """Concurrent saves via org_config_writer and a payload-locked writer
    serialize cleanly in both orders and preserve both updates."""
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL advisory locks")

    org = _seed_org(first)
    first_entered = threading.Event()
    release_first = threading.Event()
    results: dict[str, tuple[str, object]] = {}

    def shared_save():
        def updater(cfg):
            if first == "shared":
                first_entered.set()
                release_first.wait(JOIN_TIMEOUT)
            mcp = copy.deepcopy(cfg.mcp or {})
            servers = dict(mcp.get("servers") or {})
            servers["shared-srv"] = {"url": "https://shared.example.test/mcp"}
            mcp["servers"] = servers
            cfg.mcp = mcp

        return org_config_writer.write_config_version_with(
            org,
            updater,
            description="shared writer update",
            push=lambda _org_id, _cfg: True,
        )

    def payload_save():
        with transaction.atomic():
            config_push.lock_org_payload(org.pk)
            if first == "payload":
                first_entered.set()
                release_first.wait(JOIN_TIMEOUT)
            active = (
                AgentccOrgConfig.no_workspace_objects.select_for_update()
                .filter(organization=org, is_active=True, deleted=False)
                .first()
            )
            max_v = (
                AgentccOrgConfig.no_workspace_objects.filter(
                    organization=org, deleted=False
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            ).update(is_active=False)
            mcp = copy.deepcopy(active.mcp if active is not None else {})
            servers = dict(mcp.get("servers") or {})
            servers["payload-srv"] = {"url": "https://payload.example.test/mcp"}
            mcp["servers"] = servers
            return AgentccOrgConfig.no_workspace_objects.create(
                organization=org,
                version=max_v + 1,
                is_active=True,
                cost_tracking=default_cost_tracking_config(),
                mcp=mcp,
                change_description="payload writer update",
            )

    first_fn = shared_save if first == "shared" else payload_save
    second_fn = payload_save if first == "shared" else shared_save

    t1 = _run_in_thread(first_fn, results, "first")
    assert first_entered.wait(JOIN_TIMEOUT)
    t2 = _run_in_thread(second_fn, results, "second")
    release_first.set()
    t1.join(JOIN_TIMEOUT)
    t2.join(JOIN_TIMEOUT)

    assert not t1.is_alive() and not t2.is_alive()
    assert results["first"][0] == "ok", results
    assert results["second"][0] == "ok", results

    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    )
    assert active.version == 3
    assert set(active.mcp["servers"]) == {"shared-srv", "payload-srv"}


@pytest.mark.django_db(transaction=True)
def test_shared_writer_and_mcp_revisions_writer_serialize() -> None:
    """Concurrent saves via org_config_writer and mcp_revisions serialize
    through the same unified lock_org and preserve both updates."""
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL advisory locks")

    org = _seed_org("mcprev")
    first_entered = threading.Event()
    release_first = threading.Event()
    results: dict[str, tuple[str, object]] = {}

    def shared_save():
        def updater(cfg):
            first_entered.set()
            release_first.wait(JOIN_TIMEOUT)
            mcp = copy.deepcopy(cfg.mcp or {})
            servers = dict(mcp.get("servers") or {})
            servers["from-shared"] = {"url": "https://shared.example.test/mcp"}
            mcp["servers"] = servers
            cfg.mcp = mcp

        return org_config_writer.write_config_version_with(
            org,
            updater,
            description="shared writer update",
            push=lambda _org_id, _cfg: True,
        )

    def revisions_save():
        def updater(cfg):
            mcp = copy.deepcopy(cfg.mcp or {})
            servers = dict(mcp.get("servers") or {})
            servers["from-revisions"] = {"url": "https://rev.example.test/mcp"}
            mcp["servers"] = servers
            cfg.mcp = mcp

        with patch.object(config_push, "push_org_config", return_value=True):
            return mcp_revisions.write_config_version_with(
                org, updater, description="revisions writer update"
            )

    t1 = _run_in_thread(shared_save, results, "shared")
    assert first_entered.wait(JOIN_TIMEOUT)
    t2 = _run_in_thread(revisions_save, results, "revisions")
    release_first.set()
    t1.join(JOIN_TIMEOUT)
    t2.join(JOIN_TIMEOUT)

    assert not t1.is_alive() and not t2.is_alive()
    assert results["shared"][0] == "ok", results
    assert results["revisions"][0] == "ok", results

    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    )
    assert active.version == 3
    assert set(active.mcp["servers"]) == {"from-shared", "from-revisions"}
