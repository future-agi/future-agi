import asyncio
import json
from datetime import datetime
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tracer.models.project import Project
from tracer.socket import GraphDataConsumer
from tracer.tests.eval_task_factories import make_config, make_template


def _ordered_series(data):
    return [
        (series["name"], [point["value"] for point in series["value"]])
        for series in data
    ]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "eval_id", ["", "config-1"], ids=["all-evaluations", "selected-evaluation"]
)
@pytest.mark.parametrize(
    ("first", "last", "name", "expected"),
    [
        (
            {"yes": {"score": 75}, "no": {"score": 25}},
            {"yes": {"score": 40}, "no": {"score": 60}},
            "Preference",
            [("yes", [75, 0, 40]), ("no", [25, 0, 60])],
        ),
        ({"score": 75}, {"score": 40}, "Quality", [("Quality", [75, 0, 40])]),
    ],
    ids=["choice", "numeric"],
)
async def test_evaluation_keeps_values_across_time_buckets(
    eval_id, first, last, name, expected
):
    consumer = GraphDataConsumer()
    consumer.project_id = "project-1"
    consumer.interval = "hour"
    consumer.graph = "charts"
    consumer.eval_id = eval_id
    consumer.property = ""
    consumer.filters = [
        {
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [
                    "2026-01-01T10:00:00.000Z",
                    "2026-01-01T12:00:00.000Z",
                ],
            }
        }
    ]
    rows = [
        (
            datetime(2026, 1, 1, 10),
            "config-1",
            json.dumps({"metric_config-1": first}),
            name,
        ),
        (
            datetime(2026, 1, 1, 12),
            "config-1",
            json.dumps({"metric_config-1": last}),
            name,
        ),
    ]
    if eval_id:
        rows.insert(
            1,
            (
                datetime(2026, 1, 1, 11),
                "config-2",
                json.dumps({"metric_config-2": {"score": 50}}),
                "Other",
            ),
        )
    consumer.fetch_raw_data = AsyncMock(
        side_effect=[rows, [(name,)]] if eval_id else None,
        return_value=rows if not eval_id else None,
    )
    consumer.send_json = AsyncMock()

    await consumer.send_evaluation_data()

    result = consumer.send_json.await_args.args[0]["data"]
    assert list(result) == ["config-1"]
    assert _ordered_series(result["config-1"]["data"]) == expected


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("metric", "expected"),
    [
        ({"yes": {"score": 75}, "no": {"score": 25}}, [("yes", [75]), ("no", [25])]),
        ({"score": 75}, [("Quality", [75])]),
    ],
    ids=["single-choice-bucket", "numeric-bucket"],
)
@pytest.mark.parametrize(
    "eval_id", ["", "config-1"], ids=["all-evaluations", "selected-evaluation"]
)
async def test_evaluation_single_bucket_output(metric, expected, eval_id):
    consumer = GraphDataConsumer()
    consumer.project_id = "project-1"
    consumer.interval = "hour"
    consumer.graph = "charts"
    consumer.eval_id = eval_id
    consumer.property = ""
    consumer.filters = []
    rows = [
        (
            datetime(2026, 1, 1, 10),
            "config-1",
            json.dumps({"metric_config-1": metric}),
            "Quality",
        )
    ]
    consumer.fetch_raw_data = AsyncMock(
        side_effect=[rows, [("Quality",)]] if eval_id else None,
        return_value=rows if not eval_id else None,
    )
    consumer.send_json = AsyncMock()

    await consumer.send_evaluation_data()

    data = consumer.send_json.await_args.args[0]["data"]["config-1"]["data"]
    assert _ordered_series(data) == expected


@pytest.mark.unit
@pytest.mark.asyncio
async def test_selected_evaluation_without_rows_keeps_empty_series():
    consumer = GraphDataConsumer()
    consumer.project_id = "project-1"
    consumer.interval = "hour"
    consumer.graph = "charts"
    consumer.eval_id = "config-1"
    consumer.property = ""
    consumer.filters = []
    consumer.fetch_raw_data = AsyncMock(side_effect=[[], [("Quality",)]])
    consumer.send_json = AsyncMock()

    await consumer.send_evaluation_data()

    assert consumer.send_json.await_args.args[0]["data"] == {
        "config-1": {"name": "", "data": [{"name": "Quality", "value": []}]}
    }


@pytest.mark.unit
@pytest.mark.asyncio
async def test_selected_evaluation_without_a_stored_name_keeps_empty_series():
    consumer = GraphDataConsumer()
    consumer.project_id = "project-1"
    consumer.interval = "hour"
    consumer.graph = "charts"
    consumer.eval_id = "config-1"
    consumer.property = ""
    consumer.filters = []
    consumer.fetch_raw_data = AsyncMock(side_effect=[[], []])
    consumer.send_json = AsyncMock()

    await consumer.send_evaluation_data()

    assert consumer.send_json.await_args.args[0]["data"] == {
        "config-1": {"name": "", "data": [{"name": "", "value": []}]}
    }


@pytest.mark.unit
@pytest.mark.asyncio
async def test_selected_evaluation_with_only_other_rows_keeps_empty_series():
    consumer = GraphDataConsumer()
    consumer.project_id = "project-1"
    consumer.interval = "hour"
    consumer.graph = "charts"
    consumer.eval_id = "config-1"
    consumer.property = ""
    consumer.filters = []
    other_rows = [
        (
            datetime(2026, 1, 1, 10),
            "config-2",
            json.dumps({"metric_config-2": {"score": 50}}),
            "Other",
        )
    ]
    consumer.fetch_raw_data = AsyncMock(side_effect=[other_rows, [("Quality",)]])
    consumer.send_json = AsyncMock()

    await consumer.send_evaluation_data()

    assert consumer.send_json.await_args.args[0]["data"] == {
        "config-1": {"name": "", "data": [{"name": "Quality", "value": []}]}
    }


def _filter(column_id, filter_type, filter_op, filter_value):
    return {
        "column_id": column_id,
        "filter_config": {
            "filter_type": filter_type,
            "filter_op": filter_op,
            "filter_value": filter_value,
        },
    }


def _charts_consumer(filters):
    consumer = GraphDataConsumer()
    consumer.project_id = "project-1"
    consumer.interval = "hour"
    consumer.graph = "charts"
    consumer.eval_id = ""
    consumer.property = ""
    consumer.filters = filters
    consumer.fetch_raw_data = AsyncMock(return_value=[])
    consumer.send_json = AsyncMock()
    return consumer


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "choice"),
    [("checkout", "yes"), ("alpha' OR '1'='1", "ye's")],
    ids=["plain-values", "quoted-values"],
)
async def test_evaluation_query_passes_filter_values_as_parameters(value, choice):
    consumer = _charts_consumer(
        [
            _filter("run_name", "text", "contains", value),
            _filter("node_type", "text", "equals", value),
            _filter(f"cfg_{choice}", "number", "greater_than", 50),
            _filter("cfg", "array", "contains", value),
        ]
    )

    await consumer.send_evaluation_data()

    sql, params = consumer.fetch_raw_data.await_args_list[0].args
    assert params == [
        *(["project-1"] * 5),
        f"%{value}%",
        value,
        f"%{value}%",
        "metric_cfg",
        choice,
        50.0,
    ]
    assert value not in sql
    assert f"'{choice}'" not in sql
    assert sql.count("%s") == len(params)
    assert "%" not in sql.replace("%s", "")
    assert "t.run_name ILIKE %s AND os.observation_type = %s" in sql
    assert "str_list_values::text ILIKE %s" in sql
    assert sql.rindex("GROUP BY") < sql.index("having COALESCE(")
    assert "%s, %s, 'score'" in sql
    assert sql.rstrip().endswith("> %s;")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_evaluation_query_without_filters_binds_only_project_ids():
    consumer = _charts_consumer([])

    await consumer.send_evaluation_data()

    sql, params = consumer.fetch_raw_data.await_args_list[0].args
    assert params == ["project-1"] * 5
    assert sql.count("%s") == 5
    assert "%" not in sql.replace("%s", "")
    assert sql.rstrip().endswith(";")
    assert "having" not in sql


CREATED_AT_WINDOW = ["2026-01-01T10:00:00.000Z", "2026-01-01T12:00:00.000Z"]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unbounded_filters",
    [[], [_filter(None, "datetime", "between", CREATED_AT_WINDOW)]],
    ids=["no-window", "window-without-column-id"],
)
async def test_evaluation_ctes_are_bounded_only_by_the_created_at_window(
    unbounded_filters,
):
    run_name = _filter("run_name", "text", "contains", "checkout")
    bounded = _charts_consumer(
        [_filter("created_at", "datetime", "between", CREATED_AT_WINDOW), run_name]
    )
    unbounded = _charts_consumer([*unbounded_filters, run_name])

    await bounded.send_evaluation_data()
    await unbounded.send_evaluation_data()

    sql, params = bounded.fetch_raw_data.await_args_list[0].args
    plain_sql, plain_params = unbounded.fetch_raw_data.await_args_list[0].args
    sql, plain_sql = " ".join(sql.split()), " ".join(plain_sql.split())
    assert params == [*(["project-1", *CREATED_AT_WINDOW] * 5), "%checkout%"]
    assert sql.count("%s") == len(params)
    cte_bound = "WHERE project_id = %s AND os.created_at BETWEEN %s AND %s )"
    span_bound = "WHERE os.project_id = %s AND os.created_at BETWEEN %s AND %s"
    assert sql.count(cte_bound) == 3
    assert sql.count(span_bound) == 2
    # Without a created_at window the SQL is the same minus the bounds.
    assert plain_params == [*(["project-1"] * 5), "%checkout%"]
    stripped = sql.replace(" AND os.created_at BETWEEN %s AND %s", "")
    assert stripped == plain_sql


BROAD_CREATED_AT_WINDOW = ["2025-12-01T00:00:00.000Z", "2026-02-01T00:00:00.000Z"]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("created_at_filters", "bounds", "values"),
    [
        (
            [
                _filter(
                    "created_at",
                    "datetime",
                    "greater_than_or_equal",
                    CREATED_AT_WINDOW[0],
                ),
                _filter("created_at", "datetime", "less_than", CREATED_AT_WINDOW[1]),
            ],
            "os.created_at >= %s AND os.created_at < %s",
            CREATED_AT_WINDOW,
        ),
        (
            [
                _filter("created_at", "datetime", "between", BROAD_CREATED_AT_WINDOW),
                _filter("created_at", "datetime", "between", CREATED_AT_WINDOW),
            ],
            "os.created_at BETWEEN %s AND %s AND os.created_at BETWEEN %s AND %s",
            [*BROAD_CREATED_AT_WINDOW, *CREATED_AT_WINDOW],
        ),
    ],
    ids=["paired-comparisons", "overlapping-ranges"],
)
async def test_evaluation_ctes_reuse_every_created_at_bound(
    created_at_filters, bounds, values
):
    consumer = _charts_consumer(
        [_filter("run_name", "text", "contains", "checkout"), *created_at_filters]
    )

    await consumer.send_evaluation_data()

    sql, params = consumer.fetch_raw_data.await_args_list[0].args
    sql = " ".join(sql.split())
    # Each CTE and the outer WHERE apply every created_at predicate, with the
    # operator it was sent with, and no other created_at predicate.
    assert sql.count(f"project_id = %s AND {bounds}") == 5
    assert sql.count("AND os.created_at") == 5 * len(created_at_filters)
    assert params == [*(["project-1", *values] * 5), "%checkout%"]
    assert sql.count("%s") == len(params)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_selected_evaluation_name_is_read_from_the_project():
    consumer = _charts_consumer([])
    consumer.eval_id = "config-1"
    consumer.organization_id = "org-1"
    consumer.fetch_raw_data = AsyncMock(side_effect=[[], [("Quality",)]])

    await consumer.send_evaluation_data()

    sql, params = consumer.fetch_raw_data.await_args_list[1].args
    assert params == ["config-1", "project-1", "org-1"]
    assert sql.count("%s") == 3
    assert "tcec.project_id = %s" in sql
    assert "tp.organization_id = %s" in sql


# Socket frames: the project and evaluations named in a frame must be ones the
# signed-in member may open.

PASSWORD = "Synthetic-graph-socket-password"
REFUSED_CLOSE_CODE = 4003


@pytest.fixture
def graph_channel_layer(settings):
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }


def _join(user, org, workspace, *, level):
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org,
        role="Owner" if level >= Level.OWNER else "Member",
        level=level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        organization_membership=membership,
        role="Workspace Admin" if level >= Level.OWNER else "Workspace Member",
        level=Level.WORKSPACE_ADMIN if level >= Level.OWNER else Level.WORKSPACE_MEMBER,
        is_active=True,
    )


def _user(org, role):
    suffix = uuid4().hex
    return User.objects.create_user(
        email=f"{role.lower()}-{suffix}@example.invalid",
        password=PASSWORD,
        name=f"Synthetic {role}",
        organization=org,
        organization_role=role,
    )


def _tenant():
    """Return ``(org, owner, member, workspace)``; both users join the
    organization's default workspace."""

    org = Organization.objects.create(name=f"Synthetic graph tenant {uuid4().hex}")
    set_workspace_context(organization=org)
    try:
        owner = _user(org, "Owner")
        workspace = Workspace.no_workspace_objects.create(
            name="Synthetic Workspace",
            organization=org,
            created_by=owner,
            is_active=True,
            is_default=True,
        )
        _join(owner, org, workspace, level=Level.OWNER)
        member = _user(org, "Member")
        _join(member, org, workspace, level=Level.MEMBER)
        return org, owner, member, workspace
    finally:
        clear_workspace_context()


def _project(org, workspace, owner):
    return Project.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        model_type="GenerativeLLM",
        name=f"Synthetic graph project {uuid4().hex}",
        trace_type="observe",
        user=owner,
    )


def _eval_config(project, workspace):
    template = make_template(
        organization=project.organization,
        workspace=workspace,
        name=f"Synthetic template {uuid4().hex}",
    )
    return make_config(
        project=project, template=template, name=f"Synthetic eval {uuid4().hex}"
    )


def _send_frame(user, org, frame):
    """Send one frame as ``user``; return the socket's events and the two
    chart query methods, which only record their calls."""

    fetch_data = AsyncMock(return_value=[])
    fetch_raw_data = AsyncMock(return_value=[])

    async def run():
        socket = WebsocketCommunicator(
            GraphDataConsumer.as_asgi(), f"/ws/graphs/?organization_id={org.pk}"
        )
        socket.scope["user"] = user
        connected, code = await socket.connect(timeout=10)
        assert connected, code
        try:
            await socket.send_json_to(frame)
            events = []
            while not await socket.receive_nothing(timeout=0.5):
                events.append(await socket.receive_output(timeout=5))
            return events
        finally:
            await socket.disconnect()

    with (
        patch.object(GraphDataConsumer, "fetch_data", fetch_data),
        patch.object(GraphDataConsumer, "fetch_raw_data", fetch_raw_data),
    ):
        events = asyncio.run(run())
    return events, fetch_data, fetch_raw_data


def _frames(events):
    return [json.loads(e["text"]) for e in events if e["type"] == "websocket.send"]


def _closed(events):
    return [e.get("code") for e in events if e["type"] == "websocket.close"]


def _assert_refused(events, fetch_data, fetch_raw_data):
    assert (_frames(events), _closed(events)) == ([], [REFUSED_CLOSE_CODE])
    assert fetch_data.await_count == 0
    assert fetch_raw_data.await_count == 0


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("graph_channel_layer")
def test_graph_frame_for_own_project_is_answered():
    org, owner, member, workspace = _tenant()
    project = _project(org, workspace, owner)

    events, fetch_data, fetch_raw_data = _send_frame(
        member, org, {"projectId": str(project.id), "graph": "charts"}
    )

    frames = _frames(events)
    assert _closed(events) == []
    assert len(frames) == 5
    assert {frame["project_id"] for frame in frames} == {str(project.id)}
    assert fetch_data.await_count == 4
    assert {call.args[2]["project_id"] for call in fetch_data.await_args_list} == {
        str(project.id)
    }
    assert fetch_raw_data.await_count == 1


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("graph_channel_layer")
def test_graph_frame_for_another_organizations_project_is_refused():
    org, _, member, _ = _tenant()
    other_org, other_owner, _, other_workspace = _tenant()
    project = _project(other_org, other_workspace, other_owner)

    events, fetch_data, fetch_raw_data = _send_frame(
        member, org, {"projectId": str(project.id), "graph": "charts"}
    )

    _assert_refused(events, fetch_data, fetch_raw_data)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("graph_channel_layer")
def test_graph_frame_for_a_workspace_the_member_cannot_open_is_refused():
    org, owner, member, _ = _tenant()
    restricted = Workspace.no_workspace_objects.create(
        name="Synthetic Restricted Workspace",
        organization=org,
        created_by=owner,
        is_active=True,
        is_default=False,
    )
    project = _project(org, restricted, owner)

    events, fetch_data, fetch_raw_data = _send_frame(
        member, org, {"projectId": str(project.id), "graph": "charts"}
    )

    _assert_refused(events, fetch_data, fetch_raw_data)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("graph_channel_layer")
def test_graph_frame_for_a_deleted_project_is_refused():
    org, owner, member, workspace = _tenant()
    project = _project(org, workspace, owner)
    Project.no_workspace_objects.filter(id=project.id).update(deleted=True)

    events, fetch_data, fetch_raw_data = _send_frame(
        member, org, {"projectId": str(project.id), "graph": "charts"}
    )

    _assert_refused(events, fetch_data, fetch_raw_data)


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("graph_channel_layer")
def test_graph_frame_with_own_evaluation_is_answered():
    org, owner, member, workspace = _tenant()
    project = _project(org, workspace, owner)
    config = _eval_config(project, workspace)

    events, _, fetch_raw_data = _send_frame(
        member,
        org,
        {
            "projectId": str(project.id),
            "graph": "charts",
            "evalIds": [str(config.id)],
        },
    )

    assert _closed(events) == []
    evaluations = [f for f in _frames(events) if f.get("type") == "evaluations"]
    assert [list(frame["data"]) for frame in evaluations] == [[str(config.id)]]
    name_params = fetch_raw_data.await_args_list[1].args[1]
    assert name_params == [str(config.id), str(project.id), str(org.pk)]


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("graph_channel_layer")
@pytest.mark.parametrize("position", ["only", "after-own"])
@pytest.mark.parametrize(
    "owner_of_eval", ["other-project", "other-organization", "malformed"]
)
def test_graph_frame_with_an_evaluation_outside_the_project_is_refused(
    owner_of_eval, position
):
    org, owner, member, workspace = _tenant()
    project = _project(org, workspace, owner)
    own_config = _eval_config(project, workspace)
    if owner_of_eval == "other-project":
        sibling = _project(org, workspace, owner)
        eval_id = str(_eval_config(sibling, workspace).id)
    elif owner_of_eval == "other-organization":
        other_org, other_owner, _, other_workspace = _tenant()
        foreign = _project(other_org, other_workspace, other_owner)
        eval_id = str(_eval_config(foreign, other_workspace).id)
    else:
        eval_id = "not-an-evaluation-id"
    eval_ids = [eval_id] if position == "only" else [str(own_config.id), eval_id]

    events, fetch_data, fetch_raw_data = _send_frame(
        member,
        org,
        {"projectId": str(project.id), "graph": "charts", "evalIds": eval_ids},
    )

    _assert_refused(events, fetch_data, fetch_raw_data)
