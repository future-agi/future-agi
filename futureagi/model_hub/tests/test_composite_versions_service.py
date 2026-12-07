"""Tests for model_hub.services.composite_versions."""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.db.models import Q
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.services.composite_versions import (
    CompositeVersionNotRestorable,
    _resolve_child_pinned_versions,
    composite_version_snapshot,
    find_composite_children,
    restore_composite_as_new_version,
    set_composite_default,
)

pytestmark = [pytest.mark.django_db]


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _make_child(
    organization,
    workspace,
    *,
    name: str,
    owner: str = OwnerChoices.USER.value,
    eval_type: str = "llm",
    output_type_normalized: str = "pass_fail",
    config: dict | None = None,
    template_type: str = "single",
    deleted: bool = False,
) -> EvalTemplate:
    return EvalTemplate.no_workspace_objects.create(
        name=name,
        organization=None if owner == OwnerChoices.SYSTEM.value else organization,
        workspace=None if owner == OwnerChoices.SYSTEM.value else workspace,
        owner=owner,
        eval_type=eval_type,
        output_type_normalized=output_type_normalized,
        config=config if config is not None else {"output": "Pass/Fail"},
        template_type=template_type,
        visible_ui=True,
        deleted=deleted,
    )


def _make_composite_with_two_versions(organization, workspace, user):
    """Build a composite at V2 (A, C) whose V1 had (A with pin, B)."""
    child_a = _make_child(organization, workspace, name="child-alpha", eval_type="llm")
    child_b = _make_child(organization, workspace, name="child-beta", eval_type="llm")
    child_c = _make_child(organization, workspace, name="child-gamma", eval_type="code")
    child_a_v1 = EvalTemplateVersion.objects.create_version(
        eval_template=child_a,
        prompt_messages=[{"role": "system", "content": "alpha v1"}],
        config_snapshot={"output": "Pass/Fail"},
        criteria="alpha v1",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
        output_type_normalized="pass_fail",
        make_default=True,
    )

    parent = EvalTemplate.no_workspace_objects.create(
        name="my-composite",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="composite",
        eval_type="code",
        config={"sentinel_parent_config": True},
        criteria="sentinel parent criteria",
        description="v2 description",
        eval_tags=["v2-tag"],
        aggregation_enabled=False,
        aggregation_function="avg",
        composite_child_axis="pass_fail",
        pass_threshold=0.4,
        visible_ui=True,
    )

    v1_snapshot = {
        "aggregation_enabled": True,
        "aggregation_function": "min",
        "composite_child_axis": "pass_fail",
        "children": [
            {
                "child_id": str(child_a.id),
                "child_name": child_a.name,
                "order": 0,
                "weight": 2.5,
                "config": {"temperature": 0.1},
                "pinned_version_id": str(child_a_v1.id),
            },
            {
                "child_id": str(child_b.id),
                "child_name": child_b.name,
                "order": 1,
                "weight": 0.5,
                "config": {"strict": True},
                "pinned_version_id": None,
            },
        ],
    }
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=parent,
        prompt_messages=[],
        config_snapshot=v1_snapshot,
        criteria="v1 description",
        model="",
        user=user,
        organization=organization,
        workspace=workspace,
        pass_threshold=0.8,
        eval_tags=["v1-tag"],
        make_default=True,
    )

    v2_snapshot = {
        "aggregation_enabled": False,
        "aggregation_function": "avg",
        "composite_child_axis": "pass_fail",
        "children": [
            {
                "child_id": str(child_a.id),
                "child_name": child_a.name,
                "order": 0,
                "weight": 1.0,
                "config": {},
                "pinned_version_id": None,
            },
            {
                "child_id": str(child_c.id),
                "child_name": child_c.name,
                "order": 1,
                "weight": 3.0,
                "config": {"mode": "v2"},
                "pinned_version_id": None,
            },
        ],
    }
    v2 = EvalTemplateVersion.objects.create_version(
        eval_template=parent,
        prompt_messages=[],
        config_snapshot=v2_snapshot,
        criteria="v2 description",
        model="",
        user=user,
        organization=organization,
        workspace=workspace,
        pass_threshold=0.4,
        eval_tags=["v2-tag"],
        make_default=True,
    )

    CompositeEvalChild.objects.create(
        parent=parent,
        child=child_a,
        order=0,
        weight=1.0,
        config={},
        pinned_version=None,
    )
    CompositeEvalChild.objects.create(
        parent=parent,
        child=child_c,
        order=1,
        weight=3.0,
        config={"mode": "v2"},
        pinned_version=None,
    )

    return {
        "parent": parent,
        "child_a": child_a,
        "child_b": child_b,
        "child_c": child_c,
        "child_a_v1": child_a_v1,
        "v1": v1,
        "v2": v2,
    }


def _live_links_state(parent) -> list[tuple]:
    return [
        (
            str(link.child_id),
            link.order,
            link.weight,
            link.config,
            str(link.pinned_version_id) if link.pinned_version_id else None,
        )
        for link in CompositeEvalChild.objects.filter(
            parent=parent, deleted=False
        ).order_by("order")
    ]


def _parent_state(parent) -> dict:
    fresh = EvalTemplate.no_workspace_objects.get(pk=parent.pk)
    return {
        "name": fresh.name,
        "config": fresh.config,
        "criteria": fresh.criteria,
        "description": fresh.description,
        "eval_tags": list(fresh.eval_tags or []),
        "aggregation_enabled": fresh.aggregation_enabled,
        "aggregation_function": fresh.aggregation_function,
        "composite_child_axis": fresh.composite_child_axis,
        "pass_threshold": fresh.pass_threshold,
        "eval_type": fresh.eval_type,
    }


def _versions_state(parent) -> list[tuple]:
    return list(
        EvalTemplateVersion.objects.filter(eval_template=parent)
        .order_by("version_number")
        .values_list("id", "version_number", "is_default")
    )


def _call_action(action: str, parent, version, *, organization, scope, user):
    if action == "set_default":
        return set_composite_default(
            parent, version, organization=organization, user_child_scope=scope
        )
    return restore_composite_as_new_version(
        parent,
        version,
        organization=organization,
        user_child_scope=scope,
        user=user,
    )


def test_set_composite_default_restores_links_aggregation_threshold_and_flag(
    organization, workspace, user
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent = data["parent"]
    v1, v2 = data["v1"], data["v2"]

    set_composite_default(
        parent,
        v1,
        organization=organization,
        user_child_scope=Q(workspace=workspace),
    )

    assert _live_links_state(parent) == [
        (
            str(data["child_a"].id),
            0,
            2.5,
            {"temperature": 0.1},
            str(data["child_a_v1"].id),
        ),
        (str(data["child_b"].id), 1, 0.5, {"strict": True}, None),
    ]
    assert (
        CompositeEvalChild.all_objects.filter(parent=parent, deleted=True).count() == 2
    )

    fresh = EvalTemplate.no_workspace_objects.get(pk=parent.pk)
    assert fresh.aggregation_enabled is True
    assert fresh.aggregation_function == "min"
    assert fresh.composite_child_axis == "pass_fail"
    assert fresh.pass_threshold == 0.8
    assert fresh.eval_type == "llm"
    assert fresh.name == "my-composite"
    assert fresh.config == {"sentinel_parent_config": True}
    assert fresh.criteria == "sentinel parent criteria"

    v1.refresh_from_db()
    v2.refresh_from_db()
    assert v1.is_default is True
    assert v2.is_default is False
    assert EvalTemplateVersion.objects.filter(eval_template=parent).count() == 2


def test_restore_composite_as_new_version_copies_source_and_restores_links(
    organization, workspace, user
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent = data["parent"]
    v1, v2 = data["v1"], data["v2"]
    v1_snapshot_before = dict(v1.config_snapshot)

    v3 = restore_composite_as_new_version(
        parent,
        v1,
        organization=organization,
        user_child_scope=Q(workspace=workspace),
        user=user,
    )

    assert v3.version_number == 3
    assert v3.is_default is True
    assert v3.created_by == user
    assert v3.config_snapshot == v1_snapshot_before
    assert v3.pass_threshold == 0.8
    assert v3.criteria == "v1 description"
    assert v3.eval_tags == ["v1-tag"]

    v1.refresh_from_db()
    v2.refresh_from_db()
    assert v1.is_default is False
    assert v1.config_snapshot == v1_snapshot_before
    assert v2.is_default is False
    assert EvalTemplateVersion.objects.filter(eval_template=parent).count() == 3

    assert _live_links_state(parent) == [
        (
            str(data["child_a"].id),
            0,
            2.5,
            {"temperature": 0.1},
            str(data["child_a_v1"].id),
        ),
        (str(data["child_b"].id), 1, 0.5, {"strict": True}, None),
    ]
    fresh = EvalTemplate.no_workspace_objects.get(pk=parent.pk)
    assert fresh.aggregation_enabled is True
    assert fresh.aggregation_function == "min"
    assert fresh.composite_child_axis == "pass_fail"
    assert fresh.pass_threshold == 0.8
    assert fresh.eval_type == "llm"
    assert fresh.name == "my-composite"
    assert fresh.config == {"sentinel_parent_config": True}
    assert fresh.criteria == "sentinel parent criteria"


@pytest.mark.parametrize("action", ["set_default", "restore"])
@pytest.mark.parametrize(
    "bad_snapshot",
    [
        {},
        {"children": []},
        {"children": [{"child_name": "no-id", "order": 0}]},
        {"children": [{"child_id": "00000000-0000-0000-0000-000000000001"}]},
        {
            "children": [
                {
                    "child_id": "00000000-0000-0000-0000-000000000001",
                    "order": True,
                }
            ]
        },
    ],
    ids=[
        "empty_dict",
        "empty_children",
        "missing_child_id",
        "missing_order",
        "bool_order",
    ],
)
def test_check_row1_missing_or_incomplete_children_refused(
    organization, workspace, user, action, bad_snapshot
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    v1.config_snapshot = bad_snapshot
    v1.save(update_fields=["config_snapshot"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable) as exc_info:
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    assert "does not record its evaluators" in str(exc_info.value).lower()
    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_check_row2_missing_child_refused_by_recorded_name(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    data["child_b"].deleted = True
    data["child_b"].save(update_fields=["deleted"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable) as exc_info:
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    msg = str(exc_info.value)
    assert "child-beta" in msg
    assert "no longer exists or cannot be used" in msg.lower()
    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_check_row3_nested_composite_child_refused(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    nested = _make_child(
        organization,
        workspace,
        name="nested-comp",
        template_type="composite",
    )
    v1.config_snapshot = {
        "aggregation_enabled": True,
        "aggregation_function": "min",
        "composite_child_axis": "pass_fail",
        "children": [
            {
                "child_id": str(nested.id),
                "child_name": nested.name,
                "order": 0,
            }
        ],
    }
    v1.save(update_fields=["config_snapshot"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable) as exc_info:
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    msg = str(exc_info.value).lower()
    assert "composite" in msg and "cannot contain" in msg
    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
@pytest.mark.parametrize(
    "omit_snapshot_axis", [False, True], ids=["snapshot_axis", "parent_axis_fallback"]
)
def test_check_row4_axis_mismatch_refused_judging_child_row_even_when_switch_on(
    organization, workspace, user, action, omit_snapshot_axis
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]

    # Child's saved default version is pass_fail, but its working row changed to score.
    # Axis validation must judge the child's own row even when EVAL_BUILD_FROM_VERSION_ENABLED is on.
    data["child_b"].output_type_normalized = "percentage"
    data["child_b"].config = {"output": "score"}
    data["child_b"].save(update_fields=["output_type_normalized", "config"])
    EvalTemplateVersion.objects.create_version(
        eval_template=data["child_b"],
        prompt_messages=[],
        config_snapshot={"output": "Pass/Fail"},
        criteria="",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
        output_type_normalized="pass_fail",
        make_default=True,
    )

    if omit_snapshot_axis:
        snapshot = dict(v1.config_snapshot)
        snapshot.pop("composite_child_axis", None)
        v1.config_snapshot = snapshot
        v1.save(update_fields=["config_snapshot"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=True):
        with pytest.raises(CompositeVersionNotRestorable) as exc_info:
            _call_action(
                action,
                parent,
                v1,
                organization=organization,
                scope=Q(workspace=workspace),
                user=user,
            )

    msg = str(exc_info.value)
    assert "child-beta" in msg
    assert "Pass/Fail" in msg
    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_check_row5_missing_pinned_version_refused_by_recorded_name(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    data["child_a_v1"].deleted = True
    data["child_a_v1"].save(update_fields=["deleted"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable) as exc_info:
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    msg = str(exc_info.value)
    assert "child-alpha" in msg
    assert "pinned version" in msg.lower()
    assert "no longer exists" in msg.lower()
    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_check_row6_unknown_aggregation_function_refused(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    snapshot = dict(v1.config_snapshot)
    snapshot["aggregation_function"] = "not_a_known_agg"
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable) as exc_info:
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    assert "not a known function" in str(exc_info.value).lower()
    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


def test_missing_optional_child_and_parent_keys_default_cleanly_and_zero_weight_kept(
    organization, workspace, user
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    v1.config_snapshot = {
        "children": [
            {
                "child_id": str(data["child_a"].id),
                "child_name": data["child_a"].name,
                "order": 0,
            },
            {
                "child_id": str(data["child_b"].id),
                "child_name": data["child_b"].name,
                "order": 1,
                "weight": 0.0,
            },
        ],
    }
    v1.pass_threshold = None
    v1.save(update_fields=["config_snapshot", "pass_threshold"])

    set_composite_default(
        parent,
        v1,
        organization=organization,
        user_child_scope=Q(workspace=workspace),
    )

    assert _live_links_state(parent) == [
        (str(data["child_a"].id), 0, 1.0, {}, None),
        (str(data["child_b"].id), 1, 0.0, {}, None),
    ]
    fresh = EvalTemplate.no_workspace_objects.get(pk=parent.pk)
    # Omitted snapshot keys and NULL pass_threshold leave existing parent values untouched.
    assert fresh.aggregation_enabled is False
    assert fresh.aggregation_function == "avg"
    assert fresh.composite_child_axis == "pass_fail"
    assert fresh.pass_threshold == 0.4


def test_rollback_when_set_default_flag_write_fails_after_links_written(
    organization, workspace, user
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    called = False

    def fail_on_flag_save(self, *args, **kwargs):
        nonlocal called
        called = True
        raise RuntimeError("forced flag failure")

    with patch.object(EvalTemplateVersion, "save", fail_on_flag_save):
        with pytest.raises(RuntimeError, match="forced flag failure"):
            set_composite_default(
                parent,
                v1,
                organization=organization,
                user_child_scope=Q(workspace=workspace),
            )

    assert called is True
    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


def test_rollback_when_restore_version_create_fails_after_links_written(
    organization, workspace, user
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    called = False

    def fail_on_create_version(*args, **kwargs):
        nonlocal called
        called = True
        raise RuntimeError("forced version create failure")

    with patch.object(
        EvalTemplateVersion.objects,
        "create_version",
        side_effect=fail_on_create_version,
    ):
        with pytest.raises(RuntimeError, match="forced version create failure"):
            restore_composite_as_new_version(
                parent,
                v1,
                organization=organization,
                user_child_scope=Q(workspace=workspace),
                user=user,
            )

    assert called is True
    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


def test_find_composite_children_scope_and_filtering(organization, workspace, user):
    other_org = Organization.objects.create(name="Other Org Scope Test")
    other_org_ws = Workspace.objects.create(
        name="Other Org WS",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    sibling_ws = Workspace.objects.create(
        name="Sibling WS",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )

    sys_eval = _make_child(
        organization, workspace, name="sys-eval", owner=OwnerChoices.SYSTEM.value
    )
    own_eval = _make_child(organization, workspace, name="own-eval")
    deleted_eval = _make_child(
        organization, workspace, name="deleted-eval", deleted=True
    )
    other_org_eval = _make_child(other_org, other_org_ws, name="other-org-eval")
    outside_scope_eval = _make_child(
        organization, sibling_ws, name="outside-scope-eval"
    )

    found = find_composite_children(
        [
            str(sys_eval.id),
            str(own_eval.id),
            str(deleted_eval.id),
            str(other_org_eval.id),
            str(outside_scope_eval.id),
            "not-a-valid-uuid",
        ],
        organization=organization,
        user_child_scope=Q(workspace=workspace),
    )

    assert set(found.keys()) == {str(sys_eval.id), str(own_eval.id)}
    assert found[str(sys_eval.id)].pk == sys_eval.pk
    assert found[str(own_eval.id)].pk == own_eval.pk


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_stale_parent_object_does_not_overwrite_newer_db_fields(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    stale_parent = data["parent"]
    v1 = data["v1"]

    EvalTemplate.no_workspace_objects.filter(pk=stale_parent.pk).update(
        name="renamed-in-db",
        config={"fresh_db_config": 42},
        criteria="fresh db criteria",
    )

    _call_action(
        action,
        stale_parent,
        v1,
        organization=organization,
        scope=Q(workspace=workspace),
        user=user,
    )

    fresh = EvalTemplate.no_workspace_objects.get(pk=stale_parent.pk)
    assert fresh.name == "renamed-in-db"
    assert fresh.config == {"fresh_db_config": 42}
    assert fresh.criteria == "fresh db criteria"
    assert fresh.aggregation_enabled is True
    assert fresh.aggregation_function == "min"
    assert fresh.pass_threshold == 0.8


@pytest.mark.parametrize(
    "long_name",
    ["a" * 255, "\U0001f600" * 255],
    ids=["ascii_255", "emoji_255_utf16_510"],
)
def test_refusal_messages_are_single_line_within_240_utf16_units_and_keep_reason(
    organization, workspace, user, long_name
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]

    # Missing evaluator refusal (service-worded): name cut to <=80 UTF-16 units so reason survives.
    data["child_b"].deleted = True
    data["child_b"].save(update_fields=["deleted"])
    snapshot = dict(v1.config_snapshot)
    snapshot["children"] = [
        dict(snapshot["children"][0]),
        {**snapshot["children"][1], "child_name": long_name},
    ]
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    with pytest.raises(CompositeVersionNotRestorable) as exc_info:
        set_composite_default(
            parent,
            v1,
            organization=organization,
            user_child_scope=Q(workspace=workspace),
        )

    msg = str(exc_info.value)
    assert "\n" not in msg and "\r" not in msg
    assert _utf16_units(msg) <= 240
    assert msg.encode("utf-8").decode("utf-8") == msg
    assert "\u2026" in msg
    assert msg.lower().endswith("no longer exists or cannot be used.")

    # Pinned version missing refusal (service-worded): reason survives for 255-emoji name too.
    data["child_b"].deleted = False
    data["child_b"].save(update_fields=["deleted"])
    data["child_a_v1"].deleted = True
    data["child_a_v1"].save(update_fields=["deleted"])
    snapshot["children"] = [
        {**snapshot["children"][0], "child_name": long_name},
        dict(snapshot["children"][1]),
    ]
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    with pytest.raises(CompositeVersionNotRestorable) as pin_exc:
        set_composite_default(
            parent,
            v1,
            organization=organization,
            user_child_scope=Q(workspace=workspace),
        )

    pin_msg = str(pin_exc.value)
    assert "\n" not in pin_msg and "\r" not in pin_msg
    assert _utf16_units(pin_msg) <= 240
    assert pin_msg.encode("utf-8").decode("utf-8") == pin_msg
    assert "\u2026" in pin_msg
    assert pin_msg.lower().endswith("pinned version that no longer exists.")

    # Axis refusal (helper-worded): gets 240 UTF-16 guard cleanly without splitting surrogate pairs.
    data["child_a_v1"].deleted = False
    data["child_a_v1"].save(update_fields=["deleted"])
    EvalTemplate.no_workspace_objects.filter(pk=data["child_b"].pk).update(
        name=long_name,
        output_type_normalized="percentage",
        config={"output": "score"},
    )

    with pytest.raises(CompositeVersionNotRestorable) as axis_exc:
        set_composite_default(
            parent,
            v1,
            organization=organization,
            user_child_scope=Q(workspace=workspace),
        )

    axis_msg = str(axis_exc.value)
    assert "\n" not in axis_msg and "\r" not in axis_msg
    assert _utf16_units(axis_msg) <= 240
    assert axis_msg.encode("utf-8").decode("utf-8") == axis_msg
    assert "\u2026" in axis_msg
    assert axis_msg.endswith("only accepts Pass/Fail evals.")


def test_exception_collapses_whitespace_and_newlines_to_single_line():
    exc = CompositeVersionNotRestorable("First line\n\tsecond   line\r\nthird line")
    assert str(exc) == "First line second line third line"

    emoji_exc = CompositeVersionNotRestorable("\U0001f600" * 255)
    msg = str(emoji_exc)
    assert _utf16_units(msg) <= 240
    assert msg.endswith("\u2026")
    assert msg.encode("utf-8").decode("utf-8") == msg


def test_pin_composite_version_snapshot_matches_create_view_key_for_key(
    auth_client, organization, workspace, user
):
    child_a = _make_child(organization, workspace, name="snap-child-a")
    child_b = _make_child(organization, workspace, name="snap-child-b")
    child_a_v1 = EvalTemplateVersion.objects.create_version(
        eval_template=child_a,
        prompt_messages=[],
        config_snapshot={"output": "Pass/Fail"},
        criteria="a",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
        output_type_normalized="pass_fail",
        make_default=True,
    )

    response = auth_client.post(
        "/model-hub/eval-templates/create-composite/",
        {
            "name": "snapshot-parity-composite",
            "child_template_ids": [str(child_a.id), str(child_b.id)],
            "aggregation_enabled": True,
            "aggregation_function": "min",
            "composite_child_axis": "pass_fail",
            "child_weights": {str(child_a.id): 2.0, str(child_b.id): 0.5},
            "child_configs": {str(child_a.id): {"k": "v"}},
            "child_pinned_versions": {str(child_a.id): str(child_a_v1.id)},
        },
        format="json",
    )
    assert response.status_code == 200
    parent = EvalTemplate.no_workspace_objects.get(id=response.data["result"]["id"])
    v1 = EvalTemplateVersion.objects.get(eval_template=parent, version_number=1)
    links = list(
        CompositeEvalChild.objects.filter(parent=parent, deleted=False)
        .select_related("child")
        .order_by("order")
    )

    expected_snapshot = {
        "aggregation_enabled": True,
        "aggregation_function": "min",
        "composite_child_axis": "pass_fail",
        "children": [
            {
                "child_id": str(child_a.id),
                "child_name": "snap-child-a",
                "order": 0,
                "weight": 2.0,
                "config": {"k": "v"},
                "pinned_version_id": str(child_a_v1.id),
            },
            {
                "child_id": str(child_b.id),
                "child_name": "snap-child-b",
                "order": 1,
                "weight": 0.5,
                "config": {},
                "pinned_version_id": None,
            },
        ],
    }
    assert v1.config_snapshot == expected_snapshot
    assert composite_version_snapshot(parent, links) == expected_snapshot


def test_pin_set_composite_default_preserves_dataset_column_and_binding_pins(
    organization, workspace, user
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent = data["parent"]
    v1, v2 = data["v1"], data["v2"]

    dataset = Dataset.no_workspace_objects.create(
        name="pin-preservation-ds",
        organization=organization,
        workspace=workspace,
    )
    dataset_column_metric = UserEvalMetric.objects.create(
        name="composite-dataset-column",
        template=parent,
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        pinned_version=v2,
    )
    child_binding = UserEvalMetric.objects.create(
        name="child-binding",
        template=data["child_a"],
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        pinned_version=data["child_a_v1"],
    )

    set_composite_default(
        parent,
        v1,
        organization=organization,
        user_child_scope=Q(workspace=workspace),
    )

    dataset_column_metric.refresh_from_db()
    child_binding.refresh_from_db()
    assert dataset_column_metric.pinned_version_id == v2.id
    assert child_binding.pinned_version_id == data["child_a_v1"].id


@pytest.mark.parametrize("action,max_queries", [("set_default", 13), ("restore", 15)])
def test_set_composite_default_uses_constant_query_count_across_child_counts(
    organization, workspace, user, action, max_queries
):
    def _run_with_pinned_children(count: int) -> tuple[int, list[str]]:
        children = []
        child_specs = []
        for idx in range(count):
            child = _make_child(
                organization, workspace, name=f"qcount-{action}-{count}-child-{idx}"
            )
            ver = EvalTemplateVersion.objects.create_version(
                eval_template=child,
                prompt_messages=[],
                config_snapshot={"output": "Pass/Fail"},
                criteria="",
                model="turing_large",
                user=user,
                organization=organization,
                workspace=workspace,
                output_type_normalized="pass_fail",
                make_default=True,
            )
            children.append((child, ver))
            child_specs.append(
                {
                    "child_id": str(child.id),
                    "child_name": child.name,
                    "order": idx,
                    "weight": 1.0,
                    "config": {},
                    "pinned_version_id": str(ver.id),
                }
            )
        parent = EvalTemplate.no_workspace_objects.create(
            name=f"qcount-{action}-comp-{count}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            eval_type="llm",
            config={},
            aggregation_enabled=True,
            aggregation_function="weighted_avg",
            composite_child_axis="pass_fail",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=parent,
            prompt_messages=[],
            config_snapshot={
                "aggregation_enabled": True,
                "aggregation_function": "min",
                "composite_child_axis": "pass_fail",
                "children": child_specs,
            },
            criteria="",
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=False,
        )
        CompositeEvalChild.objects.create(
            parent=parent, child=children[0][0], order=0, weight=1.0
        )

        with CaptureQueriesContext(connection) as ctx:
            _call_action(
                action,
                parent,
                v1,
                organization=organization,
                scope=Q(workspace=workspace),
                user=user,
            )
        non_savepoint = [
            q["sql"]
            for q in ctx.captured_queries
            if not q["sql"]
            .lstrip()
            .upper()
            .startswith(("SAVEPOINT", "RELEASE SAVEPOINT"))
        ]
        lazy_fk_selects = [
            sql
            for sql in non_savepoint
            if (
                'FROM "accounts_organization"' in sql
                or 'FROM "accounts_workspace"' in sql
            )
            and "SELECT 1 " not in sql
            and "SELECT (1)" not in sql
        ]
        return len(non_savepoint), lazy_fk_selects

    queries_2, lazy_2 = _run_with_pinned_children(2)
    queries_4, lazy_4 = _run_with_pinned_children(4)
    assert queries_2 == queries_4
    assert queries_2 <= max_queries
    assert lazy_2 == []
    assert lazy_4 == []


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_restores_non_empty_description_and_eval_tags_without_touching_parent_criteria(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    v1.criteria = "v1 restored description"
    v1.eval_tags = ["v1-tag", "safety"]
    v1.save(update_fields=["criteria", "eval_tags"])

    _call_action(
        action,
        parent,
        v1,
        organization=organization,
        scope=Q(workspace=workspace),
        user=user,
    )

    fresh = EvalTemplate.no_workspace_objects.get(pk=parent.pk)
    assert fresh.description == "v1 restored description"
    assert fresh.eval_tags == ["v1-tag", "safety"]
    assert fresh.criteria == "sentinel parent criteria"


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_restores_empty_description_and_empty_eval_tags(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    v1.criteria = ""
    v1.eval_tags = []
    v1.save(update_fields=["criteria", "eval_tags"])

    _call_action(
        action,
        parent,
        v1,
        organization=organization,
        scope=Q(workspace=workspace),
        user=user,
    )

    fresh = EvalTemplate.no_workspace_objects.get(pk=parent.pk)
    assert fresh.description == ""
    assert fresh.eval_tags == []
    assert fresh.criteria == "sentinel parent criteria"


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_skips_none_eval_tags_without_touching_parent_criteria(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    v1.eval_tags = None
    v1.save(update_fields=["eval_tags"])

    _call_action(
        action,
        parent,
        v1,
        organization=organization,
        scope=Q(workspace=workspace),
        user=user,
    )

    fresh = EvalTemplate.no_workspace_objects.get(pk=parent.pk)
    assert fresh.eval_tags == ["v2-tag"]
    assert fresh.criteria == "sentinel parent criteria"


@pytest.mark.parametrize(
    "transform",
    [lambda u: str(u).upper(), lambda u: u.hex],
    ids=["uppercase_uuid", "unhyphenated_hex_uuid"],
)
def test_resolve_child_pinned_versions_and_restore_accept_non_canonical_uuid_formats(
    organization, workspace, user, transform
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    child_a, child_a_v1 = data["child_a"], data["child_a_v1"]

    formatted_child_id = transform(child_a.id)
    formatted_version_id = transform(child_a_v1.id)

    resolved = _resolve_child_pinned_versions(
        [formatted_child_id],
        {formatted_child_id: formatted_version_id},
    )
    assert resolved == {formatted_child_id: child_a_v1}

    snapshot = dict(v1.config_snapshot)
    snapshot["children"] = [
        {**snapshot["children"][0], "pinned_version_id": formatted_version_id},
        dict(snapshot["children"][1]),
    ]
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    set_composite_default(
        parent,
        v1,
        organization=organization,
        user_child_scope=Q(workspace=workspace),
    )

    links = _live_links_state(parent)
    assert links[0][4] == str(child_a_v1.id)


def test_find_composite_children_with_none_org_never_returns_orgless_user_rows(
    organization, workspace
):
    sys_eval = _make_child(
        organization, workspace, name="sys-visible", owner=OwnerChoices.SYSTEM.value
    )
    orgless_user_eval = EvalTemplate.no_workspace_objects.create(
        name="orgless-user-eval",
        organization=None,
        workspace=None,
        owner=OwnerChoices.USER.value,
        eval_type="llm",
        output_type_normalized="pass_fail",
        config={"output": "Pass/Fail"},
        visible_ui=True,
    )
    EvalTemplate.no_workspace_objects.filter(pk=orgless_user_eval.pk).update(
        organization=None, workspace=None
    )
    orgless_user_eval.refresh_from_db()
    assert orgless_user_eval.organization_id is None

    found = find_composite_children(
        [str(sys_eval.id), str(orgless_user_eval.id)],
        organization=None,
        user_child_scope=Q(),
    )

    assert set(found.keys()) == {str(sys_eval.id)}
    assert str(orgless_user_eval.id) not in found


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_restore_and_set_default_refuse_none_organization(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    sys_eval = _make_child(
        organization, workspace, name="sys-only-child", owner=OwnerChoices.SYSTEM.value
    )
    v1.config_snapshot = {
        "aggregation_enabled": True,
        "aggregation_function": "min",
        "composite_child_axis": "pass_fail",
        "children": [
            {
                "child_id": str(sys_eval.id),
                "child_name": sys_eval.name,
                "order": 0,
            }
        ],
    }
    v1.save(update_fields=["config_snapshot"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable):
        _call_action(
            action,
            parent,
            v1,
            organization=None,
            scope=Q(),
            user=user,
        )

    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_snapshot_null_composite_child_axis_normalizes_to_empty_string(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    snapshot = dict(v1.config_snapshot)
    snapshot["composite_child_axis"] = None
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    _call_action(
        action,
        parent,
        v1,
        organization=organization,
        scope=Q(workspace=workspace),
        user=user,
    )

    fresh = EvalTemplate.no_workspace_objects.get(pk=parent.pk)
    assert fresh.composite_child_axis == ""


@pytest.mark.parametrize("action", ["set_default", "restore"])
@pytest.mark.parametrize("bad_enabled", [None, "yes", 1], ids=["none", "str", "int"])
def test_snapshot_non_bool_aggregation_enabled_refused_before_writes(
    organization, workspace, user, action, bad_enabled
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    snapshot = dict(v1.config_snapshot)
    snapshot["aggregation_enabled"] = bad_enabled
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable):
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_restore_and_set_default_advance_parent_updated_at(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    old_ts = timezone.now() - timedelta(days=30)
    EvalTemplate.no_workspace_objects.filter(pk=parent.pk).update(updated_at=old_ts)

    _call_action(
        action,
        parent,
        v1,
        organization=organization,
        scope=Q(workspace=workspace),
        user=user,
    )

    fresh = EvalTemplate.no_workspace_objects.get(pk=parent.pk)
    assert fresh.updated_at > old_ts


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_locks_parent_row_before_writes_and_reads_fresh_db_axis(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]

    # Part 1: Verify FOR UPDATE on EvalTemplate executes BEFORE any link/parent write.
    with CaptureQueriesContext(connection) as ctx:
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    parent_table = EvalTemplate._meta.db_table.lower()
    child_table = CompositeEvalChild._meta.db_table.lower()
    sqls = [q["sql"] for q in ctx.captured_queries]
    lock_indices = [
        i
        for i, sql in enumerate(sqls)
        if "FOR UPDATE" in sql.upper() and parent_table in sql.lower()
    ]
    write_indices = [
        i
        for i, sql in enumerate(sqls)
        if sql.lstrip().upper().startswith(("UPDATE ", "INSERT "))
        and (child_table in sql.lower() or parent_table in sql.lower())
    ]
    assert lock_indices, f"Expected SELECT ... FOR UPDATE on EvalTemplate, got: {sqls}"
    assert write_indices
    assert lock_indices[0] < write_indices[0]

    # Part 2: Hold a stale parent with empty axis, update DB row's axis to pass_fail,
    # omit composite_child_axis from snapshot, and change child_b to score -> must refuse
    # using the locked DB row's fresh axis (fails if working on stale_parent).
    EvalTemplate.no_workspace_objects.filter(pk=parent.pk).update(
        composite_child_axis=""
    )
    stale_parent = EvalTemplate.no_workspace_objects.get(pk=parent.pk)
    assert stale_parent.composite_child_axis == ""

    EvalTemplate.no_workspace_objects.filter(pk=parent.pk).update(
        composite_child_axis="pass_fail"
    )
    EvalTemplate.no_workspace_objects.filter(pk=data["child_b"].pk).update(
        output_type_normalized="percentage",
        config={"output": "score"},
    )
    snapshot = dict(v1.config_snapshot)
    snapshot.pop("composite_child_axis", None)
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    with pytest.raises(CompositeVersionNotRestorable) as exc_info:
        _call_action(
            action,
            stale_parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    assert "child-beta" in str(exc_info.value)
    assert "Pass/Fail" in str(exc_info.value)


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_pin_failure_names_correct_evaluator_when_pin_id_equals_sibling_child_id(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    child_a, child_b = data["child_a"], data["child_b"]

    # Child 0 has no pin; child 1 has an invalid pinned_version_id equal to child 0's child_id.
    v1.config_snapshot = {
        "aggregation_enabled": True,
        "aggregation_function": "min",
        "composite_child_axis": "pass_fail",
        "children": [
            {
                "child_id": str(child_b.id),
                "child_name": "child-beta-first",
                "order": 0,
                "pinned_version_id": None,
            },
            {
                "child_id": str(child_a.id),
                "child_name": "child-alpha-second",
                "order": 1,
                "pinned_version_id": str(child_b.id),
            },
        ],
    }
    v1.save(update_fields=["config_snapshot"])

    with pytest.raises(CompositeVersionNotRestorable) as exc_info:
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    msg = str(exc_info.value)
    assert "child-alpha-second" in msg
    assert "child-beta-first" not in msg


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_refuses_soft_deleted_version_without_writing(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    EvalTemplateVersion.all_objects.filter(pk=v1.pk).update(deleted=True)
    v1.refresh_from_db()

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable, match="no longer exists"):
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_refuses_cross_template_version_without_writing(
    organization, workspace, user, action
):
    data_a = _make_composite_with_two_versions(organization, workspace, user)
    other_parent = EvalTemplate.no_workspace_objects.create(
        name="other-composite-owner",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="composite",
        eval_type="llm",
        config={},
        aggregation_enabled=True,
        aggregation_function="min",
        composite_child_axis="pass_fail",
        visible_ui=True,
    )
    other_v1 = EvalTemplateVersion.objects.create_version(
        eval_template=other_parent,
        prompt_messages=[],
        config_snapshot=dict(data_a["v1"].config_snapshot),
        criteria="other composite v1",
        model="",
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=False,
    )
    parent_a = data_a["parent"]

    links_before = _live_links_state(parent_a)
    parent_before = _parent_state(parent_a)
    versions_a_before = _versions_state(parent_a)
    versions_other_before = _versions_state(other_parent)

    with pytest.raises(CompositeVersionNotRestorable, match="no longer exists"):
        _call_action(
            action,
            parent_a,
            other_v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    assert _live_links_state(parent_a) == links_before
    assert _parent_state(parent_a) == parent_before
    assert _versions_state(parent_a) == versions_a_before
    assert _versions_state(other_parent) == versions_other_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_refuses_cross_org_parent_without_writing(
    organization, workspace, user, action
):
    other_org = Organization.objects.create(name="Cross Org Target")
    other_ws = Workspace.objects.create(
        name="Cross Org Target WS",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    sys_eval = _make_child(
        other_org, other_ws, name="sys-cross-org-child", owner=OwnerChoices.SYSTEM.value
    )
    other_parent = EvalTemplate.no_workspace_objects.create(
        name="other-org-composite",
        organization=other_org,
        workspace=other_ws,
        owner=OwnerChoices.USER.value,
        template_type="composite",
        eval_type="llm",
        config={},
        aggregation_enabled=False,
        aggregation_function="avg",
        composite_child_axis="pass_fail",
        visible_ui=True,
    )
    other_v1 = EvalTemplateVersion.objects.create_version(
        eval_template=other_parent,
        prompt_messages=[],
        config_snapshot={
            "aggregation_enabled": True,
            "aggregation_function": "min",
            "composite_child_axis": "pass_fail",
            "children": [
                {
                    "child_id": str(sys_eval.id),
                    "child_name": sys_eval.name,
                    "order": 0,
                }
            ],
        },
        criteria="other org v1",
        model="",
        user=user,
        organization=other_org,
        workspace=other_ws,
        make_default=False,
    )

    links_before = _live_links_state(other_parent)
    parent_before = _parent_state(other_parent)
    versions_before = _versions_state(other_parent)

    with pytest.raises(CompositeVersionNotRestorable, match="no longer exists"):
        _call_action(
            action,
            other_parent,
            other_v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    assert _live_links_state(other_parent) == links_before
    assert _parent_state(other_parent) == parent_before
    assert _versions_state(other_parent) == versions_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_refuses_non_composite_and_soft_deleted_parent_without_writing(
    organization, workspace, user, action
):
    child = _make_child(organization, workspace, name="single-child-for-target")
    single_target = _make_child(organization, workspace, name="single-target-eval")
    single_v1 = EvalTemplateVersion.objects.create_version(
        eval_template=single_target,
        prompt_messages=[],
        config_snapshot={
            "aggregation_enabled": True,
            "aggregation_function": "min",
            "composite_child_axis": "pass_fail",
            "children": [
                {
                    "child_id": str(child.id),
                    "child_name": child.name,
                    "order": 0,
                }
            ],
        },
        criteria="single v1",
        model="",
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=False,
    )

    with pytest.raises(CompositeVersionNotRestorable, match="no longer exists"):
        _call_action(
            action,
            single_target,
            single_v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )
    assert CompositeEvalChild.all_objects.filter(parent=single_target).count() == 0

    data = _make_composite_with_two_versions(organization, workspace, user)
    deleted_parent, deleted_parent_v1 = data["parent"], data["v1"]
    EvalTemplate.all_objects.filter(pk=deleted_parent.pk).update(deleted=True)

    with pytest.raises(CompositeVersionNotRestorable, match="no longer exists"):
        _call_action(
            action,
            deleted_parent,
            deleted_parent_v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_canonicalizes_non_canonical_child_ids_and_rejects_mixed_case_duplicates(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    child_a, child_b, child_a_v1 = data["child_a"], data["child_b"], data["child_a_v1"]

    snapshot = dict(v1.config_snapshot)
    snapshot["children"] = [
        {
            **snapshot["children"][0],
            "child_id": str(child_a.id).upper(),
            "pinned_version_id": child_a_v1.id.hex,
        },
        {
            **snapshot["children"][1],
            "child_id": child_b.id.hex,
        },
    ]
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    _call_action(
        action,
        parent,
        v1,
        organization=organization,
        scope=Q(workspace=workspace),
        user=user,
    )
    assert _live_links_state(parent) == [
        (str(child_a.id), 0, 2.5, {"temperature": 0.1}, str(child_a_v1.id)),
        (str(child_b.id), 1, 0.5, {"strict": True}, None),
    ]

    dup_snapshot = dict(v1.config_snapshot)
    dup_snapshot["children"] = [
        {"child_id": str(child_a.id), "child_name": child_a.name, "order": 0},
        {"child_id": str(child_a.id).upper(), "child_name": child_a.name, "order": 1},
    ]
    v1.config_snapshot = dup_snapshot
    v1.save(update_fields=["config_snapshot"])

    links_before = _live_links_state(parent)
    with pytest.raises(
        CompositeVersionNotRestorable, match="does not record its evaluators"
    ):
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )
    assert _live_links_state(parent) == links_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
@pytest.mark.parametrize(
    "bad_entry_patch",
    [
        {"config": ["not-a-dict"]},
        {"config": "not-a-dict"},
        {"weight": "heavy"},
        {"weight": True},
    ],
    ids=["list_config", "str_config", "str_weight", "bool_weight"],
)
def test_refuses_malformed_child_config_or_weight_before_writes(
    organization, workspace, user, action, bad_entry_patch
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    snapshot = dict(v1.config_snapshot)
    snapshot["children"] = [
        {**snapshot["children"][0], **bad_entry_patch},
        dict(snapshot["children"][1]),
    ]
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable):
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


@pytest.mark.parametrize("bad_weight", [float("nan"), float("inf"), float("-inf")])
def test_refuses_non_finite_weight_before_writes(
    organization, workspace, user, bad_weight, monkeypatch
):
    from django.db.models.query import QuerySet

    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    bad_snap = dict(v1.config_snapshot)
    bad_snap["children"] = [
        {**bad_snap["children"][0], "weight": bad_weight},
        dict(bad_snap["children"][1]),
    ]
    v1.config_snapshot = bad_snap
    real_first = QuerySet.first

    def _first_with_non_finite_weight(qs):
        obj = real_first(qs)
        if isinstance(obj, EvalTemplateVersion) and obj.pk == v1.pk:
            obj.config_snapshot = bad_snap
        return obj

    monkeypatch.setattr(QuerySet, "first", _first_with_non_finite_weight)

    links_before = _live_links_state(parent)
    with pytest.raises(CompositeVersionNotRestorable):
        set_composite_default(
            parent,
            v1,
            organization=organization,
            user_child_scope=Q(workspace=workspace),
        )
    assert _live_links_state(parent) == links_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_refuses_overlong_version_criteria_before_writes(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    v1.criteria = "x" * 1001
    v1.save(update_fields=["criteria"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable):
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


def test_whitespace_only_child_name_falls_back_to_child_id_in_refusal(
    organization, workspace, user
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    child_b = data["child_b"]
    EvalTemplate.all_objects.filter(pk=child_b.pk).update(deleted=True)

    snapshot = dict(v1.config_snapshot)
    snapshot["children"] = [
        dict(snapshot["children"][0]),
        {**snapshot["children"][1], "child_name": "   \t\n  "},
    ]
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    with pytest.raises(CompositeVersionNotRestorable) as exc_info:
        set_composite_default(
            parent,
            v1,
            organization=organization,
            user_child_scope=Q(workspace=workspace),
        )

    msg = str(exc_info.value)
    assert "''" not in msg
    assert str(child_b.id) in msg


@pytest.mark.parametrize("action", ["set_default", "restore"])
@pytest.mark.parametrize("bad_axis", [False, 0, [], {}, 123])
def test_refuses_non_string_composite_child_axis_including_falsy_values(
    organization, workspace, user, action, bad_axis
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    snapshot = dict(v1.config_snapshot)
    snapshot["composite_child_axis"] = bad_axis
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable):
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
@pytest.mark.parametrize("bad_pin", [False, 0, [], {}, 123])
def test_refuses_non_string_pinned_version_id_including_falsy_values(
    organization, workspace, user, action, bad_pin
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    snapshot = dict(v1.config_snapshot)
    snapshot["children"] = [
        {**snapshot["children"][0], "pinned_version_id": bad_pin},
        dict(snapshot["children"][1]),
    ]
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable):
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_actions_succeed_when_parent_has_null_workspace(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    EvalTemplate.no_workspace_objects.filter(pk=parent.pk).update(workspace=None)
    parent.refresh_from_db()
    assert parent.workspace_id is None

    _call_action(
        action,
        parent,
        v1,
        organization=organization,
        scope=Q(workspace=workspace),
        user=user,
    )

    parent.refresh_from_db()
    default_ver = EvalTemplateVersion.objects.get_default(parent)
    assert default_ver is not None
    if action == "set_default":
        assert default_ver.id == v1.id
    else:
        assert default_ver.version_number == 3


@pytest.mark.parametrize("action", ["set_default", "restore"])
@pytest.mark.parametrize("bad_order", [10**18, 2**31, -(2**31) - 1])
def test_refuses_out_of_range_integer_order_before_writes(
    organization, workspace, user, action, bad_order
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    snapshot = dict(v1.config_snapshot)
    snapshot["children"] = [
        {**snapshot["children"][0], "order": bad_order},
        dict(snapshot["children"][1]),
    ]
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable):
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
@pytest.mark.parametrize("bad_weight", [10**400, -(10**400)])
def test_refuses_overflowing_integer_weight_before_writes(
    organization, workspace, user, action, bad_weight
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    snapshot = dict(v1.config_snapshot)
    snapshot["children"] = [
        {**snapshot["children"][0], "weight": bad_weight},
        dict(snapshot["children"][1]),
    ]
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable):
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_crafted_pin_mentioning_sibling_child_id_names_the_actual_failing_child(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1, child_a = data["parent"], data["v1"], data["child_a"]
    snapshot = dict(v1.config_snapshot)
    snapshot["children"] = [
        {
            **snapshot["children"][0],
            "child_name": "FIRST-EVAL",
            "pinned_version_id": None,
        },
        {
            **snapshot["children"][1],
            "child_name": "SECOND-EVAL",
            "pinned_version_id": f"x child template {child_a.id}",
        },
    ]
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    links_before = _live_links_state(parent)
    parent_before = _parent_state(parent)
    versions_before = _versions_state(parent)

    with pytest.raises(CompositeVersionNotRestorable) as exc_info:
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    msg = str(exc_info.value)
    assert "SECOND-EVAL" in msg
    assert "FIRST-EVAL" not in msg
    assert _live_links_state(parent) == links_before
    assert _parent_state(parent) == parent_before
    assert _versions_state(parent) == versions_before


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_nested_composite_refusal_names_the_child_evaluator(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    nested = EvalTemplate.no_workspace_objects.create(
        name="nested-composite-target",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="composite",
        eval_type="llm",
        config={},
        visible_ui=True,
    )
    v1.config_snapshot = {
        "aggregation_enabled": True,
        "aggregation_function": "min",
        "composite_child_axis": "pass_fail",
        "children": [
            {
                "child_id": str(nested.id),
                "child_name": nested.name,
                "order": 0,
            }
        ],
    }
    v1.save(update_fields=["config_snapshot"])

    with pytest.raises(CompositeVersionNotRestorable) as exc_info:
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    msg = str(exc_info.value)
    assert "nested-composite-target" in msg
    assert _utf16_units(msg) <= 240


def test_pin_refusal_uses_structured_child_id_without_parsing_error_text(
    organization, workspace, user, monkeypatch
):
    from model_hub.services import composite_versions as cv_module

    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1, child_a, child_b = (
        data["parent"],
        data["v1"],
        data["child_a"],
        data["child_b"],
    )

    with pytest.raises(ValueError) as raw_exc:
        _resolve_child_pinned_versions(
            [str(child_a.id), str(child_b.id)],
            {str(child_b.id): str(uuid.uuid4())},
        )
    assert getattr(raw_exc.value, "child_id", None) == str(child_b.id)

    snapshot = dict(v1.config_snapshot)
    snapshot["children"] = [
        {
            **snapshot["children"][0],
            "child_name": "FIRST-EVAL",
            "pinned_version_id": None,
        },
        {
            **snapshot["children"][1],
            "child_name": "SECOND-EVAL",
            "pinned_version_id": str(uuid.uuid4()),
        },
    ]
    v1.config_snapshot = snapshot
    v1.save(update_fields=["config_snapshot"])

    err_cls = type(raw_exc.value)

    def _raise_different_wording(*_args, **_kwargs):
        raise err_cls("custom wording without child id text", child_id=str(child_b.id))

    monkeypatch.setattr(
        cv_module, "_resolve_child_pinned_versions", _raise_different_wording
    )

    with pytest.raises(CompositeVersionNotRestorable) as exc_info:
        set_composite_default(
            parent,
            v1,
            organization=organization,
            user_child_scope=Q(workspace=workspace),
        )

    msg = str(exc_info.value)
    assert "SECOND-EVAL" in msg
    assert "FIRST-EVAL" not in msg


@pytest.mark.parametrize("action", ["set_default", "restore"])
def test_axis_refusal_preserves_reason_for_300_char_child_name(
    organization, workspace, user, action
):
    data = _make_composite_with_two_versions(organization, workspace, user)
    parent, v1 = data["parent"], data["v1"]
    long_ascii_name = "a" * 300
    EvalTemplate.no_workspace_objects.filter(pk=data["child_b"].pk).update(
        name=long_ascii_name,
        output_type_normalized="percentage",
        config={"output": "score"},
    )

    with pytest.raises(CompositeVersionNotRestorable) as exc_info:
        _call_action(
            action,
            parent,
            v1,
            organization=organization,
            scope=Q(workspace=workspace),
            user=user,
        )

    msg = str(exc_info.value)
    assert "\n" not in msg and "\r" not in msg
    assert _utf16_units(msg) <= 240
    assert "\u2026" in msg
    assert "only accepts Pass/Fail evals." in msg
