"""Tests for the composite evaluator default-mark data migration."""

from __future__ import annotations

import importlib
import json
import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.apps import apps as django_apps
from django.db import OperationalError, connection, connections, migrations, transaction
from django.db.migrations.loader import MigrationLoader
from django.db.models import Q
from django.test.utils import CaptureQueriesContext

from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
)
from model_hub.services.composite_versions import set_composite_default
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_workspace,
    set_workspace_context,
)

MIGRATION_MODULE = "model_hub.migrations.0146_move_composite_default_mark"
EXPECTED_DEPENDENCY = ("model_hub", "0145_automation_rule_destinations_and_receipts")
LOG_PREFIX = "move_composite_default_mark: "

migration = importlib.import_module(MIGRATION_MODULE)


def _uid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _run_migration() -> dict:
    return migration.move_composite_default_mark(
        django_apps, SimpleNamespace(connection=connection)
    )


def _make_child(
    organization,
    workspace,
    *,
    prefix: str = "child",
    owner: str = OwnerChoices.USER.value,
    eval_type: str = "llm",
    output_type_normalized: str = "pass_fail",
    config: dict | None = None,
    template_type: str = "single",
    deleted: bool = False,
) -> EvalTemplate:
    return EvalTemplate.no_workspace_objects.create(
        name=_uid(prefix),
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


def _attach_deleted_child_link(parent: EvalTemplate, organization, workspace) -> None:
    extra_child = _make_child(organization, workspace, prefix="deleted-link-child")
    CompositeEvalChild._base_manager.create(
        parent=parent,
        child=extra_child,
        order=99,
        weight=3.0,
        config={"retired": True},
        deleted=True,
    )


def _make_composite(
    organization,
    workspace,
    *,
    prefix: str = "comp",
    owner: str = OwnerChoices.USER.value,
    deleted: bool = False,
    aggregation_enabled: bool = True,
    aggregation_function: str = "weighted_avg",
    composite_child_axis: str = "pass_fail",
    pass_threshold: float | None = 0.5,
    config: dict | None = None,
    description: str = "live description",
    eval_tags: list[str] | None = None,
    with_deleted_link: bool = True,
) -> EvalTemplate:
    parent = EvalTemplate.no_workspace_objects.create(
        name=_uid(prefix),
        organization=None if owner == OwnerChoices.SYSTEM.value else organization,
        workspace=None if owner == OwnerChoices.SYSTEM.value else workspace,
        owner=owner,
        template_type="composite",
        eval_type="llm",
        config=config if config is not None else {},
        description=description,
        eval_tags=eval_tags if eval_tags is not None else ["live-tag"],
        aggregation_enabled=aggregation_enabled,
        aggregation_function=aggregation_function,
        composite_child_axis=composite_child_axis,
        pass_threshold=pass_threshold,
        visible_ui=True,
        deleted=deleted,
    )
    if with_deleted_link:
        _attach_deleted_child_link(parent, organization, workspace)
    return parent


def _make_version(
    parent: EvalTemplate,
    *,
    version_number: int,
    config_snapshot,
    is_default: bool = False,
    deleted: bool = False,
    pass_threshold: float | None = 0.5,
    criteria: str = "",
    eval_tags: list[str] | None = None,
) -> EvalTemplateVersion:
    return EvalTemplateVersion._base_manager.create(
        eval_template=parent,
        version_number=version_number,
        config_snapshot=config_snapshot,
        is_default=is_default,
        deleted=deleted,
        pass_threshold=pass_threshold,
        criteria=criteria,
        eval_tags=eval_tags,
        organization=parent.organization,
        workspace=parent.workspace,
    )


def _snapshot_for_links(parent: EvalTemplate, links: list[CompositeEvalChild]) -> dict:
    return {
        "aggregation_enabled": parent.aggregation_enabled,
        "aggregation_function": parent.aggregation_function,
        "composite_child_axis": parent.composite_child_axis or "",
        "children": [
            {
                "child_id": str(link.child_id),
                "child_name": link.child.name,
                "order": link.order,
                "weight": link.weight,
                "config": {} if link.config is None else link.config,
                "pinned_version_id": (
                    str(link.pinned_version_id)
                    if link.pinned_version_id is not None
                    else None
                ),
            }
            for link in links
        ],
    }


def _make_movable_sibling(organization, workspace, *, prefix: str = "sibling"):
    child_a = _make_child(organization, workspace, prefix=f"{prefix}-a")
    child_b = _make_child(organization, workspace, prefix=f"{prefix}-b")
    parent = _make_composite(organization, workspace, prefix=prefix)
    link_a = CompositeEvalChild._base_manager.create(
        parent=parent,
        child=child_a,
        order=0,
        weight=1.0,
        config={"mode": "live"},
    )
    link_b = CompositeEvalChild._base_manager.create(
        parent=parent,
        child=child_b,
        order=1,
        weight=2.0,
        config={},
    )
    v1 = _make_version(
        parent,
        version_number=1,
        is_default=True,
        config_snapshot={
            "aggregation_enabled": parent.aggregation_enabled,
            "aggregation_function": parent.aggregation_function,
            "composite_child_axis": parent.composite_child_axis,
            "children": [
                {
                    "child_id": str(child_a.id),
                    "order": 0,
                    "weight": 1.0,
                    "config": {"mode": "old"},
                }
            ],
        },
        pass_threshold=parent.pass_threshold,
    )
    v2 = _make_version(
        parent,
        version_number=2,
        is_default=False,
        config_snapshot=_snapshot_for_links(parent, [link_a, link_b]),
        pass_threshold=parent.pass_threshold,
    )
    return parent, v1, v2


def _assert_sibling_moved(result: dict, sibling, v1, v2) -> None:
    v1.refresh_from_db()
    v2.refresh_from_db()
    assert v1.is_default is False
    assert v2.is_default is True
    assert {
        "composite_id": str(sibling.pk),
        "old_version_id": str(v1.pk),
        "old_version_number": 1,
        "new_version_id": str(v2.pk),
        "new_version_number": 2,
    } in result["moved"]


def _parse_single_warning_json(records: list[logging.LogRecord]) -> dict:
    warning_records = [
        r
        for r in records
        if r.name == MIGRATION_MODULE and r.levelno == logging.WARNING
    ]
    assert len(warning_records) == 1
    message = warning_records[0].getMessage()
    assert message.startswith(LOG_PREFIX)
    return json.loads(message.split(LOG_PREFIX, 1)[1])


@pytest.mark.django_db
def test_1_moves_upward_ignores_soft_deleted_higher_version_and_allows_soft_deleted_pin(
    organization, workspace
):
    child_1 = _make_child(organization, workspace, prefix="c1")
    child_2 = _make_child(organization, workspace, prefix="c2")
    child_1_live_v1 = _make_version(
        child_1,
        version_number=1,
        config_snapshot={"output": "Pass/Fail"},
        is_default=True,
    )

    comp_a = _make_composite(
        organization,
        workspace,
        prefix="comp-a",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        composite_child_axis="pass_fail",
        pass_threshold=0.6,
        description="live-desc-a",
        eval_tags=["live-a"],
    )
    link_a1 = CompositeEvalChild._base_manager.create(
        parent=comp_a,
        child=child_1,
        order=0,
        weight=1.5,
        config={"strict": True},
        pinned_version=child_1_live_v1,
    )
    link_a2 = CompositeEvalChild._base_manager.create(
        parent=comp_a,
        child=child_2,
        order=1,
        weight=2.0,
        config=None,
        pinned_version=None,
    )
    matching_a = _snapshot_for_links(comp_a, [link_a1, link_a2])
    a_v1 = _make_version(
        comp_a,
        version_number=1,
        is_default=True,
        config_snapshot={"children": [{"child_id": str(child_1.id), "order": 0}]},
        pass_threshold=0.6,
    )
    a_v2 = _make_version(
        comp_a,
        version_number=2,
        is_default=False,
        config_snapshot=matching_a,
        pass_threshold=0.6,
        criteria="different-version-desc",
        eval_tags=["different-version-tag"],
    )
    a_v3_deleted = _make_version(
        comp_a,
        version_number=3,
        is_default=False,
        deleted=True,
        config_snapshot=matching_a,
        pass_threshold=0.6,
    )

    # Composite with live link pinned to a soft-deleted child version.
    child_3 = _make_child(organization, workspace, prefix="c3")
    soft_deleted_pin = _make_version(
        child_3,
        version_number=1,
        config_snapshot={"output": "Pass/Fail"},
        is_default=False,
        deleted=True,
    )
    comp_b = _make_composite(
        organization,
        workspace,
        prefix="comp-b",
        pass_threshold=0.7,
    )
    link_b1 = CompositeEvalChild._base_manager.create(
        parent=comp_b,
        child=child_3,
        order=0,
        weight=1.0,
        config={"k": "v"},
        pinned_version=soft_deleted_pin,
    )
    b_v1 = _make_version(
        comp_b,
        version_number=1,
        is_default=True,
        config_snapshot={
            "children": [
                {
                    "child_id": str(child_3.id),
                    "order": 0,
                    "weight": 1.0,
                    "config": {"k": "v"},
                    "pinned_version_id": None,
                }
            ]
        },
        pass_threshold=0.7,
    )
    b_v2 = _make_version(
        comp_b,
        version_number=2,
        is_default=False,
        config_snapshot=_snapshot_for_links(comp_b, [link_b1]),
        pass_threshold=0.7,
    )

    before_links = list(
        CompositeEvalChild._base_manager.filter(parent_id__in=[comp_a.pk, comp_b.pk])
        .order_by("pk")
        .values(
            "pk",
            "parent_id",
            "child_id",
            "order",
            "weight",
            "config",
            "pinned_version_id",
            "deleted",
        )
    )
    before_parents = list(
        EvalTemplate._base_manager.filter(pk__in=[comp_a.pk, comp_b.pk])
        .order_by("pk")
        .values(
            "pk",
            "aggregation_enabled",
            "aggregation_function",
            "composite_child_axis",
            "pass_threshold",
            "description",
            "eval_tags",
        )
    )
    before_snapshots = list(
        EvalTemplateVersion._base_manager.filter(
            eval_template_id__in=[comp_a.pk, comp_b.pk]
        )
        .order_by("pk")
        .values(
            "pk",
            "config_snapshot",
            "pass_threshold",
            "criteria",
            "eval_tags",
            "deleted",
        )
    )

    result = _run_migration()

    for ver in (a_v1, a_v2, a_v3_deleted, b_v1, b_v2):
        ver.refresh_from_db()

    assert a_v1.is_default is False
    assert a_v2.is_default is True
    assert a_v3_deleted.is_default is False
    assert b_v1.is_default is False
    assert b_v2.is_default is True

    assert result["moved_count"] == 2
    assert result["already_true_count"] == 0
    assert result["no_version_equals_count"] == 0
    assert result["no_version_equals"] == []
    assert result["could_not_be_compared"] == []
    assert result["moved"] == sorted(
        [
            {
                "composite_id": str(comp_a.pk),
                "old_version_id": str(a_v1.pk),
                "old_version_number": 1,
                "new_version_id": str(a_v2.pk),
                "new_version_number": 2,
            },
            {
                "composite_id": str(comp_b.pk),
                "old_version_id": str(b_v1.pk),
                "old_version_number": 1,
                "new_version_id": str(b_v2.pk),
                "new_version_number": 2,
            },
        ],
        key=lambda item: item["composite_id"],
    )

    assert (
        list(
            CompositeEvalChild._base_manager.filter(
                parent_id__in=[comp_a.pk, comp_b.pk]
            )
            .order_by("pk")
            .values(
                "pk",
                "parent_id",
                "child_id",
                "order",
                "weight",
                "config",
                "pinned_version_id",
                "deleted",
            )
        )
        == before_links
    )
    assert (
        list(
            EvalTemplate._base_manager.filter(pk__in=[comp_a.pk, comp_b.pk])
            .order_by("pk")
            .values(
                "pk",
                "aggregation_enabled",
                "aggregation_function",
                "composite_child_axis",
                "pass_threshold",
                "description",
                "eval_tags",
            )
        )
        == before_parents
    )
    assert (
        list(
            EvalTemplateVersion._base_manager.filter(
                eval_template_id__in=[comp_a.pk, comp_b.pk]
            )
            .order_by("pk")
            .values(
                "pk",
                "config_snapshot",
                "pass_threshold",
                "criteria",
                "eval_tags",
                "deleted",
            )
        )
        == before_snapshots
    )


@pytest.mark.django_db
def test_2_multiple_matching_live_versions_moves_to_highest_equal_not_top(
    organization, workspace
):
    child = _make_child(organization, workspace, prefix="multi-child")
    parent = _make_composite(organization, workspace, prefix="multi-comp")
    link = CompositeEvalChild._base_manager.create(
        parent=parent, child=child, order=0, weight=1.0, config={"x": 1}
    )
    matching = _snapshot_for_links(parent, [link])
    non_matching = {
        **matching,
        "children": [
            {"child_id": str(child.id), "order": 0, "weight": 9.0, "config": {"x": 1}}
        ],
    }

    v1 = _make_version(
        parent, version_number=1, is_default=True, config_snapshot=non_matching
    )
    v2 = _make_version(
        parent, version_number=2, is_default=False, config_snapshot=matching
    )
    v3 = _make_version(
        parent, version_number=3, is_default=False, config_snapshot=non_matching
    )
    v4 = _make_version(
        parent, version_number=4, is_default=False, config_snapshot=matching
    )
    # Non-equal column save sitting above the highest equal live version V4.
    v5_column_save = _make_version(
        parent,
        version_number=5,
        is_default=False,
        config_snapshot={"output": "Pass/Fail", "model": "turing_large"},
    )
    v6_deleted_match = _make_version(
        parent,
        version_number=6,
        is_default=False,
        deleted=True,
        config_snapshot=matching,
    )

    result = _run_migration()

    for ver in (v1, v2, v3, v4, v5_column_save, v6_deleted_match):
        ver.refresh_from_db()

    assert v1.is_default is False
    assert v2.is_default is False
    assert v3.is_default is False
    assert v4.is_default is True
    assert v5_column_save.is_default is False
    assert v6_deleted_match.is_default is False
    assert result["moved_count"] == 1
    assert result["moved"] == [
        {
            "composite_id": str(parent.pk),
            "old_version_id": str(v1.pk),
            "old_version_number": 1,
            "new_version_id": str(v4.pk),
            "new_version_number": 4,
        }
    ]


@pytest.mark.django_db
def test_3_marked_already_equals_with_column_save_on_top_two_variants(
    organization, workspace
):
    child_a = _make_child(organization, workspace, prefix="col-a")
    child_b = _make_child(organization, workspace, prefix="col-b")
    other_child = _make_child(organization, workspace, prefix="col-other")

    # Variant (a): parent.config has no children key.
    comp_a = _make_composite(
        organization,
        workspace,
        prefix="already-a",
        config={"output": "Pass/Fail", "prompt_note": "keep"},
    )
    link_a = CompositeEvalChild._base_manager.create(
        parent=comp_a, child=child_a, order=0, weight=1.0, config={}
    )
    a_v1 = _make_version(
        comp_a,
        version_number=1,
        is_default=True,
        config_snapshot=_snapshot_for_links(comp_a, [link_a]),
    )
    a_v2 = _make_version(
        comp_a,
        version_number=2,
        is_default=False,
        config_snapshot={**comp_a.config, "model": "turing_large"},
    )

    # Variant (b): parent.config has a children list differing from live links.
    comp_b = _make_composite(
        organization,
        workspace,
        prefix="already-b",
        config={
            "children": [{"child_id": str(other_child.id), "order": 0, "weight": 1.0}]
        },
    )
    link_b = CompositeEvalChild._base_manager.create(
        parent=comp_b, child=child_b, order=0, weight=1.0, config={}
    )
    b_v1 = _make_version(
        comp_b,
        version_number=1,
        is_default=True,
        config_snapshot=_snapshot_for_links(comp_b, [link_b]),
    )
    b_v2 = _make_version(
        comp_b,
        version_number=2,
        is_default=False,
        config_snapshot={**comp_b.config, "model": "turing_large"},
    )

    sibling, sib_v1, sib_v2 = _make_movable_sibling(organization, workspace)

    result = _run_migration()

    for ver in (a_v1, a_v2, b_v1, b_v2):
        ver.refresh_from_db()

    assert a_v1.is_default is True
    assert a_v2.is_default is False
    assert b_v1.is_default is True
    assert b_v2.is_default is False
    _assert_sibling_moved(result, sibling, sib_v1, sib_v2)
    assert result["moved_count"] == 1
    assert result["already_true_count"] == 2
    assert result["no_version_equals_count"] == 0


@pytest.mark.django_db
def test_4_marked_differs_no_higher_equal_and_zero_live_links(organization, workspace):
    child_live = _make_child(organization, workspace, prefix="noeq-live")
    child_other = _make_child(organization, workspace, prefix="noeq-other")

    # Variant (a): live links exist, marked V1 and higher V2 both differ.
    comp_a = _make_composite(organization, workspace, prefix="noeq-a")
    CompositeEvalChild._base_manager.create(
        parent=comp_a, child=child_live, order=0, weight=1.0, config={}
    )
    a_v1 = _make_version(
        comp_a,
        version_number=1,
        is_default=True,
        config_snapshot={"children": [{"child_id": str(child_other.id), "order": 0}]},
    )
    a_v2 = _make_version(
        comp_a,
        version_number=2,
        is_default=False,
        config_snapshot={
            "children": [{"child_id": str(child_live.id), "order": 0, "weight": 5.0}]
        },
    )

    # Variant (b): zero live links (only soft-deleted link attached by fixture).
    comp_b = _make_composite(organization, workspace, prefix="noeq-zero-links")
    b_v1 = _make_version(
        comp_b,
        version_number=1,
        is_default=True,
        config_snapshot={"children": []},
    )
    b_v2 = _make_version(
        comp_b,
        version_number=2,
        is_default=False,
        config_snapshot={"children": []},
    )

    sibling, sib_v1, sib_v2 = _make_movable_sibling(organization, workspace)

    result = _run_migration()

    for ver in (a_v1, a_v2, b_v1, b_v2):
        ver.refresh_from_db()

    assert a_v1.is_default is True
    assert a_v2.is_default is False
    assert b_v1.is_default is True
    assert b_v2.is_default is False
    _assert_sibling_moved(result, sibling, sib_v1, sib_v2)
    assert result["moved_count"] == 1
    assert result["already_true_count"] == 0
    assert result["no_version_equals_count"] == 2
    assert set(result["no_version_equals"]) == {str(comp_a.pk), str(comp_b.pk)}


@pytest.mark.django_db
def test_5_only_matching_version_below_marked_never_moves_backward(
    organization, workspace
):
    child = _make_child(organization, workspace, prefix="fwd-child")
    parent = _make_composite(organization, workspace, prefix="fwd-comp")
    link = CompositeEvalChild._base_manager.create(
        parent=parent, child=child, order=0, weight=1.0, config={}
    )
    v1_matches = _make_version(
        parent,
        version_number=1,
        is_default=False,
        config_snapshot=_snapshot_for_links(parent, [link]),
    )
    v2_marked_differs = _make_version(
        parent,
        version_number=2,
        is_default=True,
        config_snapshot={
            "children": [{"child_id": str(child.id), "order": 0, "weight": 3.0}]
        },
    )

    sibling, sib_v1, sib_v2 = _make_movable_sibling(organization, workspace)

    result = _run_migration()

    v1_matches.refresh_from_db()
    v2_marked_differs.refresh_from_db()

    assert v1_matches.is_default is False
    assert v2_marked_differs.is_default is True
    _assert_sibling_moved(result, sibling, sib_v1, sib_v2)
    assert result["moved_count"] == 1
    assert result["already_true_count"] == 0
    assert result["no_version_equals_count"] == 1
    assert result["no_version_equals"] == [str(parent.pk)]


@pytest.mark.django_db
def test_6_out_of_scope_records_untouched_and_absent_from_all_counts(
    organization, workspace
):
    child = _make_child(organization, workspace, prefix="oos-child")

    # (a) Single evaluator with mark on V1 and newer V2 on top.
    single = _make_child(organization, workspace, prefix="oos-single")
    single_v1 = _make_version(
        single,
        version_number=1,
        is_default=True,
        config_snapshot={"output": "Pass/Fail"},
    )
    single_v2 = _make_version(
        single,
        version_number=2,
        is_default=False,
        config_snapshot={"output": "Pass/Fail"},
    )

    # (b) System-owned composite.
    sys_comp = _make_composite(
        organization, workspace, prefix="oos-system", owner=OwnerChoices.SYSTEM.value
    )
    sys_link = CompositeEvalChild._base_manager.create(
        parent=sys_comp, child=child, order=0, weight=1.0, config={}
    )
    sys_v1 = _make_version(
        sys_comp, version_number=1, is_default=True, config_snapshot={"children": []}
    )
    sys_v2 = _make_version(
        sys_comp,
        version_number=2,
        is_default=False,
        config_snapshot=_snapshot_for_links(sys_comp, [sys_link]),
    )

    # (c) Soft-deleted composite.
    del_comp = _make_composite(
        organization, workspace, prefix="oos-deleted", deleted=True
    )
    del_link = CompositeEvalChild._base_manager.create(
        parent=del_comp, child=child, order=0, weight=1.0, config={}
    )
    del_v1 = _make_version(
        del_comp, version_number=1, is_default=True, config_snapshot={"children": []}
    )
    del_v2 = _make_version(
        del_comp,
        version_number=2,
        is_default=False,
        config_snapshot=_snapshot_for_links(del_comp, [del_link]),
    )

    # (d) Live user composite with no marked version at all.
    unmarked = _make_composite(organization, workspace, prefix="oos-unmarked")
    unmarked_link = CompositeEvalChild._base_manager.create(
        parent=unmarked, child=child, order=0, weight=1.0, config={}
    )
    unmarked_v1 = _make_version(
        unmarked, version_number=1, is_default=False, config_snapshot={"children": []}
    )
    unmarked_v2 = _make_version(
        unmarked,
        version_number=2,
        is_default=False,
        config_snapshot=_snapshot_for_links(unmarked, [unmarked_link]),
    )

    # (e) Live user composite whose only marked version is soft-deleted.
    del_mark = _make_composite(organization, workspace, prefix="oos-delmark")
    del_mark_link = CompositeEvalChild._base_manager.create(
        parent=del_mark, child=child, order=0, weight=1.0, config={}
    )
    del_mark_v1 = _make_version(
        del_mark,
        version_number=1,
        is_default=True,
        deleted=True,
        config_snapshot={"children": []},
    )
    del_mark_v2 = _make_version(
        del_mark,
        version_number=2,
        is_default=False,
        deleted=False,
        config_snapshot=_snapshot_for_links(del_mark, [del_mark_link]),
    )

    sibling, sib_v1, sib_v2 = _make_movable_sibling(organization, workspace)

    result = _run_migration()

    for ver in (
        single_v1,
        single_v2,
        sys_v1,
        sys_v2,
        del_v1,
        del_v2,
        unmarked_v1,
        unmarked_v2,
        del_mark_v1,
        del_mark_v2,
    ):
        ver.refresh_from_db()

    assert single_v1.is_default is True
    assert single_v2.is_default is False
    assert sys_v1.is_default is True
    assert sys_v2.is_default is False
    assert del_v1.is_default is True
    assert del_v2.is_default is False
    assert unmarked_v1.is_default is False
    assert unmarked_v2.is_default is False
    assert del_mark_v1.is_default is True
    assert del_mark_v2.is_default is False

    _assert_sibling_moved(result, sibling, sib_v1, sib_v2)
    assert result["moved_count"] == 1
    assert result["already_true_count"] == 0
    assert result["no_version_equals_count"] == 0
    assert result["no_version_equals"] == []
    assert result["could_not_be_compared"] == []
    assert len(result["moved"]) == 1


@pytest.mark.django_db
def test_7_version_equals_what_grades_equal_edge_cases_zero_queries(
    organization, workspace
):
    child_1 = _make_child(organization, workspace, prefix="eq-c1")
    child_2 = _make_child(organization, workspace, prefix="eq-c2")
    soft_deleted_pin = _make_version(
        child_1,
        version_number=1,
        config_snapshot={"output": "Pass/Fail"},
        is_default=False,
        deleted=True,
    )
    parent = _make_composite(
        organization,
        workspace,
        prefix="eq-parent",
        aggregation_enabled=False,
        aggregation_function="min",
        composite_child_axis="",
        pass_threshold=0.7,
    )
    CompositeEvalChild._base_manager.create(
        parent=parent,
        child=child_1,
        order=0,
        weight=1.0,
        config=None,
        pinned_version=soft_deleted_pin,
    )
    CompositeEvalChild._base_manager.create(
        parent=parent,
        child=child_2,
        order=1,
        weight=1.0,
        config=None,
        pinned_version=None,
    )

    # DB-loaded ORM rows using the migration's .only(...) projection.
    v_minimal = _make_version(
        parent,
        version_number=1,
        is_default=True,
        pass_threshold=None,
        config_snapshot={
            "children": [
                {
                    "child_id": str(child_1.id),
                    "order": 0,
                    "pinned_version_id": str(soft_deleted_pin.id),
                },
                {
                    "child_id": str(child_2.id),
                    "order": 1,
                    "weight": 1,
                },
            ]
        },
    )
    v_explicit_none = _make_version(
        parent,
        version_number=2,
        is_default=False,
        pass_threshold=0.7,
        config_snapshot={
            "composite_child_axis": None,
            "children": [
                {
                    "child_id": str(child_1.id),
                    "order": 0,
                    "weight": 1,
                    "config": {},
                    "pinned_version_id": str(soft_deleted_pin.id),
                },
                {
                    "child_id": str(child_2.id),
                    "order": 1,
                    "pinned_version_id": None,
                },
            ],
        },
    )

    loaded_parent = (
        EvalTemplate._base_manager.filter(pk=parent.pk)
        .only(
            "pk",
            "aggregation_enabled",
            "aggregation_function",
            "composite_child_axis",
            "pass_threshold",
        )
        .first()
    )
    loaded_links = list(
        CompositeEvalChild._base_manager.filter(parent_id=parent.pk, deleted=False)
        .only("pk", "child_id", "order", "weight", "config", "pinned_version_id")
        .order_by("order", "pk")
    )
    loaded_v_minimal = (
        EvalTemplateVersion._base_manager.filter(pk=v_minimal.pk)
        .only("pk", "version_number", "is_default", "config_snapshot", "pass_threshold")
        .first()
    )
    loaded_v_explicit_none = (
        EvalTemplateVersion._base_manager.filter(pk=v_explicit_none.pk)
        .only("pk", "version_number", "is_default", "config_snapshot", "pass_threshold")
        .first()
    )

    # Reverse axis case: snapshot "" vs parent None (in-memory).
    reverse_parent = SimpleNamespace(
        aggregation_enabled=True,
        aggregation_function="avg",
        composite_child_axis=None,
        pass_threshold=0.7,
    )
    reverse_link = SimpleNamespace(
        child_id=child_1.id,
        order=0,
        weight=1.0,
        config={},
        pinned_version_id=None,
    )
    reverse_version = SimpleNamespace(
        config_snapshot={
            "composite_child_axis": "",
            "children": [{"child_id": str(child_1.id), "order": 0}],
        },
        pass_threshold=None,
    )

    # Reversed snapshot["children"] order + permuted JSON keys (in-memory).
    reordered_link_cfg_1 = {"b": 2, "a": {"y": 1, "x": 0}}
    reordered_link_cfg_2 = {"z": True, "a": "ok"}
    reordered_snap_cfg_1 = {"a": {"x": 0, "y": 1}, "b": 2}
    reordered_snap_cfg_2 = {"a": "ok", "z": True}
    assert list(reordered_snap_cfg_1.keys()) != list(reordered_link_cfg_1.keys())
    assert list(reordered_snap_cfg_1["a"].keys()) != list(
        reordered_link_cfg_1["a"].keys()
    )
    assert list(reordered_snap_cfg_2.keys()) != list(reordered_link_cfg_2.keys())

    reordered_parent = SimpleNamespace(
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        composite_child_axis="pass_fail",
        pass_threshold=0.5,
    )
    reordered_links = [
        SimpleNamespace(
            child_id=child_1.id,
            order=0,
            weight=1.0,
            config=reordered_link_cfg_1,
            pinned_version_id=None,
        ),
        SimpleNamespace(
            child_id=child_2.id,
            order=1,
            weight=2.0,
            config=reordered_link_cfg_2,
            pinned_version_id=None,
        ),
    ]
    reordered_version = SimpleNamespace(
        config_snapshot={
            "aggregation_enabled": True,
            "aggregation_function": "weighted_avg",
            "composite_child_axis": "pass_fail",
            "children": [
                {
                    "child_id": str(child_2.id),
                    "order": 1,
                    "weight": 2.0,
                    "config": reordered_snap_cfg_2,
                },
                {
                    "child_id": str(child_1.id),
                    "order": 0,
                    "weight": 1.0,
                    "config": reordered_snap_cfg_1,
                },
            ],
        },
        pass_threshold=0.5,
    )

    with CaptureQueriesContext(connection) as ctx:
        assert (
            migration.version_equals_what_grades(
                loaded_parent, loaded_v_minimal, loaded_links
            )
            is True
        )
        assert (
            migration.version_equals_what_grades(
                loaded_parent, loaded_v_explicit_none, loaded_links
            )
            is True
        )
        assert (
            migration.version_equals_what_grades(
                reverse_parent, reverse_version, [reverse_link]
            )
            is True
        )
        assert (
            migration.version_equals_what_grades(
                reordered_parent, reordered_version, reordered_links
            )
            is True
        )

    assert len(ctx) == 0


def test_8_version_equals_what_grades_not_equal_cases():
    c1_id = uuid.uuid4()
    c2_id = uuid.uuid4()
    c3_id = uuid.uuid4()
    pin1_id = uuid.uuid4()
    pin2_id = uuid.uuid4()

    def _base():
        parent = SimpleNamespace(
            aggregation_enabled=True,
            aggregation_function="weighted_avg",
            composite_child_axis="pass_fail",
            pass_threshold=0.6,
        )
        links = [
            SimpleNamespace(
                child_id=c1_id,
                order=0,
                weight=1.5,
                config={"k": 1},
                pinned_version_id=pin1_id,
            ),
            SimpleNamespace(
                child_id=c2_id,
                order=1,
                weight=2.0,
                config={"m": "a"},
                pinned_version_id=None,
            ),
        ]
        snapshot = {
            "aggregation_enabled": True,
            "aggregation_function": "weighted_avg",
            "composite_child_axis": "pass_fail",
            "children": [
                {
                    "child_id": str(c1_id),
                    "order": 0,
                    "weight": 1.5,
                    "config": {"k": 1},
                    "pinned_version_id": str(pin1_id),
                },
                {
                    "child_id": str(c2_id),
                    "order": 1,
                    "weight": 2.0,
                    "config": {"m": "a"},
                    "pinned_version_id": None,
                },
            ],
        }
        version = SimpleNamespace(config_snapshot=snapshot, pass_threshold=0.6)
        return parent, version, links

    # Verify baseline itself is strictly equal before testing mutations.
    base_parent, base_version, base_links = _base()
    assert (
        migration.version_equals_what_grades(base_parent, base_version, base_links)
        is True
    )

    mutations = []

    # 1. order mismatch
    p, v, links = _base()
    v.config_snapshot["children"][0]["order"] = 5
    mutations.append(("order_mismatch", p, v, links))

    # 2. missing order
    p, v, links = _base()
    del v.config_snapshot["children"][0]["order"]
    mutations.append(("missing_order", p, v, links))

    # 3. weight mismatch
    p, v, links = _base()
    v.config_snapshot["children"][0]["weight"] = 9.0
    mutations.append(("weight_mismatch", p, v, links))

    # 4. config mismatch
    p, v, links = _base()
    v.config_snapshot["children"][0]["config"] = {"k": 2}
    mutations.append(("config_mismatch", p, v, links))

    # 5. config bool-vs-int mismatch ({"k": True} vs {"k": 1})
    p, v, links = _base()
    v.config_snapshot["children"][0]["config"] = {"k": True}
    mutations.append(("config_bool_vs_int", p, v, links))

    # 6. explicit weight: None
    p, v, links = _base()
    v.config_snapshot["children"][0]["weight"] = None
    mutations.append(("explicit_null_weight", p, v, links))

    # 7. explicit config: None
    p, v, links = _base()
    v.config_snapshot["children"][0]["config"] = None
    mutations.append(("explicit_null_config", p, v, links))

    # 8. pin set in snapshot vs no pin on link
    p, v, links = _base()
    v.config_snapshot["children"][1]["pinned_version_id"] = str(pin2_id)
    mutations.append(("pin_set_vs_no_pin", p, v, links))

    # 9a. explicit None pin in snapshot vs pin set on link
    p, v, links = _base()
    v.config_snapshot["children"][0]["pinned_version_id"] = None
    mutations.append(("no_pin_none_vs_pin_set", p, v, links))

    # 9b. missing pin key in snapshot vs pin set on link
    p, v, links = _base()
    del v.config_snapshot["children"][0]["pinned_version_id"]
    mutations.append(("no_pin_missing_vs_pin_set", p, v, links))

    # 10. both pins set but different
    p, v, links = _base()
    v.config_snapshot["children"][0]["pinned_version_id"] = str(pin2_id)
    mutations.append(("different_pins", p, v, links))

    # 11. aggregation_enabled mismatch
    p, v, links = _base()
    v.config_snapshot["aggregation_enabled"] = False
    mutations.append(("aggregation_enabled_mismatch", p, v, links))

    # 12. aggregation_function mismatch
    p, v, links = _base()
    v.config_snapshot["aggregation_function"] = "min"
    mutations.append(("aggregation_function_mismatch", p, v, links))

    # 13. composite_child_axis mismatch
    p, v, links = _base()
    v.config_snapshot["composite_child_axis"] = "percentage"
    mutations.append(("composite_child_axis_mismatch", p, v, links))

    # 14a. pass_threshold numeric mismatch
    p, v, links = _base()
    v.pass_threshold = 0.8
    mutations.append(("pass_threshold_mismatch", p, v, links))

    # 14b. non-null version threshold vs parent.pass_threshold=None
    p, v, links = _base()
    p.pass_threshold = None
    mutations.append(("pass_threshold_vs_parent_none", p, v, links))

    # 15. one extra child in snapshot
    p, v, links = _base()
    v.config_snapshot["children"].append(
        {"child_id": str(c3_id), "order": 2, "weight": 1.0, "config": {}}
    )
    mutations.append(("extra_child_in_snapshot", p, v, links))

    # 16. one live link missing from snapshot
    p, v, links = _base()
    v.config_snapshot["children"].pop()
    mutations.append(("live_link_missing_from_snapshot", p, v, links))

    # 17. children: []
    p, v, links = _base()
    v.config_snapshot["children"] = []
    mutations.append(("empty_children", p, v, links))

    # 18. missing children key
    p, v, links = _base()
    del v.config_snapshot["children"]
    mutations.append(("missing_children_key", p, v, links))

    # 19. entry missing child_id
    p, v, links = _base()
    del v.config_snapshot["children"][0]["child_id"]
    mutations.append(("entry_missing_child_id", p, v, links))

    # 20. duplicate child_id
    p, v, links = _base()
    v.config_snapshot["children"][1] = dict(v.config_snapshot["children"][0])
    mutations.append(("duplicate_child_id", p, v, links))

    for case_name, p, v, links in mutations:
        assert migration.version_equals_what_grades(p, v, links) is False, case_name


def test_9_version_equals_what_grades_wrong_types_never_raise():
    c1_id = uuid.uuid4()
    parent = SimpleNamespace(
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        composite_child_axis="pass_fail",
        pass_threshold=0.5,
    )
    links = [
        SimpleNamespace(
            child_id=c1_id,
            order=0,
            weight=1.0,
            config={},
            pinned_version_id=None,
        )
    ]
    cid = str(c1_id)

    bad_cases = [
        ("snapshot_list", [], 0.5),
        ("snapshot_str", "x", 0.5),
        ("snapshot_none", None, 0.5),
        ("children_dict", {"children": {}}, 0.5),
        ("entry_str", {"children": ["x"]}, 0.5),
        ("child_id_int", {"children": [{"child_id": 123, "order": 0}]}, 0.5),
        ("child_id_list", {"children": [{"child_id": [], "order": 0}]}, 0.5),
        ("order_str", {"children": [{"child_id": cid, "order": "0"}]}, 0.5),
        ("order_bool", {"children": [{"child_id": cid, "order": True}]}, 0.5),
        (
            "weight_str",
            {"children": [{"child_id": cid, "order": 0, "weight": "1.0"}]},
            0.5,
        ),
        (
            "weight_bool",
            {"children": [{"child_id": cid, "order": 0, "weight": True}]},
            0.5,
        ),
        (
            "weight_nan",
            {"children": [{"child_id": cid, "order": 0, "weight": float("nan")}]},
            0.5,
        ),
        (
            "weight_inf",
            {"children": [{"child_id": cid, "order": 0, "weight": float("inf")}]},
            0.5,
        ),
        (
            "weight_overflow",
            {"children": [{"child_id": cid, "order": 0, "weight": 10**400}]},
            0.5,
        ),
        (
            "config_list",
            {"children": [{"child_id": cid, "order": 0, "config": []}]},
            0.5,
        ),
        (
            "config_nan",
            {
                "children": [
                    {"child_id": cid, "order": 0, "config": {"x": float("nan")}}
                ]
            },
            0.5,
        ),
        (
            "pin_int",
            {"children": [{"child_id": cid, "order": 0, "pinned_version_id": 123}]},
            0.5,
        ),
        (
            "agg_enabled_str",
            {
                "children": [{"child_id": cid, "order": 0}],
                "aggregation_enabled": "true",
            },
            0.5,
        ),
        (
            "agg_enabled_int",
            {"children": [{"child_id": cid, "order": 0}], "aggregation_enabled": 1},
            0.5,
        ),
        (
            "agg_enabled_none",
            {"children": [{"child_id": cid, "order": 0}], "aggregation_enabled": None},
            0.5,
        ),
        (
            "agg_fn_none",
            {"children": [{"child_id": cid, "order": 0}], "aggregation_function": None},
            0.5,
        ),
        (
            "agg_fn_int",
            {"children": [{"child_id": cid, "order": 0}], "aggregation_function": 123},
            0.5,
        ),
        (
            "axis_int",
            {"children": [{"child_id": cid, "order": 0}], "composite_child_axis": 123},
            0.5,
        ),
        ("threshold_bool", {"children": [{"child_id": cid, "order": 0}]}, True),
        ("threshold_nan", {"children": [{"child_id": cid, "order": 0}]}, float("nan")),
    ]

    for case_name, snapshot, threshold in bad_cases:
        version = SimpleNamespace(config_snapshot=snapshot, pass_threshold=threshold)
        assert migration.version_equals_what_grades(parent, version, links) is False, (
            case_name
        )


@pytest.mark.django_db
def test_10_migration_handles_every_db_storable_wrong_type_version_above_marked(
    organization, workspace
):
    child = _make_child(organization, workspace, prefix="badshape-child")
    parent = _make_composite(organization, workspace, prefix="badshape-comp")
    CompositeEvalChild._base_manager.create(
        parent=parent,
        child=child,
        order=0,
        weight=1.0,
        config={},
        pinned_version=None,
    )
    cid = str(child.id)
    v1 = _make_version(
        parent,
        version_number=1,
        is_default=True,
        config_snapshot={"children": []},
    )

    db_storable_wrong_shapes = [
        [],
        "x",
        {"children": {}},
        {"children": ["x"]},
        {"children": [{"child_id": 123, "order": 0}]},
        {"children": [{"child_id": [], "order": 0}]},
        {"children": [{"child_id": cid, "order": "0"}]},
        {"children": [{"child_id": cid, "order": True}]},
        {"children": [{"child_id": cid, "order": 0, "weight": "1.0"}]},
        {"children": [{"child_id": cid, "order": 0, "weight": True}]},
        {"children": [{"child_id": cid, "order": 0, "config": []}]},
        {"children": [{"child_id": cid, "order": 0, "pinned_version_id": 123}]},
        {"children": [{"child_id": cid, "order": 0}], "aggregation_enabled": "true"},
        {"children": [{"child_id": cid, "order": 0}], "aggregation_enabled": 1},
        {"children": [{"child_id": cid, "order": 0}], "aggregation_enabled": None},
        {"children": [{"child_id": cid, "order": 0}], "aggregation_function": None},
        {"children": [{"child_id": cid, "order": 0}], "aggregation_function": 123},
        {"children": [{"child_id": cid, "order": 0}], "composite_child_axis": 123},
    ]
    for offset, shape in enumerate(db_storable_wrong_shapes, start=2):
        _make_version(
            parent,
            version_number=offset,
            is_default=False,
            config_snapshot=shape,
        )

    sibling, sib_v1, sib_v2 = _make_movable_sibling(organization, workspace)

    result = _run_migration()

    v1.refresh_from_db()
    assert v1.is_default is True
    assert result["no_version_equals"] == [str(parent.pk)]
    assert result["no_version_equals_count"] == 1
    assert result["could_not_be_compared"] == []
    assert result["moved_count"] == 1
    _assert_sibling_moved(result, sibling, sib_v1, sib_v2)


@pytest.mark.django_db
def test_11_last_guard_resilience_and_could_not_be_compared_warning_log(
    organization, workspace, caplog
):
    child = _make_child(organization, workspace, prefix="guard-child")
    parent = _make_composite(organization, workspace, prefix="guard-comp")
    link = CompositeEvalChild._base_manager.create(
        parent=parent, child=child, order=0, weight=1.0, config={}
    )
    v1 = _make_version(
        parent,
        version_number=1,
        is_default=True,
        config_snapshot={"children": []},
    )
    v2_exploding = _make_version(
        parent,
        version_number=2,
        is_default=False,
        config_snapshot=_snapshot_for_links(parent, [link]),
    )
    sibling, sib_v1, sib_v2 = _make_movable_sibling(organization, workspace)

    real_compare = migration.version_equals_what_grades

    def _boom_on_v2(p, ver, links):
        if ver.pk == v2_exploding.pk:
            raise RuntimeError("boom")
        return real_compare(p, ver, links)

    with (
        caplog.at_level(logging.WARNING, logger=MIGRATION_MODULE),
        patch.object(migration, "version_equals_what_grades", side_effect=_boom_on_v2),
    ):
        result = _run_migration()

    v1.refresh_from_db()
    v2_exploding.refresh_from_db()
    assert v1.is_default is True
    assert v2_exploding.is_default is False
    assert result["could_not_be_compared"] == [str(v2_exploding.pk)]
    assert result["no_version_equals"] == [str(parent.pk)]
    assert result["no_version_equals_count"] == 1
    assert result["moved_count"] == 1
    _assert_sibling_moved(result, sibling, sib_v1, sib_v2)

    payload = _parse_single_warning_json(caplog.records)
    assert payload["could_not_be_compared"] == [str(v2_exploding.pk)]
    assert payload == result


@pytest.mark.django_db
def test_12_idempotency_second_run_moves_nothing(organization, workspace):
    parent, v1, v2 = _make_movable_sibling(organization, workspace, prefix="idem")

    first = _run_migration()
    second = _run_migration()

    v1.refresh_from_db()
    v2.refresh_from_db()
    assert v1.is_default is False
    assert v2.is_default is True
    assert first["moved_count"] == 1
    assert first["already_true_count"] == 0
    assert second["moved_count"] == 0
    assert second["moved"] == []
    assert second["already_true_count"] == 1
    assert second["no_version_equals_count"] == 0
    assert second["no_version_equals"] == []
    assert second["could_not_be_compared"] == []


@pytest.mark.django_db
def test_13_single_post_loop_canonical_json_warning_log(
    organization, workspace, caplog
):
    comp_move, move_v1, move_v2 = _make_movable_sibling(
        organization, workspace, prefix="log-move"
    )

    child_ok = _make_child(organization, workspace, prefix="log-ok-child")
    comp_ok = _make_composite(organization, workspace, prefix="log-ok")
    link_ok = CompositeEvalChild._base_manager.create(
        parent=comp_ok, child=child_ok, order=0, weight=1.0, config={}
    )
    _make_version(
        comp_ok,
        version_number=1,
        is_default=True,
        config_snapshot=_snapshot_for_links(comp_ok, [link_ok]),
    )

    child_none = _make_child(organization, workspace, prefix="log-none-child")
    comp_none = _make_composite(organization, workspace, prefix="log-none")
    CompositeEvalChild._base_manager.create(
        parent=comp_none, child=child_none, order=0, weight=1.0, config={}
    )
    _make_version(
        comp_none, version_number=1, is_default=True, config_snapshot={"children": []}
    )
    _make_version(
        comp_none, version_number=2, is_default=False, config_snapshot={"children": []}
    )

    with caplog.at_level(logging.WARNING, logger=MIGRATION_MODULE):
        result = _run_migration()

    payload = _parse_single_warning_json(caplog.records)
    assert payload == {
        "already_true_count": 1,
        "could_not_be_compared": [],
        "moved": [
            {
                "composite_id": str(comp_move.pk),
                "new_version_id": str(move_v2.pk),
                "new_version_number": 2,
                "old_version_id": str(move_v1.pk),
                "old_version_number": 1,
            }
        ],
        "moved_count": 1,
        "no_version_equals": [str(comp_none.pk)],
        "no_version_equals_count": 1,
    }
    assert payload == result


def test_14_migration_class_metadata_and_safety():
    assert migration.Migration.atomic is False
    assert migration.Migration.dependencies == [EXPECTED_DEPENDENCY]
    assert len(migration.Migration.operations) == 1
    op = migration.Migration.operations[0]
    assert isinstance(op, migrations.RunPython)
    assert op.atomic is False
    assert op.code is migration.move_composite_default_mark
    assert op.reverse_code is migrations.RunPython.noop
    assert set(migration.UPDATE_SAFETY["tables"]) == {
        f"postgres:{model._meta.db_table}"
        for model in (EvalTemplate, EvalTemplateVersion, CompositeEvalChild)
    }


@pytest.mark.django_db
def test_15_tie_in_with_set_composite_default_minimal_snapshot(organization, workspace):
    child = _make_child(
        organization,
        workspace,
        prefix="tiein-child",
        eval_type="llm",
        output_type_normalized="pass_fail",
    )
    parent = _make_composite(
        organization,
        workspace,
        prefix="tiein-comp",
        aggregation_enabled=False,
        aggregation_function="avg",
        composite_child_axis="pass_fail",
        pass_threshold=0.75,
    )
    CompositeEvalChild._base_manager.create(
        parent=parent,
        child=child,
        order=0,
        weight=2.5,
        config={"stale": True},
    )
    _make_version(
        parent,
        version_number=1,
        is_default=True,
        config_snapshot={
            "children": [{"child_id": str(child.id), "order": 0, "weight": 2.5}]
        },
        pass_threshold=0.75,
    )
    minimal_v2 = _make_version(
        parent,
        version_number=2,
        is_default=False,
        config_snapshot={"children": [{"child_id": str(child.id), "order": 0}]},
        pass_threshold=None,
    )

    set_composite_default(
        parent,
        minimal_v2,
        organization=organization,
        user_child_scope=Q(),
    )

    parent.refresh_from_db()
    minimal_v2.refresh_from_db()
    live_links = list(
        CompositeEvalChild._base_manager.filter(parent_id=parent.pk, deleted=False)
        .only("pk", "child_id", "order", "weight", "config", "pinned_version_id")
        .order_by("order", "pk")
    )

    with CaptureQueriesContext(connection) as ctx:
        assert (
            migration.version_equals_what_grades(parent, minimal_v2, live_links) is True
        )
    assert len(ctx) == 0

    result = _run_migration()
    assert result["moved_count"] == 0
    assert result["already_true_count"] == 1
    assert result["no_version_equals_count"] == 0


@pytest.mark.django_db
def test_16_workspace_context_isolation_and_lock_timeout(organization, workspace, user):
    assert workspace.is_default is True
    other_ws = Workspace.objects.create(
        name=_uid("other-ws"),
        organization=organization,
        is_default=False,
        created_by=user,
    )
    comp, v1, v2 = _make_movable_sibling(organization, other_ws, prefix="other-ws-comp")

    set_workspace_context(workspace=workspace, organization=organization)
    try:
        assert get_current_workspace() == workspace
        assert EvalTemplate.objects.filter(pk=comp.pk).exists() is False

        with CaptureQueriesContext(connection) as ctx:
            result = _run_migration()
    finally:
        clear_workspace_context()

    v1.refresh_from_db()
    v2.refresh_from_db()
    assert v1.is_default is False
    assert v2.is_default is True
    assert result["moved_count"] == 1
    assert result["moved"][0]["composite_id"] == str(comp.pk)

    sqls = [entry["sql"] for entry in ctx]
    assert any("SET LOCAL lock_timeout = '20s'" in sql for sql in sqls)
    lock_sqls = [sql for sql in sqls if "FOR NO KEY UPDATE" in sql.upper()]
    assert len(lock_sqls) == 1
    assert "created_at" not in lock_sqls[0].lower()


@pytest.mark.django_db
def test_17_marked_compare_exception_fails_closed_without_moving(
    organization, workspace, caplog
):
    child = _make_child(organization, workspace, prefix="marked-err-child")
    parent = _make_composite(organization, workspace, prefix="marked-err-comp")
    link = CompositeEvalChild._base_manager.create(
        parent=parent, child=child, order=0, weight=1.0, config={}
    )
    v1_exploding = _make_version(
        parent,
        version_number=1,
        is_default=True,
        config_snapshot={"children": []},
    )
    v2_matches = _make_version(
        parent,
        version_number=2,
        is_default=False,
        config_snapshot=_snapshot_for_links(parent, [link]),
    )
    sibling, sib_v1, sib_v2 = _make_movable_sibling(
        organization, workspace, prefix="marked-err-sib"
    )

    real_compare = migration.version_equals_what_grades

    def _boom_on_marked(p, ver, links):
        if ver.pk == v1_exploding.pk:
            raise RuntimeError("boom")
        return real_compare(p, ver, links)

    with (
        caplog.at_level(logging.WARNING, logger=MIGRATION_MODULE),
        patch.object(
            migration, "version_equals_what_grades", side_effect=_boom_on_marked
        ),
    ):
        result = _run_migration()

    v1_exploding.refresh_from_db()
    v2_matches.refresh_from_db()
    assert v1_exploding.is_default is True
    assert v2_matches.is_default is False
    assert result["could_not_be_compared"] == [str(v1_exploding.pk)]
    assert result["no_version_equals"] == []
    assert result["no_version_equals_count"] == 0
    assert result["already_true_count"] == 0
    assert result["moved_count"] == 1
    _assert_sibling_moved(result, sibling, sib_v1, sib_v2)

    payload = _parse_single_warning_json(caplog.records)
    assert payload == result


@pytest.mark.django_db
def test_18_higher_candidate_compare_exception_fails_closed_over_lower_match(
    organization, workspace, caplog
):
    child = _make_child(organization, workspace, prefix="cand-err-child")
    parent = _make_composite(organization, workspace, prefix="cand-err-comp")
    link = CompositeEvalChild._base_manager.create(
        parent=parent, child=child, order=0, weight=1.0, config={}
    )
    matching = _snapshot_for_links(parent, [link])
    v1_marked = _make_version(
        parent,
        version_number=1,
        is_default=True,
        config_snapshot={"children": []},
    )
    v2_matches = _make_version(
        parent,
        version_number=2,
        is_default=False,
        config_snapshot=matching,
    )
    v3_exploding = _make_version(
        parent,
        version_number=3,
        is_default=False,
        config_snapshot=matching,
    )
    sibling, sib_v1, sib_v2 = _make_movable_sibling(
        organization, workspace, prefix="cand-err-sib"
    )

    real_compare = migration.version_equals_what_grades

    def _boom_on_v3(p, ver, links):
        if ver.pk == v3_exploding.pk:
            raise RuntimeError("boom")
        return real_compare(p, ver, links)

    with (
        caplog.at_level(logging.WARNING, logger=MIGRATION_MODULE),
        patch.object(migration, "version_equals_what_grades", side_effect=_boom_on_v3),
    ):
        result = _run_migration()

    for ver in (v1_marked, v2_matches, v3_exploding):
        ver.refresh_from_db()
    assert v1_marked.is_default is True
    assert v2_matches.is_default is False
    assert v3_exploding.is_default is False
    assert result["could_not_be_compared"] == [str(v3_exploding.pk)]
    assert result["no_version_equals"] == [str(parent.pk)]
    assert result["no_version_equals_count"] == 1
    assert result["already_true_count"] == 0
    assert result["moved_count"] == 1
    _assert_sibling_moved(result, sibling, sib_v1, sib_v2)

    payload = _parse_single_warning_json(caplog.records)
    assert payload == result


@pytest.mark.django_db(transaction=True)
def test_19_lock_timeout_raises_preserves_prior_logs_progress_and_retries(
    organization, workspace, caplog
):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row lock modes")

    pairs = sorted(
        [
            _make_movable_sibling(organization, workspace, prefix=f"lock-{idx}")
            for idx in range(2)
        ],
        key=lambda item: item[0].pk,
    )
    (first_comp, first_v1, first_v2), (locked_comp, locked_v1, locked_v2) = pairs

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def _hold_row_lock():
        try:
            with transaction.atomic():
                row = (
                    EvalTemplate._base_manager.select_for_update()
                    .filter(pk=locked_comp.pk)
                    .order_by()
                    .first()
                )
                assert row is not None
                lock_acquired.set()
                release_lock.wait(timeout=15)
        finally:
            connections.close_all()

    lock_timeout_calls: list[str] = []

    def _shorten_lock_timeout(execute, sql, params, many, context):
        if "SET LOCAL lock_timeout = '20s'" in sql:
            lock_timeout_calls.append(sql)
            return execute("SET LOCAL lock_timeout = '200ms'", params, many, context)
        return execute(sql, params, many, context)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_hold_row_lock)
        try:
            assert lock_acquired.wait(timeout=10)
            with (
                caplog.at_level(logging.WARNING, logger=MIGRATION_MODULE),
                connection.execute_wrapper(_shorten_lock_timeout),
                pytest.raises(OperationalError) as exc_info,
            ):
                _run_migration()

            cause = exc_info.value.__cause__
            code = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
            assert code == "55P03"
            assert len(lock_timeout_calls) == 2
            for ver in (first_v1, first_v2, locked_v1, locked_v2):
                ver.refresh_from_db()
            assert first_v1.is_default is False
            assert first_v2.is_default is True
            assert locked_v1.is_default is True
            assert locked_v2.is_default is False

            payload = _parse_single_warning_json(caplog.records)
            assert payload == {
                "already_true_count": 0,
                "could_not_be_compared": [],
                "moved": [
                    {
                        "composite_id": str(first_comp.pk),
                        "new_version_id": str(first_v2.pk),
                        "new_version_number": 2,
                        "old_version_id": str(first_v1.pk),
                        "old_version_number": 1,
                    }
                ],
                "moved_count": 1,
                "no_version_equals": [],
                "no_version_equals_count": 0,
            }
        finally:
            release_lock.set()
            future.result(timeout=10)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=MIGRATION_MODULE):
        rerun = _run_migration()

    for ver in (first_v1, first_v2, locked_v1, locked_v2):
        ver.refresh_from_db()
    assert first_v1.is_default is False
    assert first_v2.is_default is True
    assert locked_v1.is_default is False
    assert locked_v2.is_default is True
    assert rerun["moved_count"] == 1
    assert rerun["already_true_count"] == 1
    assert rerun["no_version_equals_count"] == 0
    assert rerun["no_version_equals"] == []
    assert rerun["could_not_be_compared"] == []
    _assert_sibling_moved(rerun, locked_comp, locked_v1, locked_v2)
    assert _parse_single_warning_json(caplog.records) == rerun


@pytest.mark.django_db(transaction=True)
def test_20_operational_error_reraises_while_prior_commit_and_log_persist(
    organization, workspace, caplog
):
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row lock modes")

    pairs = sorted(
        [
            _make_movable_sibling(organization, workspace, prefix=f"operr-{idx}")
            for idx in range(2)
        ],
        key=lambda item: item[0].pk,
    )
    (first_comp, first_v1, first_v2), (_second_comp, second_v1, second_v2) = pairs

    lock_attempts = 0

    def _fail_second_lock(execute, sql, params, many, context):
        nonlocal lock_attempts
        if "FOR NO KEY UPDATE" in sql.upper():
            lock_attempts += 1
            if lock_attempts == 2:
                raise OperationalError("connection reset by peer")
        return execute(sql, params, many, context)

    with (
        caplog.at_level(logging.WARNING, logger=MIGRATION_MODULE),
        connection.execute_wrapper(_fail_second_lock),
        pytest.raises(OperationalError, match="connection reset by peer"),
    ):
        _run_migration()

    for ver in (first_v1, first_v2, second_v1, second_v2):
        ver.refresh_from_db()
    assert first_v1.is_default is False
    assert first_v2.is_default is True
    assert second_v1.is_default is True
    assert second_v2.is_default is False

    payload = _parse_single_warning_json(caplog.records)
    assert payload == {
        "already_true_count": 0,
        "could_not_be_compared": [],
        "moved": [
            {
                "composite_id": str(first_comp.pk),
                "new_version_id": str(first_v2.pk),
                "new_version_number": 2,
                "old_version_id": str(first_v1.pk),
                "old_version_number": 1,
            }
        ],
        "moved_count": 1,
        "no_version_equals": [],
        "no_version_equals_count": 0,
    }


@pytest.mark.django_db
def test_21_runs_against_historical_project_state_apps(organization, workspace):
    movable, move_v1, move_v2 = _make_movable_sibling(
        organization, workspace, prefix="hist-move"
    )

    child_ok = _make_child(organization, workspace, prefix="hist-ok-child")
    comp_ok = _make_composite(organization, workspace, prefix="hist-ok")
    link_ok = CompositeEvalChild._base_manager.create(
        parent=comp_ok, child=child_ok, order=0, weight=1.0, config={}
    )
    ok_v1 = _make_version(
        comp_ok,
        version_number=1,
        is_default=True,
        config_snapshot=_snapshot_for_links(comp_ok, [link_ok]),
    )

    historical_apps = (
        MigrationLoader(connection).project_state([EXPECTED_DEPENDENCY]).apps
    )
    assert historical_apps.get_model("model_hub", "EvalTemplate") is not EvalTemplate
    assert (
        historical_apps.get_model("model_hub", "EvalTemplateVersion")
        is not EvalTemplateVersion
    )
    assert (
        historical_apps.get_model("model_hub", "CompositeEvalChild")
        is not CompositeEvalChild
    )

    result = migration.move_composite_default_mark(
        historical_apps, SimpleNamespace(connection=connection)
    )

    move_v1.refresh_from_db()
    move_v2.refresh_from_db()
    ok_v1.refresh_from_db()
    assert move_v1.is_default is False
    assert move_v2.is_default is True
    assert ok_v1.is_default is True
    _assert_sibling_moved(result, movable, move_v1, move_v2)
    assert result["moved_count"] == 1
    assert result["already_true_count"] == 1
    assert result["no_version_equals_count"] == 0
    assert result["could_not_be_compared"] == []
