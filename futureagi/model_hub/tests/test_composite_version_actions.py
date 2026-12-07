"""Composite evaluator version action, create/edit atomicity, and view wiring tests."""

from __future__ import annotations

import uuid

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
)
from model_hub.services import composite_versions
from model_hub.services.composite_versions import CompositeVersionNotRestorable

CREATE_URL = "/model-hub/eval-templates/create-composite/"


def _composite_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/composite/"


def _versions_create_url(template_id):
    return f"/model-hub/eval-templates/{template_id}/versions/create/"


def _set_default_url(template_id, version_id):
    return f"/model-hub/eval-templates/{template_id}/versions/{version_id}/set-default/"


def _restore_url(template_id, version_id):
    return f"/model-hub/eval-templates/{template_id}/versions/{version_id}/restore/"


def _stub_find_children(child_ids, *, organization, user_child_scope):
    from django.db.models import Q

    rows = EvalTemplate.no_workspace_objects.filter(
        id__in=child_ids, deleted=False
    ).filter(
        Q(owner=OwnerChoices.SYSTEM.value)
        | (
            Q(owner=OwnerChoices.USER.value, organization=organization)
            & user_child_scope
        )
    )
    return {str(row.id): row for row in rows}


def _stub_snapshot(parent, links):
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
                "config": link.config or {},
                "pinned_version_id": (
                    str(link.pinned_version_id) if link.pinned_version_id else None
                ),
            }
            for link in links
        ],
    }


@pytest.fixture
def child_evals(organization, workspace):
    return [
        EvalTemplate.no_workspace_objects.create(
            name=f"composite-version-child-{n}-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            output_type_normalized="pass_fail",
            eval_tags=["llm"],
            visible_ui=True,
        )
        for n in (1, 2)
    ]


@pytest.fixture
def composite_with_two_versions(auth_client, child_evals):
    """A composite saved twice: V1 holds first child, V2 holds both children."""
    first, second = child_evals
    created = auth_client.post(
        CREATE_URL,
        {
            "name": f"composite-with-versions-{uuid.uuid4().hex[:6]}",
            "description": "first description",
            "child_template_ids": [str(first.id)],
        },
        format="json",
    )
    assert created.status_code == 200, created.data
    composite_id = created.data["result"]["id"]

    edited = auth_client.patch(
        _composite_url(composite_id),
        {
            "description": "second description",
            "child_template_ids": [str(first.id), str(second.id)],
        },
        format="json",
    )
    assert edited.status_code == 200, edited.data

    composite = EvalTemplate.objects.get(id=composite_id)
    versions = list(
        EvalTemplateVersion.objects.filter(eval_template=composite).order_by(
            "version_number"
        )
    )
    assert [v.version_number for v in versions] == [1, 2]
    assert [v.is_default for v in versions] == [False, True]
    return composite, versions[0], versions[1]


@pytest.mark.integration
@pytest.mark.django_db
class TestCompositeVersionActions:
    """End-to-end unpatched route tests for composite versions (joined with service)."""

    def test_set_default_on_composites_older_version_returns_200_and_restores_detail_children(
        self, auth_client, child_evals, composite_with_two_versions
    ):
        first, _second = child_evals
        composite, v1, _v2 = composite_with_two_versions

        response = auth_client.put(
            _set_default_url(composite.id, v1.id), {}, format="json"
        )
        assert response.status_code == 200, response.data
        assert response.data["result"] == {
            "id": str(v1.id),
            "version_number": 1,
            "is_default": True,
        }

        detail = auth_client.get(_composite_url(composite.id))
        assert detail.status_code == 200, detail.data
        assert [c["child_id"] for c in detail.data["result"]["children"]] == [
            str(first.id)
        ]

    def test_restore_on_composites_older_version_returns_200_with_new_version(
        self, auth_client, child_evals, composite_with_two_versions
    ):
        first, _second = child_evals
        composite, v1, _v2 = composite_with_two_versions

        response = auth_client.post(
            _restore_url(composite.id, v1.id), {}, format="json"
        )
        assert response.status_code == 200, response.data
        result = response.data["result"]
        assert result["version_number"] == 3
        assert result["is_default"] is True
        assert result["restored_from"] == 1

        detail = auth_client.get(_composite_url(composite.id))
        assert detail.status_code == 200, detail.data
        assert [c["child_id"] for c in detail.data["result"]["children"]] == [
            str(first.id)
        ]

    def test_set_default_with_deleted_child_returns_400_naming_child_and_leaves_detail_unchanged(
        self, auth_client, child_evals, composite_with_two_versions
    ):
        first, _second = child_evals
        composite, v1, v2 = composite_with_two_versions
        # Soft-delete the child recorded in v1, keep v2's current state intact on detail.
        EvalTemplate.all_objects.filter(pk=first.pk).update(deleted=True)
        before_detail = auth_client.get(_composite_url(composite.id))
        assert before_detail.status_code == 200

        response = auth_client.put(
            _set_default_url(composite.id, v1.id), {}, format="json"
        )
        assert response.status_code == 400, response.data
        assert first.name in str(response.data.get("message", ""))
        assert first.name in str(response.data.get("result", ""))

        after_detail = auth_client.get(_composite_url(composite.id))
        assert after_detail.status_code == 200
        assert (
            after_detail.data["result"]["children"]
            == before_detail.data["result"]["children"]
        )
        assert (
            EvalTemplateVersion.objects.get(eval_template=composite, is_default=True).id
            == v2.id
        )

    def test_restore_with_deleted_child_returns_400_naming_child_and_keeps_version_count(
        self, auth_client, child_evals, composite_with_two_versions
    ):
        first, _second = child_evals
        composite, v1, v2 = composite_with_two_versions
        EvalTemplate.all_objects.filter(pk=first.pk).update(deleted=True)

        response = auth_client.post(
            _restore_url(composite.id, v1.id), {}, format="json"
        )
        assert response.status_code == 400, response.data
        assert first.name in str(response.data.get("message", ""))
        assert first.name in str(response.data.get("result", ""))

        assert EvalTemplateVersion.objects.filter(eval_template=composite).count() == 2
        assert (
            EvalTemplateVersion.objects.get(eval_template=composite, is_default=True).id
            == v2.id
        )

    def test_edit_whose_version_write_fails_rolls_back_links(
        self, auth_client, child_evals, composite_with_two_versions, monkeypatch
    ):
        first, second = child_evals
        composite, _v1, _v2 = composite_with_two_versions
        calls = 0

        def failing_create_version(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            raise RuntimeError("synthetic version write outage")

        monkeypatch.setattr(
            EvalTemplateVersion.objects, "create_version", failing_create_version
        )

        response = auth_client.patch(
            _composite_url(composite.id),
            {"child_template_ids": [str(first.id)]},
            format="json",
        )
        assert response.status_code == 400, response.data
        assert calls == 1

        live_child_ids = list(
            CompositeEvalChild.objects.filter(parent=composite, deleted=False)
            .order_by("order")
            .values_list("child_id", flat=True)
        )
        assert live_child_ids == [first.id, second.id]

    def test_create_whose_first_version_fails_leaves_no_composite_and_no_links(
        self, auth_client, child_evals, monkeypatch
    ):
        first, _second = child_evals
        name = f"atomic-create-fail-{uuid.uuid4().hex[:6]}"
        calls = 0

        def failing_create_version(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            raise RuntimeError("synthetic v1 outage")

        monkeypatch.setattr(
            EvalTemplateVersion.objects, "create_version", failing_create_version
        )

        response = auth_client.post(
            CREATE_URL,
            {"name": name, "child_template_ids": [str(first.id)]},
            format="json",
        )
        assert response.status_code == 400, response.data
        assert calls == 1
        assert not EvalTemplate.all_objects.filter(name=name).exists()
        assert not CompositeEvalChild.all_objects.filter(parent__name=name).exists()

    def test_version_create_route_refuses_composite_with_400_and_adds_no_version(
        self, auth_client, organization, workspace
    ):
        composite = EvalTemplate.no_workspace_objects.create(
            name=f"no-manual-ver-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            config={},
            criteria="",
            visible_ui=True,
        )

        response = auth_client.post(
            _versions_create_url(composite.id),
            {"criteria": "should fail"},
            format="json",
        )
        assert response.status_code == 400, response.data
        assert "saving the composite" in str(response.data.get("message", "")).lower()
        assert "saving the composite" in str(response.data.get("result", "")).lower()
        assert EvalTemplateVersion.objects.filter(eval_template=composite).count() == 0

    def test_name_only_edit_preserves_pass_threshold_and_eval_tags_changed_after_first_read(
        self, auth_client, composite_with_two_versions, monkeypatch
    ):
        composite, _v1, _v2 = composite_with_two_versions
        EvalTemplate.all_objects.filter(pk=composite.pk).update(
            pass_threshold=0.5, eval_tags=["initial"]
        )

        real_get = EvalTemplate.objects.get
        hook_calls = 0

        def wrapped_get(*args, **kwargs):
            nonlocal hook_calls
            obj = real_get(*args, **kwargs)
            if hook_calls == 0 and obj.pk == composite.pk:
                hook_calls += 1
                EvalTemplate.all_objects.filter(pk=composite.pk).update(
                    pass_threshold=0.88,
                    eval_tags=["restored-tag"],
                )
            return obj

        monkeypatch.setattr(EvalTemplate.objects, "get", wrapped_get)

        new_name = f"renamed-composite-{uuid.uuid4().hex[:6]}"
        response = auth_client.patch(
            _composite_url(composite.id),
            {"name": new_name},
            format="json",
        )
        assert response.status_code == 200, response.data
        assert hook_calls == 1

        fresh = EvalTemplate.all_objects.get(pk=composite.pk)
        assert fresh.name == new_name
        assert fresh.pass_threshold == 0.88
        assert fresh.eval_tags == ["restored-tag"]
        assert response.data["result"]["tags"] == ["restored-tag"]
        latest_version = EvalTemplateVersion.objects.get(
            eval_template=composite, is_default=True
        )
        assert latest_version.pass_threshold == 0.88
        assert latest_version.eval_tags == ["restored-tag"]

    def test_pin_single_evaluator_set_default_and_restore_work_as_today(
        self, auth_client, organization, workspace, user
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name=f"single-eval-pin-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail", "rule_prompt": "v2 prompt"},
            criteria="v2 prompt",
            model="turing_large",
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={"output": "Pass/Fail", "rule_prompt": "v1 prompt"},
            criteria="v1 prompt",
            model="turing_small",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=template,
            config_snapshot={"output": "Pass/Fail", "rule_prompt": "v2 prompt"},
            criteria="v2 prompt",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )

        set_resp = auth_client.put(
            _set_default_url(template.id, v1.id), {}, format="json"
        )
        assert set_resp.status_code == 200, set_resp.data
        assert set_resp.data["result"] == {
            "id": str(v1.id),
            "version_number": 1,
            "is_default": True,
        }
        template.refresh_from_db()
        assert template.criteria == "v1 prompt"

        restore_resp = auth_client.post(
            _restore_url(template.id, v1.id), {}, format="json"
        )
        assert restore_resp.status_code == 200, restore_resp.data
        assert restore_resp.data["result"]["version_number"] == 3
        assert restore_resp.data["result"]["is_default"] is True
        assert restore_resp.data["result"]["restored_from"] == 1

    def test_pin_composite_create_and_edit_snapshot_shape_and_inaccessible_child_message(
        self, auth_client, child_evals
    ):
        first, second = child_evals
        create_resp = auth_client.post(
            CREATE_URL,
            {
                "name": f"snapshot-pin-{uuid.uuid4().hex[:6]}",
                "description": "v1 desc",
                "aggregation_enabled": True,
                "aggregation_function": "weighted_avg",
                "composite_child_axis": "pass_fail",
                "child_template_ids": [str(first.id)],
                "child_weights": {str(first.id): 2.0},
                "child_configs": {str(first.id): {"k": "v"}},
            },
            format="json",
        )
        assert create_resp.status_code == 200, create_resp.data
        comp_id = create_resp.data["result"]["id"]
        v1 = EvalTemplateVersion.objects.get(eval_template_id=comp_id, version_number=1)
        assert v1.config_snapshot == {
            "aggregation_enabled": True,
            "aggregation_function": "weighted_avg",
            "composite_child_axis": "pass_fail",
            "children": [
                {
                    "child_id": str(first.id),
                    "child_name": first.name,
                    "order": 0,
                    "weight": 2.0,
                    "config": {"k": "v"},
                    "pinned_version_id": None,
                }
            ],
        }

        edit_resp = auth_client.patch(
            _composite_url(comp_id),
            {
                "child_template_ids": [str(first.id), str(second.id)],
                "child_weights": {str(first.id): 1.5, str(second.id): 0.5},
            },
            format="json",
        )
        assert edit_resp.status_code == 200, edit_resp.data
        v2 = EvalTemplateVersion.objects.get(eval_template_id=comp_id, version_number=2)
        assert v2.config_snapshot == {
            "aggregation_enabled": True,
            "aggregation_function": "weighted_avg",
            "composite_child_axis": "pass_fail",
            "children": [
                {
                    "child_id": str(first.id),
                    "child_name": first.name,
                    "order": 0,
                    "weight": 1.5,
                    "config": {},
                    "pinned_version_id": None,
                },
                {
                    "child_id": str(second.id),
                    "child_name": second.name,
                    "order": 1,
                    "weight": 0.5,
                    "config": {},
                    "pinned_version_id": None,
                },
            ],
        }

        bad_id = str(uuid.uuid4())
        bad_create = auth_client.post(
            CREATE_URL,
            {
                "name": f"bad-child-create-{uuid.uuid4().hex[:6]}",
                "child_template_ids": [bad_id],
            },
            format="json",
        )
        assert bad_create.status_code == 400, bad_create.data
        assert (
            bad_create.data["message"]
            == "One or more child template IDs are invalid or not accessible."
        )

        bad_edit = auth_client.patch(
            _composite_url(comp_id),
            {"child_template_ids": [bad_id]},
            format="json",
        )
        assert bad_edit.status_code == 400, bad_edit.data
        assert (
            bad_edit.data["message"]
            == "One or more child template IDs are invalid or not accessible."
        )

    def test_set_default_and_restore_refuse_same_org_sibling_workspace_child_end_to_end(
        self, auth_client, organization, workspace, user, child_evals
    ):
        first, _second = child_evals
        sibling_workspace = Workspace.objects.create(
            name=f"Sibling WS {uuid.uuid4().hex[:6]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        sibling_child = EvalTemplate.no_workspace_objects.create(
            name=f"sibling-ws-child-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=sibling_workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            output_type_normalized="pass_fail",
            eval_tags=["llm"],
            visible_ui=True,
        )
        created = auth_client.post(
            CREATE_URL,
            {
                "name": f"sibling-scope-comp-{uuid.uuid4().hex[:6]}",
                "child_template_ids": [str(first.id)],
            },
            format="json",
        )
        assert created.status_code == 200, created.data
        composite = EvalTemplate.objects.get(id=created.data["result"]["id"])

        v_sibling = EvalTemplateVersion.objects.create_version(
            eval_template=composite,
            config_snapshot={
                "aggregation_enabled": True,
                "aggregation_function": "weighted_avg",
                "composite_child_axis": "pass_fail",
                "children": [
                    {
                        "child_id": str(sibling_child.id),
                        "child_name": sibling_child.name,
                        "order": 0,
                        "weight": 1.0,
                        "config": {},
                        "pinned_version_id": None,
                    }
                ],
            },
            criteria="",
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=False,
        )

        links_before = list(
            CompositeEvalChild.objects.filter(parent=composite, deleted=False)
            .order_by("order")
            .values_list("child_id", flat=True)
        )
        version_count_before = EvalTemplateVersion.objects.filter(
            eval_template=composite, deleted=False
        ).count()

        set_resp = auth_client.put(
            _set_default_url(composite.id, v_sibling.id), {}, format="json"
        )
        assert set_resp.status_code == 400, set_resp.data
        assert sibling_child.name in set_resp.data["message"]

        restore_resp = auth_client.post(
            _restore_url(composite.id, v_sibling.id), {}, format="json"
        )
        assert restore_resp.status_code == 400, restore_resp.data
        assert sibling_child.name in restore_resp.data["message"]

        links_after = list(
            CompositeEvalChild.objects.filter(parent=composite, deleted=False)
            .order_by("order")
            .values_list("child_id", flat=True)
        )
        assert links_after == links_before
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template=composite, deleted=False
            ).count()
            == version_count_before
        )

    def test_patch_name_only_skips_lazy_org_and_workspace_selects_and_handles_null_workspace(
        self, auth_client, child_evals
    ):
        first, _second = child_evals
        created = auth_client.post(
            CREATE_URL,
            {
                "name": f"patch-qcount-comp-{uuid.uuid4().hex[:6]}",
                "child_template_ids": [str(first.id)],
            },
            format="json",
        )
        assert created.status_code == 200, created.data
        composite_id = created.data["result"]["id"]

        with CaptureQueriesContext(connection) as ctx:
            resp = auth_client.patch(
                _composite_url(composite_id),
                {"name": f"patch-qcount-renamed-{uuid.uuid4().hex[:6]}"},
                format="json",
            )
        assert resp.status_code == 200, resp.data

        non_savepoint = [
            q["sql"]
            for q in ctx.captured_queries
            if not q["sql"]
            .lstrip()
            .upper()
            .startswith(("SAVEPOINT", "RELEASE SAVEPOINT"))
        ]
        lock_idx = next(
            idx for idx, sql in enumerate(non_savepoint) if "FOR UPDATE" in sql.upper()
        )
        post_lock_lazy_fks = [
            sql
            for sql in non_savepoint[lock_idx + 1 :]
            if (
                'FROM "accounts_organization"' in sql
                or 'FROM "accounts_workspace"' in sql
            )
            and "SELECT 1 " not in sql
            and "SELECT (1)" not in sql
        ]
        assert post_lock_lazy_fks == []
        assert len(non_savepoint) <= 14

        EvalTemplate.no_workspace_objects.filter(id=composite_id).update(workspace=None)
        null_ws_resp = auth_client.patch(
            _composite_url(composite_id),
            {"name": f"patch-null-ws-{uuid.uuid4().hex[:6]}"},
            format="json",
        )
        assert null_ws_resp.status_code == 200, null_ws_resp.data


@pytest.mark.integration
@pytest.mark.django_db
class TestCompositeViewsWiringAndBoundaries:
    """View-layer tests verifying service delegation, 400 preservation, atomicity, and row locking."""

    def test_set_default_delegates_to_service_and_preserves_refusal_message(
        self, auth_client, organization, workspace, user, monkeypatch
    ):
        composite = EvalTemplate.no_workspace_objects.create(
            name=f"wire-set-def-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            config={},
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=composite,
            config_snapshot={"children": []},
            criteria="",
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
        sibling_workspace = Workspace.objects.create(
            name=f"Sibling WS {uuid.uuid4().hex[:6]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        in_workspace_child = EvalTemplate.no_workspace_objects.create(
            name=f"wire-set-def-in-ws-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            visible_ui=True,
        )
        sibling_workspace_child = EvalTemplate.no_workspace_objects.create(
            name=f"wire-set-def-sib-ws-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=sibling_workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            visible_ui=True,
        )
        calls = []

        def ok_service(parent, version, *, organization, user_child_scope):
            calls.append((parent.id, version.id, organization.id, user_child_scope))

        monkeypatch.setattr(composite_versions, "set_composite_default", ok_service)
        resp = auth_client.put(_set_default_url(composite.id, v1.id), {}, format="json")
        assert resp.status_code == 200, resp.data
        assert len(calls) == 1
        assert calls[0][:3] == (composite.id, v1.id, organization.id)
        scoped_ids = set(
            EvalTemplate.no_workspace_objects.filter(
                id__in=[in_workspace_child.id, sibling_workspace_child.id]
            )
            .filter(calls[0][3])
            .values_list("id", flat=True)
        )
        assert scoped_ids == {in_workspace_child.id}
        assert resp.data["result"] == {
            "id": str(v1.id),
            "version_number": 1,
            "is_default": True,
        }

        def refuse_service(*_args, **_kwargs):
            raise CompositeVersionNotRestorable(
                "Evaluator 'missing-child' no longer exists."
            )

        monkeypatch.setattr(composite_versions, "set_composite_default", refuse_service)
        refused = auth_client.put(
            _set_default_url(composite.id, v1.id), {}, format="json"
        )
        assert refused.status_code == 400, refused.data
        assert refused.data["message"] == "Evaluator 'missing-child' no longer exists."
        assert refused.data["result"] == "Evaluator 'missing-child' no longer exists."

    def test_set_default_returns_400_when_composite_soft_deleted_before_service_lock(
        self, auth_client, organization, workspace, user, monkeypatch
    ):
        composite = EvalTemplate.no_workspace_objects.create(
            name=f"wire-set-def-del-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            config={},
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=composite,
            config_snapshot={"children": []},
            criteria="",
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
        real_set_default = composite_versions.set_composite_default
        calls = 0

        def delete_then_call(*args, **kwargs):
            nonlocal calls
            calls += 1
            EvalTemplate.all_objects.filter(pk=composite.pk).update(deleted=True)
            return real_set_default(*args, **kwargs)

        monkeypatch.setattr(
            composite_versions, "set_composite_default", delete_then_call
        )
        resp = auth_client.put(_set_default_url(composite.id, v1.id), {}, format="json")
        assert calls == 1
        assert resp.status_code == 400, resp.data
        assert resp.data["message"] == "Composite evaluator no longer exists."

    def test_restore_delegates_to_service_and_preserves_refusal_message(
        self, auth_client, organization, workspace, user, monkeypatch
    ):
        composite = EvalTemplate.no_workspace_objects.create(
            name=f"wire-restore-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            config={},
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=composite,
            config_snapshot={"children": []},
            criteria="",
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
        v2 = EvalTemplateVersion.objects.create_version(
            eval_template=composite,
            config_snapshot={"children": []},
            criteria="",
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
        sibling_workspace = Workspace.objects.create(
            name=f"Sibling WS {uuid.uuid4().hex[:6]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        in_workspace_child = EvalTemplate.no_workspace_objects.create(
            name=f"wire-restore-in-ws-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            visible_ui=True,
        )
        sibling_workspace_child = EvalTemplate.no_workspace_objects.create(
            name=f"wire-restore-sib-ws-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=sibling_workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            visible_ui=True,
        )
        calls = []

        def ok_restore(parent, source_version, *, organization, user_child_scope, user):
            calls.append(
                (
                    parent.id,
                    source_version.id,
                    organization.id,
                    user.id,
                    user_child_scope,
                )
            )
            return v2

        monkeypatch.setattr(
            composite_versions, "restore_composite_as_new_version", ok_restore
        )
        resp = auth_client.post(_restore_url(composite.id, v1.id), {}, format="json")
        assert resp.status_code == 200, resp.data
        assert len(calls) == 1
        assert calls[0][:4] == (composite.id, v1.id, organization.id, user.id)
        scoped_ids = set(
            EvalTemplate.no_workspace_objects.filter(
                id__in=[in_workspace_child.id, sibling_workspace_child.id]
            )
            .filter(calls[0][4])
            .values_list("id", flat=True)
        )
        assert scoped_ids == {in_workspace_child.id}
        assert resp.data["result"] == {
            "id": str(v2.id),
            "version_number": 2,
            "is_default": True,
            "restored_from": 1,
        }

        def refuse_restore(*_args, **_kwargs):
            raise CompositeVersionNotRestorable(
                "Evaluator 'gone-child' no longer exists."
            )

        monkeypatch.setattr(
            composite_versions, "restore_composite_as_new_version", refuse_restore
        )
        refused = auth_client.post(_restore_url(composite.id, v1.id), {}, format="json")
        assert refused.status_code == 400, refused.data
        assert refused.data["message"] == "Evaluator 'gone-child' no longer exists."
        assert refused.data["result"] == "Evaluator 'gone-child' no longer exists."

    def test_restore_returns_400_when_composite_soft_deleted_before_service_lock(
        self, auth_client, organization, workspace, user, monkeypatch
    ):
        composite = EvalTemplate.no_workspace_objects.create(
            name=f"wire-restore-del-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            template_type="composite",
            config={},
            visible_ui=True,
        )
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=composite,
            config_snapshot={"children": []},
            criteria="",
            model="",
            user=user,
            organization=organization,
            workspace=workspace,
            make_default=True,
        )
        real_restore = composite_versions.restore_composite_as_new_version
        calls = 0

        def delete_then_call(*args, **kwargs):
            nonlocal calls
            calls += 1
            EvalTemplate.all_objects.filter(pk=composite.pk).update(deleted=True)
            return real_restore(*args, **kwargs)

        monkeypatch.setattr(
            composite_versions, "restore_composite_as_new_version", delete_then_call
        )
        resp = auth_client.post(_restore_url(composite.id, v1.id), {}, format="json")
        assert calls == 1
        assert resp.status_code == 400, resp.data
        assert resp.data["message"] == "Composite evaluator no longer exists."
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template=composite, deleted=False
            ).count()
            == 1
        )

    def test_create_and_edit_delegate_to_find_children_and_snapshot(
        self, auth_client, child_evals, monkeypatch
    ):
        first, second = child_evals
        find_calls = []
        snap_calls = []

        def spy_find(child_ids, *, organization, user_child_scope):
            find_calls.append(list(child_ids))
            return _stub_find_children(
                child_ids, organization=organization, user_child_scope=user_child_scope
            )

        def spy_snap(parent, links):
            snap_calls.append(len(links))
            return _stub_snapshot(parent, links)

        monkeypatch.setattr(composite_versions, "find_composite_children", spy_find)
        monkeypatch.setattr(composite_versions, "composite_version_snapshot", spy_snap)

        created = auth_client.post(
            CREATE_URL,
            {
                "name": f"wire-delegate-{uuid.uuid4().hex[:6]}",
                "child_template_ids": [str(first.id)],
            },
            format="json",
        )
        assert created.status_code == 200, created.data
        assert find_calls == [[str(first.id)]]
        assert snap_calls == [1]

        comp_id = created.data["result"]["id"]
        edited = auth_client.patch(
            _composite_url(comp_id),
            {"child_template_ids": [str(first.id), str(second.id)]},
            format="json",
        )
        assert edited.status_code == 200, edited.data
        assert find_calls == [[str(first.id)], [str(first.id), str(second.id)]]
        assert snap_calls == [1, 2]

    def test_create_and_edit_atomic_rollback_and_locked_copy_with_stubbed_service(
        self, auth_client, child_evals, monkeypatch
    ):
        first, second = child_evals
        monkeypatch.setattr(
            composite_versions, "find_composite_children", _stub_find_children
        )
        monkeypatch.setattr(
            composite_versions, "composite_version_snapshot", _stub_snapshot
        )

        created = auth_client.post(
            CREATE_URL,
            {
                "name": f"wire-atomic-{uuid.uuid4().hex[:6]}",
                "child_template_ids": [str(first.id), str(second.id)],
            },
            format="json",
        )
        assert created.status_code == 200, created.data
        comp_id = created.data["result"]["id"]

        # 1. Name-only edit works on locked copy and keeps concurrently changed fields.
        EvalTemplate.all_objects.filter(pk=comp_id).update(
            pass_threshold=0.5, eval_tags=["before"]
        )
        real_get = EvalTemplate.objects.get
        hook_calls = 0

        def mutate_after_first_read(*args, **kwargs):
            nonlocal hook_calls
            obj = real_get(*args, **kwargs)
            if hook_calls == 0 and str(obj.pk) == str(comp_id):
                hook_calls += 1
                EvalTemplate.all_objects.filter(pk=comp_id).update(
                    pass_threshold=0.77,
                    eval_tags=["concurrent-tag"],
                )
            return obj

        monkeypatch.setattr(EvalTemplate.objects, "get", mutate_after_first_read)
        renamed = f"wire-renamed-{uuid.uuid4().hex[:6]}"
        patch_resp = auth_client.patch(
            _composite_url(comp_id), {"name": renamed}, format="json"
        )
        assert patch_resp.status_code == 200, patch_resp.data
        assert hook_calls == 1
        fresh = EvalTemplate.all_objects.get(pk=comp_id)
        assert fresh.name == renamed
        assert fresh.pass_threshold == 0.77
        assert fresh.eval_tags == ["concurrent-tag"]
        assert patch_resp.data["result"]["tags"] == ["concurrent-tag"]
        latest_version = EvalTemplateVersion.objects.get(
            eval_template_id=comp_id, is_default=True
        )
        assert latest_version.pass_threshold == 0.77
        assert latest_version.eval_tags == ["concurrent-tag"]

        # 2. Edit whose version write fails rolls back links cleanly.
        monkeypatch.setattr(EvalTemplate.objects, "get", real_get)
        real_create_version = EvalTemplateVersion.objects.create_version
        create_version_calls = 0

        def failing_create_version(*_args, **_kwargs):
            nonlocal create_version_calls
            create_version_calls += 1
            raise RuntimeError("boom")

        monkeypatch.setattr(
            EvalTemplateVersion.objects, "create_version", failing_create_version
        )
        bad_patch = auth_client.patch(
            _composite_url(comp_id),
            {"child_template_ids": [str(first.id)]},
            format="json",
        )
        assert bad_patch.status_code == 400, bad_patch.data
        assert create_version_calls == 1
        live_ids = list(
            CompositeEvalChild.objects.filter(parent_id=comp_id, deleted=False)
            .order_by("order")
            .values_list("child_id", flat=True)
        )
        assert live_ids == [first.id, second.id]

        # 3. Create whose first version fails rolls back parent and links.
        bad_name = f"wire-create-rollback-{uuid.uuid4().hex[:6]}"
        bad_create = auth_client.post(
            CREATE_URL,
            {"name": bad_name, "child_template_ids": [str(first.id)]},
            format="json",
        )
        assert bad_create.status_code == 400, bad_create.data
        assert create_version_calls == 2
        assert not EvalTemplate.all_objects.filter(name=bad_name).exists()
        assert not CompositeEvalChild.all_objects.filter(parent__name=bad_name).exists()

        # 4. Row deleted between first read and lock returns the same 404.
        monkeypatch.setattr(
            EvalTemplateVersion.objects, "create_version", real_create_version
        )
        deleted_hook_calls = 0

        def delete_after_first_read(*args, **kwargs):
            nonlocal deleted_hook_calls
            obj = real_get(*args, **kwargs)
            if deleted_hook_calls == 0 and str(obj.pk) == str(comp_id):
                deleted_hook_calls += 1
                EvalTemplate.all_objects.filter(pk=comp_id).update(deleted=True)
            return obj

        monkeypatch.setattr(EvalTemplate.objects, "get", delete_after_first_read)
        gone_resp = auth_client.patch(
            _composite_url(comp_id), {"description": "too late"}, format="json"
        )
        assert gone_resp.status_code == 404, gone_resp.data
        assert gone_resp.data["message"] == "Composite eval template not found."
        assert deleted_hook_calls == 1
