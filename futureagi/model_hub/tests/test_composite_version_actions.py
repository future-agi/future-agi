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
            # An ordinary composite's version records that it has no jury.
            "jury": None,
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
            "jury": None,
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
        null_ws_parent = EvalTemplate.no_workspace_objects.get(id=composite_id)
        assert null_ws_parent.workspace_id is None

    def test_patch_child_fields_only_uses_constant_query_count_across_child_counts(
        self, auth_client, organization, workspace, user
    ):
        def _non_savepoint_count(ctx) -> int:
            return len(
                [
                    q["sql"]
                    for q in ctx.captured_queries
                    if not q["sql"]
                    .lstrip()
                    .upper()
                    .startswith(("SAVEPOINT", "RELEASE SAVEPOINT"))
                ]
            )

        def _measure_child_fields_patch(count: int) -> int:
            pairs = []
            for idx in range(count):
                child = EvalTemplate.no_workspace_objects.create(
                    name=f"wpatch-{count}-child-{idx}-{uuid.uuid4().hex[:6]}",
                    organization=organization,
                    workspace=workspace,
                    owner=OwnerChoices.USER.value,
                    config={"output": "Pass/Fail"},
                    output_type_normalized="pass_fail",
                    eval_tags=["llm"],
                    visible_ui=True,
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
                pairs.append((child, ver))
            created = auth_client.post(
                CREATE_URL,
                {
                    "name": f"wpatch-comp-{count}-{uuid.uuid4().hex[:6]}",
                    "child_template_ids": [str(c.id) for c, _ in pairs],
                },
                format="json",
            )
            assert created.status_code == 200, created.data
            comp_id = created.data["result"]["id"]

            new_weights = {
                str(c.id): round(0.5 + 0.25 * idx, 2)
                for idx, (c, _) in enumerate(pairs)
            }
            new_pins = {str(c.id): str(v.id) for c, v in pairs}
            new_configs = {str(c.id): {"idx": idx} for idx, (c, _) in enumerate(pairs)}
            with CaptureQueriesContext(connection) as ctx:
                resp = auth_client.patch(
                    _composite_url(comp_id),
                    {
                        "child_weights": new_weights,
                        "child_pinned_versions": new_pins,
                        "child_configs": new_configs,
                    },
                    format="json",
                )
            assert resp.status_code == 200, resp.data
            saved_rows = list(
                CompositeEvalChild.objects.filter(
                    parent_id=comp_id, deleted=False
                ).values_list("child_id", "weight", "pinned_version_id", "config")
            )
            assert {str(cid): w for cid, w, _, _ in saved_rows} == new_weights
            assert {str(cid): str(vid) for cid, _, vid, _ in saved_rows} == new_pins
            assert {str(cid): cfg for cid, _, _, cfg in saved_rows} == new_configs
            return _non_savepoint_count(ctx)

        queries_2 = _measure_child_fields_patch(2)
        queries_4 = _measure_child_fields_patch(4)
        assert queries_2 == queries_4

    def test_create_patch_with_children_and_get_use_constant_query_count_across_child_counts(
        self, auth_client, organization, workspace, user
    ):
        def _non_savepoint_count(ctx) -> int:
            return len(
                [
                    q["sql"]
                    for q in ctx.captured_queries
                    if not q["sql"]
                    .lstrip()
                    .upper()
                    .startswith(("SAVEPOINT", "RELEASE SAVEPOINT"))
                ]
            )

        def _make_pinned_children(prefix: str, count: int):
            pairs = []
            for idx in range(count):
                child = EvalTemplate.no_workspace_objects.create(
                    name=f"{prefix}-{count}-child-{idx}-{uuid.uuid4().hex[:6]}",
                    organization=organization,
                    workspace=workspace,
                    owner=OwnerChoices.USER.value,
                    config={"output": "Pass/Fail"},
                    output_type_normalized="pass_fail",
                    eval_tags=["llm"],
                    visible_ui=True,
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
                pairs.append((child, ver))
            return pairs

        def _measure_all(count: int) -> tuple[int, int, int]:
            pairs = _make_pinned_children("scale-a", count)
            alt_pairs = _make_pinned_children("scale-b", count)

            with CaptureQueriesContext(connection) as create_ctx:
                created = auth_client.post(
                    CREATE_URL,
                    {
                        "name": f"scale-comp-{count}-{uuid.uuid4().hex[:6]}",
                        "child_template_ids": [str(c.id) for c, _ in pairs],
                        "child_pinned_versions": {
                            str(c.id): str(v.id) for c, v in pairs
                        },
                    },
                    format="json",
                )
            assert created.status_code == 200, created.data
            comp_id = created.data["result"]["id"]

            with CaptureQueriesContext(connection) as patch_ctx:
                patched = auth_client.patch(
                    _composite_url(comp_id),
                    {
                        "child_template_ids": [str(c.id) for c, _ in alt_pairs],
                        "child_pinned_versions": {
                            str(c.id): str(v.id) for c, v in alt_pairs
                        },
                    },
                    format="json",
                )
            assert patched.status_code == 200, patched.data

            with CaptureQueriesContext(connection) as get_ctx:
                fetched = auth_client.get(_composite_url(comp_id))
            assert fetched.status_code == 200, fetched.data
            assert len(fetched.data["result"]["children"]) == count

            return (
                _non_savepoint_count(create_ctx),
                _non_savepoint_count(patch_ctx),
                _non_savepoint_count(get_ctx),
            )

        # Warm middleware/auth lookup before measuring.
        _measure_all(2)
        create_2, patch_2, get_2 = _measure_all(2)
        create_4, patch_4, get_4 = _measure_all(4)
        assert create_2 == create_4
        assert patch_2 == patch_4
        assert get_2 == get_4

    def test_patch_returns_404_when_composite_soft_deleted_between_read_and_lock(
        self, auth_client, child_evals, monkeypatch
    ):
        first, second = child_evals
        created = auth_client.post(
            CREATE_URL,
            {
                "name": f"patch-concurrent-del-{uuid.uuid4().hex[:6]}",
                "child_template_ids": [str(first.id), str(second.id)],
            },
            format="json",
        )
        assert created.status_code == 200, created.data
        comp_id = created.data["result"]["id"]

        real_get = EvalTemplate.objects.get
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
        real_find = composite_versions.find_composite_children
        real_snap = composite_versions.composite_version_snapshot
        find_calls = []
        snap_calls = []

        def spy_find(child_ids, *, organization, user_child_scope):
            find_calls.append(list(child_ids))
            return real_find(
                child_ids, organization=organization, user_child_scope=user_child_scope
            )

        def spy_snap(parent, links):
            snap_calls.append(len(links))
            return real_snap(parent, links)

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


_ABSENT = object()


def _non_savepoint_sql(ctx: CaptureQueriesContext) -> list[str]:
    return [
        q["sql"]
        for q in ctx.captured_queries
        if not q["sql"].lstrip().upper().startswith(("SAVEPOINT", "RELEASE SAVEPOINT"))
    ]


@pytest.mark.integration
@pytest.mark.django_db
class TestCompositePatchPinPreservation:
    """Composite PATCH pin preservation, partial merge, dead-pin validation, and lock order."""

    @staticmethod
    def _make_child_with_versions(
        organization, workspace, user, prefix: str, version_count: int = 1
    ):
        child = EvalTemplate.no_workspace_objects.create(
            name=f"{prefix}-{uuid.uuid4().hex[:6]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            output_type_normalized="pass_fail",
            eval_tags=["llm"],
            visible_ui=True,
        )
        versions = []
        for idx in range(version_count):
            ver = EvalTemplateVersion.objects.create_version(
                eval_template=child,
                prompt_messages=[],
                config_snapshot={"output": "Pass/Fail", "rev": idx + 1},
                criteria=f"criteria-{idx + 1}",
                model="turing_large",
                user=user,
                organization=organization,
                workspace=workspace,
                output_type_normalized="pass_fail",
                make_default=True,
            )
            versions.append(ver)
        return child, versions

    @staticmethod
    def _create_composite(auth_client, name_prefix: str, children_and_pins):
        payload: dict[str, object] = {
            "name": f"{name_prefix}-{uuid.uuid4().hex[:6]}",
            "child_template_ids": [str(c.id) for c, _ in children_and_pins],
        }
        pins = {str(c.id): str(v.id) for c, v in children_and_pins if v is not None}
        if pins:
            payload["child_pinned_versions"] = pins
        resp = auth_client.post(CREATE_URL, payload, format="json")
        assert resp.status_code == 200, resp.data
        return resp.data["result"]["id"]

    @staticmethod
    def _live_child_pins(comp_id):
        return [
            (link.child_id, link.pinned_version_id, link.order)
            for link in CompositeEvalChild.objects.filter(
                parent_id=comp_id, deleted=False
            ).order_by("order")
        ]

    @staticmethod
    def _response_child_pins(resp):
        return [
            (
                item["child_id"],
                item["pinned_version_id"],
                item["pinned_version_number"],
                item["order"],
            )
            for item in resp.data["result"]["children"]
        ]

    @pytest.mark.parametrize(
        "pins_field", [_ABSENT, None, {}], ids=["absent", "null", "empty"]
    )
    def test_patch_child_list_preserves_retained_pins_when_pins_absent_null_or_empty(
        self, auth_client, organization, workspace, user, pins_field
    ):
        child_a, [va1] = self._make_child_with_versions(
            organization, workspace, user, "pin-a"
        )
        child_b, [vb1] = self._make_child_with_versions(
            organization, workspace, user, "pin-b"
        )
        child_c, _ = self._make_child_with_versions(
            organization, workspace, user, "pin-c", version_count=0
        )
        child_d, [vd1] = self._make_child_with_versions(
            organization, workspace, user, "pin-d"
        )

        comp_id = self._create_composite(
            auth_client,
            "preserve-pins",
            [(child_a, va1), (child_b, vb1), (child_d, vd1)],
        )

        patch_body: dict[str, object] = {
            "child_template_ids": [str(child_b.id), str(child_a.id), str(child_c.id)]
        }
        if pins_field is not _ABSENT:
            patch_body["child_pinned_versions"] = pins_field

        patched = auth_client.patch(_composite_url(comp_id), patch_body, format="json")
        assert patched.status_code == 200, patched.data
        assert self._response_child_pins(patched) == [
            (str(child_b.id), str(vb1.id), vb1.version_number, 0),
            (str(child_a.id), str(va1.id), va1.version_number, 1),
            (str(child_c.id), None, None, 2),
        ]
        assert self._live_child_pins(comp_id) == [
            (child_b.id, vb1.id, 0),
            (child_a.id, va1.id, 1),
            (child_c.id, None, 2),
        ]
        assert not CompositeEvalChild.objects.filter(
            parent_id=comp_id, child=child_d, deleted=False
        ).exists()
        assert CompositeEvalChild.all_objects.filter(
            parent_id=comp_id, child=child_d, deleted=True
        ).exists()

        v2 = EvalTemplateVersion.objects.get(eval_template_id=comp_id, version_number=2)
        assert [
            (entry["child_id"], entry["pinned_version_id"], entry["order"])
            for entry in v2.config_snapshot["children"]
        ] == [
            (str(child_b.id), str(vb1.id), 0),
            (str(child_a.id), str(va1.id), 1),
            (str(child_c.id), None, 2),
        ]

        readd_body: dict[str, object] = {
            "child_template_ids": [
                str(child_b.id),
                str(child_a.id),
                str(child_c.id),
                str(child_d.id),
            ]
        }
        if pins_field is not _ABSENT:
            readd_body["child_pinned_versions"] = pins_field

        readded = auth_client.patch(_composite_url(comp_id), readd_body, format="json")
        assert readded.status_code == 200, readded.data
        assert self._response_child_pins(readded) == [
            (str(child_b.id), str(vb1.id), vb1.version_number, 0),
            (str(child_a.id), str(va1.id), va1.version_number, 1),
            (str(child_c.id), None, None, 2),
            (str(child_d.id), None, None, 3),
        ]
        assert self._live_child_pins(comp_id) == [
            (child_b.id, vb1.id, 0),
            (child_a.id, va1.id, 1),
            (child_c.id, None, 2),
            (child_d.id, None, 3),
        ]
        v3 = EvalTemplateVersion.objects.get(eval_template_id=comp_id, version_number=3)
        assert [
            (entry["child_id"], entry["pinned_version_id"], entry["order"])
            for entry in v3.config_snapshot["children"]
        ] == [
            (str(child_b.id), str(vb1.id), 0),
            (str(child_a.id), str(va1.id), 1),
            (str(child_c.id), None, 2),
            (str(child_d.id), None, 3),
        ]

    def test_patch_child_list_with_partial_pins_merges_and_keeps_unmentioned_children(
        self, auth_client, organization, workspace, user
    ):
        child_a, [va1] = self._make_child_with_versions(
            organization, workspace, user, "merge-a"
        )
        child_b, [vb1] = self._make_child_with_versions(
            organization, workspace, user, "merge-b"
        )
        child_c, [vc1, vc2] = self._make_child_with_versions(
            organization, workspace, user, "merge-c", version_count=2
        )

        comp_id = self._create_composite(
            auth_client, "partial-merge", [(child_a, va1), (child_b, vb1)]
        )
        all_three = [str(child_a.id), str(child_b.id), str(child_c.id)]

        resp_a = auth_client.patch(
            _composite_url(comp_id),
            {
                "child_template_ids": all_three,
                "child_pinned_versions": {str(child_c.id): str(vc1.id)},
            },
            format="json",
        )
        assert resp_a.status_code == 200, resp_a.data
        assert self._response_child_pins(resp_a) == [
            (str(child_a.id), str(va1.id), va1.version_number, 0),
            (str(child_b.id), str(vb1.id), vb1.version_number, 1),
            (str(child_c.id), str(vc1.id), vc1.version_number, 2),
        ]
        assert self._live_child_pins(comp_id) == [
            (child_a.id, va1.id, 0),
            (child_b.id, vb1.id, 1),
            (child_c.id, vc1.id, 2),
        ]

        resp_b = auth_client.patch(
            _composite_url(comp_id),
            {
                "child_template_ids": all_three,
                "child_pinned_versions": {str(child_a.id): None},
            },
            format="json",
        )
        assert resp_b.status_code == 200, resp_b.data
        assert self._response_child_pins(resp_b) == [
            (str(child_a.id), None, None, 0),
            (str(child_b.id), str(vb1.id), vb1.version_number, 1),
            (str(child_c.id), str(vc1.id), vc1.version_number, 2),
        ]
        assert self._live_child_pins(comp_id) == [
            (child_a.id, None, 0),
            (child_b.id, vb1.id, 1),
            (child_c.id, vc1.id, 2),
        ]

        resp_c = auth_client.patch(
            _composite_url(comp_id),
            {
                "child_template_ids": all_three,
                "child_pinned_versions": {
                    str(child_b.id): "",
                    str(child_c.id): str(vc2.id),
                },
            },
            format="json",
        )
        assert resp_c.status_code == 200, resp_c.data
        assert self._response_child_pins(resp_c) == [
            (str(child_a.id), None, None, 0),
            (str(child_b.id), None, None, 1),
            (str(child_c.id), str(vc2.id), vc2.version_number, 2),
        ]
        assert self._live_child_pins(comp_id) == [
            (child_a.id, None, 0),
            (child_b.id, None, 1),
            (child_c.id, vc2.id, 2),
        ]

    def test_patch_child_list_refuses_soft_deleted_or_mismatched_retained_pin_without_writing_and_allows_removal_or_override(
        self, auth_client, organization, workspace, user
    ):
        from accounts.models.organization import Organization
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.user import User
        from accounts.models.workspace import WorkspaceMembership
        from conftest import WorkspaceAwareAPIClient
        from tfc.constants.levels import Level
        from tfc.constants.roles import OrganizationRoles

        child_a, [va1, va2] = self._make_child_with_versions(
            organization, workspace, user, "deadpin-a", version_count=2
        )
        child_b, [vb1] = self._make_child_with_versions(
            organization, workspace, user, "deadpin-b"
        )

        comp_id = self._create_composite(
            auth_client, "deadpin-comp", [(child_a, va1), (child_b, vb1)]
        )
        EvalTemplateVersion.all_objects.filter(pk=va1.pk).update(deleted=True)

        links_before = self._live_child_pins(comp_id)
        description_before = EvalTemplate.objects.get(pk=comp_id).description
        versions_before = EvalTemplateVersion.objects.filter(
            eval_template_id=comp_id, deleted=False
        ).count()

        refused_dead = auth_client.patch(
            _composite_url(comp_id),
            {
                "description": "must-not-persist",
                "child_template_ids": [str(child_a.id), str(child_b.id)],
            },
            format="json",
        )
        assert refused_dead.status_code == 400, refused_dead.data
        assert str(va1.id) in str(refused_dead.data.get("message", ""))
        assert str(child_a.id) in str(refused_dead.data.get("message", ""))
        assert self._live_child_pins(comp_id) == links_before
        assert EvalTemplate.objects.get(pk=comp_id).description == description_before
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template_id=comp_id, deleted=False
            ).count()
            == versions_before
        )

        # Tenancy check must still reject another org's caller with 404 (never 400).
        suffix = uuid.uuid4().hex[:8]
        other_org = Organization.objects.create(name=f"Other Org {suffix}")
        other_user = User.objects.create_user(
            email=f"other-{suffix}@futureagi.com",
            password="testpassword123",
            name="Other User",
            organization=other_org,
            organization_role=OrganizationRoles.OWNER,
        )
        other_org_membership, _ = (
            OrganizationMembership.no_workspace_objects.get_or_create(
                user=other_user,
                organization=other_org,
                defaults={
                    "role": OrganizationRoles.OWNER,
                    "level": Level.OWNER,
                    "is_active": True,
                },
            )
        )
        other_ws = Workspace.objects.create(
            name=f"Other WS {suffix}",
            organization=other_org,
            is_default=True,
            is_active=True,
            created_by=other_user,
        )
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=other_user,
            workspace=other_ws,
            defaults={
                "role": "Workspace Owner",
                "level": Level.OWNER,
                "is_active": True,
                "organization_membership": other_org_membership,
            },
        )
        other_client = WorkspaceAwareAPIClient()
        other_client.force_authenticate(user=other_user)
        other_client.set_workspace(other_ws)
        cross_org = other_client.patch(
            _composite_url(comp_id),
            {"child_template_ids": [str(child_a.id), str(child_b.id)]},
            format="json",
        )
        assert cross_org.status_code == 404, cross_org.data
        assert self._live_child_pins(comp_id) == links_before
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template_id=comp_id, deleted=False
            ).count()
            == versions_before
        )

        override_ok = auth_client.patch(
            _composite_url(comp_id),
            {
                "child_template_ids": [str(child_a.id), str(child_b.id)],
                "child_pinned_versions": {str(child_a.id): None},
            },
            format="json",
        )
        assert override_ok.status_code == 200, override_ok.data
        assert self._response_child_pins(override_ok) == [
            (str(child_a.id), None, None, 0),
            (str(child_b.id), str(vb1.id), vb1.version_number, 1),
        ]
        assert self._live_child_pins(comp_id) == [
            (child_a.id, None, 0),
            (child_b.id, vb1.id, 1),
        ]

        va_dead = EvalTemplateVersion.objects.create_version(
            eval_template=child_a,
            prompt_messages=[],
            config_snapshot={"output": "Pass/Fail", "rev": 3},
            criteria="criteria-3",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
            output_type_normalized="pass_fail",
            make_default=False,
        )
        comp_remove_id = self._create_composite(
            auth_client, "deadpin-remove", [(child_a, va_dead), (child_b, vb1)]
        )
        EvalTemplateVersion.all_objects.filter(pk=va_dead.pk).update(deleted=True)
        removed_ok = auth_client.patch(
            _composite_url(comp_remove_id),
            {"child_template_ids": [str(child_b.id)]},
            format="json",
        )
        assert removed_ok.status_code == 200, removed_ok.data
        assert self._response_child_pins(removed_ok) == [
            (str(child_b.id), str(vb1.id), vb1.version_number, 0),
        ]
        assert self._live_child_pins(comp_remove_id) == [(child_b.id, vb1.id, 0)]

        comp_mismatch_id = self._create_composite(
            auth_client, "mismatch-pin", [(child_a, va2), (child_b, vb1)]
        )
        CompositeEvalChild.objects.filter(
            parent_id=comp_mismatch_id, child=child_a, deleted=False
        ).update(pinned_version=vb1)
        mismatch_links_before = self._live_child_pins(comp_mismatch_id)
        mismatch_description_before = EvalTemplate.objects.get(
            pk=comp_mismatch_id
        ).description
        mismatch_versions_before = EvalTemplateVersion.objects.filter(
            eval_template_id=comp_mismatch_id, deleted=False
        ).count()

        refused_mismatch = auth_client.patch(
            _composite_url(comp_mismatch_id),
            {
                "description": "must-not-persist",
                "child_template_ids": [str(child_a.id), str(child_b.id)],
            },
            format="json",
        )
        assert refused_mismatch.status_code == 400, refused_mismatch.data
        assert str(vb1.id) in str(refused_mismatch.data.get("message", ""))
        assert str(child_a.id) in str(refused_mismatch.data.get("message", ""))
        assert self._live_child_pins(comp_mismatch_id) == mismatch_links_before
        assert (
            EvalTemplate.objects.get(pk=comp_mismatch_id).description
            == mismatch_description_before
        )
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template_id=comp_mismatch_id, deleted=False
            ).count()
            == mismatch_versions_before
        )

    def test_patch_without_child_list_refuses_soft_deleted_or_mismatched_retained_pin_without_writing_and_allows_override(
        self, auth_client, organization, workspace, user
    ):
        child_a, [va1, va2] = self._make_child_with_versions(
            organization, workspace, user, "pinonly-a", version_count=2
        )
        child_b, [vb1, vb2] = self._make_child_with_versions(
            organization, workspace, user, "pinonly-b", version_count=2
        )

        comp_id = self._create_composite(
            auth_client, "pinonly-dead", [(child_a, va1), (child_b, vb1)]
        )
        EvalTemplateVersion.all_objects.filter(pk=va1.pk).update(deleted=True)

        links_before = self._live_child_pins(comp_id)
        weights_before = list(
            CompositeEvalChild.objects.filter(parent_id=comp_id, deleted=False)
            .order_by("order")
            .values_list("child_id", "weight")
        )
        description_before = EvalTemplate.objects.get(pk=comp_id).description
        versions_before = EvalTemplateVersion.objects.filter(
            eval_template_id=comp_id, deleted=False
        ).count()

        for payload in (
            {
                "description": "must-not-persist",
                "child_weights": {str(child_b.id): 3.0},
                "child_pinned_versions": {str(child_b.id): str(vb2.id)},
            },
            {
                "description": "must-not-persist",
                "child_pinned_versions": {},
            },
            {
                "description": "must-not-persist",
            },
        ):
            refused = auth_client.patch(_composite_url(comp_id), payload, format="json")
            assert refused.status_code == 400, refused.data
            assert str(va1.id) in str(refused.data.get("message", ""))
            assert str(child_a.id) in str(refused.data.get("message", ""))
            assert self._live_child_pins(comp_id) == links_before
            assert (
                list(
                    CompositeEvalChild.objects.filter(parent_id=comp_id, deleted=False)
                    .order_by("order")
                    .values_list("child_id", "weight")
                )
                == weights_before
            )
            assert (
                EvalTemplate.objects.get(pk=comp_id).description == description_before
            )
            assert (
                EvalTemplateVersion.objects.filter(
                    eval_template_id=comp_id, deleted=False
                ).count()
                == versions_before
            )

        override_ok = auth_client.patch(
            _composite_url(comp_id),
            {"child_pinned_versions": {str(child_a.id): None}},
            format="json",
        )
        assert override_ok.status_code == 200, override_ok.data
        assert self._response_child_pins(override_ok) == [
            (str(child_a.id), None, None, 0),
            (str(child_b.id), str(vb1.id), vb1.version_number, 1),
        ]
        assert self._live_child_pins(comp_id) == [
            (child_a.id, None, 0),
            (child_b.id, vb1.id, 1),
        ]

        comp_mismatch_id = self._create_composite(
            auth_client, "pinonly-mismatch", [(child_a, va2), (child_b, vb1)]
        )
        CompositeEvalChild.objects.filter(
            parent_id=comp_mismatch_id, child=child_a, deleted=False
        ).update(pinned_version=vb1)

        mismatch_links_before = self._live_child_pins(comp_mismatch_id)
        mismatch_weights_before = list(
            CompositeEvalChild.objects.filter(parent_id=comp_mismatch_id, deleted=False)
            .order_by("order")
            .values_list("child_id", "weight")
        )
        mismatch_description_before = EvalTemplate.objects.get(
            pk=comp_mismatch_id
        ).description
        mismatch_versions_before = EvalTemplateVersion.objects.filter(
            eval_template_id=comp_mismatch_id, deleted=False
        ).count()

        for payload in (
            {
                "description": "must-not-persist",
                "child_weights": {str(child_b.id): 3.0},
                "child_pinned_versions": {str(child_b.id): str(vb2.id)},
            },
            {
                "description": "must-not-persist",
            },
        ):
            refused_mismatch = auth_client.patch(
                _composite_url(comp_mismatch_id), payload, format="json"
            )
            assert refused_mismatch.status_code == 400, refused_mismatch.data
            assert str(vb1.id) in str(refused_mismatch.data.get("message", ""))
            assert str(child_a.id) in str(refused_mismatch.data.get("message", ""))
            assert self._live_child_pins(comp_mismatch_id) == mismatch_links_before
            assert (
                list(
                    CompositeEvalChild.objects.filter(
                        parent_id=comp_mismatch_id, deleted=False
                    )
                    .order_by("order")
                    .values_list("child_id", "weight")
                )
                == mismatch_weights_before
            )
            assert (
                EvalTemplate.objects.get(pk=comp_mismatch_id).description
                == mismatch_description_before
            )
            assert (
                EvalTemplateVersion.objects.filter(
                    eval_template_id=comp_mismatch_id, deleted=False
                ).count()
                == mismatch_versions_before
            )

        repair_ok = auth_client.patch(
            _composite_url(comp_mismatch_id),
            {"child_pinned_versions": {str(child_a.id): str(va2.id)}},
            format="json",
        )
        assert repair_ok.status_code == 200, repair_ok.data
        assert self._response_child_pins(repair_ok) == [
            (str(child_a.id), str(va2.id), va2.version_number, 0),
            (str(child_b.id), str(vb1.id), vb1.version_number, 1),
        ]
        assert self._live_child_pins(comp_mismatch_id) == [
            (child_a.id, va2.id, 0),
            (child_b.id, vb1.id, 1),
        ]

    def test_patch_child_list_omitting_pins_reads_live_pins_after_parent_lock(
        self, auth_client, organization, workspace, user, monkeypatch
    ):
        child_a, [va1, va2] = self._make_child_with_versions(
            organization, workspace, user, "lock-a", version_count=2
        )
        child_b, [vb1] = self._make_child_with_versions(
            organization, workspace, user, "lock-b"
        )
        comp_id = self._create_composite(
            auth_client, "lock-order", [(child_a, va1), (child_b, vb1)]
        )

        real_select_for_update = EvalTemplate.no_workspace_objects.select_for_update
        hook_calls = 0

        def mutate_pin_on_first_lock(*args, **kwargs):
            nonlocal hook_calls
            if hook_calls == 0:
                hook_calls += 1
                CompositeEvalChild.objects.filter(
                    parent_id=comp_id, child=child_a, deleted=False
                ).update(pinned_version=va2)
            return real_select_for_update(*args, **kwargs)

        monkeypatch.setattr(
            EvalTemplate.no_workspace_objects,
            "select_for_update",
            mutate_pin_on_first_lock,
        )

        with CaptureQueriesContext(connection) as ctx:
            resp = auth_client.patch(
                _composite_url(comp_id),
                {"child_template_ids": [str(child_b.id), str(child_a.id)]},
                format="json",
            )

        assert resp.status_code == 200, resp.data
        assert hook_calls == 1

        queries = _non_savepoint_sql(ctx)
        first_lock_idx = next(
            idx
            for idx, sql in enumerate(queries)
            if '"model_hub_evaltemplate"' in sql.lower() and "for update" in sql.lower()
        )
        child_select_indices = [
            idx
            for idx, sql in enumerate(queries)
            if sql.lstrip().upper().startswith("SELECT")
            and '"model_hub_composite_eval_child"' in sql.lower()
        ]
        assert child_select_indices, queries
        assert all(idx > first_lock_idx for idx in child_select_indices), (
            first_lock_idx,
            child_select_indices,
            queries,
        )

        assert self._response_child_pins(resp) == [
            (str(child_b.id), str(vb1.id), vb1.version_number, 0),
            (str(child_a.id), str(va2.id), va2.version_number, 1),
        ]
        assert self._live_child_pins(comp_id) == [
            (child_b.id, vb1.id, 0),
            (child_a.id, va2.id, 1),
        ]

    def test_patch_child_list_omitting_pins_uses_constant_query_count_across_child_counts(
        self, auth_client, organization, workspace, user
    ):
        def _measure(count: int) -> int:
            pairs = []
            for idx in range(count):
                child, [ver] = self._make_child_with_versions(
                    organization, workspace, user, f"qcount-{count}-{idx}"
                )
                pairs.append((child, ver))
            comp_id = self._create_composite(auth_client, f"qcount-comp-{count}", pairs)
            reversed_pairs = list(reversed(pairs))

            with CaptureQueriesContext(connection) as ctx:
                resp = auth_client.patch(
                    _composite_url(comp_id),
                    {"child_template_ids": [str(c.id) for c, _ in reversed_pairs]},
                    format="json",
                )
            assert resp.status_code == 200, resp.data
            assert self._response_child_pins(resp) == [
                (str(c.id), str(v.id), v.version_number, idx)
                for idx, (c, v) in enumerate(reversed_pairs)
            ]
            return len(_non_savepoint_sql(ctx))

        _measure(2)
        queries_2 = _measure(2)
        queries_4 = _measure(4)
        assert queries_2 == queries_4

    def test_pin_full_map_explicit_clear_and_replace_match_frontend_contract(
        self, auth_client, organization, workspace, user
    ):
        child_a, [va1, va2] = self._make_child_with_versions(
            organization, workspace, user, "fullmap-a", version_count=2
        )
        child_b, [vb1] = self._make_child_with_versions(
            organization, workspace, user, "fullmap-b"
        )
        comp_id = self._create_composite(
            auth_client, "fullmap-comp", [(child_a, va1), (child_b, vb1)]
        )

        with CaptureQueriesContext(connection) as clear_ctx:
            cleared = auth_client.patch(
                _composite_url(comp_id),
                {
                    "child_template_ids": [str(child_a.id), str(child_b.id)],
                    "child_pinned_versions": {
                        str(child_a.id): None,
                        str(child_b.id): None,
                    },
                },
                format="json",
            )
        assert cleared.status_code == 200, cleared.data
        assert self._response_child_pins(cleared) == [
            (str(child_a.id), None, None, 0),
            (str(child_b.id), None, None, 1),
        ]
        assert self._live_child_pins(comp_id) == [
            (child_a.id, None, 0),
            (child_b.id, None, 1),
        ]
        assert not [
            sql
            for sql in _non_savepoint_sql(clear_ctx)
            if sql.lstrip().upper().startswith("SELECT")
            and '"model_hub_composite_eval_child"' in sql.lower()
        ]

        with CaptureQueriesContext(connection) as replace_ctx:
            replaced = auth_client.patch(
                _composite_url(comp_id),
                {
                    "child_template_ids": [str(child_a.id), str(child_b.id)],
                    "child_pinned_versions": {
                        str(child_a.id): str(va2.id),
                        str(child_b.id): None,
                    },
                },
                format="json",
            )
        assert replaced.status_code == 200, replaced.data
        assert self._response_child_pins(replaced) == [
            (str(child_a.id), str(va2.id), va2.version_number, 0),
            (str(child_b.id), None, None, 1),
        ]
        assert self._live_child_pins(comp_id) == [
            (child_a.id, va2.id, 0),
            (child_b.id, None, 1),
        ]
        assert not [
            sql
            for sql in _non_savepoint_sql(replace_ctx)
            if sql.lstrip().upper().startswith("SELECT")
            and '"model_hub_composite_eval_child"' in sql.lower()
        ]

    def test_pin_invalid_explicit_pin_leaves_live_pins_untouched(
        self, auth_client, organization, workspace, user
    ):
        child_a, [va1] = self._make_child_with_versions(
            organization, workspace, user, "invpin-a"
        )
        child_b, [vb1] = self._make_child_with_versions(
            organization, workspace, user, "invpin-b"
        )
        comp_id = self._create_composite(
            auth_client, "invpin-comp", [(child_a, va1), (child_b, vb1)]
        )
        links_before = self._live_child_pins(comp_id)
        versions_before = EvalTemplateVersion.objects.filter(
            eval_template_id=comp_id, deleted=False
        ).count()

        resp = auth_client.patch(
            _composite_url(comp_id),
            {
                "child_template_ids": [str(child_a.id), str(child_b.id)],
                "child_pinned_versions": {str(child_a.id): str(uuid.uuid4())},
            },
            format="json",
        )
        assert resp.status_code == 400, resp.data
        assert self._live_child_pins(comp_id) == links_before
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template_id=comp_id, deleted=False
            ).count()
            == versions_before
        )
