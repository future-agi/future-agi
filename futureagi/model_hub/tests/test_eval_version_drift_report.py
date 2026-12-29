import io
import json

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.models import Max
from django.test.utils import CaptureQueriesContext

from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.services.eval_template_as_of import (
    COMPOSITE,
    SAVE_ADDED_MODEL_KEY,
)
from simulate.models.ask import SimulateAsk

pytestmark = pytest.mark.django_db


def _make_full_template(organization, workspace, *, name, **overrides):
    defaults = {
        "name": name,
        "organization": organization,
        "workspace": workspace,
        "owner": OwnerChoices.USER.value,
        "config": {
            "output": "choices",
            "eval_type_id": "CustomPromptEvaluator",
        },
        "criteria": "Judge {{response}}",
        "model": "turing_large",
        "choices": ["Yes", "No"],
        "choice_scores": {"Yes": 1.0, "No": 0.0},
        "multi_choice": False,
        "pass_threshold": 0.5,
        "output_type_normalized": "deterministic",
        "error_localizer_enabled": False,
        "eval_tags": ["llm"],
        "eval_type": "llm",
        "visible_ui": True,
    }
    defaults.update(overrides)
    return EvalTemplate.no_workspace_objects.create(**defaults)


def _create_full_version(template, user, organization, workspace, **overrides):
    kwargs = {
        "eval_template": template,
        "config_snapshot": dict(template.config),
        "criteria": template.criteria,
        "model": template.model,
        "user": user,
        "organization": organization,
        "workspace": workspace,
        "output_type_normalized": template.output_type_normalized,
        "pass_threshold": template.pass_threshold,
        "choice_scores": dict(template.choice_scores)
        if isinstance(template.choice_scores, dict)
        else template.choice_scores,
        "error_localizer_enabled": template.error_localizer_enabled,
        "eval_tags": list(template.eval_tags),
        "choices": list(template.choices)
        if isinstance(template.choices, list)
        else template.choices,
        "multi_choice": template.multi_choice,
    }
    kwargs.update(overrides)
    return EvalTemplateVersion.objects.create_version(**kwargs)


def _seed_report_fixture(organization, workspace, user):
    ds = Dataset.no_workspace_objects.create(
        name="drift-report-ds",
        organization=organization,
        workspace=workspace,
    )

    # 1. Template differing from its default on criteria (no holes, non-blank).
    diff_template = _make_full_template(
        organization, workspace, name="report-diff-template"
    )
    _create_full_version(
        diff_template,
        user,
        organization,
        workspace,
        criteria="Older criteria {{response}}",
    )

    # 2. Template differing ONLY by Save's added config["model"] key.
    save_only_template = _make_full_template(
        organization, workspace, name="report-save-only-template"
    )
    save_only_cfg = dict(save_only_template.config)
    save_only_cfg["model"] = save_only_template.model
    _create_full_version(
        save_only_template,
        user,
        organization,
        workspace,
        config_snapshot=save_only_cfg,
    )

    # 3. Asks naming section 1's template (one running, one finished), plus an
    #    unrelated ask naming section 2's template (must not appear in section 3).
    ask_running = SimulateAsk.objects.create(
        organization=organization,
        workspace=workspace,
        selection={"run_ids": []},
        questions=[{"key": "q1", "eval_template_id": str(diff_template.id)}],
        shown={},
        asked_by=user,
        status=SimulateAsk.Status.RUNNING,
    )
    ask_finished = SimulateAsk.objects.create(
        organization=organization,
        workspace=workspace,
        selection={"run_ids": []},
        questions=[{"key": "q1", "eval_template_id": str(diff_template.id)}],
        shown={},
        asked_by=user,
        status=SimulateAsk.Status.FINISHED,
    )
    SimulateAsk.objects.create(
        organization=organization,
        workspace=workspace,
        selection={"run_ids": []},
        questions=[{"key": "q1", "eval_template_id": str(save_only_template.id)}],
        shown={},
        asked_by=user,
        status=SimulateAsk.Status.RUNNING,
    )

    # 4a. Default version with empty criteria, plus a version with empty
    #     config_snapshot that is both default and a binding pin (rows match
    #     so neither pollutes sections 1 or 6).
    blank_template = _make_full_template(
        organization, workspace, name="report-blank-template", criteria=""
    )
    blank_default_v = _create_full_version(
        blank_template,
        user,
        organization,
        workspace,
        criteria="",
    )
    blank_config_template = _make_full_template(
        organization, workspace, name="report-blank-config-template", config={}
    )
    blank_config_v = _create_full_version(
        blank_config_template,
        user,
        organization,
        workspace,
        config_snapshot={},
    )
    UserEvalMetric.objects.create(
        name="report-blank-config-pin-binding",
        template=blank_config_template,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config={},
        pinned_version=blank_config_v,
    )

    # 4b. Kept-from-row holes split across default, pinned (non-default), and other.
    holes_template = _make_full_template(
        organization, workspace, name="report-holes-template"
    )
    hole_other_v = _create_full_version(
        holes_template,
        user,
        organization,
        workspace,
        multi_choice=None,
    )
    hole_pinned_v = _create_full_version(
        holes_template,
        user,
        organization,
        workspace,
        pass_threshold=None,
    )
    hole_default_v = _create_full_version(
        holes_template,
        user,
        organization,
        workspace,
        choices=None,
    )
    # Pin hole_pinned_v (non-default, aligned with row because NULL keeps row).
    UserEvalMetric.objects.create(
        name="report-hole-pin-binding",
        template=holes_template,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config={},
        pinned_version=hole_pinned_v,
    )

    # 5. Default naming another evaluator class.
    other_class_template = _make_full_template(
        organization, workspace, name="report-other-class-template"
    )
    _create_full_version(
        other_class_template,
        user,
        organization,
        workspace,
        config_snapshot={"output": "choices", "eval_type_id": "AgentEvaluator"},
    )

    # 6a. Pinned binding whose pinned version differs from the row (and sets
    #     model + pass_threshold under run_config).
    binding_template = _make_full_template(
        organization, workspace, name="report-binding-pin-template"
    )
    binding_pinned_v = _create_full_version(
        binding_template,
        user,
        organization,
        workspace,
        criteria="Pinned binding criteria {{response}}",
    )
    # Newer aligned default so binding_template itself is aligned with default.
    _create_full_version(binding_template, user, organization, workspace)
    pinned_binding = UserEvalMetric.objects.create(
        name="report-diff-pin-binding",
        template=binding_template,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config={"run_config": {"model": "gpt-4o", "pass_threshold": 0.75}},
        pinned_version=binding_pinned_v,
    )

    # 6b & 7. Composite with 2 live versions, and a child link with a differing pin.
    child_template = _make_full_template(
        organization, workspace, name="report-composite-child-template"
    )
    child_pinned_v = _create_full_version(
        child_template,
        user,
        organization,
        workspace,
        criteria="Pinned child criteria {{response}}",
    )
    _create_full_version(child_template, user, organization, workspace)

    composite = EvalTemplate.no_workspace_objects.create(
        name="report-composite-template",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type=COMPOSITE,
        config={},
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=composite,
        config_snapshot={"children": [{"child_id": str(child_template.id)}]},
        criteria="",
        model="",
        user=user,
        organization=organization,
        workspace=workspace,
        output_type_normalized=None,
        pass_threshold=None,
        choice_scores=None,
        error_localizer_enabled=None,
        eval_tags=None,
        choices=None,
        multi_choice=None,
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=composite,
        config_snapshot={"children": [{"child_id": str(child_template.id), "w": 2}]},
        criteria="",
        model="",
        user=user,
        organization=organization,
        workspace=workspace,
        output_type_normalized=None,
        pass_threshold=None,
        choice_scores=None,
        error_localizer_enabled=None,
        eval_tags=None,
        choices=None,
        multi_choice=None,
    )
    child_link = CompositeEvalChild.objects.create(
        parent=composite,
        child=child_template,
        order=0,
        weight=1.0,
        pinned_version=child_pinned_v,
    )

    # Deleted template + deleted ask must be excluded everywhere.
    deleted_template = _make_full_template(
        organization, workspace, name="report-deleted-template"
    )
    _create_full_version(
        deleted_template,
        user,
        organization,
        workspace,
        criteria="Deleted diff {{response}}",
    )
    EvalTemplate.all_objects.filter(id=deleted_template.id).update(deleted=True)
    deleted_ask = SimulateAsk.objects.create(
        organization=organization,
        workspace=workspace,
        selection={"run_ids": []},
        questions=[{"key": "q1", "eval_template_id": str(diff_template.id)}],
        shown={},
        asked_by=user,
        status=SimulateAsk.Status.RUNNING,
    )
    SimulateAsk.all_objects.filter(id=deleted_ask.id).update(deleted=True)

    return {
        "diff_template": diff_template,
        "save_only_template": save_only_template,
        "ask_running": ask_running,
        "ask_finished": ask_finished,
        "blank_template": blank_template,
        "blank_default_v": blank_default_v,
        "blank_config_template": blank_config_template,
        "blank_config_v": blank_config_v,
        "hole_default_v": hole_default_v,
        "hole_pinned_v": hole_pinned_v,
        "hole_other_v": hole_other_v,
        "other_class_template": other_class_template,
        "binding_template": binding_template,
        "binding_pinned_v": binding_pinned_v,
        "pinned_binding": pinned_binding,
        "child_template": child_template,
        "child_pinned_v": child_pinned_v,
        "child_link": child_link,
        "composite": composite,
        "deleted_template": deleted_template,
    }


def _snapshot_table_state():
    models = (
        ("EvalTemplate", EvalTemplate.all_objects),
        ("EvalTemplateVersion", EvalTemplateVersion.all_objects),
        ("UserEvalMetric", UserEvalMetric.all_objects),
        ("CompositeEvalChild", CompositeEvalChild.all_objects),
        ("SimulateAsk", SimulateAsk.all_objects),
    )
    return {
        name: (mgr.count(), mgr.aggregate(newest=Max("updated_at"))["newest"])
        for name, mgr in models
    }


def test_the_report_writes_nothing(organization, workspace, user):
    _seed_report_fixture(organization, workspace, user)
    before = _snapshot_table_state()

    text_out = io.StringIO()
    with CaptureQueriesContext(connection) as ctx_text:
        call_command("report_eval_version_drift", stdout=text_out)

    assert len(ctx_text.captured_queries) > 0
    for query in ctx_text.captured_queries:
        sql = query["sql"].strip().upper()
        assert sql.startswith("SELECT"), (
            f"non-SELECT statement executed: {query['sql']}"
        )
    assert _snapshot_table_state() == before
    assert text_out.getvalue().strip()

    json_out = io.StringIO()
    with CaptureQueriesContext(connection) as ctx_json:
        call_command("report_eval_version_drift", "--json", stdout=json_out)

    assert len(ctx_json.captured_queries) > 0
    for query in ctx_json.captured_queries:
        sql = query["sql"].strip().upper()
        assert sql.startswith("SELECT"), (
            f"non-SELECT statement executed: {query['sql']}"
        )
    assert _snapshot_table_state() == before
    parsed = json.loads(json_out.getvalue())
    assert isinstance(parsed, dict)


def test_the_report_counts_each_section(organization, workspace, user):
    from model_hub.services.eval_version_drift_report import build_report

    seeded = _seed_report_fixture(organization, workspace, user)
    report = build_report()

    # Section 1: templates differing from default (excludes save-only and composites).
    sec1 = report["templates_differing_from_default"]
    sec1_ids = {item["template_id"] for item in sec1["items"]}
    assert sec1_ids == {
        str(seeded["diff_template"].id),
        str(seeded["other_class_template"].id),
    }
    assert str(seeded["save_only_template"].id) not in sec1_ids
    assert str(seeded["composite"].id) not in sec1_ids
    assert str(seeded["deleted_template"].id) not in sec1_ids
    assert sec1["count"] == 2
    assert sec1["count_per_field"]["criteria"] == 1
    assert sec1["count_per_field"]["config"] == 1
    assert sec1["count_per_field"]["eval_type"] == 1

    # Section 2: differing ONLY by Save's added model key.
    sec2 = report["differing_only_by_save_model_key"]
    assert sec2["count"] == 1
    assert sec2["template_ids"] == [str(seeded["save_only_template"].id)]

    # Section 3: asks naming section 1's templates.
    sec3 = report["asks_on_differing_templates"]
    sec3_by_id = {item["ask_id"]: item for item in sec3["items"]}
    assert set(sec3_by_id) == {
        str(seeded["ask_running"].id),
        str(seeded["ask_finished"].id),
    }
    assert sec3["count"] == 2
    assert sec3["running_count"] == 1
    assert sec3_by_id[str(seeded["ask_running"].id)]["status"] == "running"
    assert sec3_by_id[str(seeded["ask_running"].id)]["template_ids"] == [
        str(seeded["diff_template"].id)
    ]

    # Section 4a: versions that blank config_snapshot or criteria, split by
    # whether the row has a value or is empty too.
    sec4a = report["versions_that_blank"]
    assert sec4a["count"] == 2
    assert sec4a["row_has_value"] == {
        "total": 0,
        "default": 0,
        "pinned": 0,
        "count_per_field": {},
    }
    assert sec4a["row_is_empty_too"] == {
        "total": 2,
        "default": 1,
        "pinned": 1,
        "count_per_field": {"config_snapshot": 1, "criteria": 1},
    }
    sec4a_by_vid = {item["version_id"]: item for item in sec4a["items"]}
    assert sec4a_by_vid == {
        str(seeded["blank_default_v"].id): {
            "version_id": str(seeded["blank_default_v"].id),
            "template_id": str(seeded["blank_template"].id),
            "reasons": ["default"],
            "fields": ["criteria"],
            "row_has_value": [],
            "row_is_empty_too": ["criteria"],
        },
        str(seeded["blank_config_v"].id): {
            "version_id": str(seeded["blank_config_v"].id),
            "template_id": str(seeded["blank_config_template"].id),
            "reasons": ["default", "binding_pin"],
            "fields": ["config_snapshot"],
            "row_has_value": [],
            "row_is_empty_too": ["config_snapshot"],
        },
    }

    # Section 4b: counts only (no ids), split default / pinned / other + per field,
    # plus the row_has_value and row_is_empty_too sub-blocks.
    sec4b = report["versions_with_a_kept_from_row_hole"]
    assert set(sec4b.keys()) == {
        "total",
        "default",
        "pinned",
        "other",
        "count_per_field",
        "row_has_value",
        "row_is_empty_too",
    }
    assert sec4b["default"] == 1
    assert sec4b["pinned"] == 1
    assert sec4b["other"] == 1
    assert sec4b["total"] == 3
    assert sec4b["count_per_field"] == {
        "choices": 1,
        "multi_choice": 1,
        "pass_threshold": 1,
    }
    assert sec4b["row_has_value"] == {
        "total": 3,
        "default": 1,
        "pinned": 1,
        "other": 1,
        "count_per_field": {
            "choices": 1,
            "multi_choice": 1,
            "pass_threshold": 1,
        },
    }
    assert sec4b["row_is_empty_too"] == {
        "total": 0,
        "default": 0,
        "pinned": 0,
        "other": 0,
        "count_per_field": {},
    }

    # Section 5: default names another class.
    sec5 = report["default_names_another_class"]
    assert sec5["count"] == 1
    assert sec5["items"] == [
        {
            "template_id": str(seeded["other_class_template"].id),
            "row_eval_type_id": "CustomPromptEvaluator",
            "default_eval_type_id": "AgentEvaluator",
        }
    ]

    # Section 6: pins that differ from the row (binding + composite_child).
    sec6 = report["pins_that_differ_from_the_row"]
    assert sec6["count"] == 2
    sec6_by_kind = {item["kind"]: item for item in sec6["items"]}
    assert set(sec6_by_kind) == {"binding", "composite_child"}
    assert sec6_by_kind["binding"] == {
        "kind": "binding",
        "id": str(seeded["pinned_binding"].id),
        "template_id": str(seeded["binding_template"].id),
        "version_id": str(seeded["binding_pinned_v"].id),
        "fields": ["criteria"],
        "config_sets_model": True,
        "config_sets_pass_threshold": True,
    }
    assert sec6_by_kind["composite_child"] == {
        "kind": "composite_child",
        "id": str(seeded["child_link"].id),
        "template_id": str(seeded["child_template"].id),
        "version_id": str(seeded["child_pinned_v"].id),
        "fields": ["criteria"],
    }

    # Section 7: composites listed on their own; never outside section 7.
    sec7 = report["composites"]
    assert sec7["count"] == 1
    assert sec7["items"] == [
        {
            "template_id": str(seeded["composite"].id),
            "live_versions": 2,
        }
    ]
    composite_id_str = str(seeded["composite"].id)
    for key in (
        "templates_differing_from_default",
        "differing_only_by_save_model_key",
        "asks_on_differing_templates",
        "versions_that_blank",
        "versions_with_a_kept_from_row_hole",
        "default_names_another_class",
        "pins_that_differ_from_the_row",
    ):
        assert composite_id_str not in json.dumps(report[key])

    # Sanity: SAVE_ADDED_MODEL_KEY is not counted in section 1 for save_only.
    assert SAVE_ADDED_MODEL_KEY not in sec1["count_per_field"]


def test_the_report_on_an_aligned_template_counts_nothing(auth_client):
    from model_hub.services.eval_version_drift_report import build_report

    resp = auth_client.post(
        "/model-hub/eval-templates/create-v2/",
        {
            "name": "aligned-p1-report-eval",
            "eval_type": "llm",
            "instructions": "Evaluate if {{response}} matches {{expected}}.",
            "model": "turing_large",
            "output_type": "pass_fail",
            "pass_threshold": 0.5,
            "description": "Aligned eval",
            "tags": ["test"],
            "check_internet": False,
        },
        format="json",
    )
    assert resp.status_code == 200, resp.data
    template_id = str(resp.data["result"]["id"])
    version = EvalTemplateVersion.objects.get(
        eval_template_id=template_id, deleted=False
    )
    version_id = str(version.id)

    report = build_report()
    for section_key in (
        "templates_differing_from_default",
        "differing_only_by_save_model_key",
        "asks_on_differing_templates",
        "versions_that_blank",
        "default_names_another_class",
        "pins_that_differ_from_the_row",
        "composites",
    ):
        serialized = json.dumps(report[section_key])
        assert template_id not in serialized, f"{template_id} found in {section_key}"
        assert version_id not in serialized, f"{version_id} found in {section_key}"


def test_iter_chunks_paginates_across_multiple_pages(organization, workspace):
    from model_hub.services.eval_version_drift_report import _iter_chunks

    created = [
        _make_full_template(organization, workspace, name=f"chunk-eval-{i}")
        for i in range(5)
    ]
    created_ids = {t.id for t in created}
    qs = EvalTemplate.no_workspace_objects.filter(id__in=created_ids)

    with CaptureQueriesContext(connection) as ctx:
        yielded = list(_iter_chunks(qs, chunk_size=2))

    assert len(yielded) == 5
    assert {t.id for t in yielded} == created_ids
    assert len(ctx.captured_queries) == 3
    for query in ctx.captured_queries:
        assert query["sql"].strip().upper().startswith("SELECT")


def test_report_excludes_column_deleted_bindings(organization, workspace, user):
    from model_hub.services.eval_version_drift_report import build_report

    ds = Dataset.no_workspace_objects.create(
        name="column-deleted-binding-ds",
        organization=organization,
        workspace=workspace,
    )
    template = _make_full_template(
        organization, workspace, name="column-deleted-binding-template"
    )
    old_version = _create_full_version(
        template,
        user,
        organization,
        workspace,
        criteria="",
        pass_threshold=None,
    )
    # Newer aligned, complete default so old_version is non-default.
    _create_full_version(template, user, organization, workspace)

    deleted_col_binding = UserEvalMetric.objects.create(
        name="column-deleted-pin-binding",
        template=template,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config={},
        pinned_version=old_version,
        column_deleted=True,
    )

    report = build_report()
    sec6_ids = {item["id"] for item in report["pins_that_differ_from_the_row"]["items"]}
    assert str(deleted_col_binding.id) not in sec6_ids

    sec4a_vids = {item["version_id"] for item in report["versions_that_blank"]["items"]}
    assert str(old_version.id) not in sec4a_vids

    sec4b = report["versions_with_a_kept_from_row_hole"]
    assert sec4b["pinned"] == 0
    assert sec4b["other"] == 1


def test_report_matches_ask_template_ids_across_uuid_formats_and_skips_invalid(
    organization, workspace, user
):
    from model_hub.services.eval_version_drift_report import build_report

    diff_template = _make_full_template(
        organization, workspace, name="uuid-format-diff-template"
    )
    _create_full_version(
        diff_template,
        user,
        organization,
        workspace,
        criteria="Drifted criteria {{response}}",
    )

    ask_upper = SimulateAsk.objects.create(
        organization=organization,
        workspace=workspace,
        selection={"run_ids": []},
        questions=[{"key": "q1", "eval_template_id": str(diff_template.id).upper()}],
        shown={},
        asked_by=user,
        status=SimulateAsk.Status.RUNNING,
    )
    ask_compact = SimulateAsk.objects.create(
        organization=organization,
        workspace=workspace,
        selection={"run_ids": []},
        questions=[{"key": "q1", "eval_template_id": diff_template.id.hex}],
        shown={},
        asked_by=user,
        status=SimulateAsk.Status.FINISHED,
    )
    ask_invalid = SimulateAsk.objects.create(
        organization=organization,
        workspace=workspace,
        selection={"run_ids": []},
        questions=[
            {"key": "q1", "eval_template_id": "not-a-uuid"},
            {"key": "q2", "eval_template_id": 12345},
        ],
        shown={},
        asked_by=user,
        status=SimulateAsk.Status.RUNNING,
    )

    report = build_report()
    sec3 = report["asks_on_differing_templates"]
    by_id = {item["ask_id"]: item for item in sec3["items"]}

    assert str(ask_upper.id) in by_id
    assert by_id[str(ask_upper.id)]["template_ids"] == [str(diff_template.id)]
    assert str(ask_compact.id) in by_id
    assert by_id[str(ask_compact.id)]["template_ids"] == [str(diff_template.id)]
    assert str(ask_invalid.id) not in by_id
    assert sec3["running_count"] == 1
