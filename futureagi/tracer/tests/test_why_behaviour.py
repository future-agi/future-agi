"""How agent behaviour differs between versions: per-run rows from fixture
sums and their order, the path share and ghost steps, too few runs or no
common day, bounded reads, prompt versions the project can see, and the API's
licence, project scope, missing cluster and read-only access."""

from datetime import datetime
from types import SimpleNamespace

import pytest
from clickhouse_driver.errors import ServerException
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tracer.models.project import Project
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2 import query_service
from tracer.services.clickhouse.v2.query_builders import why_behaviour as sql
from tracer.services.why import behaviour, events
from tracer.views.why import WhyBehaviourView

BEHAVIOUR = "/tracer/why/behaviour/"
DAY = datetime(2026, 11, 30)
NEXT_DAY = datetime(2026, 12, 1)
MODEL = {
    "kind": "model",
    "value": "openai/gpt-5",
    "peers": [],
    "label": "openai/gpt-5",
}
PROJECT = SimpleNamespace(id="p1")


def tools(**calls):
    """A sumMap result: names in order, and their values."""
    names = sorted(calls)
    return (names, [calls[name] for name in names])


def side(had, traces, day=DAY, tool_sum=None, tool_sq=None, **sums):
    row = {
        "day": day,
        "had": had,
        "traces": traces,
        "llm_sum": 0.0,
        "llm_sq": 0.0,
        "span_sum": 0.0,
        "span_sq": 0.0,
        "token_sum": 0.0,
        "token_sq": 0.0,
        "token_llm": 0.0,
        "errored_sum": 0.0,
        "tool_sum": tool_sum or ([], []),
        "tool_sq": tool_sq or ([], []),
    }
    row.update(sums)
    return row


# Side a: 10 runs of 2 LLM calls, 5 spans and 200 output tokens, one search
# and one lookup each; one errored; one run in ten took notes.
A = side(
    0,
    10,
    llm_sum=20,
    llm_sq=40,
    span_sum=50,
    span_sq=250,
    token_sum=2000,
    token_sq=400_000,
    token_llm=4000,
    errored_sum=1,
    tool_sum=tools(lookup=10, notes=1, search=10),
    tool_sq=tools(lookup=10, notes=1, search=10),
)
# Side b: 5 runs of 1 call, 4 spans and 50 tokens, 5 of 3 calls, 6 spans and
# 90 tokens; three searches and one refund each; five errored; notes as a.
B = side(
    1,
    10,
    llm_sum=20,
    llm_sq=50,
    span_sum=50,
    span_sq=260,
    token_sum=700,
    token_sq=53_000,
    token_llm=1600,
    errored_sum=5,
    tool_sum=tools(notes=1, refund=10, search=30),
    tool_sq=tools(notes=1, refund=10, search=90),
)
# Side b also ran on a day side a did not: that day is not compared.
B_ALONE = side(1, 5, day=NEXT_DAY, llm_sum=50, llm_sq=500, errored_sum=5)
PATHS = [
    {
        "had": 0,
        "path": ["lookup", "refund", "reminder", "reply"],
        "truncated": 0,
        "traces": 6,
    },
    {"had": 1, "path": ["lookup", "refund", "reply"], "truncated": 0, "traces": 7},
]
EIGHT = [f"s{step}" for step in range(1, 9)]


def reads(measures, paths=()):
    """Answer the measures read and the path read, and record both."""
    seen: list[tuple[str, dict]] = []

    def run(query, params):
        seen.append((query, params))
        if "groupArraySortedIf" in query:
            return list(paths)
        return list(measures)

    return run, seen


def summarise(measures, paths=(), candidate=MODEL):
    run, seen = reads(measures, paths)
    result = behaviour.summarise(PROJECT, DAY, NEXT_DAY, candidate, run=run)
    return result, seen


def by_key(result):
    return {row["key"]: row for row in result["rows"]}


@pytest.fixture
def licensed(monkeypatch):
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision

    allowed = {"insights"}
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(
            allowed=feature_id in allowed, feature_id=feature_id
        ),
    )
    return allowed


def project_in(organization, workspace, name):
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def body(project, candidate=None, **fields):
    return {
        "project_id": str(project.id),
        "start": "2026-11-30T00:00:00Z",
        "end": "2026-12-02T00:00:00Z",
        "candidate": candidate or {"kind": "model", "value": "openai/gpt-5"},
        **fields,
    }


def test_rows_are_per_run_measures_of_each_side_on_the_same_days():
    result, _ = summarise([A, B, B_ALONE], PATHS)
    assert result["traces"] == {"a": 10, "b": 10}
    assert result["a"] == {"label": "Other models"}
    assert result["b"] == {"label": "openai/gpt-5"}
    assert result["reason"] is None
    rows = by_key(result)
    values = {key: (row["a"], row["b"], row["unit"]) for key, row in rows.items()}
    assert values == {
        "tool:search": (1.0, 3.0, "per run"),
        "tool:lookup": (1.0, 0.0, "per run"),
        "tool:refund": (0.0, 1.0, "per run"),
        "output_tokens": (100.0, 35.0, "tokens"),
        "errored_runs": (10.0, 50.0, "%"),
        "llm_calls": (2.0, 2.0, "per run"),
        "spans": (5.0, 5.0, "per run"),
    }
    # The tokens per call spread is the linearised one: none on side a, and
    # 2250 / 20 calls on side b, so the gap is -65 over sqrt(112.5 / 2).
    assert rows["output_tokens"]["change"] == -8.6667
    # Error shares: 0.4 over sqrt((0.09 + 0.25) / 2).
    assert rows["errored_runs"]["change"] == 0.9701
    assert rows["llm_calls"]["change"] == 0.0
    # Measures with no spread on either side reach the cap.
    assert rows["tool:search"]["change"] == behaviour.MAX_CHANGE
    assert rows["tool:lookup"]["change"] == -behaviour.MAX_CHANGE
    assert {row["label"] for row in result["rows"]} >= {"LLM calls", "Spans"}


def test_rows_come_largest_standardised_change_first_with_the_top_tools():
    result, _ = summarise([A, B], PATHS)
    # Notes moved least of the four tools, so only three tool rows show.
    assert [row["key"] for row in result["rows"]] == [
        "tool:search",
        "tool:lookup",
        "tool:refund",
        "output_tokens",
        "errored_runs",
        "llm_calls",
        "spans",
    ]


def test_a_side_with_no_llm_call_has_no_tokens_per_call():
    quiet = {**B, "llm_sum": 0, "llm_sq": 0, "token_sum": 0, "token_llm": 0}
    result, _ = summarise([A, quiet], PATHS)
    last = result["rows"][-1]
    assert last["key"] == "output_tokens"
    assert (last["a"], last["b"], last["change"]) == (100.0, None, None)


def test_the_path_is_each_sides_most_common_with_its_share():
    result, seen = summarise([A, B, B_ALONE], PATHS)
    path = result["path"]
    assert path["a"]["share"] == 0.6 and path["b"]["share"] == 0.7
    assert [step["name"] for step in path["a"]["steps"]] == [
        "lookup",
        "refund",
        "reminder",
        "reply",
    ]
    assert not any(step["ghost"] for step in path["a"]["steps"])
    assert path["a"]["truncated"] is False and path["b"]["truncated"] is False
    # The path read covers only the days both sides ran.
    assert seen[1][1]["days"] == ["2026-11-30"]


def test_a_step_only_one_side_has_is_a_ghost_on_the_other():
    result, _ = summarise([A, B], PATHS)
    assert result["path"]["b"]["steps"] == [
        {"name": "lookup", "ghost": False},
        {"name": "refund", "ghost": False},
        {"name": "reminder", "ghost": True},
        {"name": "reply", "ghost": False},
    ]
    old, new = behaviour.ghost_steps(
        ["read", "docs", "edit", "build", "report"],
        ["read", "search", "edit", "report"],
    )
    assert [(step["name"], step["ghost"]) for step in old] == [
        ("read", False),
        ("docs", False),
        ("search", True),
        ("edit", False),
        ("build", False),
        ("report", False),
    ]
    assert [(step["name"], step["ghost"]) for step in new] == [
        ("read", False),
        ("docs", True),
        ("search", False),
        ("edit", False),
        ("build", True),
        ("report", False),
    ]
    # A step both sides have, in another place, is not a ghost.
    swapped = behaviour.ghost_steps(["a", "b"], ["b", "a"])
    assert not any(step["ghost"] for steps in swapped for step in steps)


def named(steps):
    return [(step["name"], step["ghost"]) for step in steps]


def test_ghost_steps_line_up_only_where_the_differing_steps_are_unique():
    # A repeated search the old path has elsewhere gets no ghost, so the rows
    # differ in length.
    old, new = behaviour.ghost_steps(
        ["search", "think", "reminder", "reply"],
        ["search", "think", "search", "reply"],
    )
    assert named(old) == [
        ("search", False),
        ("think", False),
        ("reminder", False),
        ("reply", False),
    ]
    assert named(new) == [
        ("search", False),
        ("think", False),
        ("reminder", True),
        ("search", False),
        ("reply", False),
    ]
    # A replaced block holding a step the other path has elsewhere: the ghost
    # follows the block, not the place its step holds on the other side.
    old, new = behaviour.ghost_steps(["x", "x2", "p", "s"], ["s", "x", "x2", "q"])
    assert named(old) == [
        ("x", False),
        ("x2", False),
        ("p", False),
        ("s", False),
        ("q", True),
    ]
    assert named(new) == [
        ("s", False),
        ("x", False),
        ("x2", False),
        ("p", True),
        ("q", False),
    ]


def test_a_truncated_side_gets_no_ghost_step():
    # Side a's path goes on past eight steps, so it may still reply; side b's
    # path is whole, so it never takes s8.
    replies = [*EIGHT[:7], "reply"]
    old, new = behaviour.ghost_steps(EIGHT, replies, cut_a=True)
    assert named(old) == [(name, False) for name in EIGHT]
    assert named(new) == [
        *[(name, False) for name in EIGHT[:7]],
        ("s8", True),
        ("reply", False),
    ]
    # Uncut, side a would show reply as a ghost.
    assert ("reply", True) in named(behaviour.ghost_steps(EIGHT, replies)[0])
    paths = [
        {"had": 0, "path": EIGHT, "truncated": 1, "traces": 4},
        {"had": 1, "path": replies, "truncated": 0, "traces": 5},
    ]
    result, _ = summarise([A, B], paths)
    path = result["path"]
    assert path["a"]["truncated"] is True and path["b"]["truncated"] is False
    assert not any(step["ghost"] for step in path["a"]["steps"])
    assert path["a"]["share"] == 0.4


def test_a_step_with_no_name_is_shown_unnamed():
    old, new = behaviour.ghost_steps(["", "reply"], ["reply"])
    assert named(old) == [(behaviour.UNNAMED_STEP, False), ("reply", False)]
    assert named(new) == [(behaviour.UNNAMED_STEP, True), ("reply", False)]
    # Steps are matched on their names as sent, not on the shown name.
    same = behaviour.ghost_steps([""], [behaviour.UNNAMED_STEP])
    assert named(same[1]) == [
        (behaviour.UNNAMED_STEP, True),
        (behaviour.UNNAMED_STEP, False),
    ]


def test_a_most_common_path_of_one_run_gives_no_path_diff():
    # No two of side a's runs agree, so its top path is one arbitrary run's.
    lone = [{**PATHS[0], "traces": behaviour.MIN_PATH_TRACES - 1}, PATHS[1]]
    result, seen = summarise([A, B], lone)
    assert result["path"] is None and result["reason"] is None
    assert result["rows"] and len(seen) == 2


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error",
    [ReadDeadlineExceeded(), ServerException("Estimated runtime", code=160)],
    ids=["deadline", "too-slow"],
)
def test_only_a_path_budget_failure_preserves_the_computed_rows(
    auth_client, observe_project, licensed, monkeypatch, error
):
    def path_over_budget(_query, params):
        if "days" in params:
            raise error
        return [A, B]

    monkeypatch.setattr(events, "connected_rows", path_over_budget)
    response = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["rows"] == summarise([A, B], PATHS)[0]["rows"]
    assert result["traces"] == {"a": 10, "b": 10}
    assert result["path"] is None and result["reason"] == "path_budget_exceeded"

    def measures_over_budget(*_):
        raise error

    monkeypatch.setattr(events, "connected_rows", measures_over_budget)
    response = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert b"read_budget_exceeded" in response.content


def test_a_tool_with_no_name_is_labelled_unnamed():
    nameless = {
        **B,
        "tool_sum": (["", "search"], [20, 30]),
        "tool_sq": (["", "search"], [40, 90]),
    }
    result, _ = summarise([A, nameless], PATHS)
    row = by_key(result)["tool:"]
    assert (row["label"], row["a"], row["b"]) == (behaviour.UNNAMED_TOOL, 0.0, 2.0)


def test_a_share_counted_on_a_later_read_stays_within_one():
    late = [{**PATHS[0], "traces": 11}, PATHS[1]]
    result, _ = summarise([A, B], late)
    assert result["path"]["a"]["share"] == 1.0


def test_a_side_with_no_path_has_no_path_diff():
    result, _ = summarise([A, B], PATHS[1:])
    assert result["path"] is None and result["reason"] is None
    assert result["rows"]


def test_too_few_runs_on_a_side_give_no_rows_or_path_and_a_reason():
    few = {**B, "traces": behaviour.MIN_TRACES - 1}
    result, seen = summarise([A, few, B_ALONE], PATHS)
    assert result["rows"] is None and result["path"] is None
    assert result["reason"] == behaviour.TOO_FEW_TRACES
    assert result["traces"] == {"a": 10, "b": 9}
    # The path is not read.
    assert len(seen) == 1


def test_sides_with_no_common_day_are_not_compared():
    result, seen = summarise([A, B_ALONE], PATHS)
    assert result["rows"] is None and result["path"] is None
    assert result["reason"] == behaviour.NO_SAME_DAYS
    # Each side's runs on every day, so a reader sees both ran.
    assert result["traces"] == {"a": 10, "b": 5}
    assert len(seen) == 1


@pytest.mark.parametrize("build", ["measures", "path"])
def test_reads_are_bounded_by_project_window_and_bound_values(build):
    start, end = datetime(2026, 11, 1), datetime(2026, 11, 8)
    candidate = {"kind": "prompt", "value": "v-new", "peers": ["v-old"]}
    if build == "measures":
        query, params = sql.measures_query("p1", start, end, candidate)
    else:
        query, params = sql.path_query("p1", start, end, candidate, ["2026-11-02"])
        assert params["days"] == ["2026-11-02"]
        assert "CAST(%(days)s, 'Array(String)')" in query
        # The roots are read with the same bounds as the spans.
        assert query.count("project_id = %(project_id)s") == 2
        assert query.count("start_time < %(end)s") == 2
        assert "parent_span_id = ''" in query
        # One step past the cap is read, so a longer path is marked truncated.
        assert f"groupArraySortedIf({sql.MAX_STEPS + 1})" in query
        assert f"arraySlice(steps, 1, {sql.MAX_STEPS}) AS path" in query
        assert f"length(steps) > {sql.MAX_STEPS} AS truncated" in query
        assert "GROUP BY had, path, truncated" in query
    for bound in (
        "project_id = %(project_id)s",
        "start_time >= %(start)s AND start_time < %(end)s",
        "is_deleted = 0",
        "max_bytes_to_read = %(read_bytes)s",
        "max_result_rows = %(result_rows)s",
        "max_result_bytes = %(result_bytes)s",
        "result_overflow_mode = 'throw'",
        "has(prompts, %(value)s)",
        "CAST(%(peers)s, 'Array(String)')",
    ):
        assert bound in query, bound
    assert params["result_bytes"] == sql.MAX_RESULT_BYTES
    # Each span counts once, by its newest stored copy, and the live check is
    # applied to that copy only.
    assert "ORDER BY _version DESC" in query
    assert "LIMIT 1 BY trace_id, id" in query
    assert query.count("FROM spans") == query.count("LIMIT 1 BY trace_id, id")
    assert "AND is_deleted = 0" not in query
    # Every span of the trace is read; the versions, models, LLM calls and
    # tokens come from its LLM spans only.
    assert "observation_type = 'llm' AND prompt_version_id IS NOT NULL" in query
    assert "observation_type = 'llm' AND model != ''" in query
    assert "v-new" not in query and "v-old" not in query
    assert params["project_id"] == "p1" and params["start"] == start
    assert params["value"] == "v-new" and params["peers"] == ["v-old"]
    assert "FINAL" not in query


def test_a_model_is_compared_with_traces_that_ran_any_other_model():
    query, params = sql.measures_query("p1", DAY, NEXT_DAY, MODEL)
    assert "notEmpty(models)" in query and "has(models, %(value)s)" in query
    assert params["peers"] == []


@pytest.mark.django_db
def test_prompt_peers_are_the_other_versions_of_a_visible_template(
    observe_project, organization, user, workspace
):
    template = PromptTemplate.objects.create(
        name="Support", organization=organization, workspace=workspace, created_by=user
    )
    gone = PromptVersion.objects.create(
        original_template=template, template_version="0", deleted=True
    )
    old = PromptVersion.objects.create(original_template=template, template_version="1")
    new = PromptVersion.objects.create(original_template=template, template_version="2")
    found = behaviour.prompt_candidate(observe_project, str(new.id))
    assert found is not None
    # A deleted version stays a peer: its traces ran before it was deleted.
    assert set(found.pop("peers")) == {str(old.id), str(gone.id)}
    assert found == {
        "kind": "prompt",
        "value": str(new.id),
        "label": "Support 2",
        "peers_truncated": False,
    }
    PromptTemplate.objects.filter(id=template.id).update(deleted=True)
    assert behaviour.prompt_candidate(observe_project, str(new.id)) is None


@pytest.mark.django_db
def test_only_an_overflowing_peer_list_marks_side_a_as_limited(
    observe_project, organization, user, workspace, monkeypatch
):
    assert behaviour.MAX_PEERS == 500
    monkeypatch.setattr(behaviour, "MAX_PEERS", 1)
    template = PromptTemplate.objects.create(
        name="Support", organization=organization, workspace=workspace, created_by=user
    )
    candidate = PromptVersion.objects.create(
        original_template=template, template_version="1"
    )
    for number, label in [(2, "Other versions"), (3, "Other versions (newest 1 only)")]:
        peer = PromptVersion.objects.create(
            original_template=template, template_version=str(number)
        )
        found = behaviour.prompt_candidate(observe_project, str(candidate.id))
        result, seen = summarise([], candidate=found)
        assert seen[0][1]["peers"] == [str(peer.id)]
        assert result["a"]["label"] == label


def test_viewers_can_call_the_read_only_behaviour_post():
    assert WhyBehaviourView.workspace_write_exempt is True


@pytest.mark.django_db
def test_behaviour_api_summarises_a_model(
    auth_client, observe_project, licensed, monkeypatch
):
    run, seen = reads([A, B], PATHS)
    monkeypatch.setattr(events, "connected_rows", run)
    response = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["traces"] == {"a": 10, "b": 10} and result["reason"] is None
    assert result["rows"][0]["key"] == "tool:search"
    assert result["path"]["b"]["steps"][2] == {"name": "reminder", "ghost": True}
    assert seen[0][1]["project_id"] == str(observe_project.id)
    assert seen[0][1]["value"] == "openai/gpt-5"
    assert seen[0][1]["start"] == datetime(2026, 11, 30)

    few = {**B, "traces": 3}
    monkeypatch.setattr(events, "connected_rows", reads([A, few])[0])
    response = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["rows"] is None and result["path"] is None
    assert result["reason"] == "too_few_traces"


@pytest.mark.django_db
def test_behaviour_api_reads_only_prompt_versions_the_project_can_see(
    auth_client, observe_project, user, workspace, licensed, monkeypatch
):
    run, seen = reads([])
    monkeypatch.setattr(events, "connected_rows", run)
    template = PromptTemplate.objects.create(
        name="Support",
        organization=observe_project.organization,
        workspace=workspace,
        created_by=user,
    )
    old = PromptVersion.objects.create(original_template=template, template_version="1")
    new = PromptVersion.objects.create(original_template=template, template_version="2")
    candidate = {"kind": "prompt", "value": str(new.id)}
    response = auth_client.post(
        BEHAVIOUR, body(observe_project, candidate), format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    assert seen[0][1]["peers"] == [str(old.id)]
    result = response.json()["result"]
    assert result["b"] == {"label": "Support 2"}
    assert result["reason"] == "no_same_days"

    # A version of another organization, or of another workspace of the same
    # organization, is not found, and nothing is read.
    other_org = Organization.objects.create(name="Elsewhere")
    foreign = PromptTemplate.objects.create(name="Foreign", organization=other_org)
    next_door = Workspace.objects.create(
        name="Next door", organization=observe_project.organization, created_by=user
    )
    hidden = PromptTemplate.objects.create(
        name="Hidden",
        organization=observe_project.organization,
        workspace=next_door,
        created_by=user,
    )
    for elsewhere in (foreign, hidden):
        theirs = PromptVersion.objects.create(
            original_template=elsewhere, template_version="1"
        )
        candidate = {"kind": "prompt", "value": str(theirs.id)}
        response = auth_client.post(
            BEHAVIOUR, body(observe_project, candidate), format="json"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND, elsewhere.name
    assert len(seen) == 1
    bad = {"kind": "prompt", "value": "not-a-uuid"}
    response = auth_client.post(BEHAVIOUR, body(observe_project, bad), format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_behaviour_api_needs_insights_and_a_project_in_scope(
    auth_client, observe_project, organization, user, licensed, monkeypatch
):
    run, seen = reads([])
    monkeypatch.setattr(events, "connected_rows", run)
    ok = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert ok.status_code == status.HTTP_200_OK, ok.content
    assert len(seen) == 1

    elsewhere = Organization.objects.create(name="Elsewhere")
    for org in (organization, elsewhere):
        hidden = project_in(
            org,
            Workspace.objects.create(name="Other", organization=org, created_by=user),
            "Hidden",
        )
        response = auth_client.post(BEHAVIOUR, body(hidden), format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND
    long = body(
        observe_project, start="2026-10-30T00:00:00Z", end="2026-11-30T00:00:01Z"
    )
    assert auth_client.post(BEHAVIOUR, long, format="json").status_code == 400
    licensed.clear()
    refused = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert refused.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert refused.json()["error"]["detail"]["feature"] == "insights"
    assert len(seen) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("enabled, per_query", [(False, True), (True, False)])
def test_behaviour_with_no_cluster_to_read_is_not_connected(
    auth_client, observe_project, licensed, monkeypatch, enabled, per_query
):
    class Service:
        def __init__(self):
            self.ch_client = SimpleNamespace(
                is_enabled=enabled, is_configured=True, is_available=True
            )
            self.supports_per_query_read_settings = per_query

        def execute_ch_query(self, *_args, **_kwargs):
            raise AssertionError("a read without a cluster")

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    response = auth_client.post(BEHAVIOUR, body(observe_project), format="json")
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert b"not_connected" in response.content
