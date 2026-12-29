import copy
import io
import json
import uuid
from unittest import mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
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
    differing_graded_fields,
)
from model_hub.services.eval_version_drift_report import build_report
from simulate.models.ask import SimulateAsk

pytestmark = pytest.mark.django_db


def _make_template(organization, workspace, *, name, **overrides):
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


def _create_version(template, user, organization, workspace, **overrides):
    kwargs = {
        "eval_template": template,
        "config_snapshot": copy.deepcopy(template.config),
        "criteria": template.criteria,
        "model": template.model,
        "user": user,
        "organization": organization,
        "workspace": workspace,
        "output_type_normalized": template.output_type_normalized,
        "pass_threshold": template.pass_threshold,
        "choice_scores": copy.deepcopy(template.choice_scores),
        "error_localizer_enabled": template.error_localizer_enabled,
        "eval_tags": list(template.eval_tags),
        "choices": copy.deepcopy(template.choices),
        "multi_choice": template.multi_choice,
    }
    kwargs.update(overrides)
    return EvalTemplateVersion.objects.create_version(**kwargs)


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


def _seed_mixed_universe(organization, workspace, user):
    ds = Dataset.no_workspace_objects.create(
        name="align-pass-ds",
        organization=organization,
        workspace=workspace,
    )

    # 1. Single user template differing from default on criteria & choices.
    diff_t = _make_template(organization, workspace, name="align-diff-template")
    diff_v1 = _create_version(
        diff_t,
        user,
        organization,
        workspace,
        criteria="Old criteria {{response}}",
        choices=["Old"],
    )

    # 2. Single user template already aligned (no holes).
    aligned_t = _make_template(organization, workspace, name="align-clean-template")
    _create_version(aligned_t, user, organization, workspace)

    # 3. Single user template differing ONLY by Save's added config["model"] key,
    #    plus one kept-from-row hole on its default version.
    save_only_t = _make_template(
        organization, workspace, name="align-save-only-template"
    )
    save_only_cfg = dict(save_only_t.config)
    save_only_cfg["model"] = save_only_t.model
    save_only_v1 = _create_version(
        save_only_t,
        user,
        organization,
        workspace,
        config_snapshot=save_only_cfg,
        multi_choice=None,
    )

    # 4. Single user template aligned with default, with holes across default,
    #    pinned (non-default), and older "other" live versions.
    holes_t = _make_template(organization, workspace, name="align-holes-template")
    hole_other_v = _create_version(
        holes_t, user, organization, workspace, eval_tags=None
    )
    hole_pinned_v = _create_version(
        holes_t, user, organization, workspace, pass_threshold=None, model=""
    )
    hole_default_v = _create_version(
        holes_t, user, organization, workspace, choices=None
    )
    UserEvalMetric.objects.create(
        name="align-hole-pin",
        template=holes_t,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config={},
        pinned_version=hole_pinned_v,
    )

    # 5. Composite user template with a differing version and NULL snapshot cols.
    comp_t = EvalTemplate.no_workspace_objects.create(
        name="align-composite-template",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type=COMPOSITE,
        config={},
        visible_ui=True,
    )
    comp_v1 = EvalTemplateVersion.objects.create_version(
        eval_template=comp_t,
        config_snapshot={"children": []},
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

    # 6. System template with a differing version (must stay untouched).
    sys_t = _make_template(
        organization,
        workspace,
        name="align-system-template",
        owner=OwnerChoices.SYSTEM.value,
    )
    sys_v1 = _create_version(
        sys_t,
        user,
        organization,
        workspace,
        criteria="System old criteria",
        choices=None,
    )

    # 7. Versionless user draft (0 live versions -> must stay versionless).
    draft_t = _make_template(organization, workspace, name="align-draft-template")

    # 8. Deleted differing user template (must stay untouched).
    deleted_t = _make_template(organization, workspace, name="align-deleted-template")
    _create_version(
        deleted_t,
        user,
        organization,
        workspace,
        criteria="Deleted old criteria",
        choices=None,
    )
    EvalTemplate.all_objects.filter(id=deleted_t.id).update(deleted=True)

    return {
        "dataset": ds,
        "diff_t": diff_t,
        "diff_v1": diff_v1,
        "aligned_t": aligned_t,
        "save_only_t": save_only_t,
        "save_only_v1": save_only_v1,
        "holes_t": holes_t,
        "hole_other_v": hole_other_v,
        "hole_pinned_v": hole_pinned_v,
        "hole_default_v": hole_default_v,
        "comp_t": comp_t,
        "comp_v1": comp_v1,
        "sys_t": sys_t,
        "sys_v1": sys_v1,
        "draft_t": draft_t,
        "deleted_t": deleted_t,
    }


def test_dry_run_is_default_writes_nothing_and_reports_planned_work(
    organization, workspace, user
):
    seeded = _seed_mixed_universe(organization, workspace, user)
    before = _snapshot_table_state()

    text_out = io.StringIO()
    with CaptureQueriesContext(connection) as ctx_text:
        call_command("align_eval_versions", stdout=text_out)

    assert len(ctx_text.captured_queries) > 0
    for query in ctx_text.captured_queries:
        sql = query["sql"].strip().upper()
        assert sql.startswith("SELECT"), f"dry-run executed non-SELECT: {query['sql']}"
        assert "FOR UPDATE" not in sql, f"dry-run took row lock: {query['sql']}"
    assert _snapshot_table_state() == before
    # Dry-run plain-text output prints holes_before (both blocks, with "not fillable")
    # and prints NO line for each template.
    txt = text_out.getvalue()
    assert "DRY RUN" in txt.upper()
    assert "row_has_value" in txt
    assert "row_is_empty_too" in txt
    assert "not fillable" in txt.lower()
    assert str(seeded["diff_t"].id) not in txt
    assert str(seeded["holes_t"].id) not in txt
    assert str(seeded["save_only_t"].id) not in txt

    json_out = io.StringIO()
    with CaptureQueriesContext(connection) as ctx_json:
        call_command("align_eval_versions", "--json", stdout=json_out)

    assert len(ctx_json.captured_queries) > 0
    for query in ctx_json.captured_queries:
        sql = query["sql"].strip().upper()
        assert sql.startswith("SELECT"), f"dry-run executed non-SELECT: {query['sql']}"
        assert "FOR UPDATE" not in sql, f"dry-run took row lock: {query['sql']}"
    assert _snapshot_table_state() == before

    raw_json = json_out.getvalue()
    rep = json.loads(raw_json)
    assert rep["mode"] == "dry_run"
    assert rep["errors"] == {"count": 0, "count_per_type": {}}

    # Counts only, no IDs in JSON or plain text.
    assert rep["templates_aligned"] == {
        "count": 1,
        "count_per_field": {"choices": 1, "criteria": 1},
    }
    assert "items" not in rep["templates_aligned"]
    assert rep["versions_filled"] == {
        "count": 4,
        "count_per_field": {
            "choices": 1,
            "eval_tags": 1,
            "model": 1,
            "multi_choice": 1,
            "pass_threshold": 1,
        },
    }
    assert "items" not in rep["versions_filled"]
    assert rep["skipped_save_model_key_only"] == {"count": 1}
    assert "template_ids" not in rep["skipped_save_model_key_only"]
    assert rep["unalignable_templates"] == {"count": 0, "count_per_field": {}}
    assert "items" not in rep["unalignable_templates"]
    for key in ("diff_t", "aligned_t", "save_only_t", "holes_t"):
        assert str(seeded[key].id) not in raw_json
        assert str(seeded[key].id) not in txt

    assert rep["skipped_counts"]["composites"] >= 1
    assert rep["skipped_counts"]["system_templates"] >= 1
    assert rep["skipped_counts"]["versionless_templates"] >= 1
    assert rep["holes_before"]["row_has_value"]["total"] == 4
    assert rep["holes_before"]["row_is_empty_too"]["total"] == 0
    assert rep["holes_after"] is None
    assert rep["pinned_blanks_before"] == {
        "total": 0,
        "count_per_field": {},
        "row_has_value": {"total": 0, "count_per_field": {}},
        "row_is_empty_too": {"total": 0, "count_per_field": {}},
    }
    assert rep["pinned_blanks_after"] is None
    assert "pinned_blanks_before" in txt


def test_write_aligns_only_differing_single_user_templates_and_gives_row_back(
    organization, workspace, user
):
    seeded = _seed_mixed_universe(organization, workspace, user)
    diff_t = seeded["diff_t"]
    diff_t_updated_before = EvalTemplate.all_objects.get(pk=diff_t.pk).updated_at
    save_only_t = seeded["save_only_t"]
    comp_t = seeded["comp_t"]
    sys_t = seeded["sys_t"]
    draft_t = seeded["draft_t"]
    deleted_t = seeded["deleted_t"]

    out = io.StringIO()
    call_command("align_eval_versions", "--write", "--json", stdout=out)
    raw_json = out.getvalue()
    rep = json.loads(raw_json)

    assert rep["mode"] == "write"
    assert rep["errors"] == {"count": 0, "count_per_type": {}}
    assert "items" not in rep["versions_filled"]
    assert "items" not in rep["templates_aligned"]
    assert str(diff_t.id) not in raw_json
    assert str(save_only_t.id) not in raw_json
    assert rep["templates_aligned"] == {
        "count": 1,
        "count_per_field": {"choices": 1, "criteria": 1},
    }

    # New default version gives the row back, is marked as made by this pass,
    # and leaves the EvalTemplate row untouched.
    fresh_diff_t = EvalTemplate.all_objects.get(pk=diff_t.pk)
    assert fresh_diff_t.updated_at == diff_t_updated_before
    new_v = EvalTemplateVersion.objects.get_default(fresh_diff_t)
    assert new_v is not None
    assert new_v.version_number == 2
    assert new_v.is_default is True
    assert new_v.created_by is None
    assert new_v.created_source == "alignment_pass"
    assert differing_graded_fields(fresh_diff_t, new_v) == []

    old_v1 = EvalTemplateVersion.objects.get(pk=seeded["diff_v1"].pk)
    assert old_v1.is_default is False
    assert old_v1.created_source is None

    # Untouched categories: aligned, save-only (no new version), composite, system, draft, deleted.
    assert (
        EvalTemplateVersion.objects.filter(eval_template=seeded["aligned_t"]).count()
        == 1
    )
    assert EvalTemplateVersion.objects.filter(eval_template=save_only_t).count() == 1
    assert EvalTemplateVersion.objects.filter(eval_template=comp_t).count() == 1
    comp_v1_after = EvalTemplateVersion.objects.get(pk=seeded["comp_v1"].pk)
    assert comp_v1_after.choices is None
    assert comp_v1_after.multi_choice is None

    assert EvalTemplateVersion.objects.filter(eval_template=sys_t).count() == 1
    sys_v1_after = EvalTemplateVersion.objects.get(pk=seeded["sys_v1"].pk)
    assert sys_v1_after.criteria == "System old criteria"
    assert sys_v1_after.choices is None

    assert EvalTemplateVersion.objects.filter(eval_template=draft_t).count() == 0
    assert EvalTemplateVersion.all_objects.filter(eval_template=deleted_t).count() == 1


def test_write_fills_all_kept_from_row_and_blank_holes_on_every_live_version_without_overwriting(
    organization, workspace, user
):
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass

    ds = Dataset.no_workspace_objects.create(
        name="align-fill-ds",
        organization=organization,
        workspace=workspace,
    )

    # Template 1: rich non-empty values across every column.
    rich_t = _make_template(
        organization,
        workspace,
        name="align-rich-holes",
        choices=["Alpha", "Beta"],
        choice_scores={"Alpha": 1.0, "Beta": 0.0},
        multi_choice=True,
        pass_threshold=0.75,
        output_type_normalized="deterministic",
        error_localizer_enabled=True,
        eval_tags=["tag-a", "tag-b"],
        model="turing_large",
        criteria="Rich criteria {{response}}",
    )
    # Older unpinned "other" version: blank config_snapshot & criteria must stay blank
    # (only pinned versions get blank config/criteria filled), while all eight
    # kept-from-row holes are filled.
    v_other = _create_version(
        rich_t,
        user,
        organization,
        workspace,
        config_snapshot={},
        criteria="",
        model="",
        output_type_normalized=None,
        pass_threshold=None,
        choice_scores=None,
        error_localizer_enabled=None,
        eval_tags=None,
        choices=None,
        multi_choice=None,
    )
    # Second older unpinned version with a non-empty model to confirm existing values are kept.
    v_other_keep_model = _create_version(
        rich_t,
        user,
        organization,
        workspace,
        model="turing_small",
        choices=None,
    )
    # Pinned by binding: blank criteria & config_snapshot, empty model, non-empty choices & threshold.
    v_binding_pin = _create_version(
        rich_t,
        user,
        organization,
        workspace,
        config_snapshot={},
        criteria="",
        model="",
        output_type_normalized=None,
        pass_threshold=0.9,
        choice_scores=None,
        error_localizer_enabled=None,
        eval_tags=None,
        choices=["KeepPin"],
        multi_choice=None,
    )
    # Pinned by composite child: blank config_snapshot & criteria, all snapshot columns NULL, model empty.
    v_child_pin = _create_version(
        rich_t,
        user,
        organization,
        workspace,
        config_snapshot={},
        criteria="",
        model="",
        output_type_normalized=None,
        pass_threshold=None,
        choice_scores=None,
        error_localizer_enabled=None,
        eval_tags=None,
        choices=None,
        multi_choice=None,
    )
    # Soft-deleted version with holes (must NOT be touched).
    v_deleted = _create_version(
        rich_t,
        user,
        organization,
        workspace,
        model="",
        choices=None,
        multi_choice=None,
    )
    EvalTemplateVersion.all_objects.filter(pk=v_deleted.pk).update(
        deleted=True, is_default=False
    )
    # Default version aligned with row except choices=None & multi_choice=None (kept-from-row holes).
    v_default = _create_version(
        rich_t,
        user,
        organization,
        workspace,
        choices=None,
        multi_choice=None,
    )

    UserEvalMetric.objects.create(
        name="rich-pin-binding",
        template=rich_t,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config={},
        pinned_version=v_binding_pin,
    )
    parent_comp = EvalTemplate.no_workspace_objects.create(
        name="rich-parent-composite",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type=COMPOSITE,
        config={},
    )
    CompositeEvalChild.objects.create(
        parent=parent_comp,
        child=rich_t,
        order=0,
        weight=1.0,
        pinned_version=v_child_pin,
    )

    # Template 2: falsy non-None values (False, 0.0, [], {}) MUST still fill NULL holes.
    falsy_t = _make_template(
        organization,
        workspace,
        name="align-falsy-holes",
        choices=[],
        choice_scores={},
        multi_choice=False,
        pass_threshold=0.0,
        output_type_normalized="pass_fail",
        error_localizer_enabled=False,
        eval_tags=[],
    )
    falsy_v = _create_version(
        falsy_t,
        user,
        organization,
        workspace,
        choices=None,
        choice_scores=None,
        multi_choice=None,
        pass_threshold=None,
        error_localizer_enabled=None,
        eval_tags=None,
    )

    rich_updated_before = EvalTemplate.all_objects.get(pk=rich_t.pk).updated_at
    falsy_updated_before = EvalTemplate.all_objects.get(pk=falsy_t.pk).updated_at

    rep = run_alignment_pass(write=True)

    # Neither template differed from its default -> zero new versions created, no version numbers moved.
    assert rep["templates_aligned"]["count"] == 0
    assert rep["errors"] == {"count": 0, "count_per_type": {}}
    assert (
        EvalTemplateVersion.objects.filter(eval_template=rich_t, deleted=False).count()
        == 5
    )
    assert rep["pinned_blanks_before"]["row_has_value"] == {
        "total": 2,
        "count_per_field": {"config_snapshot": 2, "criteria": 2},
    }
    assert rep["pinned_blanks_after"]["row_has_value"] == {
        "total": 0,
        "count_per_field": {},
    }
    assert (
        EvalTemplateVersion.objects.filter(eval_template=falsy_t, deleted=False).count()
        == 1
    )
    assert EvalTemplate.all_objects.get(pk=rich_t.pk).updated_at == rich_updated_before
    assert (
        EvalTemplate.all_objects.get(pk=falsy_t.pk).updated_at == falsy_updated_before
    )

    # Check v_other (unpinned): all eight kept-from-row holes filled,
    # while blank config_snapshot and criteria stay blank (not filled on unpinned versions).
    v_other.refresh_from_db()
    assert v_other.config_snapshot == {}
    assert v_other.criteria == ""
    assert v_other.model == "turing_large"
    assert v_other.output_type_normalized == "deterministic"
    assert v_other.pass_threshold == 0.75
    assert v_other.choice_scores == {"Alpha": 1.0, "Beta": 0.0}
    assert v_other.error_localizer_enabled is True
    assert v_other.eval_tags == ["tag-a", "tag-b"]
    assert v_other.choices == ["Alpha", "Beta"]
    assert v_other.multi_choice is True

    # Non-empty model on an existing version is preserved.
    v_other_keep_model.refresh_from_db()
    assert v_other_keep_model.model == "turing_small"
    assert v_other_keep_model.choices == ["Alpha", "Beta"]

    # Check v_binding_pin: filled blank config_snapshot, blank criteria, & empty model; preserved choices & threshold.
    v_binding_pin.refresh_from_db()
    assert v_binding_pin.config_snapshot == rich_t.config
    assert v_binding_pin.criteria == "Rich criteria {{response}}"
    assert v_binding_pin.model == "turing_large"
    assert v_binding_pin.choices == ["KeepPin"]
    assert v_binding_pin.pass_threshold == 0.9
    assert v_binding_pin.multi_choice is True

    # Check v_child_pin (pinned by composite child): blank config_snapshot, criteria, and kept-from-row holes filled.
    v_child_pin.refresh_from_db()
    assert v_child_pin.config_snapshot == rich_t.config
    assert v_child_pin.criteria == "Rich criteria {{response}}"
    assert v_child_pin.model == "turing_large"
    assert v_child_pin.choices == ["Alpha", "Beta"]
    assert v_child_pin.multi_choice is True

    v_default.refresh_from_db()
    assert v_default.is_default is True
    assert v_default.choices == ["Alpha", "Beta"]
    assert v_default.multi_choice is True

    # Soft-deleted version untouched.
    v_deleted_after = EvalTemplateVersion.all_objects.get(pk=v_deleted.pk)
    assert v_deleted_after.model == ""
    assert v_deleted_after.choices is None
    assert v_deleted_after.multi_choice is None

    # Falsy non-None values filled properly.
    falsy_v.refresh_from_db()
    assert falsy_v.choices == []
    assert falsy_v.choice_scores == {}
    assert falsy_v.multi_choice is False
    assert falsy_v.pass_threshold == 0.0
    assert falsy_v.error_localizer_enabled is False
    assert falsy_v.eval_tags == []

    # Second write after pinned fills writes nothing.
    state_after_first = _snapshot_table_state()
    second = run_alignment_pass(write=True)
    assert second["templates_aligned"]["count"] == 0
    assert second["versions_filled"]["count"] == 0
    assert second["pinned_blanks_after"]["row_has_value"]["total"] == 0
    assert _snapshot_table_state() == state_after_first


def test_default_version_with_blank_criteria_or_config_creates_new_default_first_then_fills_old(
    organization, workspace, user
):
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass

    ds = Dataset.no_workspace_objects.create(
        name="align-blank-default-ds",
        organization=organization,
        workspace=workspace,
    )
    blank_t = _make_template(organization, workspace, name="align-blank-default")
    v1 = _create_version(
        blank_t,
        user,
        organization,
        workspace,
        config_snapshot={},
        criteria="",
    )
    UserEvalMetric.objects.create(
        name="align-blank-default-pin",
        template=blank_t,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config={},
        pinned_version=v1,
    )

    # Also verify an UNPINNED blank default gets a new aligned v2 while old v1 keeps
    # its blank config_snapshot and criteria untouched (filling only its kept-from-row hole).
    unpinned_t = _make_template(
        organization, workspace, name="align-blank-default-unpinned"
    )
    unpinned_v1 = _create_version(
        unpinned_t,
        user,
        organization,
        workspace,
        config_snapshot={},
        criteria="",
        choices=None,
    )

    dry = run_alignment_pass(write=False)
    live = run_alignment_pass(write=True)

    assert dry["templates_aligned"]["count"] == live["templates_aligned"]["count"] == 2
    assert dry["versions_filled"]["count"] == live["versions_filled"]["count"] == 2
    assert (
        dry["versions_filled"]["count_per_field"]
        == live["versions_filled"]["count_per_field"]
        == {"choices": 1, "config_snapshot": 1, "criteria": 1}
    )

    # Pinned template: Step A created v2; Step B filled pinned v1's blank config & criteria.
    v1.refresh_from_db()
    v2 = EvalTemplateVersion.objects.get_default(blank_t)
    assert v2 is not None
    assert v2.version_number == 2
    assert v2.is_default is True
    assert v2.created_source == "alignment_pass"
    assert differing_graded_fields(blank_t, v2) == []
    assert v1.is_default is False
    assert v1.config_snapshot == blank_t.config
    assert v1.criteria == blank_t.criteria

    # Unpinned template: Step A created v2; Step B filled kept-from-row choices on v1
    # while leaving v1's blank config_snapshot and criteria untouched.
    unpinned_v1.refresh_from_db()
    unpinned_v2 = EvalTemplateVersion.objects.get_default(unpinned_t)
    assert unpinned_v2 is not None
    assert unpinned_v2.version_number == 2
    assert unpinned_v2.is_default is True
    assert unpinned_v2.created_source == "alignment_pass"
    assert differing_graded_fields(unpinned_t, unpinned_v2) == []
    assert unpinned_v1.is_default is False
    assert unpinned_v1.choices == unpinned_t.choices
    assert unpinned_v1.config_snapshot == {}
    assert unpinned_v1.criteria == ""


def test_write_takes_drift_report_differing_and_hole_counts_to_zero(
    organization, workspace, user
):
    ds = Dataset.no_workspace_objects.create(
        name="align-report-zero-ds",
        organization=organization,
        workspace=workspace,
    )
    diff_t = _make_template(organization, workspace, name="align-rpt-diff")
    _create_version(
        diff_t, user, organization, workspace, criteria="Drifted {{response}}"
    )

    other_cls_t = _make_template(organization, workspace, name="align-rpt-class")
    _create_version(
        other_cls_t,
        user,
        organization,
        workspace,
        config_snapshot={"output": "choices", "eval_type_id": "AgentEvaluator"},
    )

    save_only_t = _make_template(organization, workspace, name="align-rpt-save-only")
    save_cfg = dict(save_only_t.config)
    save_cfg["model"] = save_only_t.model
    _create_version(
        save_only_t, user, organization, workspace, config_snapshot=save_cfg
    )

    holes_t = _make_template(organization, workspace, name="align-rpt-holes")
    _create_version(holes_t, user, organization, workspace, multi_choice=None)
    pin_v = _create_version(
        holes_t, user, organization, workspace, criteria="", pass_threshold=None
    )
    _create_version(holes_t, user, organization, workspace, choices=None, model="")
    UserEvalMetric.objects.create(
        name="align-rpt-pin",
        template=holes_t,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config={},
        pinned_version=pin_v,
    )

    comp_t = EvalTemplate.no_workspace_objects.create(
        name="align-rpt-comp",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type=COMPOSITE,
        config={},
    )
    EvalTemplateVersion.objects.create_version(
        eval_template=comp_t,
        config_snapshot={"children": []},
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

    before_report = build_report()
    assert before_report["templates_differing_from_default"]["count"] == 2
    assert before_report["differing_only_by_save_model_key"]["count"] == 1
    assert before_report["versions_that_blank"]["count"] == 1
    assert before_report["versions_that_blank"]["row_has_value"]["pinned"] == 1
    assert before_report["versions_with_a_kept_from_row_hole"]["total"] == 3
    assert before_report["default_names_another_class"]["count"] == 1
    assert before_report["composites"]["count"] == 1

    call_command("align_eval_versions", "--write", stdout=io.StringIO())

    after_report = build_report()
    assert after_report["templates_differing_from_default"]["count"] == 0
    assert after_report["differing_only_by_save_model_key"]["count"] == 1
    assert after_report["versions_that_blank"]["count"] == 0
    assert after_report["versions_that_blank"]["row_has_value"]["pinned"] == 0
    assert after_report["versions_with_a_kept_from_row_hole"]["total"] == 0
    assert after_report["default_names_another_class"]["count"] == 0
    assert after_report["composites"]["count"] == 1


def test_idempotency_second_write_is_a_noop(organization, workspace, user):
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass

    _seed_mixed_universe(organization, workspace, user)

    first = run_alignment_pass(write=True)
    assert first["templates_aligned"]["count"] == 1
    assert first["versions_filled"]["count"] == 4
    assert first["errors"] == {"count": 0, "count_per_type": {}}

    state_after_first = _snapshot_table_state()

    second = run_alignment_pass(write=True)
    assert second["templates_aligned"]["count"] == 0
    assert second["versions_filled"]["count"] == 0
    assert second["errors"] == {"count": 0, "count_per_type": {}}
    assert _snapshot_table_state() == state_after_first


def test_template_id_filter_and_invalid_template_id_refused(
    organization, workspace, user
):
    t1 = _make_template(organization, workspace, name="align-filter-t1")
    _create_version(t1, user, organization, workspace, criteria="Old 1")
    t2 = _make_template(organization, workspace, name="align-filter-t2")
    _create_version(t2, user, organization, workspace, criteria="Old 2")

    out = io.StringIO()
    call_command(
        "align_eval_versions",
        "--write",
        "--template-id",
        str(t1.id),
        "--json",
        stdout=out,
    )
    raw_json = out.getvalue()
    rep = json.loads(raw_json)
    assert rep["templates_aligned"]["count"] == 1
    assert str(t1.id) not in raw_json
    assert str(t2.id) not in raw_json
    assert EvalTemplateVersion.objects.filter(eval_template=t1).count() == 2
    assert EvalTemplateVersion.objects.filter(eval_template=t2).count() == 1

    # Composite template_id is skipped cleanly with zero writes.
    comp_t = EvalTemplate.no_workspace_objects.create(
        name="align-filter-comp",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type=COMPOSITE,
        config={},
    )
    comp_out = io.StringIO()
    call_command(
        "align_eval_versions",
        "--write",
        "--template-id",
        str(comp_t.id),
        "--json",
        stdout=comp_out,
    )
    comp_rep = json.loads(comp_out.getvalue())
    assert comp_rep["templates_aligned"]["count"] == 0
    assert comp_rep["skipped_counts"]["composites"] == 1

    # Invalid or nonexistent UUID fails loudly with CommandError.
    with pytest.raises(CommandError):
        call_command("align_eval_versions", "--template-id", "not-a-uuid")
    with pytest.raises(CommandError):
        call_command("align_eval_versions", "--template-id", str(uuid.uuid4()))


def test_unalignable_self_contradictory_eval_type_row_is_not_duplicated_and_reported(
    organization, workspace, user
):
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass

    # Row says eval_type="llm" while row.config says eval_type_id="AgentEvaluator".
    # Creating a new version from this row cannot align eval_type because
    # apply_version_to_template always derives eval_type="agent" from AgentEvaluator.
    contradictory_t = _make_template(
        organization,
        workspace,
        name="align-contradictory-eval-type",
        eval_type="llm",
        config={"output": "choices", "eval_type_id": "AgentEvaluator"},
    )
    _create_version(contradictory_t, user, organization, workspace)

    txt_out = io.StringIO()
    call_command("align_eval_versions", "--write", stdout=txt_out)
    second = run_alignment_pass(write=True)

    assert (
        EvalTemplateVersion.objects.filter(eval_template=contradictory_t).count() == 1
    )
    assert str(contradictory_t.id) not in txt_out.getvalue()
    assert "unalignable_templates: count=1" in txt_out.getvalue()
    assert second["templates_aligned"]["count"] == 0
    assert second["unalignable_templates"] == {
        "count": 1,
        "count_per_field": {"eval_type": 1},
    }


def test_contradictory_eval_type_plus_save_model_key_creates_no_version(
    organization, workspace, user
):
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass

    # Contradictory eval_type ("llm" vs AgentEvaluator) PLUS Save's added config["model"] key.
    # Neither dry-run nor write should create a version because saving resolves zero real diffs.
    t = _make_template(
        organization,
        workspace,
        name="align-contradictory-plus-save-key",
        eval_type="llm",
        config={"output": "choices", "eval_type_id": "AgentEvaluator"},
    )
    save_cfg = dict(t.config)
    save_cfg["model"] = t.model
    _create_version(t, user, organization, workspace, config_snapshot=save_cfg)

    dry = run_alignment_pass(write=False, template_id=str(t.id))
    assert dry["templates_aligned"]["count"] == 0
    assert dry["unalignable_templates"] == {
        "count": 1,
        "count_per_field": {"eval_type": 1},
    }

    live = run_alignment_pass(write=True, template_id=str(t.id))
    assert live["templates_aligned"]["count"] == 0
    assert live["unalignable_templates"] == {
        "count": 1,
        "count_per_field": {"eval_type": 1},
    }
    assert (
        EvalTemplateVersion.objects.filter(eval_template=t, deleted=False).count() == 1
    )


def test_partially_unalignable_row_aligns_real_drift_and_flags_residual_on_first_run(
    organization, workspace, user
):
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass

    # Row drifts on criteria AND has self-contradictory eval_type ("llm" vs AgentEvaluator).
    t = _make_template(
        organization,
        workspace,
        name="align-partial-contradictory",
        eval_type="llm",
        criteria="Updated criteria {{response}}",
        config={"output": "choices", "eval_type_id": "AgentEvaluator"},
    )
    _create_version(
        t,
        user,
        organization,
        workspace,
        criteria="Old criteria {{response}}",
    )

    dry = run_alignment_pass(write=False, template_id=str(t.id))
    assert dry["templates_aligned"]["count"] == 1
    assert dry["unalignable_templates"] == {
        "count": 1,
        "count_per_field": {"eval_type": 1},
    }

    first = run_alignment_pass(write=True, template_id=str(t.id))
    assert first["templates_aligned"]["count"] == 1
    assert first["unalignable_templates"] == {
        "count": 1,
        "count_per_field": {"eval_type": 1},
    }
    assert (
        EvalTemplateVersion.objects.filter(eval_template=t, deleted=False).count() == 2
    )
    v2 = EvalTemplateVersion.objects.get_default(t)
    assert v2 is not None
    assert v2.criteria == "Updated criteria {{response}}"
    assert v2.created_source == "alignment_pass"

    second = run_alignment_pass(write=True, template_id=str(t.id))
    assert second["templates_aligned"]["count"] == 0
    assert second["unalignable_templates"] == {
        "count": 1,
        "count_per_field": {"eval_type": 1},
    }
    assert (
        EvalTemplateVersion.objects.filter(eval_template=t, deleted=False).count() == 2
    )


def test_dry_run_batches_version_queries_without_per_template_n_plus_one(
    organization, workspace, user
):
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass

    for i in range(2):
        t = _make_template(organization, workspace, name=f"align-batch-a-{i}")
        _create_version(t, user, organization, workspace, choices=None)

    with CaptureQueriesContext(connection) as ctx_small:
        res_small = run_alignment_pass(write=False)
    assert res_small["templates_scanned"] == 2
    small_version_queries = [
        q["sql"]
        for q in ctx_small.captured_queries
        if "MODEL_HUB_EVAL_TEMPLATE_VERSION" in q["sql"].upper()
    ]

    for i in range(4):
        t = _make_template(organization, workspace, name=f"align-batch-b-{i}")
        _create_version(t, user, organization, workspace, choices=None)

    with CaptureQueriesContext(connection) as ctx_large:
        res_large = run_alignment_pass(write=False)
    assert res_large["templates_scanned"] == 6
    large_version_queries = [
        q["sql"]
        for q in ctx_large.captured_queries
        if "MODEL_HUB_EVAL_TEMPLATE_VERSION" in q["sql"].upper()
    ]
    assert len(large_version_queries) == len(small_version_queries)


def test_partial_failure_rolls_back_failing_template_and_command_exits_nonzero(
    organization, workspace, user
):
    t1 = _make_template(organization, workspace, name="align-fail-t1")
    v1 = _create_version(
        t1, user, organization, workspace, criteria="Old 1", choices=None
    )
    t2 = _make_template(organization, workspace, name="align-fail-t2")
    _create_version(t2, user, organization, workspace, criteria="Old 2")

    # Fail during Step B AFTER Step A has already inserted v2 and cleared v1.is_default,
    # so this test genuinely fails unless Step A + Step B share a per-template transaction.
    real_save = EvalTemplateVersion.save

    def _fail_fill_on_t1_v1(self, *args, **kwargs):
        if self.pk == v1.pk and kwargs.get("update_fields"):
            raise RuntimeError("simulated fill write failure")
        return real_save(self, *args, **kwargs)

    out = io.StringIO()
    with mock.patch.object(
        EvalTemplateVersion, "save", autospec=True, side_effect=_fail_fill_on_t1_v1
    ):
        with pytest.raises(CommandError, match="1 template"):
            call_command("align_eval_versions", "--write", "--json", stdout=out)

    raw_json = out.getvalue()
    rep = json.loads(raw_json)
    assert rep["errors"] == {"count": 1, "count_per_type": {"RuntimeError": 1}}
    assert str(t1.id) not in raw_json
    assert str(t2.id) not in raw_json

    # t1 rolled back cleanly: newly inserted v2 is gone, v1 is still default, choices still None.
    assert EvalTemplateVersion.objects.filter(eval_template=t1).count() == 1
    v1.refresh_from_db()
    assert v1.is_default is True
    assert v1.choices is None

    # t2 still succeeded cleanly.
    assert rep["templates_aligned"]["count"] == 1
    assert EvalTemplateVersion.objects.filter(eval_template=t2).count() == 2


def test_interrupted_run_rerun_aligns_remaining_templates_and_third_run_is_noop(
    organization, workspace, user
):
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass

    t1 = _make_template(organization, workspace, name="align-interrupt-t1")
    v1 = _create_version(
        t1, user, organization, workspace, criteria="Old 1", choices=None
    )
    t2 = _make_template(organization, workspace, name="align-interrupt-t2")
    v2 = _create_version(
        t2, user, organization, workspace, criteria="Old 2", choices=None
    )
    # Determine deterministic processing order (keyset order by id).
    ordered = sorted((t1, t2), key=lambda row: row.id)
    first_t, second_t = ordered[0], ordered[1]
    second_v = v1 if second_t.pk == t1.pk else v2

    real_save = EvalTemplateVersion.save

    def _interrupt_on_second(self, *args, **kwargs):
        if self.pk == second_v.pk and kwargs.get("update_fields"):
            raise RuntimeError("simulated interruption on second template")
        return real_save(self, *args, **kwargs)

    # Run 1: first_t completes; second_t fails mid-template and rolls back.
    with mock.patch.object(
        EvalTemplateVersion, "save", autospec=True, side_effect=_interrupt_on_second
    ):
        run1 = run_alignment_pass(write=True)
    assert run1["templates_aligned"]["count"] == 1
    assert run1["errors"] == {"count": 1, "count_per_type": {"RuntimeError": 1}}
    assert EvalTemplateVersion.objects.filter(eval_template=first_t).count() == 2
    assert EvalTemplateVersion.objects.filter(eval_template=second_t).count() == 1

    # Run 2: completes second_t cleanly without creating another version for first_t.
    run2 = run_alignment_pass(write=True)
    assert run2["templates_aligned"]["count"] == 1
    assert run2["errors"] == {"count": 0, "count_per_type": {}}
    assert run2["holes_after"]["row_has_value"]["total"] == 0
    assert EvalTemplateVersion.objects.filter(eval_template=first_t).count() == 2
    assert EvalTemplateVersion.objects.filter(eval_template=second_t).count() == 2

    # Run 3: complete no-op.
    state_after_run2 = _snapshot_table_state()
    run3 = run_alignment_pass(write=True)
    assert run3["templates_aligned"]["count"] == 0
    assert run3["versions_filled"]["count"] == 0
    assert run3["errors"] == {"count": 0, "count_per_type": {}}
    assert _snapshot_table_state() == state_after_run2


def test_alignment_pass_delegates_kept_from_row_holes_to_shared_classifier(
    organization, workspace, user
):
    from model_hub.services import eval_version_alignment_pass as pass_mod

    t = _make_template(organization, workspace, name="align-shared-classifier")
    v = _create_version(
        t,
        user,
        organization,
        workspace,
        config_snapshot={},
        criteria="",
        choices=None,
        model="",
    )

    with (
        mock.patch.object(
            pass_mod,
            "classify_kept_from_row_holes",
            wraps=pass_mod.classify_kept_from_row_holes,
        ) as hole_spy,
        mock.patch.object(
            pass_mod,
            "classify_blank_fields",
            wraps=pass_mod.classify_blank_fields,
        ) as blank_spy,
    ):
        unpinned_updates = pass_mod._plan_version_fills(t, v, is_pinned=False)
        pinned_updates = pass_mod._plan_version_fills(t, v, is_pinned=True)

    assert hole_spy.call_count == 2
    blank_spy.assert_called_once_with(t, v)
    assert set(unpinned_updates.keys()) == {"choices", "model"}
    assert set(pinned_updates.keys()) == {
        "choices",
        "config_snapshot",
        "criteria",
        "model",
    }


def test_write_locks_template_row_before_reading_versions(
    organization, workspace, user
):
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass

    t = _make_template(organization, workspace, name="align-lock-order")
    _create_version(t, user, organization, workspace, criteria="Old criteria")

    with CaptureQueriesContext(connection) as ctx:
        rep = run_alignment_pass(write=True, template_id=str(t.id))

    assert rep["templates_aligned"]["count"] == 1
    sqls = [q["sql"].upper() for q in ctx.captured_queries]
    template_for_update_idxs = [
        i
        for i, s in enumerate(sqls)
        if "FOR UPDATE" in s and "MODEL_HUB_EVALTEMPLATE" in s
    ]
    version_for_update_idxs = [
        i
        for i, s in enumerate(sqls)
        if "FOR UPDATE" in s and "MODEL_HUB_EVAL_TEMPLATE_VERSION" in s
    ]
    insert_idxs = [
        i
        for i, s in enumerate(sqls)
        if s.strip().startswith("INSERT INTO")
        and "MODEL_HUB_EVAL_TEMPLATE_VERSION" in s
    ]
    assert template_for_update_idxs, (
        "expected SELECT ... FOR UPDATE on EvalTemplate during write"
    )
    assert version_for_update_idxs, (
        "expected SELECT ... FOR UPDATE on EvalTemplateVersion during write"
    )
    assert insert_idxs, "expected INSERT into EvalTemplateVersion during write"
    assert template_for_update_idxs[0] < version_for_update_idxs[0] < insert_idxs[0]


def test_empty_on_row_and_version_all_six_fields_stays_empty_no_new_version_idempotent(
    organization, workspace, user
):
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass

    ds = Dataset.no_workspace_objects.create(
        name="align-empty-both-ds",
        organization=organization,
        workspace=workspace,
    )
    t = _make_template(
        organization,
        workspace,
        name="align-empty-all-six",
        model="",
        output_type_normalized=None,
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=False,
    )
    # EvalTemplate.save() runs full_clean() which rejects None for multi_choice
    # even though the column is nullable; mirror a pre-existing NULL DB row.
    EvalTemplate.all_objects.filter(pk=t.pk).update(multi_choice=None)
    t.refresh_from_db()
    assert t.multi_choice is None
    v_other = _create_version(
        t,
        user,
        organization,
        workspace,
        model="",
        output_type_normalized=None,
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=None,
    )
    v_pinned = _create_version(
        t,
        user,
        organization,
        workspace,
        model="",
        output_type_normalized=None,
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=None,
    )
    v_default = _create_version(
        t,
        user,
        organization,
        workspace,
        model="",
        output_type_normalized=None,
        pass_threshold=None,
        choice_scores=None,
        choices=None,
        multi_choice=None,
    )
    UserEvalMetric.objects.create(
        name="align-empty-both-binding",
        template=t,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config={},
        pinned_version=v_pinned,
    )

    state_before = _snapshot_table_state()

    first = run_alignment_pass(write=True, template_id=str(t.id))

    # No new version, no field written, row and versions unchanged.
    assert first["templates_aligned"]["count"] == 0
    assert first["versions_filled"]["count"] == 0
    assert first["errors"] == {"count": 0, "count_per_type": {}}
    assert _snapshot_table_state() == state_before
    assert (
        EvalTemplateVersion.objects.filter(eval_template=t, deleted=False).count() == 3
    )

    for v in (v_other, v_pinned, v_default):
        v.refresh_from_db()
        assert v.model == ""
        assert v.output_type_normalized is None
        assert v.pass_threshold is None
        assert v.choice_scores is None
        assert v.choices is None
        assert v.multi_choice is None

    # After write: row_has_value is 0; row_is_empty_too holds all 3 live versions & all 6 fields.
    assert first["holes_after"]["row_has_value"]["total"] == 0
    assert first["holes_after"]["row_has_value"]["count_per_field"] == {}
    empty_too = first["holes_after"]["row_is_empty_too"]
    assert empty_too["total"] == 3
    assert empty_too["default"] == 1
    assert empty_too["pinned"] == 1
    assert empty_too["other"] == 1
    assert empty_too["count_per_field"] == {
        "choice_scores": 3,
        "choices": 3,
        "model": 3,
        "multi_choice": 3,
        "output_type_normalized": 3,
        "pass_threshold": 3,
    }

    # Second run writes nothing.
    second = run_alignment_pass(write=True, template_id=str(t.id))
    assert second["templates_aligned"]["count"] == 0
    assert second["versions_filled"]["count"] == 0
    assert _snapshot_table_state() == state_before


def test_differing_template_with_empty_field_creates_one_version_preserving_empty_and_row_model(
    organization, workspace, user
):
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass

    t = _make_template(
        organization,
        workspace,
        name="align-diff-with-empty",
        criteria="Updated criteria {{response}}",
        model="turing_large",
        choice_scores=None,
        pass_threshold=None,
        output_type_normalized=None,
    )
    v1 = _create_version(
        t,
        user,
        organization,
        workspace,
        criteria="Old criteria {{response}}",
        model="",
        choice_scores=None,
        pass_threshold=None,
        output_type_normalized=None,
    )

    first = run_alignment_pass(write=True, template_id=str(t.id))
    assert first["templates_aligned"]["count"] == 1
    assert first["errors"] == {"count": 0, "count_per_type": {}}

    # One new default version: keeps the three empty fields empty AND captures row's model.
    assert (
        EvalTemplateVersion.objects.filter(eval_template=t, deleted=False).count() == 2
    )
    fresh_t = EvalTemplate.all_objects.get(pk=t.pk)
    v2 = EvalTemplateVersion.objects.get_default(fresh_t)
    assert v2 is not None
    assert v2.version_number == 2
    assert v2.is_default is True
    assert v2.model == "turing_large"
    assert v2.choice_scores is None
    assert v2.pass_threshold is None
    assert v2.output_type_normalized is None
    assert differing_graded_fields(fresh_t, v2) == []

    # Old v1 had fillable model filled while keeping empty fields empty.
    v1.refresh_from_db()
    assert v1.model == "turing_large"
    assert v1.choice_scores is None
    assert v1.pass_threshold is None
    assert v1.output_type_normalized is None

    # After write: row_has_value is 0; row_is_empty_too counts both live versions.
    assert first["holes_after"]["row_has_value"]["total"] == 0
    assert first["holes_after"]["row_is_empty_too"]["total"] == 2

    # Second run writes nothing.
    state_after_first = _snapshot_table_state()
    second = run_alignment_pass(write=True, template_id=str(t.id))
    assert second["templates_aligned"]["count"] == 0
    assert second["versions_filled"]["count"] == 0
    assert _snapshot_table_state() == state_after_first


def test_report_and_pass_split_holes_into_row_has_value_and_row_is_empty_too(
    organization, workspace, user
):
    # Version 1: hole the row CAN fill (choices=None on version, choices=["Yes", "No"] on row).
    t_fillable = _make_template(
        organization,
        workspace,
        name="align-split-fillable",
        choices=["Yes", "No"],
    )
    _create_version(t_fillable, user, organization, workspace, choices=None)

    # Version 2: hole the row CANNOT fill (choice_scores=None on both row and version).
    t_empty_too = _make_template(
        organization,
        workspace,
        name="align-split-empty-too",
        choice_scores=None,
    )
    _create_version(t_empty_too, user, organization, workspace, choice_scores=None)

    # Before write: report shows 1 of each kind (counts only, no ids).
    before = build_report()["versions_with_a_kept_from_row_hole"]
    assert before["total"] == 2
    assert before["row_has_value"] == {
        "total": 1,
        "default": 1,
        "pinned": 0,
        "other": 0,
        "count_per_field": {"choices": 1},
    }
    assert before["row_is_empty_too"] == {
        "total": 1,
        "default": 1,
        "pinned": 0,
        "other": 0,
        "count_per_field": {"choice_scores": 1},
    }
    assert "items" not in before and "ids" not in before
    assert (
        "items" not in before["row_has_value"] and "ids" not in before["row_has_value"]
    )
    assert (
        "items" not in before["row_is_empty_too"]
        and "ids" not in before["row_is_empty_too"]
    )

    # Run pass with --write and check both plain-text blocks (before & after) + no per-template lines.
    txt_out = io.StringIO()
    call_command("align_eval_versions", "--write", stdout=txt_out)
    txt = txt_out.getvalue()
    assert "holes_before" in txt
    assert "holes_after" in txt
    assert "row_has_value" in txt
    assert "row_is_empty_too" in txt
    assert "not fillable" in txt.lower()
    assert str(t_fillable.id) not in txt
    assert str(t_empty_too.id) not in txt

    # After write: report shows 0 of the first kind and 1 of the second.
    after = build_report()["versions_with_a_kept_from_row_hole"]
    assert after["total"] == 1
    assert after["row_has_value"] == {
        "total": 0,
        "default": 0,
        "pinned": 0,
        "other": 0,
        "count_per_field": {},
    }
    assert after["row_is_empty_too"] == {
        "total": 1,
        "default": 1,
        "pinned": 0,
        "other": 0,
        "count_per_field": {"choice_scores": 1},
    }


def test_version_with_both_hole_kinds_counts_under_row_has_value_before_write_and_empty_too_after(
    organization, workspace, user
):
    # Single version with BOTH a fillable hole (choices) and an unfillable hole (choice_scores).
    t_mixed = _make_template(
        organization,
        workspace,
        name="align-mixed-both-kinds",
        choices=["Yes", "No"],
        choice_scores=None,
    )
    _create_version(
        t_mixed,
        user,
        organization,
        workspace,
        choices=None,
        choice_scores=None,
    )

    before = build_report()["versions_with_a_kept_from_row_hole"]
    # Version counts under row_has_value (not double-counted in row_is_empty_too),
    # while field counts split per field.
    assert before["total"] == 1
    assert before["row_has_value"]["total"] == 1
    assert before["row_has_value"]["count_per_field"] == {"choices": 1}
    assert before["row_is_empty_too"]["total"] == 0
    assert before["row_is_empty_too"]["count_per_field"] == {"choice_scores": 1}

    call_command("align_eval_versions", "--write", stdout=io.StringIO())

    after = build_report()["versions_with_a_kept_from_row_hole"]
    assert after["total"] == 1
    assert after["row_has_value"]["total"] == 0
    assert after["row_has_value"]["count_per_field"] == {}
    assert after["row_is_empty_too"]["total"] == 1
    assert after["row_is_empty_too"]["count_per_field"] == {"choice_scores": 1}


def test_version_pinned_after_first_write_is_filled_on_second_write(
    organization, workspace, user
):
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass

    ds = Dataset.no_workspace_objects.create(
        name="align-late-pin-ds",
        organization=organization,
        workspace=workspace,
    )
    t = _make_template(organization, workspace, name="align-late-pin-template")
    v_old = _create_version(
        t,
        user,
        organization,
        workspace,
        config_snapshot={},
        criteria="",
    )
    _create_version(t, user, organization, workspace)

    # First write: v_old is unpinned, so its blank config_snapshot and criteria stay blank.
    first = run_alignment_pass(write=True, template_id=str(t.id))
    assert first["templates_aligned"]["count"] == 0
    assert first["versions_filled"]["count"] == 0
    assert first["pinned_blanks_before"]["row_has_value"]["total"] == 0
    assert first["pinned_blanks_after"]["row_has_value"]["total"] == 0
    v_old.refresh_from_db()
    assert v_old.config_snapshot == {}
    assert v_old.criteria == ""

    # Pin v_old after the first write.
    UserEvalMetric.objects.create(
        name="align-late-pin-binding",
        template=t,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config={},
        pinned_version=v_old,
    )

    # Second write: now pinned, v_old gets both blanks filled from the row.
    second = run_alignment_pass(write=True, template_id=str(t.id))
    assert second["templates_aligned"]["count"] == 0
    assert second["versions_filled"] == {
        "count": 1,
        "count_per_field": {"config_snapshot": 1, "criteria": 1},
    }
    assert second["pinned_blanks_before"]["row_has_value"] == {
        "total": 1,
        "count_per_field": {"config_snapshot": 1, "criteria": 1},
    }
    assert second["pinned_blanks_after"]["row_has_value"] == {
        "total": 0,
        "count_per_field": {},
    }
    v_old.refresh_from_db()
    assert v_old.config_snapshot == t.config
    assert v_old.criteria == t.criteria

    # Third write: no-op.
    state_after_second = _snapshot_table_state()
    third = run_alignment_pass(write=True, template_id=str(t.id))
    assert third["templates_aligned"]["count"] == 0
    assert third["versions_filled"]["count"] == 0
    assert _snapshot_table_state() == state_after_second


def test_pinned_blank_criteria_empty_on_row_too_counted_not_fillable_and_gate_is_zero(
    organization, workspace, user
):
    from model_hub.services.eval_version_drift_report import format_report

    ds = Dataset.no_workspace_objects.create(
        name="align-blank-both-ds",
        organization=organization,
        workspace=workspace,
    )
    t = _make_template(
        organization,
        workspace,
        name="align-blank-both-criteria",
        criteria="",
    )
    v_pin = _create_version(
        t,
        user,
        organization,
        workspace,
        criteria="",
    )
    v_default = _create_version(
        t,
        user,
        organization,
        workspace,
        criteria="",
    )
    UserEvalMetric.objects.create(
        name="align-blank-both-pin",
        template=t,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config={},
        pinned_version=v_pin,
    )

    before_report = build_report()
    sec4a_before = before_report["versions_that_blank"]
    assert sec4a_before["count"] == 2
    assert sec4a_before["row_has_value"] == {
        "total": 0,
        "default": 0,
        "pinned": 0,
        "count_per_field": {},
    }
    assert sec4a_before["row_is_empty_too"] == {
        "total": 2,
        "default": 1,
        "pinned": 1,
        "count_per_field": {"criteria": 2},
    }
    by_vid = {item["version_id"]: item for item in sec4a_before["items"]}
    assert by_vid[str(v_pin.id)]["row_has_value"] == []
    assert by_vid[str(v_pin.id)]["row_is_empty_too"] == ["criteria"]
    assert by_vid[str(v_default.id)]["row_has_value"] == []
    assert by_vid[str(v_default.id)]["row_is_empty_too"] == ["criteria"]

    formatted_report = format_report(before_report)
    assert "4a. versions_that_blank" in formatted_report
    assert "row_has_value (total=0, default=0, pinned=0)" in formatted_report
    assert (
        "row_is_empty_too (not fillable) (total=2, default=1, pinned=1)"
        in formatted_report
    )

    state_before = _snapshot_table_state()

    txt_out = io.StringIO()
    call_command("align_eval_versions", "--write", stdout=txt_out)
    txt = txt_out.getvalue()
    assert "pinned_blanks_before" in txt
    assert "pinned_blanks_after" in txt
    assert "not fillable" in txt.lower()
    assert str(t.id) not in txt
    assert str(v_pin.id) not in txt

    json_out = io.StringIO()
    call_command("align_eval_versions", "--write", "--json", stdout=json_out)
    raw_json = json_out.getvalue()
    rep = json.loads(raw_json)
    assert str(t.id) not in raw_json
    assert str(v_pin.id) not in raw_json
    assert rep["templates_aligned"]["count"] == 0
    assert rep["versions_filled"]["count"] == 0
    assert rep["pinned_blanks_before"] == {
        "total": 1,
        "count_per_field": {"criteria": 1},
        "row_has_value": {"total": 0, "count_per_field": {}},
        "row_is_empty_too": {"total": 1, "count_per_field": {"criteria": 1}},
    }
    assert rep["pinned_blanks_after"] == rep["pinned_blanks_before"]
    assert _snapshot_table_state() == state_before

    v_pin.refresh_from_db()
    assert v_pin.criteria == ""

    after_report = build_report()["versions_that_blank"]
    assert after_report["row_has_value"]["pinned"] == 0
    assert after_report["row_is_empty_too"]["pinned"] == 1


def test_system_template_pinned_blank_counted_by_report_gate_and_untouched_by_pass(
    organization, workspace, user
):
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass

    ds = Dataset.no_workspace_objects.create(
        name="align-sys-pin-ds",
        organization=organization,
        workspace=workspace,
    )
    # System template 1: non-default pinned version with blank config_snapshot & criteria.
    sys_t1 = _make_template(
        organization,
        workspace,
        name="align-sys-pin-t1",
        owner=OwnerChoices.SYSTEM.value,
        criteria="System criteria 1 {{response}}",
    )
    sys_v_pin = _create_version(
        sys_t1,
        user,
        organization,
        workspace,
        config_snapshot={},
        criteria="",
    )
    _create_version(sys_t1, user, organization, workspace)
    UserEvalMetric.objects.create(
        name="align-sys-pin-binding",
        template=sys_t1,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config={},
        pinned_version=sys_v_pin,
    )

    # System template 2: single version that is BOTH default and pinned by a composite child.
    sys_t2 = _make_template(
        organization,
        workspace,
        name="align-sys-pin-t2",
        owner=OwnerChoices.SYSTEM.value,
        criteria="System criteria 2 {{response}}",
    )
    sys_v_default_and_pin = _create_version(
        sys_t2,
        user,
        organization,
        workspace,
        criteria="",
    )
    parent_comp = EvalTemplate.no_workspace_objects.create(
        name="align-sys-pin-parent",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type=COMPOSITE,
        config={},
    )
    CompositeEvalChild.objects.create(
        parent=parent_comp,
        child=sys_t2,
        order=0,
        weight=1.0,
        pinned_version=sys_v_default_and_pin,
    )

    before_sec4a = build_report()["versions_that_blank"]
    assert before_sec4a["row_has_value"] == {
        "total": 2,
        "default": 0,
        "pinned": 2,
        "count_per_field": {"config_snapshot": 1, "criteria": 2},
    }

    state_before = _snapshot_table_state()
    pass_res = run_alignment_pass(write=True)
    assert pass_res["templates_aligned"]["count"] == 0
    assert pass_res["versions_filled"]["count"] == 0
    assert pass_res["pinned_blanks_before"]["row_has_value"]["total"] == 0
    assert pass_res["pinned_blanks_after"]["row_has_value"]["total"] == 0
    assert pass_res["skipped_counts"]["system_templates"] >= 2
    assert _snapshot_table_state() == state_before

    sys_v_pin.refresh_from_db()
    assert sys_v_pin.config_snapshot == {}
    assert sys_v_pin.criteria == ""
    sys_v_default_and_pin.refresh_from_db()
    assert sys_v_default_and_pin.criteria == ""

    after_sec4a = build_report()["versions_that_blank"]
    assert after_sec4a["row_has_value"]["pinned"] == 2


def test_step_a_records_previous_default_version_id_and_undo_restores_rolled_back_default(
    organization, workspace, user
):
    from django.db import transaction
    from django.utils import timezone

    t = _make_template(
        organization,
        workspace,
        name="align-undo-rolled-back-default",
        criteria="Current row criteria {{response}}",
    )
    v1 = _create_version(
        t,
        user,
        organization,
        workspace,
        criteria="Version 1 criteria {{response}}",
    )
    v2 = _create_version(
        t,
        user,
        organization,
        workspace,
        criteria="Version 2 criteria {{response}}",
    )
    # Simulate Set default rolling default back to older v1 while v2 has higher version_number.
    EvalTemplateVersion.objects.filter(eval_template=t).update(is_default=False)
    EvalTemplateVersion.objects.filter(pk=v1.pk).update(is_default=True)
    assert EvalTemplateVersion.objects.get_default(t).id == v1.id

    json_out = io.StringIO()
    call_command(
        "align_eval_versions",
        "--write",
        "--template-id",
        str(t.id),
        "--json",
        stdout=json_out,
    )
    raw_json = json_out.getvalue()
    rep = json.loads(raw_json)
    assert rep["templates_aligned"]["count"] == 1

    v3 = EvalTemplateVersion.objects.get_default(t)
    assert v3 is not None
    assert v3.version_number == 3
    assert v3.is_default is True
    assert v3.created_source == "alignment_pass"
    assert v3.previous_default_version_id == v1.id

    # Counts-only rule stays intact: no template or version IDs in output.
    for uid in (t.id, v1.id, v2.id, v3.id):
        assert str(uid) not in raw_json

    v1.refresh_from_db()
    v2.refresh_from_db()
    assert v1.is_default is False
    assert v2.is_default is False
    assert v1.previous_default_version_id is None
    assert v2.previous_default_version_id is None

    # Execute documented undo plan: soft-delete alignment_pass version and restore
    # previous_default_version_id so v1 (not higher-numbered v2) becomes default again.
    with transaction.atomic():
        pass_versions = list(
            EvalTemplateVersion.objects.select_for_update().filter(
                eval_template=t,
                created_source="alignment_pass",
                deleted=False,
            )
        )
        assert [v.id for v in pass_versions] == [v3.id]
        prev_default_id = pass_versions[0].previous_default_version_id
        assert prev_default_id == v1.id
        EvalTemplateVersion.objects.filter(pk=v3.pk).update(
            deleted=True,
            deleted_at=timezone.now(),
            is_default=False,
        )
        restored = EvalTemplateVersion.objects.filter(
            pk=prev_default_id,
            eval_template=t,
            deleted=False,
        ).update(is_default=True)
        assert restored == 1

    restored_default = EvalTemplateVersion.objects.get_default(t)
    assert restored_default is not None
    assert restored_default.id == v1.id


def test_cross_template_binding_pin_is_classified_by_version_template_and_filled_on_write(
    organization, workspace, user
):
    from model_hub.services.eval_version_alignment_pass import run_alignment_pass
    from model_hub.services.eval_version_drift_report import get_pinned_version_ids

    ds = Dataset.no_workspace_objects.create(
        name="align-cross-template-pin-ds",
        organization=organization,
        workspace=workspace,
    )
    # Version-owning template has non-empty config and criteria.
    t_owner = _make_template(
        organization,
        workspace,
        name="align-cross-pin-owner",
        criteria="Owner criteria {{response}}",
    )
    v_cross_binding_pin = _create_version(
        t_owner,
        user,
        organization,
        workspace,
        config_snapshot={},
        criteria="",
    )
    v_cross_child_pin = _create_version(
        t_owner,
        user,
        organization,
        workspace,
        config_snapshot={},
        criteria="",
    )
    _create_version(t_owner, user, organization, workspace)

    # Binding / child target template is a DIFFERENT row with empty config and criteria.
    t_other = _make_template(
        organization,
        workspace,
        name="align-cross-pin-other",
        config={},
        criteria="",
    )
    _create_version(
        t_other,
        user,
        organization,
        workspace,
        config_snapshot={},
        criteria="",
    )

    UserEvalMetric.objects.create(
        name="align-cross-binding-pin",
        template=t_other,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config={},
        pinned_version=v_cross_binding_pin,
    )
    parent_comp = EvalTemplate.no_workspace_objects.create(
        name="align-cross-pin-parent-comp",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type=COMPOSITE,
        config={},
    )
    CompositeEvalChild.objects.create(
        parent=parent_comp,
        child=t_other,
        order=0,
        weight=1.0,
        pinned_version=v_cross_child_pin,
    )

    # get_pinned_version_ids(template_id=...) keys off pinned_version.eval_template_id.
    assert get_pinned_version_ids(template_id=t_owner.id) == {
        v_cross_binding_pin.id,
        v_cross_child_pin.id,
    }
    assert get_pinned_version_ids(template_id=t_other.id) == set()

    # Report section 4a classifies cross-template pins against pin.eval_template (t_owner),
    # not against binding.template / child_link.child (t_other).
    sec4a_before = build_report()["versions_that_blank"]
    by_vid = {item["version_id"]: item for item in sec4a_before["items"]}
    for pin_v in (v_cross_binding_pin, v_cross_child_pin):
        assert by_vid[str(pin_v.id)]["template_id"] == str(t_owner.id)
        assert by_vid[str(pin_v.id)]["row_has_value"] == [
            "config_snapshot",
            "criteria",
        ]
        assert by_vid[str(pin_v.id)]["row_is_empty_too"] == []
    assert sec4a_before["row_has_value"]["pinned"] == 2

    dry = run_alignment_pass(write=False)
    assert dry["pinned_blanks_before"]["row_has_value"] == {
        "total": 2,
        "count_per_field": {"config_snapshot": 2, "criteria": 2},
    }
    assert dry["versions_filled"] == {
        "count": 2,
        "count_per_field": {"config_snapshot": 2, "criteria": 2},
    }

    live = run_alignment_pass(write=True)
    assert live["versions_filled"] == dry["versions_filled"]
    assert live["pinned_blanks_after"]["row_has_value"] == {
        "total": 0,
        "count_per_field": {},
    }

    for pin_v in (v_cross_binding_pin, v_cross_child_pin):
        pin_v.refresh_from_db()
        assert pin_v.config_snapshot == t_owner.config
        assert pin_v.criteria == t_owner.criteria

    assert build_report()["versions_that_blank"]["row_has_value"]["pinned"] == 0
