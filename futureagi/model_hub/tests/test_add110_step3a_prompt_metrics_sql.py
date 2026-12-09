"""ADD110 step 3a: prompt metrics and per-user SQL exclude late-span evals.

A late span (span_attributes {"fi.trial.after_deadline": true}) is left out of
every score and counted in not_assessed_count; a non-late scored eval still
scores. Real Postgres models; read-side only.
"""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.prompt_label import PromptLabel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.queries.prompt.prompt_metrics import (
    fetch_prompt_metrics_query_sql_cte,
    fetch_prompt_metrics_span_query,
)
from model_hub.services.prompt_metrics import _get_eval_configs_for_prompt
from model_hub.utils.SQL_queries import SQLQueryHandler
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import (
    EndUser,
    EvalLogger,
    ObservationSpan,
)
from tracer.models.project import Project
from tracer.models.trace import Trace

pytestmark = pytest.mark.django_db

KEY = "fi.trial.after_deadline"


def _alias(config):
    return str(config.id).replace("-", "_")


@pytest.fixture
def scene(organization, workspace):
    project = Project.objects.create(
        name="p",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    trace = Trace.objects.create(project=project, name="t")
    template = PromptTemplate.no_workspace_objects.create(
        name=f"tpl-{uuid.uuid4().hex}",
        organization=organization,
        workspace=workspace,
    )
    version = PromptVersion.objects.create(
        original_template=template,
        template_version="1",
        is_default=False,
        prompt_config_snapshot=[],
    )
    label = PromptLabel.no_workspace_objects.create(
        name=f"l-{uuid.uuid4().hex}",
        type="custom",
        organization=organization,
        workspace=workspace,
    )
    return project, trace, template, version, label


def _config(project, organization, workspace, output):
    et = EvalTemplate.objects.create(
        name=f"et-{uuid.uuid4().hex}",
        organization=organization,
        workspace=workspace,
        config={"output": output},
    )
    return CustomEvalConfig.objects.create(
        name=f"c-{uuid.uuid4().hex}",
        project=project,
        eval_template=et,
        config={},
        mapping={},
        filters={},
    )


def _span(scene, attrs, end_user=None):
    project, trace, _template, version, label = scene
    return ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="s",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        span_attributes=attrs,
        prompt_version=version,
        prompt_label=label,
        end_user=end_user,
    )


def _eval(span, config, **kw):
    return EvalLogger.objects.create(
        trace=span.trace,
        observation_span=span,
        target_type="span",
        custom_eval_config=config,
        eval_type_id="CustomPromptEvaluator",
        output_metadata={},
        results_tags=[],
        results_explanation={},
        eval_tags=[],
        eval_explanation="",
        output_str_list=[],
        status="completed",
        error=False,
        **kw,
    )


def _row(scene, config):
    _project, _trace, template, _version, _label = scene
    rows, _total = fetch_prompt_metrics_query_sql_cte(template, [config], {}, 0, 10)
    assert len(rows) == 1
    return rows[0][f"metric_{_alias(config)}"]


def test_cte_float_average_excludes_late(scene, organization, workspace):
    config = _config(scene[0], organization, workspace, "score")
    _eval(_span(scene, {}), config, output_float=0.8)
    _eval(_span(scene, {KEY: True}), config, output_float=0.2)
    assert _row(scene, config)["score"] == 80.0


def test_cte_pass_fail_excludes_late(scene, organization, workspace):
    config = _config(scene[0], organization, workspace, "Pass/Fail")
    _eval(_span(scene, {}), config, output_bool=True)
    _eval(_span(scene, {KEY: True}), config, output_bool=False)
    assert _row(scene, config)["score"] == 100.0


def test_cte_all_late_is_not_a_score(scene, organization, workspace):
    config = _config(scene[0], organization, workspace, "score")
    _eval(_span(scene, {KEY: "true"}), config, output_float=0.2)
    metric = _row(scene, config)
    assert not metric or metric.get("score") is None


def test_span_view_late_span_metric_is_not_scored(scene, organization, workspace):
    config = _config(scene[0], organization, workspace, "score")
    ok = _span(scene, {})
    late = _span(scene, {KEY: True})
    _eval(ok, config, output_float=0.8)
    _eval(late, config, output_float=0.2)
    rows, _total = fetch_prompt_metrics_span_query(scene[2], [config], {}, None, 0, 10)
    by_id = {str(r["id"]): r[f"metric_{config.id}"] for r in rows}
    assert by_id[str(ok.id)] == 80.0
    assert by_id[str(late.id)] is None


def test_eval_configs_visible_only_through_scored_evals(scene, organization, workspace):
    scored_cfg = _config(scene[0], organization, workspace, "score")
    late_cfg = _config(scene[0], organization, workspace, "score")
    _eval(_span(scene, {}), scored_cfg, output_float=0.8)
    _eval(_span(scene, {KEY: True}), late_cfg, output_float=0.2)
    ids = {c.id for c in _get_eval_configs_for_prompt(scene[2])}
    assert scored_cfg.id in ids
    assert late_cfg.id not in ids


def test_user_list_sql_excludes_late_and_counts_it(scene, organization, workspace):
    project = scene[0]
    config = _config(project, organization, workspace, "score")
    user = EndUser.objects.create(
        organization=organization,
        workspace=workspace,
        project=project,
        user_id="u@example.com",
        user_id_type="email",
    )
    _eval(_span(scene, {}, end_user=user), config, output_float=0.8, output_bool=True)
    _eval(
        _span(scene, {KEY: True}, end_user=user),
        config,
        output_float=0.2,
        output_bool=False,
    )
    rows = SQLQueryHandler.get_spans_by_end_users(
        org_id=organization.id, workspace_id=workspace.id, project_id=project.id
    )
    assert len(rows) == 1
    row = rows[0]
    # Positional shape: bool_eval_pass_rate=15, avg_output_float=16; the
    # not_assessed_count column is appended last.
    assert float(row[15]) == 100.0
    assert float(row[16]) == 0.8
    assert row[-1] == 1


def test_user_list_sql_all_late_is_not_a_zero(scene, organization, workspace):
    project = scene[0]
    config = _config(project, organization, workspace, "score")
    user = EndUser.objects.create(
        organization=organization,
        workspace=workspace,
        project=project,
        user_id="v@example.com",
        user_id_type="email",
    )
    _eval(
        _span(scene, {KEY: True}, end_user=user),
        config,
        output_float=0.2,
        output_bool=False,
    )
    rows = SQLQueryHandler.get_spans_by_end_users(
        org_id=organization.id, workspace_id=workspace.id, project_id=project.id
    )
    assert len(rows) == 1
    assert rows[0][15] is None
    assert rows[0][16] is None
    assert rows[0][-1] == 1


def _late_skip_eval(span, config, **kw):
    """An eval persisted as a late-input skip, on a span with no late tag."""
    return EvalLogger.objects.create(
        trace=span.trace,
        observation_span=span,
        target_type="span",
        custom_eval_config=config,
        eval_type_id="CustomPromptEvaluator",
        output_metadata={},
        results_tags=[],
        results_explanation={},
        eval_tags=[],
        eval_explanation="",
        output_str_list=[],
        status="skipped",
        skipped_reason=KEY,
        error=False,
        **kw,
    )


def test_user_list_sql_persisted_late_skip_is_not_assessed(
    scene, organization, workspace
):
    project = scene[0]
    config = _config(project, organization, workspace, "score")
    user = EndUser.objects.create(
        organization=organization,
        workspace=workspace,
        project=project,
        user_id="w@example.com",
        user_id_type="email",
    )
    _eval(_span(scene, {}, end_user=user), config, output_float=0.8, output_bool=True)
    _late_skip_eval(
        _span(scene, {}, end_user=user), config, output_float=0.2, output_bool=False
    )
    rows = SQLQueryHandler.get_spans_by_end_users(
        org_id=organization.id, workspace_id=workspace.id, project_id=project.id
    )
    assert len(rows) == 1
    assert float(rows[0][15]) == 100.0
    assert float(rows[0][16]) == 0.8
    assert rows[0][-1] == 1


def test_scored_q_leaves_out_a_persisted_late_skip(scene, organization, workspace):
    from tracer.services.eval_quality import pg_not_assessed_q, pg_scored_q

    project = scene[0]
    config = _config(project, organization, workspace, "score")
    kept = _eval(_span(scene, {}), config, output_float=0.8)
    skipped = _late_skip_eval(_span(scene, {}), config)
    late = _eval(_span(scene, {KEY: "true"}), config, output_float=0.1)
    ids = {kept.id, skipped.id, late.id}
    scored = set(
        EvalLogger.objects.filter(id__in=ids)
        .filter(pg_scored_q("observation_span__"))
        .values_list("id", flat=True)
    )
    omitted = set(
        EvalLogger.objects.filter(id__in=ids)
        .filter(pg_not_assessed_q("observation_span__"))
        .values_list("id", flat=True)
    )
    assert scored == {kept.id}
    assert omitted == {skipped.id, late.id}
