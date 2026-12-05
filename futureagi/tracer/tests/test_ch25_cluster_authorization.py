"""Writer authorization is not inferred from a write-enabled settings profile.

These are deterministic recording clients, not proof of distributed execution.
The companion pinned-server test exercises real CHECK GRANT and role activation.
"""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.v2 import cluster_apply as apply
from tracer.services.clickhouse.v2.cluster_schema import (
    ClusterSchemaError,
    ClusterTopology,
)

TOPOLOGY = ClusterTopology("destination", "cluster", "/cluster", shards=1, replicas=2)
DESTINATIONS = (("destination", "spans"), ("destination", "traces"))
WRITER = apply.Principal(
    "app-writer", "app", writes=True, insert_destinations=DESTINATIONS
)
GOOD = {**apply.write_profile(TOPOLOGY), **apply.read_profile(), "readonly": "0"}


class Admin:
    def __init__(self, divergent=None, hosts=("h1", "h2")):
        self.queries = []
        self.divergent = divergent
        self.hosts = hosts

    def query(self, sql, **kwargs):
        self.queries.append(sql)
        if sql.startswith("SELECT hostName(), name FROM") and "system.users)" in sql:
            rows = [(host, "app") for host in self.hosts]
        elif self.divergent and self.divergent in sql:
            rows = [("h1", "different")]
        else:
            # Intentionally equal empty catalogs: equality proves no permission.
            rows = []
        return SimpleNamespace(result_rows=rows)


class Session:
    def __init__(self, response=None, *, allowed=DESTINATIONS, profile=None):
        self.response = response
        self.allowed = set(allowed)
        self.profile = GOOD if profile is None else profile
        self.queries = []
        self.closed = False

    def query(self, sql, **kwargs):
        self.queries.append(sql)
        if "system.settings" in sql:
            return SimpleNamespace(result_rows=list(self.profile.items()))
        assert sql.startswith("CHECK GRANT INSERT ON ")
        if isinstance(self.response, Exception):
            raise self.response
        if self.response is not None:
            return SimpleNamespace(result_rows=self.response)
        return SimpleNamespace(
            result_rows=[
                [
                    int(
                        sql
                        in {
                            f"CHECK GRANT INSERT ON `{db}`.`{table}`"
                            for db, table in self.allowed
                        }
                    )
                ]
            ]
        )

    def close(self):
        self.closed = True


def validate(session, principals=(WRITER,), admin=None):
    return apply.validate_principals(
        admin or Admin(), TOPOLOGY, principals, lambda _: session, hosts={"h1", "h2"}
    )


@pytest.mark.parametrize(
    "allowed",
    [(), (("destination", "wrong"),), (("other_db", "spans"),), DESTINATIONS[:1]],
)
def test_missing_wrong_database_wrong_table_or_incomplete_grants_are_refused(allowed):
    session = Session(allowed=allowed)
    with pytest.raises(ClusterSchemaError, match="INSERT permission not established"):
        validate(session)
    assert session.closed


def test_revoked_grant_is_rechecked_not_cached():
    session = Session()
    assert validate(session) == ["app-writer"]
    session.allowed.remove(DESTINATIONS[1])
    with pytest.raises(ClusterSchemaError, match="destination.traces"):
        validate(session)


def test_exact_scoped_grants_use_authenticated_session_and_no_insert():
    session, admin = Session(), Admin()
    assert validate(session, admin=admin) == ["app-writer"]
    assert session.closed
    assert session.queries[1:] == [
        f"CHECK GRANT INSERT ON `{db}`.`{name}`" for db, name in DESTINATIONS
    ]
    assert not any("CHECK GRANT" in sql for sql in admin.queries)
    assert any("system.grants)" in sql for sql in admin.queries)


@pytest.mark.parametrize(
    "response",
    [
        [],
        [[0]],
        [[2]],
        [[-1]],
        [["1"]],
        [[True]],
        [[1.0]],
        [[None]],
        [[1, 1]],
        [[1], [1]],
        [1],
        [[]],
        "1",
        {0: [1]},
        [{0: 1}],
    ],
)
def test_malformed_or_negative_permission_responses_fail_closed(response):
    session = Session(response=response)
    with pytest.raises(ClusterSchemaError, match="INSERT permission"):
        validate(session)
    assert session.closed


def test_failed_permission_check_is_sanitized_and_closed():
    session = Session(response=RuntimeError("credential-must-not-escape"))
    with pytest.raises(ClusterSchemaError, match="permission check failed") as exc:
        validate(session)
    assert "credential-must-not-escape" not in str(exc.value)
    assert exc.value.__suppress_context__
    assert session.closed


@pytest.mark.parametrize(
    "catalog",
    [
        "system.grants)",
        "system.role_grants)",
        "default_roles_all",
        "system.settings_profiles)",
        "auth_params",
        "system.settings_profile_elements)",
    ],
)
def test_local_permission_cannot_override_divergent_node_catalogs(catalog):
    session = Session()
    with pytest.raises(ClusterSchemaError, match="differ between cluster nodes"):
        validate(session, admin=Admin(divergent=catalog))
    assert session.queries == []


def test_role_equivalence_alone_is_not_authorization():
    # Equal catalogs and effective settings are necessary, but CHECK GRANT is
    # authoritative: a disabled/default-excluded role can leave permission zero.
    with pytest.raises(ClusterSchemaError, match="INSERT permission"):
        validate(Session(allowed=()))


def test_shared_login_unions_every_destination_including_other_database():
    other = replace(WRITER, role="cdc", insert_destinations=(("landing", "events"),))
    session = Session(allowed=(*DESTINATIONS, ("landing", "events")))
    assert validate(session, (p for p in (WRITER, other))) == ["app-writer+cdc"]
    assert len(session.queries) == 4
    session.allowed.remove(("landing", "events"))
    with pytest.raises(ClusterSchemaError, match="landing.events"):
        validate(session, (WRITER, other))


@pytest.mark.parametrize(
    "principals",
    [
        (replace(WRITER, insert_destinations=()),),
        (WRITER, replace(WRITER, insert_destinations=())),
    ],
)
def test_each_writer_requires_an_explicit_destination_inventory(principals):
    with pytest.raises(ClusterSchemaError, match="no INSERT destinations"):
        validate(Session(), iter(principals))


@pytest.mark.parametrize(
    "destinations",
    [
        (("destination", "*"),),
        (("*", "spans"),),
        (("destination", "spans; SELECT 1"),),
        (("", "spans"),),
    ],
)
def test_invalid_or_wildcard_destinations_do_not_reach_server(destinations):
    session = Session()
    with pytest.raises(ClusterSchemaError, match="invalid INSERT destination"):
        validate(session, (replace(WRITER, insert_destinations=destinations),))
    assert not any("CHECK GRANT" in sql for sql in session.queries)
    assert session.closed


def test_reader_does_not_need_insert_rights():
    session = Session(allowed=(), profile={**GOOD, "readonly": "1"})
    reader = replace(WRITER, writes=False, readonly=True, insert_destinations=())
    assert validate(session, (reader,)) == ["app-writer"]
    assert len(session.queries) == 1


def test_settings_are_still_checked_before_permission():
    session = Session(profile={**GOOD, "insert_quorum": "1"})
    with pytest.raises(ClusterSchemaError, match="insert_quorum"):
        validate(session)
    assert len(session.queries) == 1
    assert session.closed


def test_bootstrap_and_upgrade_refuse_before_ddl_but_accept_scoped_pregrants(
    monkeypatch,
):
    from tracer.services.clickhouse.v2.cluster_schema import compile_definitions
    from tracer.tests.test_ch25_cluster_schema import FakeCluster

    topology = ClusterTopology("test_cluster_v1", "test_cluster", "/tests/cluster")
    first = compile_definitions(
        [
            "CREATE TABLE IF NOT EXISTS traces (project_id UUID, id UUID) ENGINE=MergeTree ORDER BY (project_id, id)"
        ],
        topology,
        version="first",
    )
    added = compile_definitions(
        [
            "CREATE TABLE IF NOT EXISTS spans (project_id UUID, trace_id UUID, id String) ENGINE=MergeTree ORDER BY (project_id, trace_id, id)"
        ],
        topology,
        version="added",
    )
    client = FakeCluster(topology, [*first, *added])
    admin = Admin(hosts=tuple(f"node{n}" for n in range(6)))

    # Topology/macros are covered separately. Keep the real principal validator
    # and the checkpointed apply path, with recording-only catalog/DDL clients.
    def preflight(client, topology, *, principals, connect):
        return apply.validate_principals(admin, topology, principals, connect)

    monkeypatch.setattr(apply, "preflight", preflight)
    destinations = []
    session = Session(allowed=())
    for steps, table in ((first, "traces"), ([*first, *added], "spans")):
        destinations.append((topology.database, table))
        principal = replace(WRITER, insert_destinations=tuple(destinations))
        before = list(client.commands)
        assert table not in client.objects
        with pytest.raises(ClusterSchemaError, match="INSERT permission"):
            apply.apply_plan(
                client,
                topology,
                steps,
                principals=[principal],
                connect=lambda _: session,
            )
        assert client.commands == before
        session.allowed.add((topology.database, table))
        assert (
            apply.apply_plan(
                client,
                topology,
                steps,
                principals=[principal],
                connect=lambda _: session,
            )
            == 2
        )
        assert table in client.objects
    assert len(client.receipts) == 4
