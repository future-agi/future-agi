"""apply_schema creates its target database before binding a client to it.

A client bound to a missing database fails its first command with
UNKNOWN_DATABASE, so a fresh stack whose v2 database is not ``default``
(the compose default is ``futureagi``) could never apply its schema.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.v2 import apply_schema


class _FakeClient:
    def __init__(self, calls, kwargs, fail=False):
        self.calls = calls
        self.kwargs = kwargs
        self.fail = fail
        self.closed = False

    def command(self, sql):
        self.calls.append(sql)
        if self.fail:
            raise RuntimeError("Not enough privileges")

    def close(self):
        self.closed = True


@pytest.fixture
def clients(monkeypatch):
    state = SimpleNamespace(made=[], fail=False)

    def get_client(**kwargs):
        client = _FakeClient([], kwargs, fail=state.fail)
        state.made.append(client)
        return client

    monkeypatch.setattr(apply_schema.clickhouse_connect, "get_client", get_client)
    return state


def _args(database):
    return SimpleNamespace(
        ch_host="ch",
        ch_http_port=8123,
        ch_user="u",
        ch_password="p",
        ch_database=database,
    )


def test_creates_missing_database_through_an_unbound_client(clients):
    rc = apply_schema.ensure_database(
        _args("futureagi"), replicated=False, cluster=None
    )

    assert rc == 0
    [client] = clients.made
    assert "database" not in client.kwargs
    assert client.calls == ["CREATE DATABASE IF NOT EXISTS `futureagi`"]
    assert client.closed


def test_replicated_creates_on_every_replica(clients):
    apply_schema.ensure_database(_args("futureagi"), replicated=True, cluster="prod")

    assert clients.made[0].calls == [
        "CREATE DATABASE IF NOT EXISTS `futureagi` ON CLUSTER 'prod'"
    ]


def test_default_database_needs_no_create(clients):
    assert (
        apply_schema.ensure_database(_args("default"), replicated=False, cluster=None)
        == 0
    )
    assert clients.made == []


@pytest.mark.parametrize("name", ["", "futureagi; DROP TABLE spans", "a-b", "1db"])
def test_rejects_invalid_identifier_without_connecting(clients, name):
    assert (
        apply_schema.ensure_database(_args(name), replicated=False, cluster=None) == 1
    )
    assert clients.made == []


def test_missing_create_grant_falls_through_to_the_real_connect(clients):
    clients.fail = True

    rc = apply_schema.ensure_database(
        _args("futureagi"), replicated=False, cluster=None
    )

    assert rc == 0
    assert clients.made[0].closed


def test_main_rejects_invalid_database_before_connecting(clients):
    rc = apply_schema.main(["--ch-database", "bad-name", "--status"])

    assert rc == 1
    assert clients.made == []
