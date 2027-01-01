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
from django.utils import timezone
from rest_framework.views import APIView

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from conftest import WorkspaceAwareAPIClient
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RowType, RunType
from tracer.models.instant_eval import InstantEvalRow, InstantEvalRun
from tracer.models.observation_span import EvalLogger
from tracer.models.project import Project
from tracer.models.why import (
    COMPLETED,
    FAILED,
    RESCORE_CONFIG_KEY,
    RUNNING,
    WhyExplanation,
    WhyRescore,
)
from tracer.services.clickhouse.v2.query_builders import why_events as sql
from tracer.services.instant_eval_rows import RUN_MARKER
from tracer.services.why import events, explanations, rescore, rescore_results
from tracer.services.why.collectors import eval as eval_lane
from tracer.views import instant_eval_scale

ONSET = datetime(2026, 11, 25, tzinfo=UTC)
DAY = timedelta(days=1)
# Three days before the onset and one after: the before side is as long as
# the after side.
START, END = ONSET - 3 * DAY, ONSET + DAY
CREDITS_PER_ANSWER = 0.06


def row_ids(n, prefix="b"):
    return [f"{prefix}{i:04d}" for i in range(n)]


def reads(before=(), after=(), seen=None, targets=("trace",)):
    """A ClickHouse stand-in: the read of the before side answers ``before``
    and the read of the after side ``after``; every statement is recorded."""
    seen = [] if seen is None else seen

    def run(query, params):
        seen.append((query, params))
        if "SELECT DISTINCT target_type" in query:
            return [{"target_type": target} for target in targets]
        rows = before if params["start"] < ONSET.replace(tzinfo=None) else after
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
@pytest.mark.django_db
def test_the_estimate_spends_nothing_and_returns_credits_and_minutes(
    tone, billed, started
):
    before = written()
    seen = []
    found = rescore.estimate(
        tone.explanation,
        tone.v3,
        tone.v4.id,
        run=reads(row_ids(30), row_ids(20, "a"), seen),
    )
    rows = 50
    assert found == {
        "unit": "traces",
        "rows": {"before": 30, "after": 20},
        "answers": rows * 2,
        "credits_per_answer": CREDITS_PER_ANSWER,
        "credits": round(rows * 2 * CREDITS_PER_ANSWER, 2),
        "minutes": max(1, math.ceil(instant_eval_scale._seconds(rows, 2) / 60)),
        "allowed": True,
        "needs_confirm": False,
    }
    # Nothing written or started; billing was only asked.
    assert written() == before
    assert started == []
    assert billed.calls == [("jev_evaluator", 6.0)]
    assert len(seen) == 3


@pytest.mark.django_db
def test_rescore_quote_passes_its_organization_to_jev_pricing(
    tone, billed, started, monkeypatch
):
    seen = []

    def quote(organization):
        seen.append(organization)
        return 0.1

    monkeypatch.setattr(rescore.instant_run, "credits_per_answer_for_org", quote)
    found = rescore.estimate(
        tone.explanation,
        tone.v3,
        tone.v4.id,
        run=reads(["b1"], ["a1"]),
    )

    assert seen and seen[0].id == tone.explanation.organization_id
    assert found["answers"] == 4
    assert found["credits_per_answer"] == pytest.approx(0.1)
    assert found["credits"] == pytest.approx(0.4)


@pytest.mark.django_db
def test_the_estimate_says_when_the_credits_dont_cover_it(tone, billed, started):
    billed.refuse = True
    before = written()
    found = rescore.estimate(
        tone.explanation, tone.v3, tone.v4, run=reads(["b1"], ["a1"])
    )
    assert found["allowed"] is False
    assert written() == before


# ─── Start ───────────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_start_creates_one_run_with_two_pinned_configs(tone, billed, started, user):
    before, after = row_ids(30), row_ids(20, "a")
    made = rescore.start(
        tone.explanation,
        tone.v3,
        tone.v4,
        confirmed_rows=50,
        user=user,
        run=reads(before, after),
    )
    made.refresh_from_db()
    assert made.status == RUNNING
    assert made.explanation_id == tone.explanation.id
    assert made.custom_eval_config_id == tone.config.id
    assert (made.old_version_id, made.new_version_id) == (tone.v3.id, tone.v4.id)
    assert made.created_by_id == user.id
    assert made.organization_id == tone.explanation.organization_id
    assert made.unit == "traces"
    assert made.windows["before"]["row_ids"] == before
    assert made.windows["after"]["row_ids"] == after
    assert made.windows["before"]["start"] == (ONSET - DAY).isoformat()
    assert made.windows["after"]["end"] == END.isoformat()

    task = EvalTask.no_workspace_objects.get()
    assert made.eval_task_id == task.id
    assert task.run_type == RunType.HISTORICAL
    assert task.row_type == RowType.TRACES
    assert task.status == EvalTaskStatus.PENDING
    assert task.filters[RUN_MARKER] is True
    assert task.filters["instant_ids"] == before + after
    assert task.filters["instant_config_ids"] == [
        str(made.old_config_id),
        str(made.new_config_id),
    ]
    copies = {str(c.id): c for c in task.evals.all()}
    assert set(copies) == {str(made.old_config_id), str(made.new_config_id)}
    old_copy = copies[str(made.old_config_id)]
    new_copy = copies[str(made.new_config_id)]
    assert old_copy.live_pinned_version().id == tone.v3.id
    assert new_copy.live_pinned_version().id == tone.v4.id
    for copy, side in ((old_copy, "old"), (new_copy, "new")):
        assert copy.eval_template_id == tone.config.eval_template_id
        assert copy.mapping == tone.config.mapping
        assert copy.config["output"] == "Pass/Fail"
        assert copy.config[RESCORE_CONFIG_KEY]["side"] == side
        assert copy.config[RESCORE_CONFIG_KEY]["rescore_id"] == str(made.id)
    # The original eval is left as it was.
    tone.config.refresh_from_db()
    assert tone.config.pinned_version_id is None
    assert RESCORE_CONFIG_KEY not in tone.config.config

    run = InstantEvalRun.objects.get()
    assert run.eval_task_id == task.id
    assert run.unit == run.row_type == "traces"
    assert run.rows_requested == run.population == 50
    assert run.questions == 2
    assert run.credits_estimate == 6.0
    assert run.answers_synced is True
    assert started == [(str(task.id), {"replace_existing": False})]


@pytest.mark.django_db
def test_start_bills_through_the_instant_eval_credit_check(tone, billed, started):
    made = rescore.start(
        tone.explanation,
        tone.v3,
        tone.v4,
        run=reads(row_ids(10), ["a1"]),
        confirmed_rows=11,
    )
    # 11 rows, two answers each, at Instant eval's credits per answer.
    assert billed.calls == [("jev_evaluator", 1.32)]
    assert made.credits_estimate == 1.32
    assert InstantEvalRun.objects.get().credits_estimate == 1.32


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_the_quote_matches_the_worker_events_for_both_pins(
    tone, started, monkeypatch, stub_cost_log
):
    from decimal import Decimal

    from ee.usage.schemas.billing_config import BillingConfigSchema
    from ee.usage.services.config import BillingConfig
    from evaluations.engine.runner import EvalResult
    from tfc.constants.api_calls import APICallTypeChoices
    from tracer.models.observation_span import ObservationSpan
    from tracer.models.trace import Trace
    from tracer.utils.eval import _execute_evaluation_for_trace

    billing = BillingConfig(
        BillingConfigSchema(
            plans={},
            dimensions={},
            pricing_tiers={},
            entitlements={},
            api_call_types={},
            ee_bands={},
            ai_credit_models={},
            ai_cost_markup=Decimal("1.1"),
            eval_per_run_fee=Decimal("0.00051"),
        )
    )
    monkeypatch.setattr(BillingConfig, "get", lambda: billing)
    emitted = []
    checked = []

    def check(org, event, amount):
        checked.append((event, amount))
        return SimpleNamespace(allowed=True)

    monkeypatch.setattr("ee.usage.deployment.DeploymentMode.is_cloud", lambda: True)
    monkeypatch.setattr("tracer.ee_boundary.check_usage", check)
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)
    monkeypatch.setattr(
        "tfc.capabilities.service.check_or_raise", lambda *a, **kw: None
    )
    # No feedback is stored, so the lookup finds no examples; it would also
    # close the test's database connection when it finishes.
    monkeypatch.setattr(
        "evaluations.engine.params._get_few_shot_examples", lambda **kw: []
    )

    def answer(client, model, state, questions, **kwargs):
        client.attempt = 1
        client.attempts = [{"attempt": 1, "outcome": "success", "usage": {}}]
        return {
            "model": "jev-1.13.0",
            "answers": {"q1": {"type": "noul", "noul": 0.9}},
            "usage": {"input_tokens": 10, "output_tokens": 1},
        }

    monkeypatch.setattr("ee.jev.client.JevSystemOneClient.evaluate", answer)
    tone.template.config = {
        "eval_type_id": "CustomPromptEvaluator",
        "model": "turing_large",
        "rule_prompt": "Judge {{input}}",
        "output": "Pass/Fail",
        "required_keys": ["input"],
    }
    tone.template.save(update_fields=["config"])
    project = tone.config.project
    traces = [
        Trace.objects.create(project=project, name=side) for side in rescore.SIDES
    ]

    def trace_facets(project_id, unit, ids):
        assert unit == "traces"
        keys = Trace.objects.filter(project_id=project_id, pk__in=ids).values_list(
            "pk", flat=True
        )
        return {str(pk): {"source_created_at": ONSET} for pk in keys}

    monkeypatch.setattr(rescore.instant_eval_rows, "read_facets", trace_facets)
    missing = "a6963479-4bd6-4041-a632-3aaad261c8ed"
    run = reads([missing, str(traces[0].pk)], [str(traces[1].pk)])
    args = tone.explanation, tone.v3, tone.v4
    quote = rescore.estimate(*args, run=run)
    made = rescore.start(*args, run=run, confirmed_rows=sum(quote["rows"].values()))
    for trace in Trace.objects.filter(
        project=project, pk__in=made.eval_task.filters["instant_ids"]
    ):
        anchor = ObservationSpan.objects.create(
            id=f"span_{trace.pk}",
            project=project,
            trace=trace,
            name="Root",
            observation_type="llm",
        )
        for copy in (made.old_config, made.new_config):
            _execute_evaluation_for_trace(
                trace=trace,
                anchor_span=anchor,
                custom_eval_config=copy,
                eval_task_id=made.eval_task_id,
                run_params={"input": "Hello"},
            )
    # The usage emitter also reports each result's size (eval_result_bytes);
    # the charge is the jev_evaluator events.
    billed = [event for event in emitted if event.event_type == "jev_evaluator"]
    assert len(billed) == 4
    assert [event.properties["requested_model"] for event in billed] == [
        tone.v3.model,
        tone.v4.model,
    ] * len(traces)
    assert sum(event.amount for event in billed) == pytest.approx(quote["credits"])
    assert checked == [("jev_evaluator", quote["credits"])] * 2
    assert quote["credits"] == made.credits_estimate

    # An ordinary result includes provider cost, which isn't known at admission.
    ordinary = "turing_large"
    tone.config.config["run_config"] = {"model": ordinary}
    tone.config.save(update_fields=["config"])
    ordinary_pin = version(tone.template, 5, model=ordinary)
    tone.config.pinned_version = ordinary_pin

    def ordinary_answer(request):
        assert request.pinned_version.pk == ordinary_pin.pk
        return EvalResult(
            value=True,
            data=request.inputs,
            reason="Pass",
            failure=None,
            runtime=0.01,
            model_used=ordinary,
            metrics=None,
            metadata={},
            output_type="Pass/Fail",
            start_time=0.0,
            end_time=0.01,
            duration=0.01,
            cost={"total_cost": 0.1},
            token_usage={},
        )

    monkeypatch.setattr("evaluations.engine.run_eval", ordinary_answer)
    _execute_evaluation_for_trace(
        trace=traces[0],
        anchor_span=ObservationSpan.objects.get(trace=traces[0]),
        custom_eval_config=tone.config,
        eval_task_id=None,
        run_params={"input": "Hello"},
    )
    # The charge, not the result-size report the emitter also sends.
    event = [e for e in emitted if e.event_type != "eval_result_bytes"][-1]
    assert event.event_type == APICallTypeChoices.TURING_LARGE_EVALUATOR.value
    cost = 0.1 + billing.get_eval_per_run_fee()
    assert event.amount == billing.calculate_ai_credits(cost)
    before = written()
    for old in (tone.v3, ordinary_pin):
        if old == ordinary_pin:
            # Only the old pin now runs the metered evaluator.
            del tone.config.config["run_config"]
            tone.config.save(update_fields=["config"])
        for ask in (rescore.estimate, rescore.start):
            with pytest.raises(rescore.Refused) as refused:
                ask(tone.explanation, old, tone.v4, run=run)
            assert refused.value.code == rescore.UNPRICED
    assert checked == [("jev_evaluator", quote["credits"])] * 2
    assert written() == before and len(started) == 1


@pytest.mark.django_db
def test_a_credit_refusal_writes_and_starts_nothing(tone, billed, started):
    billed.refuse = True
    before = written()
    with pytest.raises(rescore.CreditsRefused) as refused:
        rescore.start(
            tone.explanation,
            tone.v3,
            tone.v4,
            run=reads(["b1"], ["a1"]),
            confirmed_rows=2,
        )
    assert refused.value.credits == 0.24
    assert refused.value.check.error_code == "FREE_TIER_LIMIT"
    assert written() == before
    assert started == []


@pytest.mark.django_db
def test_billing_that_cannot_answer_refuses_and_writes_nothing(
    tone, billed, started, monkeypatch
):
    def down(org_id):
        raise rescore.instant_run.CreditCheckUnavailable()

    monkeypatch.setattr(rescore.instant_run, "credits_per_answer", down)
    before = written()
    for ask in (rescore.estimate, rescore.start):
        with pytest.raises(rescore.instant_run.CreditCheckUnavailable):
            ask(tone.explanation, tone.v3, tone.v4, run=reads(["b1"], ["a1"]))
    assert written() == before
    assert started == []


@pytest.mark.django_db
@pytest.mark.parametrize("ordinary", ["v3", "v4"])
def test_start_checks_the_provider_required_by_either_pin(
    tone, billed, started, monkeypatch, ordinary
):
    from agentic_eval.core_evals.run_prompt.litellm_models import (
        MissingProviderKeyError,
    )

    selected = getattr(tone, ordinary)
    selected.model = "turing_large"
    selected.save(update_fields=["model"])
    tone.config.model = "turing_small"
    tone.config.save(update_fields=["model"])
    asked = []

    def missing(org_id, workspace_id):
        asked.append((org_id, workspace_id))
        raise MissingProviderKeyError("typesafe")

    monkeypatch.setattr("evaluations.engine.instance._get_typesafe_api_key", missing)
    before = written()
    args = tone.explanation, tone.v3, tone.v4
    with pytest.raises(rescore.Refused) as refused:
        rescore.estimate(*args, run=reads(["b1"], ["a1"]))
    assert refused.value.code == rescore.UNPRICED
    # The versions are the change's own: the refusal says why, not what to
    # choose.
    assert "no fixed price per answer" in rescore.MESSAGES[rescore.UNPRICED]
    with pytest.raises(rescore.Refused) as refused:
        rescore.start(*args, run=reads(["b1"], ["a1"]), confirmed_rows=2)
    assert refused.value.code == rescore.JEV_KEY_MISSING
    assert asked == [
        (str(tone.explanation.organization_id), str(tone.explanation.workspace_id))
    ]
    assert billed.calls == []
    assert written() == before
    assert started == []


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


@pytest.mark.django_db
def test_a_version_the_pin_would_not_run_writes_and_starts_nothing(
    tone, billed, started, monkeypatch
):
    monkeypatch.setattr(CustomEvalConfig, "live_pinned_version", lambda self: None)
    before = written()
    with pytest.raises(rescore.Refused) as refused:
        rescore.start(
            tone.explanation,
            tone.v3,
            tone.v4,
            run=reads(["b1"], ["a1"]),
            confirmed_rows=2,
        )
    assert refused.value.code == rescore.PIN_UNAVAILABLE
    assert written() == before
    assert started == []


@pytest.mark.django_db
def test_a_long_eval_name_keeps_both_copies_apart(tone, billed, started):
    CustomEvalConfig.objects.filter(id=tone.config.id).update(name="x" * 255)
    made = rescore.start(
        tone.explanation, tone.v3, tone.v4, run=reads(["b1"], ["a1"]), confirmed_rows=2
    )
    made.refresh_from_db()
    names = [made.old_config.name, made.new_config.name]
    assert all(len(name) <= 255 for name in names)
    assert names[0].endswith(f" · old v3 · re-score {str(made.id)[:8]}")
    assert names[1].endswith(f" · new v4 · re-score {str(made.id)[:8]}")


@pytest.mark.django_db
def test_start_waits_while_the_organization_runs_its_most(
    tone, billed, started, settings
):
    settings.INSTANT_EVAL_MAX_ACTIVE_PER_ORG = 0
    before = written()
    with pytest.raises(rescore.Busy):
        rescore.start(
            tone.explanation,
            tone.v3,
            tone.v4,
            run=reads(["b1"], ["a1"]),
            confirmed_rows=2,
        )
    assert written() == before
    assert started == []


@pytest.mark.django_db
def test_a_workflow_that_cannot_start_fails_the_rescore(tone, billed, monkeypatch):
    def refuse(task, **kw):
        raise RuntimeError("temporal down")

    monkeypatch.setattr(
        "tfc.temporal.eval_tasks.client.start_eval_task_workflow_sync", refuse
    )
    monkeypatch.setattr(rescore.transaction, "on_commit", lambda fn, *a, **k: fn())
    made = rescore.start(
        tone.explanation, tone.v3, tone.v4, run=reads(["b1"], ["a1"]), confirmed_rows=2
    )
    made.refresh_from_db()
    assert made.status == FAILED
    assert made.error == rescore.START_ERROR
    assert EvalTask.no_workspace_objects.get().status == EvalTaskStatus.FAILED


@pytest.mark.django_db
def test_the_project_lists_and_edits_only_the_source_config(
    tone, billed, started, auth_client
):
    made = rescore.start(
        tone.explanation, tone.v3, tone.v4, run=reads(["b1"], ["a1"]), confirmed_rows=2
    )
    base = "/tracer/custom-eval-config/"
    for fresh in ("true", "false"):
        response = auth_client.get(
            f"{base}list_custom_eval_configs/",
            {"project_id": str(tone.config.project_id), "fresh": fresh},
        )
        assert response.status_code == 200
        assert [row["id"] for row in response.json()["result"]] == [str(tone.config.pk)]
    source = f"{base}{tone.config.pk}/"
    patch = auth_client.patch(source, {"name": "Updated tone"}, format="json")
    assert patch.status_code == 200
    patch = auth_client.patch(
        source, {"config": {RESCORE_CONFIG_KEY: {"side": "old"}}}, format="json"
    )
    assert patch.status_code == 400
    for copy_id in (made.old_config_id, made.new_config_id):
        detail = f"{base}{copy_id}/"
        assert auth_client.get(detail).status_code == 404
        patch = auth_client.patch(detail, {"name": "Other"}, format="json")
        assert patch.status_code == 400
        assert auth_client.delete(detail).status_code == 404
    assert set(made.eval_task.evals.values_list("pk", flat=True)) == {
        made.old_config_id,
        made.new_config_id,
    }
    assert list(eval_lane._configs(tone.config.project)) == [str(tone.config.id)]


@pytest.mark.django_db
def test_task_details_and_reruns_are_for_ordinary_tasks(
    tone, billed, started, auth_client, monkeypatch
):
    made = rescore.start(
        tone.explanation, tone.v3, tone.v4, run=reads(["b"], ["a"]), confirmed_rows=2
    )
    ordinary = EvalTask.objects.create(project=tone.config.project, name="Tone")
    ordinary.evals.set([tone.config])
    base = "/tracer/eval-task/"
    details = f"{base}get_eval_details/"
    assert auth_client.get(details, {"eval_id": str(ordinary.pk)}).status_code == 200
    task = made.eval_task
    assert auth_client.get(details, {"eval_id": str(task.pk)}).status_code == 404
    assert auth_client.get(f"{base}{task.pk}/").status_code == 404

    reruns = []
    monkeypatch.setattr(
        "tracer.views.eval_task.start_eval_task_workflow_sync",
        lambda *args, **kwargs: reruns.append(args),
    )
    response = auth_client.patch(
        f"{base}update_eval_task/",
        {"eval_task_id": str(task.pk), "name": "Updated", "edit_type": "fresh_run"},
        format="json",
    )
    assert response.status_code == 400
    assert "Eval task not found" in response.content.decode()
    last_run = task.last_run
    task.refresh_from_db()
    assert task.last_run == last_run and task.name != "Updated"
    assert set(task.evals.values_list("pk", flat=True)) == {
        made.old_config_id,
        made.new_config_id,
    }
    assert not reruns and len(started) == 1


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


@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.django_db
def test_without_a_workspace_the_list_shows_the_source_config_only(
    tone, billed, started, organization, monkeypatch, admin
):
    """A request with no workspace lists its organization's configs, as the
    custom eval config views scope it, whatever the caller's role, and still
    never a re-score's own copies."""
    made = rescore.start(
        tone.explanation, tone.v3, tone.v4, run=reads(["b1"], ["a1"]), confirmed_rows=2
    )
    copies = CustomEvalConfig.objects.filter(
        id__in=[made.old_config_id, made.new_config_id],
        project=tone.config.project,
        config__has_key=RESCORE_CONFIG_KEY,
    )
    assert copies.count() == 2
    client = _member_without_workspace(monkeypatch, organization, admin=admin)
    for fresh in ("true", "false"):
        response = client.get(
            "/tracer/custom-eval-config/list_custom_eval_configs/",
            {"project_id": str(tone.config.project_id), "fresh": fresh},
        )
        assert response.status_code == 200, response.content
        listed = [row["id"] for row in response.json()["result"]]
        assert listed == [str(tone.config.pk)]


@pytest.mark.django_db
def test_without_a_workspace_an_admin_acts_on_ordinary_tasks_only(
    tone, billed, started, organization, monkeypatch
):
    """With no workspace an Admin reaches the organization's tasks, and still
    never a re-score's own task; a Member reaches none."""
    made = rescore.start(
        tone.explanation, tone.v3, tone.v4, run=reads(["b"], ["a"]), confirmed_rows=2
    )
    ordinary = EvalTask.objects.create(
        project=tone.config.project, name="Tone", status=EvalTaskStatus.PAUSED
    )
    ordinary.evals.set([tone.config])
    resumed = []
    monkeypatch.setattr(
        "tracer.views.eval_task.start_eval_task_workflow_sync",
        lambda task, **kwargs: resumed.append(str(task.id)),
    )
    base = "/tracer/eval-task/"
    details = f"{base}get_eval_details/"
    member = _member_without_workspace(monkeypatch, organization)
    assert member.get(details, {"eval_id": str(ordinary.pk)}).status_code == 404
    client = _member_without_workspace(monkeypatch, organization, admin=True)
    assert client.get(details, {"eval_id": str(ordinary.pk)}).status_code == 200
    task = made.eval_task
    assert client.get(details, {"eval_id": str(task.pk)}).status_code == 404

    response = client.post(f"{base}unpause_eval_task/?eval_task_id={ordinary.pk}")
    assert response.status_code == 200, response.content
    ordinary.refresh_from_db()
    assert ordinary.status == EvalTaskStatus.PENDING
    response = client.post(f"{base}unpause_eval_task/?eval_task_id={task.pk}")
    assert response.status_code == 400
    assert "Eval task not found" in response.content.decode()
    assert resumed == [str(ordinary.pk)]


@pytest.mark.django_db
def test_a_request_without_an_organization_never_reaches_a_rescore(
    tone, billed, started, organization, monkeypatch
):
    """With no organization put on the request, whatever the scopes then
    resolve, a re-score's own task and copies stay out of reach."""
    made = rescore.start(
        tone.explanation, tone.v3, tone.v4, run=reads(["b"], ["a"]), confirmed_rows=2
    )
    ordinary = EvalTask.objects.create(project=tone.config.project, name="Tone")
    ordinary.evals.set([tone.config])
    client = _member_without_workspace(monkeypatch, organization, on_request=False)
    details = "/tracer/eval-task/get_eval_details/"
    task = made.eval_task
    assert client.get(details, {"eval_id": str(task.pk)}).status_code == 404

    copies = CustomEvalConfig.objects.filter(
        id__in=[made.old_config_id, made.new_config_id],
        project=tone.config.project,
        config__has_key=RESCORE_CONFIG_KEY,
    )
    assert copies.count() == 2
    for fresh in ("true", "false"):
        response = client.get(
            "/tracer/custom-eval-config/list_custom_eval_configs/",
            {"project_id": str(tone.config.project_id), "fresh": fresh},
        )
        assert response.status_code == 200, response.content
        listed = {row["id"] for row in response.json()["result"]}
        assert listed <= {str(tone.config.pk)}
        assert not listed & {str(made.old_config_id), str(made.new_config_id)}


# ─── The sample ──────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_the_sample_is_capped_at_200_rows_per_window(tone):
    seen = []
    found = rescore.plan(tone.explanation, tone.v3, tone.v4, run=reads())
    # A row read before the onset is not read again after it.
    taken = rescore.sample(
        found, reads(row_ids(250), ["b0000", *row_ids(250, "a")], seen)
    )
    assert len(taken["before"]) == len(taken["after"]) == 200
    assert taken["before"] == row_ids(200)
    assert "b0000" not in taken["after"]
    # The after side reads past the rows the before side took.
    assert [params["limit"] for _, params in seen] == [201, 401]
    assert [(params["start"], params["end"]) for _, params in seen] == [
        ((ONSET - DAY).replace(tzinfo=None), ONSET.replace(tzinfo=None)),
        (ONSET.replace(tzinfo=None), END.replace(tzinfo=None)),
    ]
    assert {params["config_id"] for _, params in seen} == {str(tone.config.id)}


@pytest.mark.django_db
def test_the_combined_sample_must_fit_the_deployment_limit(
    tone, billed, started, settings
):
    settings.INSTANT_EVAL_MAX_ROWS = 3
    args = tone.explanation, tone.v3, tone.v4
    before = written()
    large = reads(["b1", "b2"], ["a1", "a2"])
    for ask, kwargs in ((rescore.estimate, {}), (rescore.start, {"confirmed_rows": 4})):
        with pytest.raises(rescore.Refused) as refused:
            ask(*args, run=large, **kwargs)
        assert refused.value.code == rescore.TOO_LARGE
    assert written() == before
    assert not started
    run = reads(["b1"], ["a1", "a2"])
    quote = rescore.estimate(*args, run=run)
    made = rescore.start(*args, run=run, confirmed_rows=sum(quote["rows"].values()))
    assert made.eval_task.spans_limit == 3


@pytest.mark.django_db
@pytest.mark.parametrize("threshold", [1, 100])
def test_a_larger_sample_requires_the_revised_count(
    tone, billed, started, settings, threshold
):
    settings.INSTANT_EVAL_CONFIRM_ROWS = threshold
    args = tone.explanation, tone.v3, tone.v4
    before = written()
    original = rescore.estimate(*args, run=reads(["b1"], ["a1"]))
    run = reads(["b1", "b2"], ["a1"])
    confirmed = sum(original["rows"].values())
    for ceiling in (None, confirmed):
        with pytest.raises(rescore.ConfirmRequired) as held:
            rescore.start(*args, run=run, confirmed_rows=ceiling, confirm=True)
        assert held.value.quote == rescore.estimate(*args, run=run)
        assert held.value.quote["needs_confirm"] == (threshold < 3)
    if threshold < 3:
        with pytest.raises(rescore.ConfirmRequired):
            rescore.start(*args, run=run, confirmed_rows=3)
    billed.refuse = True
    revised = rescore.estimate(*args, run=run)
    assert revised["allowed"] is False
    with pytest.raises(rescore.ConfirmRequired) as held:
        rescore.start(*args, run=run, confirmed_rows=confirmed, confirm=True)
    assert held.value.quote == revised
    with pytest.raises(rescore.CreditsRefused) as denied:
        rescore.start(*args, run=run, confirmed_rows=3, confirm=True)
    assert denied.value.credits == revised["credits"]
    assert written() == before
    assert not started
    billed.refuse = False
    made = rescore.start(*args, run=run, confirmed_rows=3, confirm=True)
    assert made.eval_task.spans_limit == 3


@pytest.mark.django_db
def test_only_retained_source_rows_are_quoted_and_saved(
    tone, billed, started, monkeypatch
):
    args = tone.explanation, tone.v3, tone.v4
    stamps = {"old": ONSET - DAY, "unknown": None, "b": ONSET, "a": ONSET + DAY}

    def facets(project, unit, ids):
        assert project == str(tone.explanation.project_id) and unit == "traces"
        return {key: {"source_created_at": stamps[key]} for key in ids if key in stamps}

    monkeypatch.setattr(rescore.instant_eval_rows, "read_facets", facets)
    before = written()
    for ask in (rescore.estimate, rescore.start):
        with pytest.raises(rescore.Refused) as refused:
            ask(*args, run=reads(["old", "unknown", "absent"], ["a"]))
        assert refused.value.code == rescore.EMPTY_SAMPLE
    assert written() == before and not started
    monkeypatch.setattr(rescore, "SAMPLE_PER_WINDOW", 2)
    monkeypatch.setattr(rescore, "MAX_SAMPLE_PAGES", 2)
    bounded = []
    with pytest.raises(rescore.Refused) as refused:
        rescore.estimate(*args, run=reads(row_ids(4) + ["b"], ["a"], bounded))
    assert refused.value.code == rescore.SAMPLE_LIMIT
    assert [p["limit"] for _, p in bounded if "limit" in p] == [3, 3]
    pages = []
    run = reads(["old", "unknown", "b"], ["b", "old", "absent", "a"], pages)
    quote = rescore.estimate(*args, run=run)
    continuations = [(query, p) for query, p in pages if "after_row" in p]
    assert [p["after_row"] for _, p in continuations] == ["unknown", "absent"]
    for query, _ in continuations:
        assert (
            "(cityHash64(row_id), row_id) > (cityHash64(%(after_row)s), %(after_row)s)"
            in query
        )
    assert quote["rows"] == {"before": 1, "after": 1}
    made = rescore.start(*args, run=run, confirmed_rows=2)
    assert made.eval_task.filters["instant_ids"] == ["b", "a"]
    assert made.windows["before"]["row_ids"] == ["b"]
    assert made.credits_estimate == quote["credits"]


@pytest.mark.django_db
def test_the_before_window_stays_inside_the_explanations_window(observe_project, tone):
    short = explanation_of(observe_project, eval_metric(tone.config))
    short.request["window"]["start"] = (ONSET - timedelta(hours=6)).isoformat()
    found = rescore.plan(short, tone.v3, tone.v4, run=reads())
    assert found.windows["before"] == (ONSET - timedelta(hours=6), ONSET)
    assert found.windows["after"] == (ONSET, END)


@pytest.mark.django_db
@pytest.mark.parametrize("empty", ["before", "after"])
def test_an_empty_side_refuses_and_writes_nothing(tone, billed, started, empty):
    rows = {"before": ["b1"], "after": ["a1"]}
    rows[empty] = []
    run = reads(rows["before"], rows["after"])
    before = written()
    with pytest.raises(rescore.Refused) as refused:
        rescore.start(tone.explanation, tone.v3, tone.v4, run=run)
    assert refused.value.code == rescore.EMPTY_SAMPLE
    assert str(refused.value) == f"No eligible traces remain {empty} the change."
    assert written() == before


@pytest.mark.django_db
def test_with_no_cluster_to_read_nothing_is_written(tone, billed, monkeypatch):
    def absent(query, params):
        raise events.NotConnected

    monkeypatch.setattr(events, "connected_rows", absent)
    before = written()
    with pytest.raises(events.NotConnected):
        rescore.start(tone.explanation, tone.v3, tone.v4)
    assert written() == before


@pytest.mark.django_db
def test_the_sample_reads_the_unit_the_eval_scores(tone, observe_project):
    later = EvalTask.objects.create(
        project=observe_project,
        name="Session scores",
        filters={},
        row_type=RowType.SESSIONS,
        run_type=RunType.CONTINUOUS,
    )
    later.evals.set([tone.config])
    args = tone.explanation, tone.v3, tone.v4
    seen = []
    run = reads(["s1"], ["s2"], seen, targets=("span",))
    found = rescore.plan(*args, run=run)
    assert found.unit == "spans"
    rescore.sample(found, run)
    query, window = seen[0]
    assert "WHERE row_live AND row_scored" in query
    assert window["start"] == START.replace(tzinfo=None)
    assert window["end"] == END.replace(tzinfo=None)
    for query, params in seen[1:]:
        assert "observation_span_id AS row_key" in query
        assert "target_type = %(target)s" in query and params["target"] == "span"
    with pytest.raises(rescore.Refused) as refused:
        rescore.plan(*args, run=reads(targets=("span", "trace")))
    assert refused.value.code == rescore.UNIT_NOT_SUPPORTED


@pytest.mark.parametrize(
    "table, live, version_column",
    [
        ("tracer_eval_logger_v2", "(is_deleted = 0) AS row_live", "_version"),
        (
            "tracer_eval_logger",
            "_peerdb_is_deleted = 0 AND (deleted = 0 OR deleted IS NULL)",
            "_peerdb_version",
        ),
    ],
)
def test_the_sample_read_is_bounded_by_config_window_and_count(
    table, live, version_column
):
    start = datetime(2026, 11, 1, tzinfo=UTC)
    end = start + timedelta(days=7)
    query, params = sql.rescore_sample_query(
        "c1", "traces", start, end, 200, "PASS_FAIL", table
    )
    for bound in (
        f"FROM {table}",
        "PREWHERE custom_eval_config_id = toUUID(%(config_id)s)",
        "created_at >= %(start)s AND created_at < %(end)s",
        "trace_id AS row_key",
        live,
        f"ORDER BY {version_column} DESC",
        "LIMIT 1 BY id",
        "(error = 0",
        "(output_bool IS NOT NULL AND row_completed) AS row_scored",
        "WHERE row_live AND row_scored AND target_type = %(target)s",
        "AND row_key IS NOT NULL",
        "toString(row_key) NOT IN ('', '00000000-0000-0000-0000-000000000000')",
        "ORDER BY cityHash64(row_id), row_id",
        "LIMIT %(limit)s",
        "max_bytes_to_read = %(read_bytes)s",
        "read_overflow_mode = 'throw'",
        "max_result_rows = %(result_rows)s",
        "result_overflow_mode = 'throw'",
    ):
        assert bound in query
    # The live test reads the newest version of each row, after the collapse.
    assert query.index("LIMIT 1 BY id") < query.index("WHERE row_live")
    assert "FINAL" not in query
    assert params["config_id"] == "c1"
    assert params["limit"] == 200
    assert params["start"] == datetime(2026, 11, 1)
    assert params["end"] == datetime(2026, 11, 8)
    assert "project_id" not in params


def test_the_sample_read_names_each_units_column_and_no_other():
    start = datetime(2026, 11, 1, tzinfo=UTC)
    for unit, column in (
        ("traces", "trace_id"),
        ("spans", "observation_span_id"),
        ("sessions", "trace_session_id"),
    ):
        query, params = sql.rescore_sample_query(
            "c1", unit, start, start + DAY, 200, "SCORE"
        )
        assert f"{column} AS row_key" in query
        assert (
            "output_float IS NOT NULL AND isFinite(output_float) AND row_completed"
            in query
        )
        assert params["target"] == unit.removesuffix("s")
    with pytest.raises(KeyError):
        sql.rescore_sample_query("c1", "users", start, start + DAY, 200, "SCORE")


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


@pytest.mark.django_db
def test_answers_land_as_scores_per_side_and_day_and_a_split(tone, rescored):
    found = rescore_results.read(rescored, "PASS_FAIL")
    assert found["status"] == RUNNING
    assert found["old"] == {"label": "Tone v3", "version": 3}
    assert found["new"] == {"label": "Tone v4", "version": 4}
    assert found["rows"] == {"before": 4, "after": 4}
    # A row counts once both versions answered it.
    assert found["answered"] == 7
    before, after = found["scores"]["before"], found["scores"]["after"]
    assert (before["old"], before["new"], before["n"]) == (75.0, 50.0, 4)
    assert after["n"] == 3
    assert after["old"] == pytest.approx(200 / 3)
    assert after["new"] == pytest.approx(100 / 3)
    # The eval's own part on the same rows, and the rows' part under the old
    # version, add up to the reported change.
    split = found["split"]
    assert split["eval"] == pytest.approx(-100 / 3)
    assert split["rows"] == pytest.approx(200 / 3 - 75)
    assert split["reported"] == pytest.approx(split["eval"] + split["rows"])
    # One ruler point per UTC day of the rows, both versions on each.
    assert [day["t"] for day in found["days"]] == [
        (ONSET - DAY).isoformat(),
        ONSET.isoformat(),
    ]
    assert [day["n"] for day in found["days"]] == [4, 3]
    assert found["days"][0]["new"] == 50.0


@pytest.mark.django_db
def test_errors_and_results_still_running_carry_no_score(rescored):
    last = rescored.after_ids[-1]
    # The new version's result for the last session: first an error, then
    # one still running; neither scores it.
    entry = scored_by(rescored, rescored.new_config_id, last, None, error=True)
    assert rescore_results.read(rescored, "PASS_FAIL")["answered"] == 7
    EvalLogger.objects.filter(id=entry.id).update(
        error=False, output_bool=True, status="running"
    )
    assert rescore_results.read(rescored, "PASS_FAIL")["answered"] == 7
    EvalLogger.objects.filter(id=entry.id).update(status="completed")
    assert rescore_results.read(rescored, "PASS_FAIL")["answered"] == 8


@pytest.mark.django_db
def test_a_rescore_is_done_when_its_run_is_or_every_row_is_answered(rescored):
    last = rescored.after_ids[-1]
    scored = scored_by(rescored, rescored.new_config_id, last, False)
    assert rescore_results.read(rescored, "PASS_FAIL")["status"] == COMPLETED
    EvalLogger.objects.filter(id=scored.id).delete()
    EvalTask.no_workspace_objects.filter(id=rescored.eval_task_id).update(
        status=EvalTaskStatus.COMPLETED
    )
    rescored.refresh_from_db()
    assert rescore_results.read(rescored, "PASS_FAIL")["status"] == COMPLETED
    WhyRescore.no_workspace_objects.filter(id=rescored.id).update(
        status=FAILED, error="The re-score couldn't start. Try again."
    )
    rescored.refresh_from_db()
    failed = rescore_results.read(rescored, "PASS_FAIL")
    assert failed["status"] == FAILED
    assert failed["error"] == "The re-score couldn't start. Try again."


@pytest.mark.django_db
def test_a_rescore_whose_run_stopped_or_ran_too_long_reads_failed(rescored):
    # Seven of eight sessions are scored by both versions, so it still runs.
    assert rescore_results.read(rescored, "PASS_FAIL")["status"] == RUNNING
    EvalTask.no_workspace_objects.filter(id=rescored.eval_task_id).update(
        status=EvalTaskStatus.PAUSED
    )
    rescored.refresh_from_db()
    paused = rescore_results.read(rescored, "PASS_FAIL")
    assert paused["status"] == FAILED
    assert paused["error"] == rescore_results.STOPPED_ERROR
    EvalTask.no_workspace_objects.filter(id=rescored.eval_task_id).update(
        status=EvalTaskStatus.RUNNING
    )
    late = timezone.now() - rescore_results.GIVE_UP_AFTER - timedelta(minutes=1)
    WhyRescore.no_workspace_objects.filter(id=rescored.id).update(created_at=late)
    rescored.refresh_from_db()
    assert rescore_results.read(rescored, "PASS_FAIL")["error"] == (
        rescore_results.LATE_ERROR
    )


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


@pytest.mark.django_db
def test_the_api_quotes_first_then_starts_once_the_rows_are_confirmed(
    tone, billed, started, why_editor, monkeypatch
):
    explanation = measured(tone)
    monkeypatch.setattr(events, "connected_rows", reads(row_ids(30), row_ids(20, "a")))
    asked = why_editor.post(
        "/tracer/why/rescore/", {"explanation_id": str(explanation.id)}, format="json"
    )
    # The first ask starts nothing: the estimate comes back to confirm.
    assert asked.status_code == 409, asked.content
    body = asked.json()
    assert body["code"] == "confirm_required"
    assert body["result"]["quote"]["rows"] == {"before": 30, "after": 20}
    assert body["result"]["quote"]["answers"] == 100
    assert (body["result"]["old"], body["result"]["new"]) == ("Tone v3", "Tone v4")
    assert WhyRescore.no_workspace_objects.count() == 0
    made = why_editor.post(
        "/tracer/why/rescore/",
        {"explanation_id": str(explanation.id), "confirmed_rows": 50},
        format="json",
    )
    assert made.status_code == 201, made.content
    result = made.json()["result"]
    assert result["status"] == RUNNING
    assert result["rows"] == {"before": 30, "after": 20}
    assert WhyRescore.no_workspace_objects.count() == 1
    # The explanation's detail reads it back.
    detail = why_editor.get(f"/tracer/why/explanations/{explanation.id}/")
    assert detail.status_code == 200, detail.content
    assert detail.json()["result"]["rescore"]["id"] == result["id"]


@pytest.mark.django_db
def test_both_answers_match_the_types_the_api_declares(
    tone, billed, started, why_editor, monkeypatch
):
    """The 409's estimate and the 201's re-score are what their declared
    serializers describe, field for field."""
    from tracer.views.why_rescore import (
        WhyRescoreConfirmResponseSerializer,
        WhyRescoreConfirmSerializer,
        WhyRescoreResponseSerializer,
    )

    explanation = measured(tone)
    monkeypatch.setattr(events, "connected_rows", reads(row_ids(30), row_ids(20, "a")))
    asked = why_editor.post(
        "/tracer/why/rescore/", {"explanation_id": str(explanation.id)}, format="json"
    )
    assert asked.status_code == 409, asked.content
    body = asked.json()
    declared = WhyRescoreConfirmResponseSerializer(data=body)
    assert declared.is_valid(), declared.errors
    estimate = WhyRescoreConfirmSerializer(data=body["result"])
    assert estimate.is_valid(), estimate.errors
    made = why_editor.post(
        "/tracer/why/rescore/",
        {"explanation_id": str(explanation.id), "confirmed_rows": 50},
        format="json",
    )
    assert made.status_code == 201, made.content
    started_body = made.json()
    declared = WhyRescoreResponseSerializer(data=started_body)
    assert declared.is_valid(), declared.errors
    assert set(declared.validated_data["result"]) == set(started_body["result"])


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


@pytest.mark.django_db
def test_the_api_requires_instant_eval_capability(
    tone, billed, started, why_editor, monkeypatch
):
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision
    from tfc.ee_gating import EEFeature

    explanation = measured(tone)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(
            allowed=feature_id != EEFeature.INSTANT_EVAL.value,
            feature_id=feature_id,
        ),
    )
    asked = why_editor.post(
        "/tracer/why/rescore/",
        {"explanation_id": str(explanation.id), "confirmed_rows": 50},
        format="json",
    )
    assert asked.status_code == 402, asked.content
    assert asked.json()["error"]["detail"]["feature"] == EEFeature.INSTANT_EVAL.value
    assert WhyRescore.no_workspace_objects.count() == 0
    assert started == []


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


@pytest.mark.django_db
def test_a_second_start_while_one_runs_is_refused_and_writes_nothing(
    tone, billed, started, user
):
    first = start_again(tone, user)
    before = written()
    with pytest.raises(rescore.Refused) as refused:
        start_again(tone, user)
    assert refused.value.code == rescore.ALREADY_RESCORED
    assert written() == before
    assert list(
        WhyRescore.no_workspace_objects.filter(explanation=tone.explanation)
    ) == [first]
    assert len(started) == 1


@pytest.mark.django_db
def test_a_completed_rescore_is_not_started_again(tone, rescored, user):
    # Its run finished with 7 of 8 rows answered by both versions.
    EvalTask.no_workspace_objects.filter(id=rescored.eval_task_id).update(
        status=EvalTaskStatus.COMPLETED
    )
    with pytest.raises(rescore.Refused) as refused:
        start_again(tone, user)
    assert refused.value.code == rescore.ALREADY_RESCORED


@pytest.mark.django_db
def test_a_rescore_whose_run_finished_with_no_row_answered_can_start_again(
    tone, billed, started, user
):
    first = start_again(tone, user)
    EvalTask.no_workspace_objects.filter(id=first.eval_task_id).update(
        status=EvalTaskStatus.COMPLETED
    )
    state = rescore_results.latest(tone.explanation)
    assert (state["status"], state["error"], state["answered"]) == (
        FAILED,
        rescore_results.UNANSWERED_ERROR,
        0,
    )
    assert rescore_results.allowed(state) is True
    start_again(tone, user)
    assert (
        WhyRescore.no_workspace_objects.filter(explanation=tone.explanation).count()
        == 2
    )


@pytest.mark.django_db
def test_a_failed_or_stopped_rescore_can_be_started_again(tone, billed, started, user):
    assert rescore_results.allowed(rescore_results.latest(tone.explanation)) is True
    first = start_again(tone, user)
    assert rescore_results.allowed(rescore_results.latest(tone.explanation)) is False
    WhyRescore.no_workspace_objects.filter(id=first.id).update(status=FAILED)
    assert rescore_results.allowed(rescore_results.latest(tone.explanation)) is True
    second = start_again(tone, user)
    # A run stopped with rows left unanswered failed too.
    EvalTask.no_workspace_objects.filter(id=second.eval_task_id).update(
        status=EvalTaskStatus.PAUSED
    )
    assert rescore_results.allowed(rescore_results.latest(tone.explanation)) is True
    start_again(tone, user)
    assert (
        WhyRescore.no_workspace_objects.filter(explanation=tone.explanation).count()
        == 3
    )


@pytest.mark.django_db
def test_a_stopped_rescore_that_answered_every_row_counts_as_completed(tone, rescored):
    scored_by(rescored, rescored.new_config_id, rescored.after_ids[-1], False)
    EvalTask.no_workspace_objects.filter(id=rescored.eval_task_id).update(
        status=EvalTaskStatus.PAUSED
    )
    assert rescore_results.allowed(rescore_results.latest(tone.explanation)) is False


@pytest.mark.django_db
def test_the_api_refuses_a_second_rescore_and_the_detail_says_so(
    tone, billed, started, why_editor, monkeypatch
):
    explanation = measured(tone)
    monkeypatch.setattr(events, "connected_rows", reads(row_ids(30), row_ids(20, "a")))
    url = "/tracer/why/rescore/"
    detail_url = f"/tracer/why/explanations/{explanation.id}/"
    detail = why_editor.get(detail_url)
    assert detail.json()["result"]["rescore_allowed"] is True
    confirmed = {"explanation_id": str(explanation.id), "confirmed_rows": 50}
    made = why_editor.post(url, confirmed, format="json")
    assert made.status_code == 201, made.content
    # Both a confirmed start and a quote are refused while it runs.
    again = why_editor.post(url, confirmed, format="json")
    assert again.status_code == 409, again.content
    assert again.json()["code"] == rescore.ALREADY_RESCORED
    quote = why_editor.post(url, {"explanation_id": str(explanation.id)}, format="json")
    assert quote.status_code == 409, quote.content
    assert quote.json()["code"] == rescore.ALREADY_RESCORED
    assert WhyRescore.no_workspace_objects.count() == 1
    assert why_editor.get(detail_url).json()["result"]["rescore_allowed"] is False
    WhyRescore.no_workspace_objects.update(status=FAILED)
    assert why_editor.get(detail_url).json()["result"]["rescore_allowed"] is True


@pytest.mark.django_db
def test_a_late_rescore_can_be_started_again_unless_it_answered_every_row(
    tone, rescored
):
    EvalTask.no_workspace_objects.filter(id=rescored.eval_task_id).update(
        status=EvalTaskStatus.RUNNING
    )
    late = timezone.now() - rescore_results.GIVE_UP_AFTER - timedelta(minutes=1)
    WhyRescore.no_workspace_objects.filter(id=rescored.id).update(created_at=late)
    assert rescore_results.allowed(rescore_results.latest(tone.explanation)) is True
    scored_by(rescored, rescored.new_config_id, rescored.after_ids[-1], False)
    assert rescore_results.allowed(rescore_results.latest(tone.explanation)) is False
