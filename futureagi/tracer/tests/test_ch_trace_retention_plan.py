"""Planner and executor of ClickHouse trace retention, against a fake store."""

from __future__ import annotations

import types
from datetime import UTC, datetime
from unittest import mock

import pytest

from tracer.services.clickhouse.v2 import retention
from tracer.services.clickhouse.v2.retention import (
    TABLES_BY_NAME,
    PartitionAction,
    Planner,
    RetentionRefused,
    execute,
    partition_bounds,
    run,
)

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
SPANS = TABLES_BY_NAME["spans"]
TRACES = TABLES_BY_NAME["traces"]
DEAD = TABLES_BY_NAME["spans_v2_dead_letter"]
GIB = 1024**3


class FakeCH:
    """Answers the retention queries from canned data and records ALTERs."""

    def __init__(
        self,
        partitions=None,
        projects=None,
        matched=1,
        pending=((0, 0),),
        free=10**15,
        disks=("default",),
        engine="MergeTree",
        span_traces=None,
        live_traces=None,
    ):
        self.partitions = partitions or {}
        self.projects = projects or {}
        self.matched = matched
        self.pending = list(pending)
        self.free = free
        self.disks = disks
        self.engine = engine
        self.span_traces = {} if span_traces is None else span_traces
        self.live_traces = set() if live_traces is None else live_traces
        self.calls: list[tuple[str, dict, dict | None]] = []
        self.disconnected = False

    def disconnect(self):
        self.disconnected = True

    @property
    def alters(self):
        return [call for call in self.calls if call[0].startswith("ALTER")]

    def execute(self, query, params=None, settings=None):
        params = params or {}
        self.calls.append((query, params, settings))
        if "%" in query.replace("%(", ""):
            raise AssertionError(f"literal % in {query}")
        if query.startswith("ALTER"):
            return []
        if query == "SELECT currentDatabase()":
            return [("db",)]
        if "FROM system.tables" in query:
            return [(self.engine,)] if self.engine else []
        if "system.mutations" in query:
            return [self.pending.pop(0) if len(self.pending) > 1 else self.pending[0]]
        if "system.disks" in query:
            return [(self.free,)]
        if "DISTINCT disk_name" in query:
            return [(disk,) for disk in self.disks]
        if "FROM system.parts" in query:
            return list(self.partitions.get(params["table"], []))
        if "DISTINCT toString(project_id), trace_id" in query:
            if callable(self.span_traces):
                return list(self.span_traces(params))
            rows = list(self.span_traces.get(params["pid"], []))
            allowed_projects: set[str] = set()
            index = 0
            while f"p{index}" in params:
                allowed_projects.update(
                    str(project_id) for project_id in params[f"p{index}"]
                )
                index += 1
            if index > 0:
                return [
                    (project_id, trace_id)
                    for project_id, trace_id in rows
                    if str(project_id) in allowed_projects
                ]
            return rows
        if "HAVING argMax(is_deleted, _version) = 0" in query:
            project_id = str(params["project_id"])
            trace_ids = [str(trace_id) for trace_id in params["trace_ids"]]
            if callable(self.live_traces):
                return [(trace_id,) for trace_id in self.live_traces(project_id, trace_ids)]
            return [
                (trace_id,)
                for trace_id in trace_ids
                if (project_id, trace_id) in self.live_traces
            ]
        if "DISTINCT project_id" in query:
            table = query.split("FROM ")[1].split()[0]
            return [(p,) for p in self.projects.get((table, params["pid"]), [])]
        if query.startswith("SELECT count()"):
            return [(self.matched,)]
        raise AssertionError(f"unexpected query {query}")


def planner(client, *, mode="policy", windows=None, orgs=None, grace=90, fixed=0):
    windows = windows if windows is not None else {}

    def resolver(org):
        value = windows[org]
        if isinstance(value, Exception):
            raise value
        return value

    return Planner(
        client,
        mode=mode,
        now=NOW,
        grace_days=grace,
        fixed_days=fixed,
        resolver=resolver,
        project_orgs=lambda ids: {p: o for p, o in (orgs or {}).items() if p in ids},
    )


def test_all_projects_expired_drops_the_partition():
    ch = FakeCH(
        partitions={"spans": [("20260101", 100)]},
        projects={("spans", "20260101"): ["p1", "p2"]},
    )
    actions = planner(
        ch, windows={"o1": 30, "o2": 90}, orgs={"p1": "o1", "p2": "o2"}
    ).plan(SPANS)
    assert [(a.kind, a.partition_id, a.org_count) for a in actions] == [
        ("drop", "20260101", 2)
    ]


def test_mixed_partition_deletes_grouped_by_window():
    ch = FakeCH(
        partitions={"spans": [("20260801", 100)]},
        projects={("spans", "20260801"): ["p1", "p2", "p3"]},
    )
    # 2026-08-01 is 136 days old: 30+90 expired, 365+90 not.
    (action,) = planner(
        ch,
        windows={"o1": 30, "o2": 30, "o3": 365},
        orgs={"p1": "o1", "p2": "o2", "p3": "o3"},
    ).plan(SPANS)
    assert action.kind == "delete"
    assert action.predicate == (
        "(project_id IN %(p0)s AND start_time < toDateTime64(%(c0)s, 6, 'UTC'))"
    )
    assert action.params == {"p0": ("p1", "p2"), "c0": "2026-08-17 12:00:00.000000"}
    assert action.org_count == 2


def test_two_windows_make_two_clauses():
    ch = FakeCH(
        partitions={"traces": [("202601", 100)]},
        projects={("traces", "202601"): ["p1", "p2", "p3"]},
    )
    (action,) = planner(
        ch,
        windows={"o1": 30, "o2": 90, "o3": -1},
        orgs={"p1": "o1", "p2": "o2", "p3": "o3"},
    ).plan(TRACES)
    assert action.kind == "delete"
    assert action.predicate.count(" OR ") == 1
    assert action.params["p0"] == ("p1",) and action.params["p1"] == ("p2",)


@pytest.mark.parametrize("window", [-1, None])
def test_unlimited_or_unconfigured_org_is_kept(window):
    ch = FakeCH(
        partitions={"spans": [("20250101", 100)]},
        projects={("spans", "20250101"): ["p1"]},
    )
    plan = planner(ch, windows={"o1": window}, orgs={"p1": "o1"})
    assert plan.plan(SPANS) == []
    assert plan.stats.counts()["unconfigured_orgs"] == (1 if window is None else 0)


def test_resolver_error_keeps_the_org_and_is_counted():
    ch = FakeCH(
        partitions={"spans": [("20250101", 100)]},
        projects={("spans", "20250101"): ["p1", "p2"]},
    )
    plan = planner(
        ch,
        windows={"o1": RuntimeError("db down"), "o2": 30},
        orgs={"p1": "o1", "p2": "o2"},
    )
    (action,) = plan.plan(SPANS)
    assert action.kind == "delete" and action.params["p0"] == ("p2",)
    assert plan.stats.counts()["unresolved_orgs"] == 1


def test_unknown_or_null_project_is_kept():
    ch = FakeCH(
        partitions={"spans": [("20250101", 100)]},
        projects={("spans", "20250101"): ["p1", "ghost", None]},
    )
    plan = planner(ch, windows={"o1": 30}, orgs={"p1": "o1"})
    (action,) = plan.plan(SPANS)
    assert action.kind == "delete" and action.params["p0"] == ("p1",)
    assert plan.stats.counts()["unknown_projects"] == 2


def test_rows_with_a_null_org_follow_their_project():
    # The plan is keyed by project_id, never by spans.org_id.
    ch = FakeCH(
        partitions={"spans": [("20250101", 100)]},
        projects={("spans", "20250101"): ["p1"]},
    )
    (action,) = planner(ch, windows={"o1": 30}, orgs={"p1": "o1"}).plan(SPANS)
    assert action.kind == "drop"
    assert not any("org_id" in query for query, _, _ in ch.calls)


def test_grace_keeps_an_org_past_its_window():
    # 2026-10-01 is 75 days old: past 30 days, inside 30 + 90.
    ch = FakeCH(
        partitions={"spans": [("20261001", 100)]},
        projects={("spans", "20261001"): ["p1"]},
    )
    assert planner(ch, windows={"o1": 30}, orgs={"p1": "o1"}).plan(SPANS) == []
    assert planner(ch, windows={"o1": 30}, orgs={"p1": "o1"}, grace=0).plan(SPANS)


def test_recent_partitions_are_not_read():
    ch = FakeCH(partitions={"spans": [("20261210", 100)]})
    assert planner(ch).plan(SPANS) == []
    assert not any("DISTINCT project_id" in q for q, _, _ in ch.calls)


def test_delete_with_no_matching_rows_is_skipped():
    ch = FakeCH(
        partitions={"traces": [("202608", 100)]},
        projects={("traces", "202608"): ["p1"]},
        matched=0,
    )
    assert planner(ch, windows={"o1": 30}, orgs={"p1": "o1"}).plan(TRACES) == []


def test_fixed_mode_without_a_window_plans_nothing():
    ch = FakeCH(partitions={"spans": [("20200101", 1)]})
    assert planner(ch, mode="fixed", fixed=0).plan(SPANS) == []


def test_fixed_mode_only_drops_and_never_resolves():
    ch = FakeCH(
        partitions={
            "spans": [("20260101", 1), ("20260820", 1), ("20261201", 1)],
            "traces": [("202607", 1), ("202608", 1)],
        }
    )
    plan = planner(ch, mode="fixed", fixed=30, windows=None)
    spans = plan.plan(SPANS)
    traces = plan.plan(TRACES)
    # cutoff is now - 120 days = 2026-08-17.
    assert [(a.kind, a.partition_id) for a in spans] == [("drop", "20260101")]
    assert [(a.kind, a.partition_id) for a in traces] == [("drop", "202607")]
    assert not any("DISTINCT project_id" in q for q, _, _ in ch.calls)


def test_off_mode_plans_nothing():
    ch = FakeCH(partitions={"spans": [("20200101", 1)]})
    assert planner(ch, mode="off").plan(SPANS) == []
    assert planner(ch, mode="off").plan(DEAD) == []
    assert ch.calls == []


def test_dead_letter_keeps_its_own_thirty_days():
    ch = FakeCH(partitions={"spans_v2_dead_letter": [("202610", 1), ("202611", 1)]})
    actions = planner(ch).plan(DEAD)
    assert [(a.kind, a.partition_id) for a in actions] == [("drop", "202610")]


def test_partition_filter_limits_the_plan():
    ch = FakeCH(
        partitions={"spans": [("20250101", 1), ("20250102", 1)]},
        projects={("spans", "20250101"): ["p1"], ("spans", "20250102"): ["p1"]},
    )
    plan = planner(ch, windows={"o1": 30}, orgs={"p1": "o1"})
    assert [a.partition_id for a in plan.plan(SPANS, partition="20250102")] == [
        "20250102"
    ]


@pytest.mark.parametrize(
    "table, partition_id",
    [
        (SPANS, "2025010"),
        (SPANS, "202501"),
        (TRACES, "20250101"),
        (SPANS, "20251301"),
        (SPANS, "x'); DROP TABLE spans; --"),
        (SPANS, "tuple()"),
    ],
)
def test_bad_partition_ids_are_rejected(table, partition_id):
    with pytest.raises(ValueError):
        partition_bounds(table, partition_id)


def test_bad_partition_ids_in_system_parts_are_skipped():
    ch = FakeCH(partitions={"spans": [("all", 1), ("20250101'", 1)]})
    assert planner(ch, windows={}).plan(SPANS) == []


def test_partition_bounds():
    assert partition_bounds(SPANS, "20251231") == (
        datetime(2025, 12, 31, tzinfo=UTC),
        datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert partition_bounds(TRACES, "202512") == (
        datetime(2025, 12, 1, tzinfo=UTC),
        datetime(2026, 1, 1, tzinfo=UTC),
    )


def _drop(table=SPANS, pid="20250101", projects=frozenset({"p1"})):
    return PartitionAction(table, pid, "drop", 10, 1, projects=projects)


def _delete(size=10):
    return PartitionAction(
        TRACES,
        "202501",
        "delete",
        size,
        1,
        predicate="(project_id IN %(p0)s AND created_at < toDateTime64(%(c0)s, 6, 'UTC'))",
        params={"p0": ("p1",), "c0": "2025-01-10 00:00:00.000000"},
    )


def test_drop_binds_the_partition_and_overrides_the_size_limit():
    ch = FakeCH(projects={("spans", "20250101"): ["p1"]})
    execute(ch, _drop())
    ((query, params, settings),) = ch.alters
    assert query == "ALTER TABLE spans DROP PARTITION ID %(pid)s"
    assert params == {"pid": "20250101"}
    assert settings == {"max_partition_size_to_drop": 0}


def test_drop_refuses_when_the_partition_gained_a_project():
    ch = FakeCH(projects={("spans", "20250101"): ["p1", "p9"]})
    with pytest.raises(RetentionRefused):
        execute(ch, _drop())
    assert ch.alters == []


def test_pending_mutation_on_another_replica_refuses():
    ch = FakeCH(pending=((1, 0),))
    with pytest.raises(RetentionRefused, match="pending mutation"):
        execute(ch, _delete(), cluster="prod")
    guard = next(c for c in ch.calls if "system.mutations" in c[0])
    assert "clusterAllReplicas(%(cluster)s, system.mutations)" in guard[0]
    assert guard[1]["cluster"] == "prod" and guard[1]["db"] == "db"
    assert ch.alters == []


def test_single_node_reads_local_system_tables():
    ch = FakeCH()
    execute(ch, _delete(), sleep=lambda _: None)
    assert not any("clusterAllReplicas" in q for q, _, _ in ch.calls)


@pytest.mark.parametrize("engine", ["ReplicatedMergeTree", None])
def test_replicated_or_missing_table_without_cluster_refuses(engine):
    ch = FakeCH(engine=engine)
    with pytest.raises(RetentionRefused):
        execute(ch, _delete(), sleep=lambda _: None)
    assert ch.alters == []


def test_replicated_table_with_cluster_runs():
    ch = FakeCH(engine="ReplicatedMergeTree")
    execute(ch, _delete(), cluster="prod", sleep=lambda _: None)
    assert len(ch.alters) == 1


def test_delete_queries_raise_the_query_size_limit():
    ch = FakeCH(
        partitions={"traces": [("202601", 100)]},
        projects={("traces", "202601"): ["p1", "p2"]},
    )
    (action,) = planner(
        ch, windows={"o1": 30, "o2": 3650}, orgs={"p1": "o1", "p2": "o2"}
    ).plan(TRACES)
    execute(ch, action, sleep=lambda _: None)
    count = next(c for c in ch.calls if c[0].startswith("SELECT count() FROM traces"))
    ((_, _, alter_settings),) = ch.alters
    assert count[2] == alter_settings == retention.QUERY_SETTINGS


def test_low_disk_on_any_replica_refuses():
    ch = FakeCH(free=29)
    with pytest.raises(RetentionRefused, match="free disk"):
        execute(ch, _delete(size=10), cluster="prod")
    disk = next(c for c in ch.calls if "system.disks" in c[0])
    assert "clusterAllReplicas(%(cluster)s, system.disks)" in disk[0]
    assert ch.alters == []


def test_delete_runs_in_partition_and_waits_for_every_replica():
    ch = FakeCH(pending=((0, 0), (2, 0), (1, 0), (0, 0)))
    sleeps: list[float] = []
    execute(ch, _delete(), cluster="prod", sleep=sleeps.append)
    ((query, params, _),) = ch.alters
    assert query.startswith("ALTER TABLE traces DELETE IN PARTITION ID %(pid)s WHERE ")
    assert params["pid"] == "202501" and params["p0"] == ("p1",)
    assert len(sleeps) == 3


def test_failing_mutation_stops_the_wait():
    ch = FakeCH(pending=((0, 0), (1, 1)))
    with pytest.raises(RetentionRefused, match="failing"):
        execute(ch, _delete(), sleep=lambda _: None)


def test_execute_rejects_a_table_outside_the_constant():
    rogue = retention.RetentionTable("users; DROP", "x", monthly=False)
    with pytest.raises(RetentionRefused):
        execute(FakeCH(), PartitionAction(rogue, "20250101", "drop", 1, 0))


def test_execute_rejects_a_bad_partition_id():
    with pytest.raises(ValueError):
        execute(FakeCH(), PartitionAction(SPANS, "2025'", "drop", 1, 0))


def _run(ch, **kwargs):
    kwargs.setdefault("pg_stager", lambda _client, _action: 0)
    kwargs.setdefault("pg_drainer", lambda _client, **_kw: 0)
    return run(
        client=ch,
        now=NOW,
        mode="policy",
        resolver=lambda org: 30,
        project_orgs=lambda ids: dict.fromkeys(ids, "o1"),
        cluster="",
        **kwargs,
    )


def test_check_mode_changes_nothing():
    ch = FakeCH(
        partitions={"spans": [("20250101", 5)]},
        projects={("spans", "20250101"): ["p1"]},
    )
    summary = _run(ch, apply=False, max_bytes=GIB, tables=[SPANS])
    assert summary["actions"][0]["action"] == "drop"
    assert summary["applied"] == 0 and ch.alters == []


def test_budget_stops_the_run_before_an_oversized_delete():
    ch = FakeCH(
        partitions={"traces": [("202501", 6 * GIB), ("202502", 6 * GIB)]},
        projects={("traces", "202501"): ["p1"], ("traces", "202502"): ["p1"]},
    )
    executor = mock.Mock()
    summary = run(
        client=ch,
        now=NOW,
        mode="policy",
        resolver=lambda org: 30 if org == "o1" else -1,
        project_orgs=lambda ids: {"p1": "o1", "keep": "o2"},
        cluster="",
        apply=True,
        max_bytes=12 * GIB,
        tables=[TRACES],
        executor=executor,
        pg_stager=lambda _client, _action: 0,
        pg_drainer=lambda _client, **_kw: 0,
    )
    # Both month partitions are fully past 30 + 90 days, so both are drops.
    assert summary["applied"] == 2
    ch.projects[("traces", "202501")] = ["p1", "keep"]
    ch.projects[("traces", "202502")] = ["p1", "keep"]
    executor.reset_mock()
    summary = run(
        client=ch,
        now=NOW,
        mode="policy",
        resolver=lambda org: 30 if org == "o1" else -1,
        project_orgs=lambda ids: {"p1": "o1", "keep": "o2"},
        cluster="",
        apply=True,
        max_bytes=10 * GIB,
        tables=[TRACES],
        executor=executor,
        pg_stager=lambda _client, _action: 0,
        pg_drainer=lambda _client, **_kw: 0,
    )
    assert summary["stopped"] == "budget" and summary["applied"] == 1
    assert executor.call_count == 1


def test_a_refusal_stops_the_run():
    ch = FakeCH(
        partitions={"spans": [("20250101", 1), ("20250102", 1)]},
        projects={("spans", "20250101"): ["p1"], ("spans", "20250102"): ["p1"]},
    )
    executor = mock.Mock(side_effect=RetentionRefused("pending"))
    summary = _run(ch, apply=True, max_bytes=GIB, tables=[SPANS], executor=executor)
    assert summary["stopped"] == "pending" and executor.call_count == 1


def test_oldest_first_orders_across_tables():
    ch = FakeCH(
        partitions={"spans": [("20250301", 1)], "traces": [("202501", 1)]},
        projects={("spans", "20250301"): ["p1"], ("traces", "202501"): ["p1"]},
    )
    summary = _run(
        ch, apply=False, max_bytes=GIB, tables=[SPANS, TRACES], oldest_first=True
    )
    assert [a["table"] for a in summary["actions"]] == ["traces", "spans"]


def test_policy_mode_needs_cloud_retention_and_control_plane(settings):
    settings.TRACE_RETENTION_DAYS = 0
    with (
        mock.patch.object(retention, "has_ee", return_value=True),
        mock.patch("django.apps.apps.is_installed", return_value=True),
    ):
        assert retention.enforcement_mode() == "policy"
    with (
        mock.patch.object(retention, "has_ee", return_value=True),
        mock.patch("django.apps.apps.is_installed", return_value=False),
    ):
        assert retention.enforcement_mode() == "off"
        settings.TRACE_RETENTION_DAYS = 30
        assert retention.enforcement_mode() == "fixed"
    with mock.patch.object(retention, "has_ee", return_value=False):
        assert retention.enforcement_mode() == "fixed"


CONTRACT_DAYS = (
    "ee.usage.services.retention_policy._resolve_active_contract_retention_days"
)
PLAN_CONFIG = "ee.usage.services.retention_policy._resolve_plan_config_for_org_id"
_UNSET = object()


def _plan_config_for(plan: str | None):
    from ee.usage.services.retention_policy import (
        PLAN_RETENTION_CONFIGS,
        PLAN_TO_RETENTION_TIER,
    )

    tier = PLAN_TO_RETENTION_TIER.get(plan or "")
    return PLAN_RETENTION_CONFIGS[tier] if tier is not None else None


@pytest.mark.parametrize(
    "limit, expected",
    [(30, 30), (-1, -1), (0, None), (-2, None), (True, None), ("30", None)],
)
def test_policy_window_is_a_strict_plan_read(limit, expected):
    entitlements = mock.Mock()
    entitlements.get_limit.return_value = limit
    module = mock.Mock(Entitlements=entitlements)
    with (
        mock.patch.dict("sys.modules", {"ee.usage.services.entitlements": module}),
        mock.patch(CONTRACT_DAYS, return_value=None),
        mock.patch(PLAN_CONFIG, return_value=_plan_config_for("free")),
        mock.patch.object(retention, "subscription_plan", return_value="free"),
    ):
        assert retention.policy_window("org") == expected
    entitlements.get_limit.assert_called_once_with(
        "org", "retention_traces_days", use_cache=False
    )
    entitlements.get_retention_days.assert_not_called()


@pytest.mark.parametrize(
    "plan, contract, expected",
    [
        (30, 365, 365),
        (90, 30, 90),
        (30, None, 30),
        (-1, 30, -1),
        (0, 365, None),
    ],
)
def test_policy_window_keeps_the_longer_of_plan_and_contract(plan, contract, expected):
    entitlements = mock.Mock()
    entitlements.get_limit.return_value = plan
    module = mock.Mock(Entitlements=entitlements)
    with (
        mock.patch.dict("sys.modules", {"ee.usage.services.entitlements": module}),
        mock.patch(CONTRACT_DAYS, return_value=contract) as contract_days,
        mock.patch(PLAN_CONFIG, return_value=_plan_config_for("free")) as plan_cfg,
        mock.patch.object(retention, "subscription_plan", return_value="free"),
    ):
        assert retention.policy_window("org") == expected
    if plan > 0:
        plan_cfg.assert_called_once_with("org", strict=True)
        contract_days.assert_called_once_with("org", "traces", strict=True)


def _window(*, plan="free", limit=30, contract=None, plan_config=_UNSET):
    entitlements = mock.Mock()
    entitlements.get_limit.return_value = limit
    module = mock.Mock(Entitlements=entitlements)
    contract_mock = (
        mock.patch(CONTRACT_DAYS, side_effect=contract)
        if isinstance(contract, Exception)
        else mock.patch(CONTRACT_DAYS, return_value=contract)
    )
    resolved_cfg = _plan_config_for(plan) if plan_config is _UNSET else plan_config
    plan_config_mock = (
        mock.patch(PLAN_CONFIG, side_effect=resolved_cfg)
        if isinstance(resolved_cfg, Exception)
        else mock.patch(PLAN_CONFIG, return_value=resolved_cfg)
    )
    with (
        mock.patch.dict("sys.modules", {"ee.usage.services.entitlements": module}),
        contract_mock,
        plan_config_mock,
        mock.patch.object(retention, "subscription_plan", return_value=plan),
    ):
        return retention.policy_window("org")


def test_a_grandfathered_row_never_beats_a_longer_plan_window():
    # A free org kept its grandfathered 30 days, then upgraded to Business (90).
    assert _window(plan="free", limit=30) == 30
    assert _window(plan="business", limit=30) == 90
    assert _window(plan="business", limit=30, contract=365) == 365


@pytest.mark.django_db
def test_cloud_v2_business_org_with_legacy_payg_keeps_business_floor():
    from accounts.models.organization import Organization
    from ee.usage.models.usage import (
        OrganizationSubscription,
        PlanChoices,
        SubscriptionTier,
    )

    org = Organization.objects.create(name="Cloud V2 Business Retention Org")
    tier, _ = SubscriptionTier.objects.get_or_create(name="payg")
    OrganizationSubscription.objects.create(
        organization=org,
        subscription_tier=tier,
        plan=PlanChoices.PAYG,
        status="active",
    )
    entitlements = mock.Mock()
    entitlements.get_limit.return_value = 30
    entitlements_mod = mock.Mock(Entitlements=entitlements)

    billing_v2 = types.ModuleType("ee.cloud.billing.billing_v2_views")
    billing_v2._subscription = lambda organization: object()  # type: ignore[attr-defined]
    billing_v2.catalog = lambda: {}  # type: ignore[attr-defined]
    billing_v2.state_for = lambda organization, sub, cat: {"plan": "business"}  # type: ignore[attr-defined]
    billing_pkg = types.ModuleType("ee.cloud.billing")
    billing_pkg.billing_v2_views = billing_v2  # type: ignore[attr-defined]

    with mock.patch.dict(
        "sys.modules",
        {
            "ee.usage.services.entitlements": entitlements_mod,
            "ee.cloud.billing": billing_pkg,
            "ee.cloud.billing.billing_v2_views": billing_v2,
        },
    ):
        window = retention.policy_window(str(org.id))
        assert window == 90

        # A partition past 30 + 90 days (120d) but inside 90 + 90 days (180d) is kept;
        # a partition older than 90 + 90 days is planned.
        ch = FakeCH(
            partitions={"spans": [("20260720", 100), ("20260601", 100)]},
            projects={
                ("spans", "20260720"): ["p1"],
                ("spans", "20260601"): ["p1"],
            },
        )
        plan = Planner(
            ch,
            mode="policy",
            now=NOW,
            grace_days=90,
            fixed_days=0,
            resolver=retention.policy_window,
            project_orgs=lambda ids: {"p1": str(org.id)},
        )
        actions = plan.plan(SPANS)
        assert [a.partition_id for a in actions] == ["20260601"]
        assert actions[0].windows == ((str(org.id), 90, "2026-06-18 12:00:00.000000"),)


@pytest.mark.django_db
def test_unverified_cloud_v2_plan_state_keeps_the_org():
    from accounts.models.organization import Organization
    from ee.usage.models.usage import (
        OrganizationSubscription,
        PlanChoices,
        SubscriptionTier,
    )
    from ee.usage.services.retention_policy import resolve_org_plan_config

    org = Organization.objects.create(name="Cloud V2 Unverified Retention Org")
    tier, _ = SubscriptionTier.objects.get_or_create(name="payg")
    OrganizationSubscription.objects.create(
        organization=org,
        subscription_tier=tier,
        plan=PlanChoices.PAYG,
        status="active",
    )
    entitlements = mock.Mock()
    entitlements.get_limit.return_value = 30
    entitlements_mod = mock.Mock(Entitlements=entitlements)

    # What state_for() returns when its billing lookup fails: no raise, the
    # legacy-mapped plan and state_unverified.
    billing_v2 = types.ModuleType("ee.cloud.billing.billing_v2_views")
    billing_v2._subscription = lambda organization: object()  # type: ignore[attr-defined]
    billing_v2.catalog = lambda: {}  # type: ignore[attr-defined]
    billing_v2.state_for = lambda organization, sub, cat: {  # type: ignore[attr-defined]
        "plan": "team",
        "state_unverified": True,
    }
    billing_pkg = types.ModuleType("ee.cloud.billing")
    billing_pkg.billing_v2_views = billing_v2  # type: ignore[attr-defined]

    with mock.patch.dict(
        "sys.modules",
        {
            "ee.usage.services.entitlements": entitlements_mod,
            "ee.cloud.billing": billing_pkg,
            "ee.cloud.billing.billing_v2_views": billing_v2,
        },
    ):
        with pytest.raises(LookupError):
            retention.policy_window(str(org.id))

        ch = FakeCH(
            partitions={"spans": [("20250101", 100)]},
            projects={("spans", "20250101"): ["p1"]},
        )
        plan = Planner(
            ch,
            mode="policy",
            now=NOW,
            grace_days=90,
            fixed_days=0,
            resolver=retention.policy_window,
            project_orgs=lambda ids: {"p1": str(org.id)},
        )
        assert plan.plan(SPANS) == []
        assert plan.stats.counts()["unresolved_orgs"] == 1

        # Non-strict callers keep the unverified legacy-mapped plan.
        assert resolve_org_plan_config(org).plan_key == "team"


def test_missing_or_failed_plan_config_is_unresolved():
    with pytest.raises(retention.RetentionUnresolved):
        _window(plan="payg", plan_config=None)
    with pytest.raises(RuntimeError):
        _window(plan="payg", plan_config=RuntimeError("billing v2 down"))


@pytest.mark.parametrize("plan", [None, "", "no-such-plan"])
def test_no_subscription_or_unknown_plan_is_unresolved(plan):
    with pytest.raises(retention.RetentionUnresolved):
        _window(plan=plan)


def test_a_failed_contract_lookup_is_not_swallowed():
    with pytest.raises(RuntimeError):
        _window(plan="team", contract=RuntimeError("db down"))
    ch = FakeCH(
        partitions={"spans": [("20250101", 100)]},
        projects={("spans", "20250101"): ["p1"]},
    )
    plan = Planner(
        ch,
        mode="policy",
        now=NOW,
        grace_days=90,
        fixed_days=0,
        resolver=lambda org: _window(plan="team", contract=RuntimeError("db down")),
        project_orgs=lambda ids: {"p1": "o1"},
    )
    assert plan.plan(SPANS) == []
    assert plan.stats.counts()["unresolved_orgs"] == 1


def test_strict_contract_lookup_reraises():
    from ee.usage.models.custom_billing import OrganizationBillingContract
    from ee.usage.services.retention_policy import (
        _resolve_active_contract_retention_days,
    )

    with mock.patch.object(
        OrganizationBillingContract,
        "objects",
        mock.Mock(**{"filter.side_effect": RuntimeError}),
    ):
        assert _resolve_active_contract_retention_days("org", "traces") is None
        with pytest.raises(RuntimeError):
            _resolve_active_contract_retention_days("org", "traces", strict=True)


def test_actions_carry_org_window_and_cutoff():
    ch = FakeCH(
        partitions={"spans": [("20260801", 100)]},
        projects={("spans", "20260801"): ["p1", "p2"]},
    )
    (action,) = planner(
        ch, windows={"o1": 30, "o2": 365}, orgs={"p1": "o1", "p2": "o2"}
    ).plan(SPANS)
    assert action.windows == (("o1", 30, "2026-08-17 12:00:00.000000"),)
    (fixed,) = planner(
        FakeCH(partitions={"spans": [("20250101", 1)]}), mode="fixed", fixed=30, grace=0
    ).plan(SPANS)
    assert fixed.windows == (("*", 30, "2026-11-15 12:00:00.000000"),)


def test_org_filter_only_removes_that_orgs_rows():
    ch = FakeCH(
        partitions={"spans": [("20250101", 100)]},
        projects={("spans", "20250101"): ["p1", "p2"]},
    )
    plan = planner(ch, windows={"o1": 30, "o2": 30}, orgs={"p1": "o1", "p2": "o2"})
    plan.org = "o1"
    (action,) = plan.plan(SPANS)
    assert action.kind == "delete" and action.params["p0"] == ("p1",)
    assert [org for org, _, _ in action.windows] == ["o1"]
    fixed = planner(
        FakeCH(partitions={"spans": [("20250101", 1)]}), mode="fixed", fixed=30
    )
    fixed.org = "o1"
    assert fixed.plan(SPANS) == [] and fixed.plan(DEAD) == []


def test_a_window_changed_since_planning_skips_the_action():
    ch = FakeCH(
        partitions={"spans": [("20250101", 1), ("20250102", 1)]},
        projects={("spans", "20250101"): ["p1"], ("spans", "20250102"): ["p2"]},
    )
    reads = {"o1": [30, 365], "o2": [30, 30]}
    executor = mock.Mock()
    summary = run(
        client=ch,
        now=NOW,
        mode="policy",
        resolver=lambda org: reads[org].pop(0),
        project_orgs=lambda ids: {"p1": "o1", "p2": "o2"},
        cluster="",
        apply=True,
        max_bytes=GIB,
        tables=[SPANS],
        executor=executor,
        pg_stager=lambda _client, _action: 0,
        pg_drainer=lambda _client, **_kw: 0,
    )
    assert summary["skipped"] == 1 and summary["applied"] == 1
    (((_, action), _),) = executor.call_args_list
    assert action.partition_id == "20250102"


def test_budget_also_covers_drops():
    ch = FakeCH(
        partitions={"spans": [("20250101", 6 * GIB), ("20250102", 6 * GIB)]},
        projects={("spans", "20250101"): ["p1"], ("spans", "20250102"): ["p1"]},
    )
    executor = mock.Mock()
    summary = _run(
        ch, apply=True, max_bytes=10 * GIB, tables=[SPANS], executor=executor
    )
    assert summary["stopped"] == "budget" and summary["applied"] == 1


def test_policy_run_never_reads_the_metrics_provider(settings):
    ch = FakeCH(
        partitions={"spans": [("20250101", 1)]},
        projects={("spans", "20250101"): ["p1"]},
    )
    with mock.patch(
        "tfc.capabilities.retention.current_trace_retention_days"
    ) as provider:
        _run(ch, apply=False, max_bytes=GIB, tables=[SPANS])
    provider.assert_not_called()


def test_values_are_always_bound_never_formatted():
    hostile = "x') OR 1=1 --"
    ch = FakeCH(
        partitions={"spans": [("20250101", 1)]},
        projects={("spans", "20250101"): [hostile, "p2"]},
    )
    plan = Planner(
        ch,
        mode="policy",
        now=NOW,
        grace_days=90,
        fixed_days=0,
        resolver=lambda org: 30 if org == "o1" else -1,
        project_orgs=lambda ids: {hostile: "o1", "p2": "o2"},
    )
    (action,) = plan.plan(SPANS)
    assert action.params["p0"] == (hostile,)
    execute(ch, action, sleep=lambda _: None)
    assert ch.alters
    for query, _, _ in ch.calls:
        assert hostile not in query and "o1" not in query
