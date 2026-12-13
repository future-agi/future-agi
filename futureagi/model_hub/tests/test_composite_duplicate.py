"""Composite evaluator duplication API, atomicity, concurrency, and scaling tests."""

from __future__ import annotations

import threading
import time
import uuid

import pytest
from django.db import connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
)
from model_hub.services import composite_versions
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils.error_codes import get_error_message

DUPLICATE_URL = "/model-hub/duplicate-eval-template/"


def _composite_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/composite/"


def _versions_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/versions/"


def _set_default_url(template_id, version_id):
    return f"/model-hub/eval-templates/{template_id}/versions/{version_id}/set-default/"


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _make_user_child(
    organization,
    workspace,
    *,
    prefix="dup-child",
    eval_type="llm",
    output_type_normalized="pass_fail",
    config=None,
):
    return EvalTemplate.no_workspace_objects.create(
        name=f"{prefix}-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type=eval_type,
        output_type_normalized=output_type_normalized,
        config=config if config is not None else {"output": "Pass/Fail"},
        eval_tags=[eval_type],
        visible_ui=True,
    )


def _make_system_child(*, prefix="sys-dup-child"):
    return EvalTemplate.no_workspace_objects.create(
        name=f"{prefix}-{uuid.uuid4().hex[:8]}",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
        eval_type="llm",
        output_type_normalized="pass_fail",
        config={"output": "Pass/Fail"},
        eval_tags=["system"],
        visible_ui=True,
    )


def _make_child_version(child, *, user, organization, workspace, criteria="v1"):
    return EvalTemplateVersion.objects.create_version(
        eval_template=child,
        prompt_messages=[],
        config_snapshot={"output": "Pass/Fail"},
        criteria=criteria,
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
        output_type_normalized=child.output_type_normalized,
        make_default=True,
    )


def _make_composite(
    organization,
    workspace,
    *,
    prefix="dup-comp",
    description="composite description",
    eval_tags=None,
    pass_threshold=0.72,
    aggregation_enabled=False,
    aggregation_function="min",
    composite_child_axis="pass_fail",
    eval_type="llm",
    visible_ui=True,
    proxy_agi=False,
    owner=OwnerChoices.USER.value,
):
    return EvalTemplate.no_workspace_objects.create(
        name=f"{prefix}-{uuid.uuid4().hex[:8]}",
        description=description,
        organization=organization,
        workspace=workspace,
        owner=owner,
        eval_tags=list(eval_tags) if eval_tags is not None else ["safety", "prod"],
        config={},
        template_type="composite",
        eval_type=eval_type,
        pass_threshold=pass_threshold,
        aggregation_enabled=aggregation_enabled,
        aggregation_function=aggregation_function,
        composite_child_axis=composite_child_axis,
        visible_ui=visible_ui,
        proxy_agi=proxy_agi,
    )


def _make_pinned_composite_with_n_children(
    organization, workspace, user, *, count: int, prefix: str
):
    parent = _make_composite(
        organization,
        workspace,
        prefix=prefix,
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        composite_child_axis="pass_fail",
    )
    links = []
    for idx in range(count):
        child = _make_user_child(organization, workspace, prefix=f"{prefix}-c{idx}")
        ver = _make_child_version(
            child,
            user=user,
            organization=organization,
            workspace=workspace,
            criteria=f"c{idx}-v1",
        )
        links.append(
            CompositeEvalChild.objects.create(
                parent=parent,
                child=child,
                order=idx,
                weight=1.0 + idx * 0.5,
                config={"threshold": 0.5 + idx * 0.1},
                pinned_version=ver,
            )
        )
    return parent, links


def _row_counts():
    return (
        EvalTemplate._base_manager.count(),
        CompositeEvalChild._base_manager.count(),
        EvalTemplateVersion._base_manager.count(),
    )


def _assert_user_refusal_text(response) -> str:
    msg = str(response.data.get("message") or response.data.get("result") or "")
    assert msg.strip(), response.data
    assert "\n" not in msg and "\r" not in msg, msg
    assert _utf16_len(msg) <= 240, msg
    return msg


@pytest.mark.integration
@pytest.mark.django_db
class TestCompositeDuplicateAPI:
    @pytest.mark.parametrize("pass_threshold", [0.72, None])
    def test_duplicate_composite_clones_children_metadata_and_v1_default_version(
        self, auth_client, organization, workspace, user, pass_threshold
    ):
        user_child = _make_user_child(organization, workspace, prefix="dup-user-child")
        user_child_v1 = _make_child_version(
            user_child,
            user=user,
            organization=organization,
            workspace=workspace,
            criteria="pinned-criteria",
        )
        system_child = _make_system_child(prefix="dup-sys-child")
        historical_child = _make_user_child(
            organization, workspace, prefix="dup-removed-child"
        )

        source = _make_composite(
            organization,
            workspace,
            prefix="dup-source",
            description="Source composite criteria",
            eval_tags=["safety", "release-gate"],
            pass_threshold=pass_threshold,
            aggregation_enabled=False,
            aggregation_function="min",
            composite_child_axis="pass_fail",
            visible_ui=True,
            proxy_agi=False,
        )
        live_link_0 = CompositeEvalChild.objects.create(
            parent=source,
            child=user_child,
            order=0,
            weight=2.5,
            config={"params": {"strict": True}, "threshold": 0.8},
            pinned_version=user_child_v1,
        )
        live_link_1 = CompositeEvalChild.objects.create(
            parent=source,
            child=system_child,
            order=1,
            weight=0.75,
            config={"mode": "fast"},
            pinned_version=None,
        )
        # Soft-deleted historical link must not be cloned.
        CompositeEvalChild.objects.create(
            parent=source,
            child=historical_child,
            order=2,
            weight=3.0,
            config={"stale": True},
            deleted=True,
        )
        source_snap = composite_versions.composite_version_snapshot(
            source, [live_link_0, live_link_1]
        )
        src_v1 = EvalTemplateVersion.objects.create_version(
            eval_template=source,
            prompt_messages=[],
            config_snapshot=source_snap,
            criteria="old source criteria",
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            pass_threshold=pass_threshold,
            eval_tags=["old"],
            make_default=True,
        )
        src_v2 = EvalTemplateVersion.objects.create_version(
            eval_template=source,
            prompt_messages=[],
            config_snapshot=source_snap,
            criteria=source.description,
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            pass_threshold=pass_threshold,
            eval_tags=list(source.eval_tags),
            make_default=True,
        )

        clone_name = f"dup-clone-{uuid.uuid4().hex[:8]}"
        resp = auth_client.post(
            DUPLICATE_URL,
            {"eval_template_id": str(source.id), "name": clone_name},
            format="json",
        )
        assert resp.status_code == 200, resp.data
        clone_id = resp.data["result"]["eval_template_id"]
        assert clone_id != str(source.id)

        clone = EvalTemplate.no_workspace_objects.get(id=clone_id)
        assert clone.name == clone_name
        assert clone.template_type == "composite"
        assert clone.owner == OwnerChoices.USER.value
        assert clone.organization_id == organization.id
        assert clone.workspace_id == workspace.id
        assert clone.description == source.description
        assert clone.eval_tags == ["safety", "release-gate"]
        assert clone.pass_threshold == pass_threshold
        assert clone.aggregation_enabled is False
        assert clone.aggregation_function == "min"
        assert clone.composite_child_axis == "pass_fail"
        assert clone.config == {}
        assert clone.eval_type == source.eval_type
        assert clone.visible_ui is True
        assert clone.proxy_agi is False
        assert clone.allow_edit is True
        assert clone.allow_copy is True

        clone_links = list(
            CompositeEvalChild.objects.filter(parent=clone, deleted=False)
            .select_related("child")
            .order_by("order", "id")
        )
        assert len(clone_links) == 2
        assert [
            (
                link.order,
                link.child_id,
                link.weight,
                link.config,
                link.pinned_version_id,
            )
            for link in clone_links
        ] == [
            (
                0,
                user_child.id,
                2.5,
                {"params": {"strict": True}, "threshold": 0.8},
                user_child_v1.id,
            ),
            (1, system_child.id, 0.75, {"mode": "fast"}, None),
        ]
        # Soft-deleted link on source was never copied.
        assert (
            CompositeEvalChild.all_objects.filter(
                parent=clone, child=historical_child
            ).count()
            == 0
        )

        clone_versions = list(
            EvalTemplateVersion.objects.filter(
                eval_template=clone, deleted=False
            ).order_by("version_number")
        )
        assert len(clone_versions) == 1
        v1 = clone_versions[0]
        assert v1.version_number == 1
        assert v1.is_default is True
        assert v1.criteria == source.description
        assert v1.eval_tags == ["safety", "release-gate"]
        assert v1.pass_threshold == pass_threshold
        assert v1.created_by_id == user.id
        assert v1.organization_id == organization.id
        assert v1.workspace_id == workspace.id
        assert v1.config_snapshot == composite_versions.composite_version_snapshot(
            clone, clone_links
        )

        # GET /composite/ and GET /versions/ surface the full clone immediately.
        comp_detail = auth_client.get(_composite_url(clone.id))
        assert comp_detail.status_code == 200, comp_detail.data
        detail_children = comp_detail.data["result"]["children"]
        assert [c["child_id"] for c in detail_children] == [
            str(user_child.id),
            str(system_child.id),
        ]
        assert [c["pinned_version_id"] for c in detail_children] == [
            str(user_child_v1.id),
            None,
        ]
        assert [c["weight"] for c in detail_children] == [2.5, 0.75]

        versions_resp = auth_client.get(_versions_url(clone.id))
        assert versions_resp.status_code == 200, versions_resp.data
        api_versions = versions_resp.data["result"]["versions"]
        assert len(api_versions) == 1
        assert api_versions[0]["version_number"] == 1
        assert api_versions[0]["is_default"] is True

        # Mutate the clone via PATCH -> v2, verify source is untouched, then restore v1.
        patched = auth_client.patch(
            _composite_url(clone.id),
            {
                "description": "Clone v2 description",
                "child_template_ids": [str(user_child.id)],
            },
            format="json",
        )
        assert patched.status_code == 200, patched.data

        source_links_after = list(
            CompositeEvalChild.objects.filter(parent=source, deleted=False).order_by(
                "order", "id"
            )
        )
        assert [link.child_id for link in source_links_after] == [
            user_child.id,
            system_child.id,
        ]
        source_versions_after = list(
            EvalTemplateVersion.objects.filter(
                eval_template=source, deleted=False
            ).order_by("version_number")
        )
        assert [v.id for v in source_versions_after] == [src_v1.id, src_v2.id]
        assert [v.is_default for v in source_versions_after] == [False, True]

        restored = auth_client.put(_set_default_url(clone.id, v1.id), {}, format="json")
        assert restored.status_code == 200, restored.data
        after_restore = auth_client.get(_composite_url(clone.id))
        assert after_restore.status_code == 200, after_restore.data
        assert [c["child_id"] for c in after_restore.data["result"]["children"]] == [
            str(user_child.id),
            str(system_child.id),
        ]
        assert [
            c["pinned_version_id"] for c in after_restore.data["result"]["children"]
        ] == [str(user_child_v1.id), None]

    @pytest.mark.parametrize("mode", ["no_links", "only_soft_deleted_links"])
    def test_duplicate_composite_refuses_empty_composite_with_zero_writes(
        self, auth_client, organization, workspace, mode
    ):
        source = _make_composite(organization, workspace, prefix=f"empty-{mode}")
        if mode == "only_soft_deleted_links":
            child = _make_user_child(organization, workspace, prefix="empty-del-child")
            CompositeEvalChild.objects.create(
                parent=source, child=child, order=0, weight=1.0, deleted=True
            )

        counts_before = _row_counts()
        resp = auth_client.post(
            DUPLICATE_URL,
            {
                "eval_template_id": str(source.id),
                "name": f"empty-copy-{uuid.uuid4().hex[:8]}",
            },
            format="json",
        )
        assert resp.status_code == 400, resp.data
        msg = _assert_user_refusal_text(resp)
        assert msg == "Composite evaluator has no evaluators to duplicate."
        assert _row_counts() == counts_before

    @pytest.mark.parametrize(
        "case",
        [
            "deleted_child",
            "other_org_child",
            "other_workspace_child",
            "nested_composite_child",
            "axis_mismatched_child",
            "invalid_axis",
            "invalid_aggregation_function",
            "deleted_pinned_version",
            "mismatched_pinned_version",
            "non_dict_child_config",
            "non_finite_weight",
        ],
    )
    def test_duplicate_composite_refuses_deleted_or_inaccessible_child_and_invalid_pin_with_zero_writes(
        self, auth_client, organization, workspace, user, case
    ):
        case_slug = case[:10].replace("_", "-").rstrip("-")
        source = _make_composite(
            organization,
            workspace,
            prefix=f"refuse-{case_slug}",
            composite_child_axis="code"
            if case == "axis_mismatched_child"
            else "pass_fail",
        )
        expected_fragment = ""
        expected_reason = ""
        missing_remedy = (
            "no longer exists or cannot be used. "
            "Edit and save this composite to remove it, then duplicate again."
        )

        if case == "deleted_child":
            child = _make_user_child(organization, workspace, prefix="gone-child")
            CompositeEvalChild.objects.create(parent=source, child=child, order=0)
            EvalTemplate.all_objects.filter(pk=child.pk).update(deleted=True)
            expected_fragment = child.name
            expected_reason = missing_remedy
        elif case == "other_org_child":
            other_org = Organization.objects.create(
                name=f"Other Org {uuid.uuid4().hex[:6]}"
            )
            other_ws = Workspace.objects.create(
                name=f"Other WS {uuid.uuid4().hex[:6]}",
                organization=other_org,
                is_default=True,
                is_active=True,
                created_by=user,
            )
            child = _make_user_child(other_org, other_ws, prefix="foreign-org-child")
            CompositeEvalChild.objects.create(parent=source, child=child, order=0)
            expected_fragment = child.name
            expected_reason = missing_remedy
        elif case == "other_workspace_child":
            sibling_ws = Workspace.objects.create(
                name=f"Sibling WS {uuid.uuid4().hex[:6]}",
                organization=organization,
                is_default=False,
                is_active=True,
                created_by=user,
            )
            child = _make_user_child(
                organization, sibling_ws, prefix="sibling-ws-child"
            )
            CompositeEvalChild.objects.create(parent=source, child=child, order=0)
            expected_fragment = child.name
            expected_reason = missing_remedy
        elif case == "nested_composite_child":
            nested = _make_composite(
                organization, workspace, prefix="nested-comp-child"
            )
            CompositeEvalChild.objects.create(parent=source, child=nested, order=0)
            expected_fragment = nested.name
            expected_reason = "cannot contain other composite evaluators."
        elif case == "axis_mismatched_child":
            child = _make_user_child(
                organization, workspace, prefix="llm-not-code", eval_type="llm"
            )
            CompositeEvalChild.objects.create(parent=source, child=child, order=0)
            expected_fragment = child.name
            expected_reason = "This composite only accepts Code evals."
        elif case == "invalid_axis":
            child = _make_user_child(organization, workspace, prefix="bad-axis-child")
            CompositeEvalChild.objects.create(parent=source, child=child, order=0)
            EvalTemplate.all_objects.filter(pk=source.pk).update(
                composite_child_axis="bogus_axis"
            )
            expected_fragment = "bogus_axis"
            expected_reason = "is not supported."
        elif case == "invalid_aggregation_function":
            child = _make_user_child(organization, workspace, prefix="bad-agg-child")
            CompositeEvalChild.objects.create(parent=source, child=child, order=0)
            EvalTemplate.all_objects.filter(pk=source.pk).update(
                aggregation_function="bogus_fn"
            )
            expected_fragment = "bogus_fn"
            expected_reason = "is not a known function."
        elif case == "deleted_pinned_version":
            child = _make_user_child(organization, workspace, prefix="del-pin-child")
            ver = _make_child_version(
                child, user=user, organization=organization, workspace=workspace
            )
            CompositeEvalChild.objects.create(
                parent=source, child=child, order=0, pinned_version=ver
            )
            EvalTemplateVersion.all_objects.filter(pk=ver.pk).update(deleted=True)
            expected_fragment = child.name
            expected_reason = "has a pinned version that no longer exists."
        elif case == "mismatched_pinned_version":
            child_a = _make_user_child(organization, workspace, prefix="pin-child-a")
            child_b = _make_user_child(organization, workspace, prefix="pin-child-b")
            ver_b = _make_child_version(
                child_b, user=user, organization=organization, workspace=workspace
            )
            CompositeEvalChild.objects.create(
                parent=source, child=child_a, order=0, pinned_version=ver_b
            )
            expected_fragment = child_a.name
            expected_reason = "has a pinned version that no longer exists."
        elif case == "non_dict_child_config":
            child = _make_user_child(organization, workspace, prefix="bad-cfg-child")
            link = CompositeEvalChild.objects.create(
                parent=source, child=child, order=0, config={}
            )
            CompositeEvalChild.all_objects.filter(pk=link.pk).update(
                config=["not-a-dict"]
            )
            expected_fragment = child.name
            expected_reason = "has an invalid configuration."
        elif case == "non_finite_weight":
            child = _make_user_child(organization, workspace, prefix="nan-wt-child")
            link = CompositeEvalChild.objects.create(
                parent=source, child=child, order=0, weight=1.0
            )
            CompositeEvalChild.all_objects.filter(pk=link.pk).update(
                weight=float("nan")
            )
            expected_fragment = child.name
            expected_reason = "has an invalid weight."

        counts_before = _row_counts()
        resp = auth_client.post(
            DUPLICATE_URL,
            {
                "eval_template_id": str(source.id),
                "name": f"refused-copy-{uuid.uuid4().hex[:8]}",
            },
            format="json",
        )
        assert resp.status_code == 400, resp.data
        msg = _assert_user_refusal_text(resp)
        assert expected_fragment in msg, f"{expected_fragment!r} not in {msg!r}"
        assert expected_reason in msg, f"{expected_reason!r} not in {msg!r}"
        assert _row_counts() == counts_before

    @pytest.mark.parametrize("fail_target", ["create_version", "bulk_create"])
    def test_duplicate_composite_rolls_back_atomically_on_version_or_child_write_failure(
        self, auth_client, organization, workspace, user, monkeypatch, fail_target
    ):
        source, _ = _make_pinned_composite_with_n_children(
            organization, workspace, user, count=2, prefix="rollback-src"
        )
        clone_name = f"rollback-clone-{uuid.uuid4().hex[:8]}"

        def _boom(*_args, **_kwargs):
            raise RuntimeError("boom")

        if fail_target == "create_version":
            monkeypatch.setattr(EvalTemplateVersion.objects, "create_version", _boom)
        else:
            monkeypatch.setattr(CompositeEvalChild.objects, "bulk_create", _boom)

        counts_before = _row_counts()
        resp = auth_client.post(
            DUPLICATE_URL,
            {"eval_template_id": str(source.id), "name": clone_name},
            format="json",
        )
        assert resp.status_code == 400, resp.data
        body_text = str(resp.data)
        assert "Evaluation template could not be duplicated" in body_text
        assert "boom" not in body_text
        assert _row_counts() == counts_before
        assert not EvalTemplate.all_objects.filter(name=clone_name).exists()

    def test_duplicate_composite_returns_404_when_source_deleted_before_lock(
        self, auth_client, organization, workspace, user, monkeypatch
    ):
        source, _ = _make_pinned_composite_with_n_children(
            organization, workspace, user, count=2, prefix="race-del-src"
        )
        clone_name = f"race-del-clone-{uuid.uuid4().hex[:8]}"
        real_get = EvalTemplate.objects.get
        deleted_once = False

        def get_then_soft_delete(*args, **kwargs):
            nonlocal deleted_once
            obj = real_get(*args, **kwargs)
            if not deleted_once and obj.pk == source.pk:
                deleted_once = True
                EvalTemplate.all_objects.filter(pk=source.pk).update(deleted=True)
            return obj

        monkeypatch.setattr(EvalTemplate.objects, "get", get_then_soft_delete)
        counts_before = _row_counts()
        resp = auth_client.post(
            DUPLICATE_URL,
            {"eval_template_id": str(source.id), "name": clone_name},
            format="json",
        )
        assert deleted_once is True
        assert resp.status_code == 404, resp.data
        assert resp.data["message"] == get_error_message("MISSING_EVAL_TEMPLATE")
        assert _row_counts() == counts_before
        assert not EvalTemplate.all_objects.filter(name=clone_name).exists()

    def test_duplicate_composite_query_count_is_o1_with_child_count_and_locks_source(
        self, auth_client, organization, workspace, user
    ):
        source_2, _ = _make_pinned_composite_with_n_children(
            organization, workspace, user, count=2, prefix="o1-src2"
        )
        source_4, _ = _make_pinned_composite_with_n_children(
            organization, workspace, user, count=4, prefix="o1-src4"
        )

        with CaptureQueriesContext(connection) as ctx_2:
            resp_2 = auth_client.post(
                DUPLICATE_URL,
                {
                    "eval_template_id": str(source_2.id),
                    "name": f"o1-clone2-{uuid.uuid4().hex[:8]}",
                },
                format="json",
            )
        assert resp_2.status_code == 200, resp_2.data

        with CaptureQueriesContext(connection) as ctx_4:
            resp_4 = auth_client.post(
                DUPLICATE_URL,
                {
                    "eval_template_id": str(source_4.id),
                    "name": f"o1-clone4-{uuid.uuid4().hex[:8]}",
                },
                format="json",
            )
        assert resp_4.status_code == 200, resp_4.data

        assert len(ctx_2) == len(ctx_4), (
            f"Expected strictly O(1) query count across 2 vs 4 children, "
            f"got {len(ctx_2)} vs {len(ctx_4)}"
        )

        sqls_2 = [q["sql"] for q in ctx_2.captured_queries]
        src2_tokens = (str(source_2.pk).lower(), source_2.pk.hex.lower())
        assert any(
            "for update" in sql.lower()
            and any(tok in sql.lower() for tok in src2_tokens)
            for sql in sqls_2
        ), (
            f"Missing SELECT ... FOR UPDATE explicitly locking source_2.pk ({source_2.pk})"
        )

        child_table = CompositeEvalChild._meta.db_table.lower()
        version_table = EvalTemplateVersion._meta.db_table.lower()
        child_inserts = [
            sql
            for sql in sqls_2
            if sql.lstrip().lower().startswith("insert into")
            and child_table in sql.lower()
        ]
        version_inserts = [
            sql
            for sql in sqls_2
            if sql.lstrip().lower().startswith("insert into")
            and version_table in sql.lower()
        ]
        assert len(child_inserts) == 1, child_inserts
        assert len(version_inserts) == 1, version_inserts

    def test_duplicate_composite_handles_legacy_null_workspace_in_default_vs_non_default_workspace(
        self, auth_client, organization, workspace, user
    ):
        assert workspace.is_default is True
        legacy_child = _make_user_child(
            organization, None, prefix="legacy-null-ws-child"
        )
        system_child = _make_system_child(prefix="legacy-sys-child")
        legacy_source = _make_composite(
            organization, None, prefix="legacy-null-ws-comp"
        )
        # Clear auto-assigned workspace from pre_save signal to simulate legacy rows.
        EvalTemplate.no_workspace_objects.filter(
            pk__in=[legacy_child.pk, legacy_source.pk]
        ).update(workspace=None)
        CompositeEvalChild.objects.create(
            parent=legacy_source, child=legacy_child, order=0, weight=1.5
        )
        CompositeEvalChild.objects.create(
            parent=legacy_source, child=system_child, order=1, weight=0.5
        )

        # Non-default workspace must NOT see or lock the legacy workspace=None composite.
        other_ws = Workspace.objects.create(
            name=f"NonDefault WS {uuid.uuid4().hex[:6]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        counts_before = _row_counts()
        auth_client.set_workspace(other_ws)
        try:
            with CaptureQueriesContext(connection) as other_ctx:
                other_resp = auth_client.post(
                    DUPLICATE_URL,
                    {
                        "eval_template_id": str(legacy_source.id),
                        "name": f"legacy-other-ws-{uuid.uuid4().hex[:8]}",
                    },
                    format="json",
                )
        finally:
            auth_client.set_workspace(workspace)
        assert other_resp.status_code == 404, other_resp.data
        assert other_resp.data["message"] == get_error_message("MISSING_EVAL_TEMPLATE")
        assert _row_counts() == counts_before
        assert not any(
            "for update" in q["sql"].lower() for q in other_ctx.captured_queries
        )

        # Default workspace duplicates cleanly and binds clone + v1 to default workspace.
        default_resp = auth_client.post(
            DUPLICATE_URL,
            {
                "eval_template_id": str(legacy_source.id),
                "name": f"legacy-default-copy-{uuid.uuid4().hex[:8]}",
            },
            format="json",
        )
        assert default_resp.status_code == 200, default_resp.data
        clone = EvalTemplate.no_workspace_objects.get(
            id=default_resp.data["result"]["eval_template_id"]
        )
        assert clone.workspace_id == workspace.id
        clone_links = list(
            CompositeEvalChild.objects.filter(parent=clone, deleted=False).order_by(
                "order", "id"
            )
        )
        assert [link.child_id for link in clone_links] == [
            legacy_child.id,
            system_child.id,
        ]
        v1 = EvalTemplateVersion.objects.get(eval_template=clone, deleted=False)
        assert v1.version_number == 1
        assert v1.is_default is True
        assert v1.workspace_id == workspace.id

    def test_pin_duplicate_composite_tenancy_visibility_and_duplicate_name_precedence(
        self, auth_client, organization, workspace, user
    ):
        other_org = Organization.objects.create(
            name=f"Tenancy Org {uuid.uuid4().hex[:6]}"
        )
        other_org_ws = Workspace.objects.create(
            name=f"Tenancy Org WS {uuid.uuid4().hex[:6]}",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=user,
        )
        other_org_comp = _make_composite(
            other_org, other_org_ws, prefix="other-org-comp"
        )

        sibling_ws = Workspace.objects.create(
            name=f"Tenancy Sibling WS {uuid.uuid4().hex[:6]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        sibling_ws_comp = _make_composite(
            organization, sibling_ws, prefix="sibling-ws-comp"
        )

        deleted_comp = _make_composite(organization, workspace, prefix="deleted-comp")
        EvalTemplate.all_objects.filter(pk=deleted_comp.pk).update(deleted=True)

        system_comp = _make_composite(
            None, None, prefix="system-comp", owner=OwnerChoices.SYSTEM.value
        )

        for hidden in (other_org_comp, sibling_ws_comp, deleted_comp, system_comp):
            counts_before = _row_counts()
            with CaptureQueriesContext(connection) as ctx:
                resp = auth_client.post(
                    DUPLICATE_URL,
                    {
                        "eval_template_id": str(hidden.id),
                        "name": f"blocked-{uuid.uuid4().hex[:8]}",
                    },
                    format="json",
                )
            assert resp.status_code == 404, (hidden.name, resp.data)
            assert resp.data["message"] == get_error_message("MISSING_EVAL_TEMPLATE")
            assert _row_counts() == counts_before
            assert not any(
                "for update" in q["sql"].lower() for q in ctx.captured_queries
            )

        # Duplicate name already in active workspace -> 400 before taking any lock.
        existing = _make_user_child(organization, workspace, prefix="taken-name")
        empty_comp = _make_composite(organization, workspace, prefix="dup-name-comp")
        counts_before = _row_counts()
        with CaptureQueriesContext(connection) as dup_name_ctx:
            dup_name_resp = auth_client.post(
                DUPLICATE_URL,
                {"eval_template_id": str(empty_comp.id), "name": existing.name},
                format="json",
            )
        assert dup_name_resp.status_code == 400, dup_name_resp.data
        assert dup_name_resp.data["message"] == get_error_message(
            "EVAL_TEMPLATE_ALREADY_EXISTS"
        )
        assert _row_counts() == counts_before
        assert not any(
            "for update" in q["sql"].lower() for q in dup_name_ctx.captured_queries
        )

        # Invalid name format -> 400 and zero writes.
        valid_source, _ = _make_pinned_composite_with_n_children(
            organization, workspace, user, count=1, prefix="invalid-name-src"
        )
        counts_before = _row_counts()
        bad_name_resp = auth_client.post(
            DUPLICATE_URL,
            {"eval_template_id": str(valid_source.id), "name": "Invalid Name!"},
            format="json",
        )
        assert bad_name_resp.status_code == 400, bad_name_resp.data
        assert _row_counts() == counts_before

    def test_duplicate_composite_copies_live_links_over_stale_default_and_preserves_pinned_system_child(
        self, auth_client, organization, workspace, user
    ):
        stale_child = _make_user_child(organization, workspace, prefix="stale-ver-c")
        live_user_child = _make_user_child(
            organization, workspace, prefix="live-user-c"
        )
        system_child = _make_system_child(prefix="pinned-sys-c")
        system_child_v1 = _make_child_version(
            system_child,
            user=user,
            organization=None,
            workspace=None,
            criteria="sys-v1",
        )

        source = _make_composite(
            organization,
            workspace,
            prefix="live-over-default",
            description="Live composite description",
        )
        stale_link = CompositeEvalChild.objects.create(
            parent=source, child=stale_child, order=0, weight=1.0
        )
        # Default version records stale_child while live links have moved on.
        EvalTemplateVersion.objects.create_version(
            eval_template=source,
            prompt_messages=[],
            config_snapshot=composite_versions.composite_version_snapshot(
                source, [stale_link]
            ),
            criteria="Stale default version criteria",
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
        CompositeEvalChild.objects.filter(pk=stale_link.pk).update(deleted=True)
        CompositeEvalChild.objects.create(
            parent=source, child=live_user_child, order=0, weight=1.25
        )
        CompositeEvalChild.objects.create(
            parent=source,
            child=system_child,
            order=1,
            weight=2.75,
            pinned_version=system_child_v1,
        )

        resp = auth_client.post(
            DUPLICATE_URL,
            {
                "eval_template_id": str(source.id),
                "name": f"live-sys-clone-{uuid.uuid4().hex[:8]}",
            },
            format="json",
        )
        assert resp.status_code == 200, resp.data
        clone = EvalTemplate.no_workspace_objects.get(
            id=resp.data["result"]["eval_template_id"]
        )
        clone_links = list(
            CompositeEvalChild.objects.filter(parent=clone, deleted=False).order_by(
                "order", "id"
            )
        )
        assert [
            (link.order, link.child_id, link.weight, link.pinned_version_id)
            for link in clone_links
        ] == [
            (0, live_user_child.id, 1.25, None),
            (1, system_child.id, 2.75, system_child_v1.id),
        ]
        v1 = EvalTemplateVersion.objects.get(eval_template=clone, deleted=False)
        assert v1.version_number == 1
        assert v1.is_default is True
        assert v1.criteria == "Live composite description"
        assert [c["child_id"] for c in v1.config_snapshot["children"]] == [
            str(live_user_child.id),
            str(system_child.id),
        ]
        assert v1.config_snapshot["children"][1]["pinned_version_id"] == str(
            system_child_v1.id
        )

    def test_pin_duplicate_single_eval_unchanged_and_zero_extra_queries(
        self, auth_client, organization, workspace
    ):
        single = _make_user_child(
            organization,
            workspace,
            prefix="single-src",
            config={"output": "Pass/Fail", "rule_prompt": "Check {{response}}"},
        )
        clone_name = f"single-clone-{uuid.uuid4().hex[:8]}"
        with CaptureQueriesContext(connection) as ctx:
            resp = auth_client.post(
                DUPLICATE_URL,
                {"eval_template_id": str(single.id), "name": clone_name},
                format="json",
            )
        assert resp.status_code == 200, resp.data
        clone = EvalTemplate.no_workspace_objects.get(
            id=resp.data["result"]["eval_template_id"]
        )
        assert clone.name == clone_name
        assert clone.template_type == "single"
        assert clone.config == single.config
        assert CompositeEvalChild.all_objects.filter(parent=clone).count() == 0

        sqls = [q["sql"].lower() for q in ctx.captured_queries]
        assert not any("for update" in sql for sql in sqls)
        assert not any(CompositeEvalChild._meta.db_table.lower() in sql for sql in sqls)
        assert not any(
            EvalTemplateVersion._meta.db_table.lower() in sql for sql in sqls
        )
        # Single-eval path performs only auth/workspace lookup + template fetch +
        # duplicate-name check + full_clean/insert (no composite/version queries).
        non_savepoint = [
            sql
            for sql in sqls
            if not sql.lstrip().startswith(("savepoint", "release savepoint"))
        ]
        assert len(non_savepoint) <= 12, non_savepoint


@pytest.mark.integration
@pytest.mark.django_db(transaction=True)
def test_duplicate_composite_serializes_against_concurrent_patch(
    auth_client, organization, workspace, user
):
    child_a = _make_user_child(organization, workspace, prefix="conc-a")
    child_b = _make_user_child(organization, workspace, prefix="conc-b")
    child_c = _make_user_child(organization, workspace, prefix="conc-c")
    child_d = _make_user_child(organization, workspace, prefix="conc-d")

    source = _make_composite(
        organization,
        workspace,
        prefix="conc-src",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        composite_child_axis="pass_fail",
    )
    CompositeEvalChild.objects.create(parent=source, child=child_a, order=0, weight=1.0)
    CompositeEvalChild.objects.create(parent=source, child=child_b, order=1, weight=1.0)

    holding = threading.Event()
    release = threading.Event()
    dup_done = threading.Event()
    holder_pid: list[int] = []
    holder_errors: list[BaseException] = []
    dup_result: dict[str, object] = {}

    def _lock_and_replace_children():
        try:
            with transaction.atomic():
                locked = EvalTemplate.no_workspace_objects.select_for_update(
                    of=("self",)
                ).get(pk=source.pk)
                with connection.cursor() as cur:
                    cur.execute("SELECT pg_backend_pid()")
                    holder_pid.append(int(cur.fetchone()[0]))
                holding.set()
                assert release.wait(timeout=10.0), "release signal timed out"
                CompositeEvalChild.objects.filter(parent=locked, deleted=False).update(
                    deleted=True
                )
                CompositeEvalChild.objects.bulk_create(
                    [
                        CompositeEvalChild(
                            parent=locked, child=child_c, order=0, weight=2.0
                        ),
                        CompositeEvalChild(
                            parent=locked, child=child_d, order=1, weight=3.0
                        ),
                    ]
                )
        except BaseException as exc:  # pragma: no cover - surfaced in main thread
            holder_errors.append(exc)
            holding.set()
        finally:
            connections.close_all()

    clone_name = f"conc-clone-{uuid.uuid4().hex[:8]}"

    def _run_duplicate():
        try:
            client = APIClient()
            client.force_authenticate(user=user)
            resp = client.post(
                DUPLICATE_URL,
                {"eval_template_id": str(source.id), "name": clone_name},
                format="json",
                HTTP_X_WORKSPACE_ID=str(workspace.id),
                HTTP_X_ORGANIZATION_ID=str(organization.id),
            )
            dup_result["response"] = resp
        except BaseException as exc:  # pragma: no cover - surfaced in main thread
            dup_result["error"] = exc
        finally:
            clear_workspace_context()
            connections.close_all()
            dup_done.set()

    holder_thread = threading.Thread(target=_lock_and_replace_children)
    dup_thread = threading.Thread(target=_run_duplicate)

    holder_thread.start()
    try:
        assert holding.wait(timeout=10.0), "holder failed to acquire FOR UPDATE lock"
        assert holder_pid, "holder failed to record pg_backend_pid"
        dup_thread.start()
        # Deterministically observe Thread 2 blocked directly on Thread 1's Postgres lock.
        saw_lock_wait = False
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not dup_done.is_set():
            with connection.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1
                      FROM pg_stat_activity
                     WHERE datname = current_database()
                       AND wait_event_type = 'Lock'
                       AND %s = ANY(pg_blocking_pids(pid))
                     LIMIT 1
                    """,
                    [holder_pid[0]],
                )
                if cur.fetchone() is not None:
                    saw_lock_wait = True
                    break
            time.sleep(0.05)
        assert saw_lock_wait and not dup_done.is_set(), (
            "Duplicate did not block on source parent SELECT FOR UPDATE in pg_stat_activity"
        )
    finally:
        release.set()
        holder_thread.join(timeout=10.0)
        dup_thread.join(timeout=10.0)

    assert not holder_errors, holder_errors
    assert "error" not in dup_result, dup_result.get("error")
    resp = dup_result["response"]
    assert resp.status_code == 200, resp.data

    clone = EvalTemplate.no_workspace_objects.get(
        id=resp.data["result"]["eval_template_id"]
    )
    clone_links = list(
        CompositeEvalChild.objects.filter(parent=clone, deleted=False).order_by(
            "order", "id"
        )
    )
    assert [link.child_id for link in clone_links] == [child_c.id, child_d.id]
    assert [link.weight for link in clone_links] == [2.0, 3.0]

    v1 = EvalTemplateVersion.objects.get(eval_template=clone, deleted=False)
    assert v1.version_number == 1
    assert v1.is_default is True
    assert [c["child_id"] for c in v1.config_snapshot["children"]] == [
        str(child_c.id),
        str(child_d.id),
    ]
