"""Re-scoring a change explanation's eval with the version before and the
version after its change: the estimate, the run it starts, its billing and
credit refusal, the sample and its bounded read, project scope, and the
table it adds."""

import importlib
import math
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.db import migrations
from rest_framework.views import APIView

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from conftest import WorkspaceAwareAPIClient
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask
from tracer.models.instant_eval import InstantEvalRow, InstantEvalRun
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project
from tracer.models.why import (
    COMPLETED,
    RESCORE_CONFIG_KEY,
    WhyExplanation,
    WhyRescore,
)
from tracer.services.trajectdb.span_reader import to_ns
from tracer.services.why import explanations, rescore, rescore_results

ONSET = datetime(2026, 11, 25, tzinfo=UTC)
DAY = timedelta(days=1)
# Three days before the onset and one after: the before side is as long as
# the after side.
START, END = ONSET - 3 * DAY, ONSET + DAY
CREDITS_PER_ANSWER = 0.06


def row_ids(n, prefix="b"):
    return [f"{prefix}{i:04d}" for i in range(n)]


def reads(before=(), after=(), seen=None, targets=("trace",)):
    """A TrajectDB stand-in: the read of the before side answers ``before``
    and the read of the after side ``after``; every statement is recorded."""
    seen = [] if seen is None else seen

    def run(query, params):
        seen.append((query, params))
        if "SELECT DISTINCT target_type" in query:
            return [{"target_type": target} for target in targets]
        rows = before if params["start_ns"] < to_ns(ONSET) else after
        offset = rows.index(params["after_row"]) + 1 if "after_row" in params else 0
        return [{"row_id": key} for key in rows[offset : offset + params["limit"]]]

    return run


@pytest.fixture
def billed(monkeypatch):
    """Instant eval billed as Cloud bills it; every credit check recorded,
    refused with ``refuse`` set."""
    calls = []
    state = SimpleNamespace(refuse=False, calls=calls)

    def check_usage(org_id, event_type, amount=0):
        calls.append((event_type, round(amount, 2)))
        if state.refuse:
            return SimpleNamespace(
                allowed=False,
                error_code="FREE_TIER_LIMIT",
                reason="Free tier limit reached",
                current_usage=100.0,
                limit=100.0,
            )
        return SimpleNamespace(allowed=True, error_code="", reason="")

    monkeypatch.setattr(
        "tracer.ee_boundary.jev_credits_per_answer",
        lambda org=None: CREDITS_PER_ANSWER,
    )
    monkeypatch.setattr("tracer.ee_boundary.check_usage", check_usage)
    return state


@pytest.fixture(autouse=True)
def jev_key_saved(monkeypatch):
    """The organization has the key a Jev eval runs on."""
    monkeypatch.setattr(
        "evaluations.engine.instance._get_typesafe_api_key", lambda *args: "test-key"
    )


@pytest.fixture(autouse=True)
def retained_sources(monkeypatch):
    monkeypatch.setattr(rescore, "trace_retention_cutoff", lambda org: ONSET)
    monkeypatch.setattr(
        rescore.instant_eval_rows,
        "read_facets",
        lambda project, unit, ids: {key: {"source_created_at": ONSET} for key in ids},
    )


@pytest.fixture
def started(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "tfc.temporal.eval_tasks.client.start_eval_task_workflow_sync",
        lambda task, **kw: calls.append((str(task.id), kw)) or "wf",
    )
    # Tests run inside one transaction, so nothing ever commits.
    monkeypatch.setattr(rescore.transaction, "on_commit", lambda fn, *a, **k: fn())
    return calls


def template(organization, workspace, name="tone", **fields):
    return EvalTemplate.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        owner="user",
        config={"type": "pass_fail", "criteria": "Polite?"},
        **fields,
    )


def version(used, number, **fields):
    fields.setdefault("organization", used.organization)
    fields.setdefault("workspace", used.workspace)
    return EvalTemplateVersion.objects.create(
        eval_template=used, version_number=number, **fields
    )


def config_for(project, used, name="Tone"):
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=used,
        config={"output": "Pass/Fail"},
        mapping={"input": "input"},
        filters={},
    )


def explanation_of(project, metric, status=COMPLETED, change=None):
    if change is None:
        change = {
            "onset": {"t": ONSET.isoformat(), "delta": -0.2, "p": 0.01},
            "segments": [],
            "is_noise": False,
        }
    return WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        status=status,
        request=explanations.request_for(metric, "Tone", START, END, "hour"),
        result={"change": change},
    )


def eval_metric(config):
    return {"type": "eval_metric", "id": str(config.id), "output": "PASS_FAIL"}


@pytest.fixture
def tone(observe_project, organization, workspace):
    """The project's Tone eval with versions 3 and 4, and an explanation of a
    change in it."""
    used = template(organization, workspace)
    v3 = version(used, 3, model="jev-1.13.0")
    v4 = version(used, 4, model="jev-latest", is_default=True)
    config = config_for(observe_project, used)
    explanation = explanation_of(observe_project, eval_metric(config))
    return SimpleNamespace(
        config=config, template=used, v3=v3, v4=v4, explanation=explanation
    )


def written():
    """What a re-score writes, counted."""
    return (
        WhyRescore.no_workspace_objects.count(),
        EvalTask.no_workspace_objects.count(),
        InstantEvalRun.objects.count(),
        CustomEvalConfig.no_workspace_objects.count(),
    )


# ─── Estimate ────────────────────────────────────────────────────────────────


# ─── Start ───────────────────────────────────────────────────────────────────


@pytest.mark.django_db
@pytest.mark.parametrize("overrides", ["ordinary", ["model"], None])
def test_run_overrides_must_be_an_object(tone, billed, started, auth_client, overrides):
    config = {"run_config": overrides}
    response = auth_client.patch(
        f"/tracer/custom-eval-config/{tone.config.pk}/",
        {"config": config},
        format="json",
    )
    assert response.status_code == 400
    tone.config.refresh_from_db()
    assert "run_config" not in tone.config.config

    CustomEvalConfig.objects.filter(pk=tone.config.pk).update(config=config)
    before = written()
    for ask in (rescore.estimate, rescore.start):
        with pytest.raises(rescore.Refused) as refused:
            ask(tone.explanation, tone.v3, tone.v4, run=reads(["b"], ["a"]))
        assert refused.value.code == rescore.PIN_UNAVAILABLE
    assert written() == before
    assert not billed.calls and not started


def _member_without_workspace(
    monkeypatch, organization, *, on_request=True, admin=False
):
    """A client for an organization Member (or, with ``admin``, an Admin, who
    reads every workspace of it) whose requests resolve no workspace. With
    ``on_request`` the request carries the organization; without it the view
    has only the user's own organization to go on."""
    role = OrganizationRoles.ADMIN if admin else OrganizationRoles.MEMBER
    member = User.objects.create_user(
        email=f"member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Member",
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": role,
            "level": Level.ADMIN if admin else Level.MEMBER,
            "is_active": True,
        },
    )
    if on_request:
        initial = APIView.initial

        def initial_without_workspace(view, request, *args, **kwargs):
            request.organization = organization
            request.workspace = None
            return initial(view, request, *args, **kwargs)

        monkeypatch.setattr(APIView, "initial", initial_without_workspace)
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    return client


# ─── The sample ──────────────────────────────────────────────────────────────


@pytest.mark.django_db
def test_the_before_window_stays_inside_the_explanations_window(observe_project, tone):
    short = explanation_of(observe_project, eval_metric(tone.config))
    short.request["window"]["start"] = (ONSET - timedelta(hours=6)).isoformat()
    found = rescore.plan(short, tone.v3, tone.v4, run=reads())
    assert found.windows["before"] == (ONSET - timedelta(hours=6), ONSET)
    assert found.windows["after"] == (ONSET, END)


# ─── What may be re-scored ───────────────────────────────────────────────────
@pytest.mark.django_db
def test_only_a_completed_explanation_of_a_change_in_an_eval(observe_project, tone):
    metric = eval_metric(tone.config)
    noise = {"onset": None, "segments": [], "is_noise": True}
    cases = [
        (
            explanation_of(observe_project, metric, status="running"),
            rescore.NOT_COMPLETED,
        ),
        (
            explanation_of(observe_project, {"type": "system_metric", "id": "cost"}),
            rescore.NOT_AN_EVAL,
        ),
        (explanation_of(observe_project, metric, change=noise), rescore.NO_CHANGE),
    ]
    for explanation, code in cases:
        with pytest.raises(rescore.Refused) as refused:
            rescore.plan(explanation, tone.v3, tone.v4)
        assert refused.value.code == code


@pytest.mark.django_db
def test_both_versions_must_differ(tone):
    with pytest.raises(rescore.Refused) as refused:
        rescore.plan(tone.explanation, tone.v4, tone.v4.id)
    assert refused.value.code == rescore.SAME_VERSION


@pytest.mark.django_db
def test_a_composite_eval_cannot_be_pinned(observe_project, organization, workspace):
    used = template(organization, workspace, name="all", template_type="composite")
    v1, v2 = version(used, 1), version(used, 2)
    config = config_for(observe_project, used, name="All")
    explanation = explanation_of(observe_project, eval_metric(config))
    with pytest.raises(rescore.Refused) as refused:
        rescore.plan(explanation, v1, v2)
    assert refused.value.code == rescore.PIN_UNAVAILABLE


@pytest.mark.django_db
def test_the_rescore_stays_in_the_explanations_project(
    observe_project, organization, workspace, tone
):
    # A version of another template, of another organization's template, made
    # for another organization, deleted, or not a version at all.
    other_org = Organization.objects.create(name="Other")
    other_template = template(organization, workspace, name="other")
    foreign = template(other_org, None, name="theirs")
    made_for_other = version(tone.template, 7, organization=other_org, workspace=None)
    gone = version(tone.template, 8)
    EvalTemplateVersion.objects.filter(id=gone.id).update(deleted=True)
    for wrong in (
        version(other_template, 5),
        version(foreign, 6, organization=other_org, workspace=None),
        made_for_other,
        gone,
        "not-a-version",
    ):
        with pytest.raises(rescore.Refused) as refused:
            rescore.plan(tone.explanation, tone.v3, wrong)
        assert refused.value.code == rescore.VERSION_NOT_FOUND

    # An explanation that names an eval of another project.
    other_project = Project.objects.create(
        name="Other project",
        organization=organization,
        workspace=workspace,
        model_type=observe_project.model_type,
        trace_type="observe",
    )
    theirs = config_for(other_project, tone.template, name="Theirs")
    crossed = explanation_of(observe_project, eval_metric(theirs))
    # A deleted eval, and a re-score's own copy, are not re-scored either.
    deleted = config_for(observe_project, tone.template, name="Deleted")
    CustomEvalConfig.objects.filter(id=deleted.id).update(deleted=True)
    copy = config_for(observe_project, tone.template, name="Copy")
    CustomEvalConfig.objects.filter(id=copy.id).update(
        config={RESCORE_CONFIG_KEY: {"side": "old"}}
    )
    for explanation in (
        crossed,
        explanation_of(observe_project, eval_metric(deleted)),
        explanation_of(observe_project, eval_metric(copy)),
    ):
        with pytest.raises(rescore.Refused) as refused:
            rescore.plan(explanation, tone.v3, tone.v4)
        assert refused.value.code == rescore.NOT_FOUND


# ─── The table ───────────────────────────────────────────────────────────────
def test_the_migration_creates_one_new_table_only():
    migration = importlib.import_module("tracer.migrations.0153_whyrescore").Migration
    assert len(migration.operations) == 1
    (operation,) = migration.operations
    assert isinstance(operation, migrations.CreateModel)
    assert operation.name == "WhyRescore"
    assert operation.options["db_table"] == "tracer_why_rescore"
    assert WhyRescore._meta.db_table == "tracer_why_rescore"
    # The link to the eval task adds no database constraint, so the
    # migration takes no lock on the busy eval task table.
    fields = dict(operation.fields)
    assert fields["eval_task"].db_constraint is False
    assert WhyRescore._meta.get_field("eval_task").db_constraint is False
    # It follows both migrations numbered 0151: the eval version pin directly,
    # change explanations through 0152.
    assert ("tracer", "0151_customevalconfig_pinned_version") in migration.dependencies
    assert ("tracer", "0152_changemarker") in migration.dependencies
    marker = importlib.import_module("tracer.migrations.0152_changemarker").Migration
    assert ("tracer", "0151_whyexplanation") in marker.dependencies


# ─── What a re-score found ───────────────────────────────────────────────────
def scored_by(made, config_id, row_id, passed, **fields):
    """One settled result of a pinned copy for a session row, as the eval
    writes it: a pass/fail eval's verdict in ``output_bool``."""
    return EvalLogger.objects.create(
        eval_task_id=str(made.eval_task_id),
        target_type="session",
        trace_session_id=uuid.UUID(row_id),
        custom_eval_config_id=config_id,
        output_bool=passed,
        status="completed",
        **fields,
    )


def score_rows(made, scored):
    """The run's rows and each version's results: ``scored`` maps a row id
    to ``(time, old verdict, new verdict)``; None is not scored yet."""
    for rank, (row_id, (at, old, new)) in enumerate(scored.items()):
        InstantEvalRow.objects.create(
            task_id=made.eval_task_id,
            row_id=row_id,
            unit="sessions",
            sample_rank=rank,
            time=at,
        )
        for config_id, passed in ((made.old_config_id, old), (made.new_config_id, new)):
            if passed is not None:
                scored_by(made, config_id, row_id, passed)


def session_ids(n):
    return [str(uuid.uuid4()) for _ in range(n)]


@pytest.fixture
def rescored(tone, billed, started, user):
    """A re-score of four sessions a side: Tone v3 passes 3 of 4 on both
    sides, Tone v4 passes 2 of 4 before and 1 of 3 after the onset; one
    session after is not scored by v4 yet."""
    before, after = session_ids(4), session_ids(4)
    made = rescore.start(
        tone.explanation,
        tone.v3,
        tone.v4,
        confirmed_rows=8,
        user=user,
        run=reads(before, after, targets=("session",)),
    )
    day_before, day_after = ONSET - DAY + timedelta(hours=3), ONSET + timedelta(hours=3)
    verdicts = [
        (True, True),
        (True, True),
        (True, False),
        (False, False),
        (True, True),
        (True, False),
        (False, False),
        (True, None),
    ]
    times = [day_before] * 4 + [day_after] * 4
    scored = {
        row_id: (at, old, new)
        for row_id, at, (old, new) in zip(before + after, times, verdicts, strict=True)
    }
    score_rows(made, scored)
    made.after_ids = after
    return made


@pytest.mark.parametrize(
    "output_bool, output_float, output, value",
    [
        (True, None, "PASS_FAIL", 100.0),
        (False, None, "PASS_FAIL", 0.0),
        (None, 0.4, "PASS_FAIL", None),
        (None, 0.8, "SCORE", 80.0),
        (None, math.nan, "SCORE", None),
        (True, None, "SCORE", None),
    ],
)
def test_a_result_reads_as_the_series_reads_the_eval(
    output_bool, output_float, output, value
):
    assert rescore_results.value_of(output_bool, output_float, output) == value


@pytest.mark.django_db
def test_the_versions_are_the_changes_own_or_the_one_before_it(tone):
    def caused(diff):
        event = {"id": "eval:1", "kind": "eval", "diff": diff}
        explanation = SimpleNamespace(
            result={"cause_event_id": "eval:1", "events": [event]}
        )
        return rescore.versions_for(explanation)

    named = {"old_version_id": str(tone.v3.id), "new_version_id": str(tone.v4.id)}
    assert caused(named) == (str(tone.v3.id), str(tone.v4.id))
    # Several versions before it: the one made just before.
    v5 = version(tone.template, 5)
    assert caused({"new_version_id": str(v5.id)}) == (str(tone.v4.id), str(v5.id))
    with pytest.raises(rescore.Refused):
        caused({"new_version_id": None})
    first = version(tone.template, 1)
    with pytest.raises(rescore.Refused):
        caused({"new_version_id": str(first.id)})


@pytest.fixture
def why_editor(organization, workspace, monkeypatch, settings):
    """A signed-in editor with the explainer on, as the Why routes need."""
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision
    from tracer.services.why import gate
    from tracer.tests.test_why_markers import EDITOR, _member, _session

    settings.TOPICS_TAB = settings.TOPICS_LIVE = True
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(allowed=True, feature_id=feature_id),
    )
    monkeypatch.setattr(gate, "why_enabled", lambda request: True)
    return _session(_member(organization, workspace, **EDITOR), organization, workspace)


def measured(tone):
    """An explanation of Tone whose verdict is the eval's own change to v4.
    A completed snapshot is final, so it is made completed with it."""
    event = {
        "id": "eval:tone4",
        "kind": "eval",
        "label": "Tone v4",
        "at": ONSET.isoformat(),
        "diff": {
            "config_id": str(tone.config.id),
            "old_version_id": str(tone.v3.id),
            "new_version_id": str(tone.v4.id),
            "version": 4,
            "old_version": 3,
        },
    }
    project = tone.explanation.project
    return WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        status=COMPLETED,
        request=tone.explanation.request,
        result={
            **tone.explanation.result,
            "family": "measurement",
            "cause_event_id": "eval:tone4",
            "events": [event],
        },
    )


def test_the_rescore_answers_are_typed_in_the_api_schema():
    """POST /tracer/why/rescore/ declares no broad response: the 201's result
    is the re-score's state, field by field, and the 409's is the estimate to
    confirm (or a refusal's text)."""
    from django.urls import path
    from drf_yasg import openapi
    from drf_yasg.generators import OpenAPISchemaGenerator

    from tracer.views.why_rescore import (
        WhyRescoreQuoteSerializer,
        WhyRescoreStateSerializer,
        WhyRescoreView,
    )

    schema = (
        OpenAPISchemaGenerator(
            info=openapi.Info(title="Why re-score", default_version="v1"),
            patterns=[path("tracer/why/rescore/", WhyRescoreView.as_view())],
        )
        .get_schema(request=None, public=True)
        .as_odict()
    )
    definitions = schema["definitions"]

    def resolved(node):
        ref = node.get("$ref")
        return definitions[ref.rsplit("/", 1)[-1]] if ref else node

    (operation,) = [route["post"] for route in schema["paths"].values()]
    responses = operation["responses"]
    started = resolved(resolved(responses["201"]["schema"])["properties"]["result"])
    assert set(started["properties"]) == set(WhyRescoreStateSerializer().fields)
    for key in ("old", "new", "rows", "windows", "scores", "split"):
        assert resolved(started["properties"][key])["properties"], key
    # Every fresh re-score answers ``split: null``.
    assert resolved(started["properties"]["split"])["x-nullable"] is True
    assert resolved(started["properties"]["days"]["items"])["properties"]
    confirm = resolved(responses["409"]["schema"])["properties"]["result"]
    assert confirm["x-string-or-object"] is True
    assert set(confirm["properties"]) == {"message", "quote", "old", "new"}
    quote = confirm["properties"]["quote"]["properties"]
    assert set(quote) == set(WhyRescoreQuoteSerializer().fields)
    assert set(quote["rows"]["properties"]) == {"before", "after"}


@pytest.mark.django_db
def test_the_api_refuses_an_explanation_that_is_not_an_eval_change(
    tone, billed, started, why_editor
):
    asked = why_editor.post(
        "/tracer/why/rescore/",
        {"explanation_id": str(tone.explanation.id)},
        format="json",
    )
    assert asked.status_code == 409, asked.content
    assert asked.json()["code"] == rescore.NOT_AN_EVAL
    assert WhyRescore.no_workspace_objects.count() == 0


# ─── One re-score per explanation ────────────────────────────────────────────
def start_again(tone, user):
    return rescore.start(
        tone.explanation,
        tone.v3,
        tone.v4,
        confirmed_rows=2,
        user=user,
        run=reads(["b1"], ["a1"]),
    )


