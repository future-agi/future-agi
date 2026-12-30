"""A report that compares two groups by a split: the units that ran a prompt
version (or a model) against those that ran another
(``tracer/services/insights_split.py``).

The server draws the scope's sample as usual, puts each picked unit in its
group by what its LLM spans ran, keeps half of the sample from each group in
the pick's order, and saves each unit's group with it, so the report's
contrast stage reads the groups the run was drawn with."""

import uuid

import pytest
from rest_framework import status

from tracer.models.insights import InsightConfig, InsightRun, InsightUnit
from tracer.services import insights_split
from tracer.services.trajectdb.query_builders import insights_split as split_query
from tracer.tests.test_insights_api import RUNS, population
from tracer.tests.test_insights_api import insight_enabled as insight_enabled
from tracer.tests.test_insights_scope import WINDOW, report
from tracer.tests.test_insights_scope import scope_view as scope_view

VERSION = "00000000-0000-4000-8000-0000000000a4"
PEER = "00000000-0000-4000-8000-0000000000a3"
OTHER_TEMPLATE = "00000000-0000-4000-8000-0000000000f1"
FOUND = {"kind": "prompt", "value": VERSION, "peers": [PEER], "label": "Prompt v2.4"}
COMPARE = {
    "a": {"label": "Prompt v2.4"},
    "b": {"label": "earlier versions"},
    "split": {"lane": "prompt", "value": VERSION},
}


def test_a_unit_is_in_the_group_of_what_it_ran():
    side = insights_split.side
    assert side(FOUND, [VERSION], []) == "a"
    # A unit that ran both is on the candidate's side.
    assert side(FOUND, [PEER, VERSION], []) == "a"
    assert side(FOUND, [PEER], []) == "b"
    # Another template's version, or none: in neither group.
    assert side(FOUND, [OTHER_TEMPLATE], []) is None
    assert side(FOUND, [], ["openai/gpt-5"]) is None
    model = {"kind": "model", "value": "openai/gpt-5", "peers": []}
    assert side(model, [], ["openai/gpt-5", "openai/gpt-4o"]) == "a"
    assert side(model, [], ["openai/gpt-4o"]) == "b"
    # A span that names no provider ran the same model.
    assert side(model, [], ["gpt-5"]) == "a"
    # Unless two providers serve it: nobody can say which one's it was.
    assert side(model, [], ["gpt-5"], ["gpt-5"]) == "b"
    assert side(model, [], ["openai/gpt-5"], ["gpt-5"]) == "a"
    assert side({**model, "value": "gpt-5"}, [], ["gpt-5"], ["gpt-5"]) == "a"
    assert side(model, [VERSION], []) is None


def test_each_group_keeps_half_of_the_sample_in_the_picks_order():
    picked = [f"u{i}" for i in range(10)]
    groups = {u: ("a" if i % 3 == 0 else "b") for i, u in enumerate(picked)}
    groups["u9"] = None  # ran neither
    chosen = insights_split.balanced(picked, groups, 4)
    assert chosen == [("u0", "a"), ("u3", "a"), ("u1", "b"), ("u2", "b")]
    # A group with fewer than half gives the rest to the other.
    assert insights_split.balanced(picked, groups, 8) == [
        ("u0", "a"),
        ("u3", "a"),
        ("u6", "a"),
        ("u1", "b"),
        ("u2", "b"),
        ("u4", "b"),
        ("u5", "b"),
        ("u7", "b"),
    ]
    assert insights_split.balanced(picked, {}, 4) == []


def test_classify_reads_the_units_spans_once_bounded_by_the_units_given():
    asked = []

    def read(sql, params):
        asked.append((sql, params))
        return [
            {"unit_id": "s1", "prompts": [VERSION], "models": ["openai/gpt-5"]},
            {"unit_id": "s2", "prompts": [PEER], "models": ["openai/gpt-5"]},
            {"unit_id": "s3", "prompts": [], "models": ["openai/gpt-5"]},
        ]

    from datetime import UTC, datetime

    start, end = datetime(2026, 12, 2, tzinfo=UTC), datetime(2026, 12, 16, tzinfo=UTC)
    groups = insights_split.classify(
        "p1", "sessions", ["s1", "s2", "s3", "s4"], FOUND, start, end, run=read
    )
    assert groups == {"s1": "a", "s2": "b"}
    assert len(asked) == 1
    sql, params = asked[0]
    assert "trace_session_id IN {ids:Array(String)}" in sql
    assert split_query.IS_LLM in sql
    assert sql.rstrip().endswith(split_query.STATEMENT_BOUNDS.strip())
    assert params["ids"] == ["s1", "s2", "s3", "s4"]
    assert params["project_id"] == "p1"
    # No units, no read.
    assert (
        insights_split.classify("p1", "sessions", [], FOUND, start, end, run=read) == {}
    )
    assert len(asked) == 1


def test_a_sessions_id_is_read_as_its_uuid_and_kept_as_handed_over():
    from datetime import UTC, datetime

    handed = "0000000000004000800000000000ABCD"
    canonical = str(uuid.UUID(handed))
    asked = []

    def read(sql, params):
        asked.append(params["ids"])
        return [{"unit_id": canonical, "prompts": [VERSION], "models": []}]

    start, end = datetime(2026, 12, 2, tzinfo=UTC), datetime(2026, 12, 3, tzinfo=UTC)
    groups = insights_split.classify(
        "p1", "sessions", [handed], FOUND, start, end, run=read
    )
    assert asked == [[canonical]]
    assert groups == {handed: "a"}


def test_a_trace_is_split_by_its_own_spans():
    from datetime import UTC, datetime

    sql, params = split_query.ran_query(
        "p1",
        "traces",
        ["t1"],
        datetime(2026, 12, 2, tzinfo=UTC),
        datetime(2026, 12, 3, tzinfo=UTC),
    )
    assert "trace_id IN {ids:Array(String)}" in sql
    assert params["ids"] == ["t1"]


def test_classify_says_when_the_spans_cannot_be_read():
    from datetime import UTC, datetime

    from tracer.services.trajectdb.errors import TrajectDbUnavailableError

    def offline(sql, params):
        raise TrajectDbUnavailableError("offline")

    start, end = datetime(2026, 12, 2, tzinfo=UTC), datetime(2026, 12, 3, tzinfo=UTC)
    with pytest.raises(insights_split.SplitUnavailable):
        insights_split.classify("p1", "traces", ["t1"], FOUND, start, end, run=offline)

    # A read the cluster stopped for its budget may work again.
    from tracer.services.read_deadlines import ReadDeadlineExceeded

    def slow(sql, params):
        raise ReadDeadlineExceeded("too slow")

    with pytest.raises(insights_split.SplitUnavailable):
        insights_split.classify("p1", "traces", ["t1"], FOUND, start, end, run=slow)

    # Anything else is a fault, not a retry.
    def broken(sql, params):
        raise KeyError("unit_id")

    with pytest.raises(KeyError):
        insights_split.classify("p1", "traces", ["t1"], FOUND, start, end, run=broken)


def _split_body(project, compare=COMPARE, unit="sessions", sample_size=10):
    return {
        "project_id": str(project.id),
        "config": report(unit),
        "scope": {
            "filters": [],
            "window": WINDOW,
            "preset": "Custom",
            "compare": compare,
        },
        "sample_size": sample_size,
    }


@pytest.fixture
def split(monkeypatch, scope_view):
    """The picked units' groups: every third ran Prompt v2.4, the rest an
    earlier version, the twentieth neither."""
    asked = []

    def classify(project_id, unit, ids, found, start, end, run=None):
        asked.append({"unit": unit, "ids": list(ids), "found": found})
        groups = {}
        for i, unit_id in enumerate(ids):
            if i % 20 == 19:
                continue
            groups[unit_id] = "a" if i % 3 == 0 else "b"
        return groups

    monkeypatch.setattr(insights_split, "classify", classify)
    monkeypatch.setattr(insights_split, "candidate", lambda project, s: FOUND)
    return asked


@pytest.mark.django_db
def test_a_split_report_draws_half_its_sample_from_each_group(
    auth_client, observe_project, scope_view, split
):
    response = auth_client.post(RUNS, _split_body(observe_project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    run = InsightRun.objects.get(id=response.json()["result"]["run_id"])
    # It picked as many as the largest sample to put in their groups.
    assert scope_view["pick"][-1]["n"] == insights_split.MAX_PICK
    assert split[0]["unit"] == "sessions"
    assert split[0]["ids"] == scope_view["ids"][: insights_split.MAX_PICK]
    groups = dict(
        InsightUnit.objects.filter(run=run).values_list("unit_id", "metrics__group")
    )
    assert sorted(groups.values()).count("a") == 5
    assert sorted(groups.values()).count("b") == 5
    ids = scope_view["ids"]
    assert {u for u, g in groups.items() if g == "a"} == {
        ids[0],
        ids[3],
        ids[6],
        ids[9],
        ids[12],
    }
    assert {u for u, g in groups.items() if g == "b"} == {
        ids[1],
        ids[2],
        ids[4],
        ids[5],
        ids[7],
    }
    assert run.sample_size == 10
    assert run.scope["compare"]["split"] == {"lane": "prompt", "value": VERSION}
    assert InsightConfig.objects.get(id=run.config_id).scope["compare"] == {
        "a": {"label": "Prompt v2.4"},
        "b": {"label": "earlier versions"},
        "split": {"lane": "prompt", "value": VERSION},
    }


def _saved_split(auth_client, project):
    """A saved split report whose first run is done, so the next one starts
    anew."""
    response = auth_client.post(RUNS, _split_body(project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    InsightRun.objects.filter(id=result["run_id"]).update(status="completed")
    return result


def _run_again(auth_client, project, first, scope, **body):
    # Run again sends the scope without its groups.
    return auth_client.post(
        RUNS,
        {
            "project_id": str(project.id),
            "config_id": first["config_id"],
            "scope": scope,
            **body,
        },
        format="json",
    )


@pytest.mark.django_db
def test_run_again_of_a_split_report_keeps_its_split_and_draws_half_from_each_group(
    auth_client, observe_project, scope_view, split
):
    first = _saved_split(auth_client, observe_project)
    response = _run_again(
        auth_client,
        observe_project,
        first,
        {"filters": [], "window": WINDOW, "preset": "Custom"},
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    run = InsightRun.objects.get(id=response.json()["result"]["run_id"])
    assert str(run.id) != str(first["run_id"])
    # The run again put its picked units in their groups too.
    assert len(split) == 2
    assert split[-1]["found"] == FOUND
    assert run.scope["compare"] == COMPARE
    assert InsightConfig.objects.get(id=first["config_id"]).scope["compare"] == COMPARE
    groups = list(
        InsightUnit.objects.filter(run=run).values_list("metrics__group", flat=True)
    )
    assert sorted(groups) == ["a"] * 5 + ["b"] * 5


@pytest.mark.django_db
def test_a_carried_split_on_rows_with_no_days_is_refused(
    auth_client, observe_project, scope_view, split
):
    # The saved split has no days of its own, and the rows handed over none.
    first = _saved_split(auth_client, observe_project)
    saved = InsightConfig.objects.get(id=first["config_id"]).scope
    response = _run_again(
        auth_client,
        observe_project,
        first,
        {"label": "12 sessions", "preset": "fixed"},
        population=population(12),
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "needs the days its rows ran in" in response.json()["message"]
    assert InsightConfig.objects.get(id=first["config_id"]).scope == saved
    assert InsightRun.objects.filter(config_id=first["config_id"]).count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("handed", [None, 12])
def test_run_again_of_a_split_report_on_days_with_no_units_in_one_group_runs_unsplit(
    auth_client, observe_project, scope_view, split, monkeypatch, handed
):
    first = _saved_split(auth_client, observe_project)
    # On these days every unit ran Prompt v2.4.
    monkeypatch.setattr(
        insights_split,
        "classify",
        lambda project_id, unit, ids, found, start, end, run=None: dict.fromkeys(
            ids, "a"
        ),
    )
    response = _run_again(
        auth_client,
        observe_project,
        first,
        {"filters": [], "window": WINDOW, "preset": "Custom"},
        **({"population": population(handed)} if handed else {}),
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    run = InsightRun.objects.get(id=response.json()["result"]["run_id"])
    assert str(run.id) != str(first["run_id"])
    # This run goes without the groups; the report keeps its split.
    assert "compare" not in run.scope
    assert InsightConfig.objects.get(id=first["config_id"]).scope["compare"] == COMPARE
    assert not InsightUnit.objects.filter(run=run, metrics__has_key="group").exists()
    if handed is None:
        assert InsightUnit.objects.filter(run=run).count() == 10


@pytest.mark.django_db
def test_run_again_after_the_splits_version_is_gone_runs_without_the_split(
    auth_client, observe_project, scope_view, split, monkeypatch
):
    first = _saved_split(auth_client, observe_project)
    # The prompt version was deleted after the report was saved.
    monkeypatch.setattr(insights_split, "candidate", lambda project, s: None)
    response = _run_again(
        auth_client,
        observe_project,
        first,
        {"filters": [], "window": WINDOW, "preset": "Custom"},
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    run = InsightRun.objects.get(id=response.json()["result"]["run_id"])
    assert str(run.id) != str(first["run_id"])
    assert "compare" not in run.scope
    assert "compare" not in InsightConfig.objects.get(id=first["config_id"]).scope
    # No unit was put in a group.
    assert len(split) == 1
    assert not InsightUnit.objects.filter(run=run, metrics__has_key="group").exists()


@pytest.mark.django_db
@pytest.mark.parametrize("gone", [False, True])
def test_editing_a_split_report_keeps_its_split_while_its_version_is_there(
    auth_client, observe_project, scope_view, split, monkeypatch, gone
):
    # An edit decides as Run again does.
    first = _saved_split(auth_client, observe_project)
    if gone:
        monkeypatch.setattr(insights_split, "candidate", lambda project, s: None)
    response = auth_client.patch(
        f"/tracer/insights/configs/{first['config_id']}/",
        {"scope": {"filters": [], "window": WINDOW, "preset": "Custom"}},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    scope = InsightConfig.objects.get(id=first["config_id"]).scope
    assert scope.get("compare") == (None if gone else COMPARE)


@pytest.mark.django_db
def test_a_sent_split_whose_version_is_gone_is_still_refused(
    auth_client, observe_project, scope_view, split, monkeypatch
):
    first = _saved_split(auth_client, observe_project)
    monkeypatch.setattr(insights_split, "candidate", lambda project, s: None)
    response = _run_again(
        auth_client,
        observe_project,
        first,
        {"filters": [], "window": WINDOW, "preset": "Custom", "compare": COMPARE},
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "can see" in response.json()["message"]
    assert InsightRun.objects.filter(config_id=first["config_id"]).count() == 1


@pytest.mark.django_db
def test_a_topics_rows_handed_over_are_split_over_the_splits_days(
    auth_client, observe_project, scope_view, split
):
    # A change explanation's report on a topic hands the topic's sessions
    # over by id; the split reads their spans over its own days.
    handed = population(12)
    body = _split_body(observe_project)
    body["population"] = handed
    body["scope"] = {
        "label": "12 sessions from Change explanation",
        "preset": "fixed",
        "compare": {**COMPARE, "split": {**COMPARE["split"], "window": WINDOW}},
    }
    response = auth_client.post(RUNS, body, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    run = InsightRun.objects.get(id=response.json()["result"]["run_id"])
    # The scope is not read again; every row handed over is put in a group.
    assert scope_view["pick"] == []
    assert sorted(split[0]["ids"]) == sorted(entry["id"] for entry in handed)
    assert split[0]["ids"] == insights_split.hash_order(e["id"] for e in handed)
    groups = list(
        InsightUnit.objects.filter(run=run).values_list("metrics__group", flat=True)
    )
    # Four of the twelve ran the version: all four, and six of the rest.
    assert sorted(groups) == ["a"] * 4 + ["b"] * 6
    assert run.population_size == 12
    assert run.sample_size == 10
    # Each unit keeps the time it was handed over with.
    times = {entry["id"]: entry["time"] for entry in handed}
    for unit in InsightUnit.objects.filter(run=run):
        assert unit.time.isoformat().replace("+00:00", "Z") == times[unit.unit_id]


@pytest.mark.django_db
def test_a_report_without_a_split_picks_only_its_sample(
    auth_client, observe_project, scope_view, split
):
    body = _split_body(observe_project)
    del body["scope"]["compare"]
    response = auth_client.post(RUNS, body, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert scope_view["pick"][-1]["n"] == 10
    assert split == []
    run = InsightRun.objects.get(id=response.json()["result"]["run_id"])
    assert not InsightUnit.objects.filter(run=run, metrics__has_key="group").exists()


@pytest.mark.django_db
def test_a_group_with_no_units_is_refused_before_anything_is_saved(
    auth_client, observe_project, scope_view, monkeypatch
):
    monkeypatch.setattr(insights_split, "candidate", lambda project, s: FOUND)
    monkeypatch.setattr(
        insights_split,
        "classify",
        lambda project_id, unit, ids, found, start, end, run=None: dict.fromkeys(
            ids, "a"
        ),
    )
    response = auth_client.post(RUNS, _split_body(observe_project), format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "earlier versions" in response.json()["message"]
    assert not InsightConfig.objects.filter(project=observe_project).exists()


@pytest.mark.django_db
def test_a_split_that_cannot_be_read_is_refused_with_503(
    auth_client, observe_project, scope_view, monkeypatch
):
    def offline(*args, **kwargs):
        raise insights_split.SplitUnavailable()

    monkeypatch.setattr(insights_split, "candidate", lambda project, s: FOUND)
    monkeypatch.setattr(insights_split, "classify", offline)
    response = auth_client.post(RUNS, _split_body(observe_project), format="json")
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.content
    assert not InsightConfig.objects.filter(project=observe_project).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change, said",
    [
        # Rows handed over carry no days of their own: the split needs its own.
        (
            {
                "population": population(12),
                "scope": {
                    "label": "12 sessions",
                    "preset": "fixed",
                    "compare": COMPARE,
                },
            },
            "needs the days its rows ran in",
        ),
        # Users have no spans of their own to split by.
        ({"config": report("users")}, "traces or sessions"),
        # Without a split, both groups need their days.
        (
            {
                "scope": {
                    "filters": [],
                    "window": WINDOW,
                    "preset": "Custom",
                    "compare": {"a": {"label": "A"}, "b": {"label": "B"}},
                }
            },
            "the split that tells them apart",
        ),
        # Only prompt versions and models split.
        (
            {
                "scope": {
                    "filters": [],
                    "window": WINDOW,
                    "preset": "Custom",
                    "compare": {**COMPARE, "split": {"lane": "tool", "value": "x"}},
                }
            },
            "valid choice",
        ),
    ],
)
def test_splits_that_cannot_be_drawn_are_refused(
    auth_client, observe_project, scope_view, split, change, said
):
    body = {**_split_body(observe_project), **change}
    response = auth_client.post(RUNS, body, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert said in response.content.decode()
    assert not InsightConfig.objects.filter(project=observe_project).exists()


@pytest.mark.django_db
def test_a_version_the_project_cannot_see_is_refused(
    auth_client, observe_project, scope_view
):
    # A real lookup: no such version exists for this project.
    body = _split_body(
        observe_project,
        {**COMPARE, "split": {"lane": "prompt", "value": str(uuid.uuid4())}},
    )
    response = auth_client.post(RUNS, body, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "isn't one this project can see" in response.json()["message"]
    # A value that is no version id at all reads the same.
    body["scope"]["compare"] = {
        **COMPARE,
        "split": {"lane": "prompt", "value": "v2.4"},
    }
    response = auth_client.post(RUNS, body, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert "isn't one this project can see" in response.json()["message"]
