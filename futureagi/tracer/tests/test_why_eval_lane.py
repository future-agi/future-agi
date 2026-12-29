"""The eval lane of change explanations: new default eval versions from Evals,
changes to the definition eval rows were scored with, the server switch, the
probe for the hash columns, bounded reads, which versions and template names a
project may read, and how the verdict reads when the metric is the eval that
changed."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from structlog.testing import capture_logs

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.why import WhyExplanation
from tracer.services.clickhouse.eval_logger_table import EVAL_COMPLETED_PREDICATE
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2.query_builders import why_events as sql
from tracer.services.why import events, explain, explanations, gate, lanes
from tracer.services.why.collectors import eval as eval_lane
from tracer.views.why_actions import pin_eval_version

# The window starts at H0, a whole hour a day ago, so versions made during the
# test fall inside it.
H0 = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(days=1)
H1, H2 = H0 + timedelta(hours=1), H0 + timedelta(hours=2)
EARLIER = H0 - timedelta(hours=5)
ONSET = datetime(2026, 11, 25, tzinfo=UTC)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


def window():
    return H0, datetime.now(UTC) + HOUR


def hrow(hour, config, definition, n, first_at=None):
    return {
        "hour": hour,
        "config_id": str(config.id),
        "definition_hash": definition,
        "n": n,
        "first_at": hour if first_at is None else first_at,
    }


# The column probe's answer when every hash column is there.
ALL_COLUMNS = {"n": len(sql.EVAL_HASH_COLUMNS)}


def reads(rows=(), column=True, seen=None):
    """A ClickHouse stand-in: the column probe answers whether the hash columns
    are there, the hash read answers ``rows``; every statement is recorded."""
    seen = [] if seen is None else seen

    def run(query, params):
        seen.append((query, params))
        if "system.columns" in query:
            return [ALL_COLUMNS if column else {"n": 0}]
        return list(rows)

    return run


def hash_reads(seen):
    return [query for query, _ in seen if "definition_hash" in query]


@pytest.fixture(autouse=True)
def fresh_probe(monkeypatch):
    """Each test starts with no remembered answer about the hash column."""
    monkeypatch.setattr(eval_lane, "_present", set())
    monkeypatch.setattr(eval_lane, "_absent_until", {})


@pytest.fixture
def explainer_on(monkeypatch):
    switched = []

    def enabled_for(organization, user=None):
        switched.append(organization.pk)
        return True

    monkeypatch.setattr(gate, "enabled_for", enabled_for)
    return switched


def template(organization, workspace, name="tone", **fields):
    return EvalTemplate.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        owner="user",
        config={"type": "pass_fail", "criteria": "Polite?"},
        **fields,
    )


def config_for(project, used, name="Tone"):
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=used,
        config={},
        mapping={"input": "input"},
        filters={},
    )


def version(used, number, at=None, **fields):
    fields.setdefault("organization", used.organization)
    fields.setdefault("workspace", used.workspace)
    made = EvalTemplateVersion.objects.create(
        eval_template=used, version_number=number, **fields
    )
    if at is not None:
        EvalTemplateVersion.objects.filter(id=made.id).update(created_at=at)
    return made


@pytest.fixture
def tone(observe_project, organization, workspace):
    """The project's Tone eval: v3 made before the window."""
    used = template(organization, workspace)
    v3 = version(used, 3, at=H0 - timedelta(days=3))
    return config_for(observe_project, used), used, v3


# ─── The switch and the lane's state ─────────────────────────────────────────
@pytest.mark.django_db
def test_with_the_explainer_off_nothing_is_read(
    observe_project, tone, monkeypatch, django_assert_num_queries
):
    monkeypatch.setattr(gate, "enabled_for", lambda organization, user=None: False)
    seen = []
    run = reads(seen=seen)
    # Fetched again, so its organization is not loaded yet.
    fresh = Project.no_workspace_objects.get(pk=observe_project.pk)
    with django_assert_num_queries(0):
        assert eval_lane.collect(fresh, *window(), run) == ("", [])
        result = events.collect(fresh, *window(), kinds={"eval"}, run=run)
    assert result["sources"] == [
        {"source": "eval", "state": lanes.NOT_CONNECTED, "origin": ""}
    ]
    assert seen == []


def test_a_project_without_an_organization_is_not_read(explainer_on):
    assert eval_lane.collect(Project(), *window(), reads()) == ("", [])
    assert explainer_on == []


@pytest.mark.django_db
def test_no_eval_configs_leaves_the_lane_not_connected(observe_project, explainer_on):
    seen = []
    assert eval_lane.collect(observe_project, *window(), reads(seen=seen)) == ("", [])
    assert seen == []
    used = template(observe_project.organization, observe_project.workspace)
    gone = config_for(observe_project, used)
    CustomEvalConfig.no_workspace_objects.filter(id=gone.id).update(deleted=True)
    assert eval_lane.collect(observe_project, *window(), reads(seen=seen)) == ("", [])
    assert explainer_on == [observe_project.organization_id] * 2


# ─── Versions from Evals ─────────────────────────────────────────────────────
@pytest.mark.django_db
def test_a_new_default_version_in_the_window_is_an_event(
    observe_project, tone, explainer_on
):
    config, used, v3 = tone
    v4 = version(used, 4, is_default=True)
    version(used, 5, at=window()[1] + timedelta(days=1))
    origin, found = eval_lane.collect(observe_project, *window(), reads())
    assert origin == eval_lane.FROM_EVALS
    assert len(found) == 1
    event = found[0]
    assert event["kind"] == "eval" and event["label"] == "Tone v4"
    assert event["origin"] == "from Evals"
    assert event["ref"] == f"{config.id}:{v4.id}"
    assert event["ramp"] is None
    # The version before is named by its number too, so a revert can say
    # "Revert to v3".
    assert event["diff"] == {
        "config_id": str(config.id),
        "old_version_id": str(v3.id),
        "new_version_id": str(v4.id),
        "version": 4,
        "old_version": 3,
    }


@pytest.mark.django_db
def test_a_new_version_carries_what_it_changed_in_how_the_eval_judges(
    observe_project, tone, explainer_on, django_assert_max_num_queries
):
    _, used, v3 = tone
    EvalTemplateVersion.objects.filter(id=v3.id).update(
        criteria="Pass if the reply is polite, clear and on topic.",
        model="gpt-5.1-mini",
        pass_threshold=0.5,
    )
    version(
        used,
        4,
        is_default=True,
        criteria=(
            "Pass if the reply is polite, clear and on topic.\n\n"
            "Penalise apologies without action."
        ),
        model="claude-haiku-5-5",
        pass_threshold=0.5,
    )
    # The lane's reads stay bounded: the diff adds three, whatever the count
    # of versions or configs.
    with django_assert_max_num_queries(20):
        found = eval_lane.collect(observe_project, *window(), reads(column=False))[1]
    assert len(found) == 1
    diff = found[0]["diff"]
    # Only what changed, in order: the line put in, then the judge model.
    assert diff["rubric"] == [
        {"op": "+", "text": "Penalise apologies without action."},
        {"op": "-", "text": "Judge model: gpt-5.1-mini"},
        {"op": "+", "text": "Judge model: claude-haiku-5-5"},
    ]
    assert diff["judge"] == {"old": "gpt-5.1-mini", "new": "claude-haiku-5-5"}


@pytest.mark.django_db
def test_a_version_against_several_earlier_ones_is_diffed_with_the_one_before(
    observe_project, tone, explainer_on
):
    _, used, v3 = tone
    EvalTemplateVersion.objects.filter(id=v3.id).update(criteria="Be polite.")
    version(used, 4, at=H1, criteria="Be polite and brief.")
    version(used, 5, at=H2, is_default=True, criteria="Be brief.")
    found = eval_lane.collect(observe_project, *window(), reads(column=False))[1]
    assert [event["label"] for event in found] == ["Tone v5"]
    # Which version was the default before is not known, so none is named,
    # but the rubric is read against the version made just before (v4).
    assert found[0]["diff"]["old_version_id"] is None
    assert found[0]["diff"]["rubric"] == [
        {"op": "-", "text": "Be polite and brief."},
        {"op": "+", "text": "Be brief."},
    ]
    assert "judge" not in found[0]["diff"]


@pytest.mark.django_db
def test_a_built_in_evals_rubric_is_never_shown(observe_project, explainer_on):
    built_in = EvalTemplate.objects.create(
        name="toxicity",
        owner="system",
        config={"type": "pass_fail", "criteria": "Toxic?"},
    )
    config_for(observe_project, built_in, name="Toxicity")
    version(
        built_in,
        1,
        at=H0 - timedelta(days=3),
        organization=None,
        workspace=None,
        criteria="Fail toxic replies.",
    )
    version(
        built_in,
        2,
        is_default=True,
        organization=None,
        workspace=None,
        criteria="Fail toxic or rude replies.",
    )
    found = eval_lane.collect(observe_project, *window(), reads(column=False))[1]
    assert [event["label"] for event in found] == ["Toxicity v2"]
    assert "rubric" not in found[0]["diff"]


def test_a_rubric_diff_reads_prompt_messages_and_the_pass_threshold():
    before = {
        "criteria": "",
        "prompt_messages": [
            {"role": "system", "content": "Score tone.\nBe strict."},
            {"role": "user", "content": [{"type": "text", "text": "{{output}}"}]},
        ],
        "model": "",
        "pass_threshold": 0.5,
    }
    after = {
        **before,
        "prompt_messages": [
            {"role": "system", "content": "Score tone.\nBe very strict."},
            {"role": "user", "content": [{"type": "text", "text": "{{output}}"}]},
        ],
        "pass_threshold": 0.7,
    }
    lines, judge = eval_lane.rubric_diff(before, after)
    assert lines == [
        {"op": "-", "text": "Be strict."},
        {"op": "+", "text": "Be very strict."},
        {"op": "-", "text": "Pass threshold: 50%"},
        {"op": "+", "text": "Pass threshold: 70%"},
    ]
    # No judge model named on either side: none moved.
    assert judge is None
    # Nothing it reads changed: no lines.
    assert eval_lane.rubric_diff(before, dict(before)) == ([], None)
    # A long line is cut.
    long = {**before, "criteria": "x" * 400}
    cut = eval_lane.rubric_diff(before, long)[0][-1]["text"]
    assert len(cut) == eval_lane.LINE_CHARS and cut.endswith("…")


@pytest.mark.django_db
def test_a_new_evals_first_version_is_not_a_change(
    observe_project, organization, workspace, explainer_on
):
    # An eval made in the window: its first version scored nothing before,
    # so it changed how nothing was measured.
    fresh = template(organization, workspace, name="helpful")
    config_for(observe_project, fresh, name="Helpful")
    version(fresh, 1, at=H1, is_default=True)
    found = eval_lane.collect(observe_project, *window(), reads(column=False))[1]
    assert found == []
    # Its second version is one. A template has one default at a time.
    first = EvalTemplateVersion.objects.filter(eval_template=fresh, version_number=1)
    first.update(is_default=False)
    version(fresh, 2, at=H2, is_default=True)
    found = eval_lane.collect(observe_project, *window(), reads(column=False))[1]
    assert [event["label"] for event in found] == ["Helpful v2"]


@pytest.mark.django_db
def test_snapshot_keeps_earlier_chart_breaks_out_of_the_cause_search(
    observe_project, organization, workspace, user, explainer_on, monkeypatch
):
    start = H0 - timedelta(days=14)
    early = start + timedelta(days=2)
    observe_project.workspace = None
    observe_project.save(update_fields=["workspace"])
    used = template(organization, workspace)
    config = config_for(observe_project, used)
    sibling = Workspace.objects.create(
        name="Other", organization=organization, created_by=user
    )
    version(used, 1, at=early - HOUR, workspace=sibling)
    version(used, 2, at=early)
    # Only the template's default version now is a version event, so v2,
    # replaced since, draws no break of its own.
    version(used, 3, at=early + HOUR, workspace=None, is_default=True)
    other = template(organization, workspace, name="style")
    config_for(observe_project, other, name="Style")
    version(other, 5, at=early)
    metric = {"type": "eval_metric", "id": str(config.id), "output": "pass_fail"}
    row = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization=organization,
        workspace=None,
        request=explanations.request_for(metric, "Tone", start, H0, "day"),
    )
    points = [
        {"t": start + timedelta(days=i), "value": 90.0 if i < 10 else 50.0, "n": 100}
        for i in range(14)
    ]
    monkeypatch.setattr(events, "clickhouse_rows", reads(column=False))
    monkeypatch.setattr(
        explanations.series, "build", lambda *a, **kw: {"points": points, "unit": "%"}
    )
    explanations.read_series(str(row.id), now=H0)
    explanations.collect_events(str(row.id))
    explanations.save(str(row.id), now=H0)
    row.refresh_from_db()
    assert row.snapshot_at == H0
    onset = start + timedelta(days=10)
    assert row.result["change"]["onset"]["t"] == onset.isoformat()
    assert early < datetime.fromisoformat(row.result["events_window"]["start"])
    assert all(event["kind"] != "eval" for event in row.result["events"])
    assert row.result["eval_breaks"] == {
        "config_id": str(config.id),
        "points": [
            # Labelled with the eval's own name, as the chart draws the break.
            {"at": (early + HOUR).isoformat(), "version": 3, "label": "Tone v3"},
        ],
    }


@pytest.mark.django_db
@pytest.mark.parametrize("bucket", ["hour", "day"])
def test_an_eval_that_scored_one_trace_an_hour_is_explained_by_its_new_version(
    observe_project, organization, workspace, explainer_on, monkeypatch, bucket
):
    """Six results that pass, then six that fail, and version 2 made ten
    minutes before the first that fails: the eval changed."""
    step = explain.STEP[bucket]
    end = H0.replace(hour=0)
    onset = end - 6 * step
    used = template(organization, workspace)
    config = config_for(observe_project, used)
    old = version(used, 1, at=onset - timedelta(days=3))
    new = version(used, 2, at=onset - 10 * MINUTE, is_default=True)
    metric = {"type": "eval_metric", "id": str(config.id), "output": "pass_fail"}
    row = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization=organization,
        workspace=workspace,
        request=explanations.request_for(
            metric, "Tone", end - timedelta(days=14), end, bucket
        ),
    )
    points = [
        {"t": onset + i * step, "value": 100.0 if i < 0 else 0.0, "n": 1}
        for i in range(-6, 6)
    ]
    monkeypatch.setattr(events, "clickhouse_rows", reads(column=False))
    monkeypatch.setattr(
        explanations.series, "build", lambda *a, **kw: {"points": points, "unit": "%"}
    )
    for stage in (
        explanations.read_series,
        explanations.collect_events,
        explanations.compare_candidates,
        explanations.decide,
    ):
        stage(str(row.id))
    explanations.save(str(row.id))
    row.refresh_from_db()
    assert row.result["change"]["onset"]["t"] == onset.isoformat()
    assert row.result["family"] == explain.MEASUREMENT
    assert row.result["verdict"]["kind"] == explain.EVAL_CHANGED
    assert row.result["verdict"]["headline"] == "Eval changed: Tone v2"
    (cause,) = [
        event
        for event in row.result["events"]
        if event["id"] == row.result["cause_event_id"]
    ]
    assert cause["kind"] == "eval" and cause["diff"]["version"] == 2
    assert cause["diff"]["new_version_id"] == str(new.id)
    assert cause["diff"]["old_version_id"] == str(old.id)


@pytest.mark.django_db
def test_chart_associates_hashes_across_the_cause_window_boundary(
    observe_project, organization, workspace, explainer_on, monkeypatch
):
    start = H0 - timedelta(days=40)
    onset = start + timedelta(days=10)
    boundary = onset - explain.FIT_BEFORE + explanations.EVENTS_SPAN
    used = template(organization, workspace)
    config = config_for(observe_project, used)
    released = boundary - MINUTE
    version(used, 2, at=released, is_default=True)
    rows = [
        hrow(boundary - HOUR, config, "old", 10),
        hrow(boundary, config, "new", 10),
        hrow(boundary + HOUR, config, "settings", 10),
    ]

    def read(query, params):
        if "system.columns" in query:
            return [ALL_COLUMNS]
        if "definition_hash" not in query:
            return []
        return [
            row
            for row in rows
            if params["start"] <= row["hour"].replace(tzinfo=None) < params["end"]
        ]

    points = [
        {"t": start + timedelta(days=i), "value": 90.0 if i < 10 else 50.0, "n": 100}
        for i in range(40)
    ]
    monkeypatch.setattr(events, "clickhouse_rows", read)
    monkeypatch.setattr(
        explanations.series, "build", lambda *a, **kw: {"points": points, "unit": "%"}
    )
    metric = {"type": "eval_metric", "id": str(config.id), "output": "pass_fail"}
    row = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization=organization,
        workspace=workspace,
        request=explanations.request_for(metric, "Tone", start, H0, "day"),
    )
    explanations.read_series(str(row.id), now=H0)
    explanations.collect_events(str(row.id))
    explanations.save(str(row.id), now=H0)
    row.refresh_from_db()
    assert row.result["events_window"]["end"] == boundary.isoformat()
    assert row.result["eval_breaks"]["points"] == [
        {"at": released.isoformat(), "version": 2, "label": "Tone v2"},
        {
            "at": (boundary + HOUR).isoformat(),
            "version": None,
            "label": "Tone settings",
        },
    ]


@pytest.mark.django_db
def test_only_the_default_version_is_an_event_and_an_unclear_one_before_is_unnamed(
    observe_project, tone, explainer_on
):
    _, used, _ = tone
    # Whether v4 was ever the default is not recorded: it may have been, or
    # it may have been saved for a dataset column that pins another since.
    version(used, 4, at=H1)
    v5 = version(used, 5, at=H2, is_default=True)
    found = eval_lane.collect(observe_project, *window(), reads(column=False))[1]
    assert [(e["label"], e["diff"]["old_version_id"]) for e in found] == [
        ("Tone v5", None)
    ]
    assert found[0]["diff"]["new_version_id"] == str(v5.id)


@pytest.mark.django_db
def test_a_version_saved_only_for_a_dataset_column_is_not_an_event(
    observe_project, organization, workspace, tone, explainer_on
):
    _, used, _ = tone
    # Saving a dataset column's eval pins a new version without making it the
    # default, so traces never ran it. A column may also pin a version that
    # was the default once, so a pin does not tell which version came before.
    pinned = version(used, 4, at=H1)
    dataset = Dataset.no_workspace_objects.create(
        name="Pinned", organization=organization, workspace=workspace
    )
    UserEvalMetric.objects.create(
        name="Tone column",
        template=used,
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        config={},
        pinned_version=pinned,
    )
    v5 = version(used, 5, at=H2, is_default=True)
    found = eval_lane.collect(observe_project, *window(), reads(column=False))[1]
    assert [(e["label"], e["diff"]["old_version_id"]) for e in found] == [
        ("Tone v5", None)
    ]
    assert found[0]["diff"]["new_version_id"] == str(v5.id)


@pytest.mark.django_db
def test_a_dataset_column_saved_twice_is_never_a_trace_version(
    observe_project, organization, workspace, tone, explainer_on
):
    _, used, _ = tone
    dataset = Dataset.no_workspace_objects.create(
        name="Pinned", organization=organization, workspace=workspace
    )
    first = version(used, 4, at=H1)
    column = UserEvalMetric.objects.create(
        name="Tone column",
        template=used,
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        config={},
        pinned_version=first,
    )
    # The second save pins a newer version, so the first is pinned by none.
    second = version(used, 5, at=H1 + 10 * MINUTE)
    UserEvalMetric.no_workspace_objects.filter(id=column.id).update(
        pinned_version=second
    )
    assert eval_lane.collect(observe_project, *window(), reads(column=False)) == (
        eval_lane.FROM_VERSIONS,
        [],
    )
    v6 = version(used, 6, at=H2, is_default=True)
    found = eval_lane.collect(observe_project, *window(), reads(column=False))[1]
    pairs = [(e["diff"]["new_version_id"], e["diff"]["old_version_id"]) for e in found]
    assert pairs == [(str(v6.id), None)]


@pytest.mark.django_db
def test_without_the_hash_column_only_versions_are_read(
    observe_project, tone, explainer_on
):
    config, used, _ = tone
    version(used, 4, is_default=True)
    seen = []
    rows = [hrow(H0, config, "aaa", 5), hrow(H1, config, "bbb", 5)]
    origin, found = eval_lane.collect(
        observe_project, *window(), reads(rows, column=False, seen=seen)
    )
    assert origin == eval_lane.FROM_VERSIONS == "from Evals (versions)"
    assert [event["label"] for event in found] == ["Tone v4"]
    assert hash_reads(seen) == []
    assert len(seen) == 1 and "system.columns" in seen[0][0]


@pytest.mark.django_db
def test_template_versions_are_read_only_where_the_project_may_read_them(
    observe_project, organization, workspace, user, tone, explainer_on
):
    config, used, v3 = tone
    elsewhere_org = Organization.objects.create(name="Elsewhere")
    other_workspace = Workspace.objects.create(
        name="Other", organization=organization, created_by=user
    )
    # Made for another organization, made in another workspace, deleted: none
    # of these is read.
    version(used, 4, organization=elsewhere_org)
    version(used, 5, workspace=other_workspace)
    gone = version(used, 6)
    EvalTemplateVersion.objects.filter(id=gone.id).update(deleted=True)
    mine = version(used, 7, is_default=True)
    # Another organization's own eval is not read, even when a config points
    # at it and its default version names this organization and workspace.
    theirs = template(
        elsewhere_org,
        Workspace.objects.create(
            name="Theirs", organization=elsewhere_org, created_by=user
        ),
        name="their-tone",
    )
    config_for(observe_project, theirs, name="Theirs")
    version(theirs, 2, organization=organization, workspace=workspace, is_default=True)
    found = eval_lane.collect(observe_project, *window(), reads(column=False))[1]
    assert [event["diff"]["new_version_id"] for event in found] == [str(mine.id)]
    # The versions the project may not read are not the one before either.
    assert found[0]["diff"]["old_version_id"] == str(v3.id)


@pytest.mark.django_db
def test_a_project_without_a_workspace_reads_only_the_default_workspace(
    observe_project, organization, workspace, user, tone, explainer_on
):
    config, used, v3 = tone
    Project.no_workspace_objects.filter(pk=observe_project.pk).update(workspace=None)
    legacy = Project.no_workspace_objects.get(pk=observe_project.pk)
    assert legacy.workspace_id is None
    private = Workspace.objects.create(
        name="Private", organization=organization, created_by=user
    )
    assert not private.is_default
    # A version in another workspace of the organization is neither an event
    # nor the one before.
    version(used, 4, at=H0 - timedelta(days=1), workspace=private)
    v5 = version(used, 5, at=H1, is_default=True)
    # The organization's eval in that workspace: its default version is not
    # read, even made in the default workspace, and its name does not label
    # the config's hash change.
    hidden = template(organization, private, name="private-tone")
    unnamed = config_for(legacy, hidden, name="Private")
    CustomEvalConfig.no_workspace_objects.filter(id=unnamed.id).update(name=None)
    assert workspace.is_default
    version(hidden, 1, at=H1, is_default=True, workspace=workspace)
    rows = [hrow(H0, unnamed, "aaa", 10), hrow(H2, unnamed, "bbb", 10)]
    found = eval_lane.collect(legacy, *window(), reads(rows))[1]
    assert [(e["label"], e["diff"]["old_version_id"]) for e in found] == [
        ("Tone v5", str(v3.id)),
        ("Eval settings", None),
    ]
    assert found[0]["diff"]["new_version_id"] == str(v5.id)
    assert found[0]["diff"]["config_id"] == str(config.id)


@pytest.mark.django_db
def test_a_template_the_project_may_not_read_never_names_a_hash_change(
    observe_project, user, explainer_on
):
    elsewhere = Organization.objects.create(name="Elsewhere")
    theirs = template(
        elsewhere,
        Workspace.objects.create(
            name="Theirs", organization=elsewhere, created_by=user
        ),
        name="their-tone",
    )
    config = config_for(observe_project, theirs)
    CustomEvalConfig.no_workspace_objects.filter(id=config.id).update(name="")
    rows = [hrow(H0, config, "aaa", 10), hrow(H1, config, "bbb", 10)]
    found = eval_lane.collect(observe_project, *window(), reads(rows))[1]
    assert [event["label"] for event in found] == ["Eval settings"]
    assert "their-tone" not in str(found)


@pytest.mark.django_db
def test_too_many_version_events_stop_the_lane_before_clickhouse(
    observe_project, tone, explainer_on, monkeypatch
):
    monkeypatch.setattr(lanes, "MAX_NEW_KEYS", 1)
    _, used, _ = tone
    # One version, but two configs run its template: two events.
    config_for(observe_project, used, name="Tone again")
    version(used, 4, at=H1, is_default=True)
    seen = []
    with pytest.raises(lanes.TooManyKeys):
        eval_lane.collect(observe_project, *window(), reads(seen=seen))
    assert seen == []
    result = events.collect(
        observe_project, *window(), kinds={"eval"}, run=reads(seen=seen)
    )
    assert result["sources"][0]["state"] == lanes.UNAVAILABLE
    assert result["events"] == []
    assert seen == []


# ─── Definition hash changes ─────────────────────────────────────────────────
@pytest.mark.django_db
def test_a_definition_hash_change_is_an_event(observe_project, tone, explainer_on):
    config, used, _ = tone
    # Another project of the same workspace runs the same eval.
    neighbour = Project.objects.create(
        name="Neighbour",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=observe_project.model_type,
        trace_type="observe",
    )
    config_for(neighbour, used)
    rows = [
        hrow(EARLIER, config, "aaa", 10),
        hrow(H0, config, "aaa", 10),
        hrow(H1, config, "aaa", 2),
        hrow(H1, config, "bbb", 8),
        hrow(H2, config, "bbb", 10),
    ]
    seen = []
    origin, found = eval_lane.collect(
        observe_project, *window(), reads(rows, seen=seen)
    )
    assert origin == eval_lane.FROM_EVALS
    assert len(found) == 1
    event = found[0]
    assert event["at"] == H1 and event["label"] == "Tone settings"
    assert event["ref"] == str(config.id)
    assert [point["share"] for point in event["ramp"]] == [0.8, 1.0]
    assert event["diff"] == {
        "config_id": str(config.id),
        "old_version_id": None,
        "new_version_id": None,
        "old_hash": "aaa",
        "new_hash": "bbb",
    }
    # The hash read covers the lookback before the window, for this config.
    [(_, params)] = [(q, p) for q, p in seen if "definition_hash" in q]
    assert params["start"] == (H0 - lanes.LOOKBACK).replace(tzinfo=None)
    assert params["config_ids"] == (str(config.id),)


@pytest.mark.django_db
def test_a_hash_change_that_follows_a_new_version_is_that_version(
    observe_project, tone, explainer_on
):
    config, used, v3 = tone
    v4 = version(used, 4, at=H1 + 10 * MINUTE, is_default=True)
    rows = [
        hrow(H0, config, "aaa", 10),
        hrow(H1, config, "aaa", 5),
        hrow(H1, config, "bbb", 5, first_at=H1 + 20 * MINUTE),
        hrow(H2, config, "bbb", 10),
    ]
    found = eval_lane.collect(observe_project, *window(), reads(rows))[1]
    assert len(found) == 1
    event = found[0]
    assert event["label"] == "Tone v4"
    assert event["ref"] == f"{config.id}:{v4.id}"
    assert [point["share"] for point in event["ramp"]] == [0.5, 1.0]
    assert event["diff"]["old_version_id"] == str(v3.id)
    assert (event["diff"]["old_hash"], event["diff"]["new_hash"]) == ("aaa", "bbb")


def pin_before(config, pinned):
    """Pins ``config`` a day before the window, so before any version made in it."""
    CustomEvalConfig.no_workspace_objects.filter(id=config.id).update(
        pinned_version=pinned, updated_at=H0 - timedelta(days=1)
    )


@pytest.mark.django_db
def test_a_config_pinned_before_a_new_default_has_no_event_for_it(
    observe_project, tone, explainer_on
):
    config, used, v3 = tone
    pin_before(config, version(used, 2, at=H0 - timedelta(days=4)))
    other = config_for(observe_project, used, name="Other")
    version(used, 4, at=H1 + 10 * MINUTE, is_default=True)
    found = eval_lane.collect(observe_project, *window(), reads())[1]
    assert [(e["label"], e["diff"]["config_id"]) for e in found] == [
        ("Other v4", str(other.id))
    ]


@pytest.mark.django_db
def test_a_pin_set_before_the_new_default_turns_its_hash_change_into_settings(
    observe_project, tone, explainer_on
):
    config, used, v3 = tone
    pin_before(config, v3)
    version(used, 4, at=H1 + 10 * MINUTE, is_default=True)
    rows = [
        hrow(H0, config, "aaa", 10),
        hrow(H1, config, "aaa", 5),
        hrow(H1, config, "bbb", 5, first_at=H1 + 20 * MINUTE),
        hrow(H2, config, "bbb", 10),
    ]
    found = eval_lane.collect(observe_project, *window(), reads(rows))[1]
    assert len(found) == 1
    event = found[0]
    assert event["label"] == "Tone settings"
    assert [point["share"] for point in event["ramp"]] == [0.5, 1.0]
    assert event["diff"]["new_version_id"] is None


@pytest.mark.django_db
def test_a_revert_after_the_new_default_keeps_its_event(
    observe_project, tone, explainer_on
):
    config, used, v3 = tone
    v4 = version(used, 4, at=H1 + 10 * MINUTE, is_default=True)
    rows = [
        hrow(H0, config, "aaa", 10),
        hrow(H1, config, "aaa", 5),
        hrow(H1, config, "bbb", 5, first_at=H1 + 20 * MINUTE),
        hrow(H2, config, "bbb", 10),
    ]
    assert pin_eval_version(config, v3)
    found = eval_lane.collect(observe_project, *window(), reads(rows))[1]
    assert len(found) == 1
    event = found[0]
    assert event["label"] == "Tone v4"
    assert event["diff"]["new_version_id"] == str(v4.id)
    assert [point["share"] for point in event["ramp"]] == [0.5, 1.0]
    assert (event["diff"]["old_hash"], event["diff"]["new_hash"]) == ("aaa", "bbb")


@pytest.mark.django_db
def test_a_stale_pin_still_reads_the_new_default(observe_project, tone, explainer_on):
    config, used, v3 = tone
    v2 = version(used, 2, at=H0 - timedelta(days=4))
    pin_before(config, v2)
    EvalTemplateVersion.objects.filter(id=v2.id).update(deleted=True)
    version(used, 4, at=H1 + 10 * MINUTE, is_default=True)
    found = eval_lane.collect(observe_project, *window(), reads())[1]
    assert [e["label"] for e in found] == ["Tone v4"]


@pytest.mark.django_db
def test_a_version_made_after_the_new_hash_was_first_scored_stays_apart(
    observe_project, tone, explainer_on
):
    config, used, _ = tone
    v4 = version(used, 4, at=H1 + 40 * MINUTE, is_default=True)
    rows = [
        hrow(H0, config, "aaa", 10),
        hrow(H1, config, "aaa", 5),
        hrow(H1, config, "bbb", 5, first_at=H1 + 20 * MINUTE),
        hrow(H2, config, "bbb", 10),
    ]
    found = eval_lane.collect(observe_project, *window(), reads(rows))[1]
    assert [(e["label"], e["ramp"] is None) for e in found] == [
        ("Tone v4", True),
        ("Tone settings", False),
    ]
    assert found[0]["diff"]["new_version_id"] == str(v4.id)
    assert "new_hash" not in found[0]["diff"]
    assert (found[1]["at"], found[1]["diff"]["new_hash"]) == (H1, "bbb")


@pytest.mark.django_db
def test_a_default_replaced_after_the_window_shows_only_as_a_settings_change(
    observe_project, tone, explainer_on
):
    config, used, _ = tone
    # v4 was the default in the window and v5 replaced it after. Which version
    # was the default when is not recorded, so v4 is no event of its own.
    version(used, 4, at=H1 + 10 * MINUTE)
    version(used, 5, at=window()[1] + timedelta(days=1), is_default=True)
    rows = [
        hrow(H0, config, "aaa", 10),
        hrow(H1, config, "bbb", 10, first_at=H1 + 20 * MINUTE),
        hrow(H2, config, "bbb", 10),
    ]
    found = eval_lane.collect(observe_project, *window(), reads(rows))[1]
    assert [(e["label"], e["at"]) for e in found] == [("Tone settings", H1)]
    assert found[0]["diff"]["new_version_id"] is None


@pytest.mark.django_db
def test_a_config_set_back_to_an_earlier_definition_is_a_change(
    observe_project, tone, explainer_on
):
    config, used, _ = tone
    again = config_for(observe_project, used, name="Tone again")
    H3, H4 = H2 + HOUR, H2 + 2 * HOUR
    rows = [
        # Tone: aaa before the window, bbb in it, then aaa once more.
        hrow(EARLIER, config, "aaa", 10),
        hrow(EARLIER + HOUR, config, "aaa", 10),
        hrow(H1, config, "bbb", 10),
        hrow(H2, config, "bbb", 10),
        hrow(H3, config, "aaa", 10),
        hrow(H4, config, "aaa", 10),
        # Tone again: aaa, then bbb, both before the window, then aaa in it.
        hrow(EARLIER, again, "aaa", 10),
        hrow(EARLIER + HOUR, again, "aaa", 10),
        hrow(EARLIER + 2 * HOUR, again, "bbb", 10),
        hrow(EARLIER + 3 * HOUR, again, "bbb", 10),
        hrow(H1, again, "aaa", 10),
        hrow(H2, again, "aaa", 10),
    ]
    found = eval_lane.collect(observe_project, *window(), reads(rows))[1]
    changes = sorted(
        (e["label"], e["at"], e["diff"]["old_hash"], e["diff"]["new_hash"])
        for e in found
    )
    assert changes == [
        ("Tone again settings", H1, "bbb", "aaa"),
        ("Tone settings", H1, "aaa", "bbb"),
        ("Tone settings", H3, "bbb", "aaa"),
    ]
    back = next(e for e in found if e["at"] == H3)
    assert back["ramp"] == [{"t": H3, "share": 1.0}, {"t": H4, "share": 1.0}]


@pytest.mark.django_db
def test_a_switch_to_a_definition_seen_but_never_settled_before_is_a_change(
    observe_project, tone, explainer_on
):
    config, used, _ = tone
    beside = config_for(observe_project, used, name="Tone beside")
    H3 = H2 + HOUR
    rows = [
        # Tone: aaa, bbb for one hour, aaa again, all before the window; then
        # bbb in it.
        hrow(EARLIER, config, "aaa", 10),
        hrow(EARLIER + HOUR, config, "aaa", 10),
        hrow(EARLIER + 2 * HOUR, config, "bbb", 10),
        hrow(EARLIER + 3 * HOUR, config, "aaa", 10),
        hrow(EARLIER + 4 * HOUR, config, "aaa", 10),
        hrow(H1, config, "bbb", 10),
        hrow(H2, config, "bbb", 10),
        # Tone beside: a few bbb rows beside aaa before the window, then bbb.
        hrow(EARLIER, beside, "aaa", 9),
        hrow(EARLIER, beside, "bbb", 1),
        hrow(EARLIER + HOUR, beside, "aaa", 10),
        hrow(H2, beside, "bbb", 10),
        hrow(H3, beside, "bbb", 10),
    ]
    found = eval_lane.collect(observe_project, *window(), reads(rows))[1]
    changes = sorted(
        (e["label"], e["at"], e["diff"]["old_hash"], e["diff"]["new_hash"])
        for e in found
    )
    assert changes == [
        ("Tone beside settings", H2, "aaa", "bbb"),
        ("Tone settings", H1, "aaa", "bbb"),
    ]
    switched = next(e for e in found if e["at"] == H1)
    assert switched["ramp"] == [{"t": H1, "share": 1.0}, {"t": H2, "share": 1.0}]


@pytest.mark.django_db
def test_a_stray_or_mixed_earlier_definition_is_not_a_change(
    observe_project, tone, explainer_on
):
    config, _, _ = tone
    # A steady mix whose lead flips every hour.
    flips = [("aaa", "bbb"), ("bbb", "aaa")] * 2
    mix = [
        hrow(H2 + n * HOUR, config, key, count)
        for n, pair in enumerate(flips)
        for key, count in zip(pair, (6, 4), strict=True)
    ]
    # Then aaa leads two hours, with less than half of each.
    thin = [
        hrow(H2 + n * HOUR, config, key, count)
        for n in (4, 5)
        for key, count in (("aaa", 4), ("bbb", 3), ("ccc", 3))
    ]
    rows = [
        # aaa, then bbb, both settled before the window; ccc ran beside them.
        hrow(EARLIER, config, "aaa", 10),
        hrow(EARLIER, config, "ccc", 1),
        hrow(EARLIER + HOUR, config, "aaa", 10),
        hrow(EARLIER + 2 * HOUR, config, "bbb", 10),
        hrow(EARLIER + 3 * HOUR, config, "bbb", 10),
        # One stray aaa row in a quiet hour, then bbb.
        hrow(H0, config, "aaa", 1),
        hrow(H1, config, "bbb", 10),
        *mix,
        *thin,
    ]
    assert eval_lane.collect(observe_project, *window(), reads(rows)) == (
        eval_lane.FROM_EVALS,
        [],
    )


@pytest.mark.django_db
def test_the_first_hash_a_config_carries_is_not_a_change(
    observe_project, tone, explainer_on
):
    config, _, _ = tone
    # Rows from before the hash was recorded, then the first hash, and a hash
    # too rare to report.
    rows = [
        hrow(EARLIER, config, "", 10),
        hrow(H1, config, "", 2),
        hrow(H1, config, "aaa", 8),
        hrow(H2, config, "aaa", 99),
        hrow(H2, config, "rare", 1),
    ]
    assert eval_lane.collect(observe_project, *window(), reads(rows)) == (
        eval_lane.FROM_EVALS,
        [],
    )


@pytest.mark.django_db
def test_a_budget_error_in_the_hash_read_keeps_the_versions(
    observe_project, tone, explainer_on
):
    _, used, _ = tone
    v4 = version(used, 4, at=H1, is_default=True)

    def run(query, params):
        if "definition_hash" in query:
            raise ReadDeadlineExceeded("budget")
        if "system.columns" in query:
            return [ALL_COLUMNS]
        # The prompt and tool lanes find nothing; the model lane answers.
        if "prompt_version_id" in query or "observation_type = 'tool'" in query:
            return []
        return [
            {"hour": H0, "model": "gpt-4o", "provider": "openai", "n": 2},
            {"hour": H1, "model": "claude-x", "provider": "", "n": 2},
        ]

    result = events.collect(observe_project, *window(), run=run)
    states = {row["source"]: row["state"] for row in result["sources"]}
    assert states["eval"] == lanes.CONNECTED
    assert states["model"] == lanes.CONNECTED
    # The versions still answer, as they do without the hash column.
    only = events.collect(observe_project, *window(), kinds={"eval"}, run=run)
    assert only["sources"] == [
        {"source": "eval", "state": lanes.CONNECTED, "origin": eval_lane.FROM_VERSIONS}
    ]
    found = only["events"]
    assert [event["diff"]["new_version_id"] for event in found] == [str(v4.id)]


@pytest.mark.django_db
def test_a_failed_column_lookup_reads_versions_only(
    observe_project, tone, explainer_on
):
    _, used, _ = tone
    version(used, 4, at=H1, is_default=True)
    seen = []

    def run(query, params):
        seen.append(query)
        if "system.columns" in query:
            raise RuntimeError("no access")
        return []

    origin, found = eval_lane.collect(observe_project, *window(), run)
    assert origin == eval_lane.FROM_VERSIONS
    assert [event["label"] for event in found] == ["Tone v4"]
    # Only the lookup ran, and it is not asked again at once.
    assert len(seen) == 1 and "system.columns" in seen[0]
    eval_lane.collect(observe_project, *window(), run)
    assert len(seen) == 1


# ─── The hash column probe ───────────────────────────────────────────────────
def test_the_hash_column_answer_is_kept_per_process(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(eval_lane, "monotonic", lambda: now[0])
    seen = []
    absent = reads(column=False, seen=seen)
    assert not eval_lane._has_hash_column("tracer_eval_logger_v2", absent)
    assert not eval_lane._has_hash_column("tracer_eval_logger_v2", absent)
    assert len(seen) == 1
    # A missing column is looked for again after a while.
    now[0] += eval_lane.RECHECK_SECONDS + 1
    present = reads(seen=seen)
    assert eval_lane._has_hash_column("tracer_eval_logger_v2", present)
    assert eval_lane._has_hash_column("tracer_eval_logger_v2", absent)
    assert len(seen) == 2
    # No cluster to ask: nothing is remembered.
    assert not eval_lane._has_hash_column("tracer_eval_logger", lambda *_: [])
    assert eval_lane._has_hash_column("tracer_eval_logger", reads())


def test_a_table_with_the_hash_but_not_the_status_reads_as_absent():
    only_hash = [{"n": len(sql.EVAL_HASH_COLUMNS) - 1}]
    table = "tracer_eval_logger_v2"
    assert not eval_lane._has_hash_column(table, lambda *_: only_hash)


def test_a_failed_column_lookup_is_logged_with_its_traceback():
    def run(query, params):
        raise RuntimeError("no access")

    with capture_logs() as logged:
        assert not eval_lane._has_hash_column("tracer_eval_logger_v2", run)
    [failed] = [row for row in logged if row["event"] == "why_eval_hash_probe_failed"]
    assert failed["log_level"] == "error"
    assert failed["exc_info"]
    assert failed["table"] == "tracer_eval_logger_v2"


# ─── Bounded reads ───────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "table, live",
    [
        ("tracer_eval_logger_v2", "(is_deleted = 0)"),
        (
            "tracer_eval_logger",
            "(_peerdb_is_deleted = 0 AND (deleted = 0 OR deleted IS NULL))",
        ),
    ],
)
def test_the_hash_read_is_bounded_by_configs_and_window(table, live):
    start = datetime(2026, 11, 1, tzinfo=UTC)
    end = start + timedelta(days=7)
    query, params = sql.eval_hash_query(["c2", "c1"], start, end, table)
    for bound in (
        f"FROM {table} FINAL",
        "PREWHERE custom_eval_config_id IN %(config_ids)s",
        "created_at >= %(start)s AND created_at < %(end)s",
        f"{live}, ({EVAL_COMPLETED_PREDICATE})) AS winner",
        "min(greatest(tupleElement(latest, 2), tupleElement(latest, 1))), 'UTC'",
        "max_bytes_to_read = %(read_bytes)s",
        "max_result_rows = %(result_rows)s",
        "result_overflow_mode = 'throw'",
        # The config's bloom index is all that prunes the legacy table.
        "use_skip_indexes_if_final = 1",
    ):
        assert bound in query
    # The live and scored tests read the newest version of each row, after the
    # collapse, so a pending, skipped or errored newest version does not count:
    # only the config and the time made, the same in every version, reach it.
    assert "'pending', 'running', 'skipped', 'errored'" in EVAL_COMPLETED_PREDICATE
    before, after = query.split("ARRAY JOIN [winner] AS latest")
    assert "WHERE tupleElement(latest, 5) AND tupleElement(latest, 6)" in after
    reaches = before.split("PREWHERE")[1]
    assert "is_deleted" not in reaches and "status" not in reaches
    assert params["config_ids"] == ("c1", "c2")
    assert params["start"] == datetime(2026, 11, 1)
    assert params["end"] == datetime(2026, 11, 8)
    assert "project_id" not in params
    with pytest.raises(ValueError):
        sql.eval_hash_query([], start, start + timedelta(days=1), table)


def test_the_column_probe_reads_the_hash_columns_of_one_table():
    query, params = sql.eval_hash_column_query("tracer_eval_logger_v2")
    for bound in (
        "FROM system.columns",
        "database = currentDatabase()",
        "table = %(table)s",
        "name IN %(columns)s",
        "max_result_rows = %(result_rows)s",
    ):
        assert bound in query
    assert params["table"] == "tracer_eval_logger_v2"
    assert params["columns"] == ("config_hash", "status")


# ─── The verdict ─────────────────────────────────────────────────────────────
CONFIG = str(uuid4())


def change(delta=-12.0, before=91.0):
    return {
        "onset": {"t": ONSET, "direction": "down", "delta": delta, "p": 1e-6},
        "segments": [
            {"start": ONSET - 72 * HOUR, "end": ONSET - HOUR, "mean": before},
            {"start": ONSET, "end": ONSET + 47 * HOUR, "mean": before + delta},
        ],
        "normal_band": {"lo": None, "hi": None, "method": "none"},
        "is_noise": False,
    }


def sources():
    claimed = dict.fromkeys(lanes.LANES, "from fixtures")
    return lanes.source_states(claimed)


def eval_event(at, label="Tone v4", config_id=CONFIG):
    found = lanes.event("eval", label, at, label, "from Evals", f"{config_id}:v")
    found["diff"] = {"config_id": config_id}
    return found


def states(result):
    return {row["source"]: row["state"] for row in result["sources"]}


def same_days(result):
    return next(item for item in result["checks"] if item["id"] == "same_days")


def test_the_eval_that_changed_reads_as_a_measurement_change():
    tone = eval_event(ONSET - 3 * HOUR)
    result = explain.explain(
        change(), sources(), [tone], metric="Tone", eval_config_id=CONFIG
    )
    assert result["family"] == explain.MEASUREMENT
    assert result["confidence"] == explain.TIMING_ONLY
    assert result["confidence_capped_by"] == []
    assert result["cause_event_id"] == tone["id"]
    assert states(result)["eval"] == explain.CAUSE
    verdict = result["verdict"]
    assert verdict["kind"] == explain.EVAL_CHANGED
    assert verdict["headline"] == "Eval changed: Tone v4"
    assert len(verdict["headline"].split()) <= explain.HEADLINE_WORDS
    assert verdict["sentence"].startswith("Tone v4 landed Nov 24, 21:00 UTC")
    check = same_days(result)
    assert (check["label"], check["state"]) == (
        "Re-scored old sessions",
        explain.NOT_RUN,
    )
    assert result["odds"] is None
    # Nothing measured a part, so the whole change is left not explained.
    assert result["waterfall"][-2]["d"] == pytest.approx(-12.0)


def test_an_eval_change_landed_with_another_change_is_still_the_verdict():
    tone = eval_event(ONSET - 3 * HOUR)
    prompt = lanes.event("prompt", "v2", ONSET - 3 * HOUR, "Prompt v2", "x")
    result = explain.explain(change(), sources(), [prompt, tone], eval_config_id=CONFIG)
    assert result["verdict"]["kind"] == explain.EVAL_CHANGED
    assert states(result)["prompt"] == explain.NOT_TESTED


def test_an_eval_change_is_the_verdict_over_other_changes_landed_together():
    # In the hour before the onset: changes landed together there reached
    # the break, so with any other metric they cannot be separated.
    tone = eval_event(ONSET - 50 * MINUTE)
    prompt = lanes.event("prompt", "v2", ONSET - 50 * MINUTE, "Prompt v2", "x")
    model = lanes.event("model", "m", ONSET - 20 * MINUTE, "gpt-4o", "y")
    found = [prompt, model, tone]
    other = explain.explain(change(), sources(), found, eval_config_id="")
    assert other["verdict"]["kind"] == explain.OVERLAP
    result = explain.explain(change(), sources(), found, eval_config_id=CONFIG)
    assert result["verdict"]["kind"] == explain.EVAL_CHANGED
    assert result["family"] == explain.MEASUREMENT
    assert result["confidence"] == explain.TIMING_ONLY
    assert result["cause_event_id"] == tone["id"]
    assert states(result)["prompt"] == explain.NOT_TESTED
    assert states(result)["model"] == explain.NOT_TESTED
    assert same_days(result)["label"] == explain.RESCORED


def test_a_partly_measured_change_names_the_eval_as_the_open_lead():
    tone = eval_event(ONSET - 3 * HOUR)
    prompt = lanes.event("prompt", "v2", ONSET - 2 * HOUR, "Prompt v2", "x")
    measured = {
        "with": {"value": 87.0, "n": 900},
        "without": {"value": 91.0, "n": 100},
        "effect": -4.0,
        "p": 1e-6,
        "share": 1.0,
        "balance": {"balanced": True},
    }
    result = explain.explain(
        change(),
        sources(),
        [prompt, tone],
        {prompt["id"]: measured},
        eval_config_id=CONFIG,
    )
    assert result["verdict"]["kind"] == explain.PARTIAL
    assert states(result)["eval"] == explain.NOT_TESTED
    rest = result["waterfall"][-2]
    assert rest["d"] == pytest.approx(-8.0)
    assert rest["leads"] == {"state": explain.NOT_TESTED, "sources": ["eval"]}


def test_a_measured_cause_still_wins_over_an_eval_change():
    tone = eval_event(ONSET - 3 * HOUR)
    prompt = lanes.event("prompt", "v2", ONSET - 2 * HOUR, "Prompt v2", "x")
    measured = {
        "with": {"value": 79.0, "n": 900},
        "without": {"value": 91.0, "n": 100},
        "effect": -12.0,
        "p": 1e-6,
        "share": 1.0,
        "balance": {"balanced": True},
    }
    result = explain.explain(
        change(),
        sources(),
        [prompt, tone],
        {prompt["id"]: measured},
        eval_config_id=CONFIG,
    )
    assert result["cause_event_id"] == prompt["id"]
    assert result["family"] == explain.AGENT
    assert states(result)["eval"] == explain.NOT_TESTED


def test_eval_changes_on_other_metrics_stay_not_tested_or_after():
    tone = eval_event(ONSET - 3 * HOUR)
    later = eval_event(ONSET + 2 * HOUR, label="Tone v5")
    prompt = lanes.event("prompt", "v2", ONSET - 3 * HOUR, "Prompt v2", "x")
    for metric_eval in ("", str(uuid4())):
        result = explain.explain(
            change(), sources(), [prompt, tone, later], eval_config_id=metric_eval
        )
        assert result["verdict"]["kind"] == explain.TIMING
        assert result["family"] is None
        assert result["confidence"] == explain.TIMING_ONLY
        assert result["cause_event_id"] is None
        row = next(row for row in result["sources"] if row["source"] == "eval")
        assert row["state"] == explain.NOT_TESTED and row["event_id"] == tone["id"]
        assert same_days(result)["label"] == "Same days, side by side"
    roles = explain.explain(change(), sources(), [later], eval_config_id="")
    assert states(roles)["eval"] == explain.AFTER


def test_an_eval_change_after_the_onset_is_not_the_verdict():
    later = eval_event(ONSET + 2 * HOUR)
    result = explain.explain(change(), sources(), [later], eval_config_id=CONFIG)
    assert states(result)["eval"] == explain.AFTER
    assert result["verdict"]["kind"] == explain.UNKNOWN
    assert result["family"] is None


@pytest.mark.django_db
def test_an_eval_explanation_tells_the_verdict_which_eval_it_is(
    observe_project, tone, monkeypatch
):
    config, _, _ = tone
    asked: list[dict] = []

    def decide(*args, **kwargs):
        asked.append(kwargs)
        return {}

    monkeypatch.setattr(explain, "explain", decide)
    metric = {"type": "eval_metric", "id": str(config.id), "output": "pass_fail"}
    for found, expected in (
        (metric, str(config.id)),
        ({"type": "system_metric", "id": "error_rate"}, ""),
    ):
        explanation = WhyExplanation.no_workspace_objects.create(
            project=observe_project,
            organization_id=observe_project.organization_id,
            workspace_id=observe_project.workspace_id,
            request=explanations.request_for(found, "Tone", H0, H2, "hour"),
        )
        explanations.decide(str(explanation.id))
        assert asked[-1]["eval_config_id"] == expected
