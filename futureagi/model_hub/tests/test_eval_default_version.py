import ast
from pathlib import Path
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from model_hub.management.commands.backfill_eval_usage_version import (
    _ensure_default_version,
)
from model_hub.models.choices import DataTypeChoices, OwnerChoices, SourceChoices
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import (
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.services.eval_template_as_of import differing_graded_fields
from model_hub.services.eval_version_pinning import maybe_pin_new_version

pytestmark = pytest.mark.django_db

REPO_ROOT = Path(__file__).resolve().parents[3]
SOURCE_ROOT = REPO_ROOT / "futureagi"
_SKIP_DIR_NAMES = {
    "tests",
    "migrations",
    "node_modules",
    "site-packages",
    "__pycache__",
}
_COLUMN_EDIT_PATH = Path("futureagi/model_hub/services/eval_version_pinning.py")


@pytest.fixture
def user_template(organization, workspace, user):
    return EvalTemplate.no_workspace_objects.create(
        name="versioned-eval",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        eval_tags=["llm"],
        criteria="Check {{response}}",
        model="turing_large",
        visible_ui=True,
    )


def _make_uem(organization, workspace, user, template, config=None):
    ds = Dataset.no_workspace_objects.create(
        name="test-ds",
        organization=organization,
        workspace=workspace,
    )
    return UserEvalMetric.objects.create(
        name="test-binding",
        template=template,
        dataset=ds,
        organization=organization,
        workspace=workspace,
        config=config or {},
    )


def _flagged(template):
    return EvalTemplateVersion.objects.filter(
        eval_template=template, is_default=True, deleted=False
    )


def _iter_source_files():
    for path in SOURCE_ROOT.rglob("*.py"):
        relative = path.relative_to(REPO_ROOT)
        if (
            any(part in _SKIP_DIR_NAMES for part in relative.parts)
            or any(part.startswith(".") for part in relative.parts)
            or path.name.startswith("test_")
            or path.name == "conftest.py"
        ):
            continue
        yield path, relative


def test_a_column_edit_keeps_the_templates_default_version(
    organization, workspace, user, user_template
):
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=user_template,
        criteria="v1",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
    )
    uem = _make_uem(organization, workspace, user, user_template)
    maybe_pin_new_version(
        uem,
        {"config": {"config": {"system_prompt": "edited for this column"}}},
        user=user,
        organization=organization,
        workspace=workspace,
    )
    uem.save()
    v1.refresh_from_db()
    column_version = uem.pinned_version
    column_version.refresh_from_db()
    assert column_version.id != v1.id
    assert EvalTemplateVersion.objects.get_default(user_template).id == v1.id
    assert v1.is_default is True
    assert column_version.is_default is False
    assert uem.pinned_version_id == column_version.id


def test_the_same_through_the_edit_and_run_view(
    auth_client, organization, workspace, user, user_template
):
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=user_template,
        criteria="v1",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
    )
    uem = _make_uem(organization, workspace, user, user_template)
    output_column = Column.objects.create(
        name="Output Column",
        dataset=uem.dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    uem.dataset.column_order.append(str(output_column.id))
    uem.dataset.save()

    payload = {
        "name": "updated-eval",
        "output_column_id": str(output_column.id),
        "config": {
            "config": {"system_prompt": "edited through view"},
            "mapping": {"response": str(output_column.id)},
        },
    }

    with patch("model_hub.views.develop_dataset.run_evaluation_task.apply_async"):
        response = auth_client.post(
            f"/model-hub/develops/{uem.dataset_id}/edit_and_run_user_eval/{uem.id}/",
            payload,
            format="json",
        )

    assert response.status_code == 200, response.data
    uem.refresh_from_db()
    v1.refresh_from_db()
    column_version = uem.pinned_version
    assert column_version is not None
    column_version.refresh_from_db()
    assert column_version.id != v1.id
    assert EvalTemplateVersion.objects.get_default(user_template).id == v1.id
    assert v1.is_default is True
    assert column_version.is_default is False
    assert list(_flagged(user_template).values_list("id", flat=True)) == [v1.id]


def test_edit_and_run_view_with_save_as_template_seeds_row_default_and_pins_column(
    auth_client, organization, workspace, user
):
    system_template = EvalTemplate.no_workspace_objects.create(
        name="default-ver-system-source",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
        config={"output": "Pass/Fail"},
        eval_tags=["llm"],
        criteria="Check {{response}}",
        model="turing_large",
        visible_ui=True,
    )
    uem = _make_uem(organization, workspace, user, system_template)
    output_column = Column.objects.create(
        name="Output Column",
        dataset=uem.dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    uem.dataset.column_order.append(str(output_column.id))
    uem.dataset.save()

    payload = {
        "name": "copied_column_eval",
        "save_as_template": True,
        "output_column_id": str(output_column.id),
        "config": {
            "config": {"system_prompt": "edited after copy"},
            "mapping": {"response": str(output_column.id)},
        },
    }

    with patch("model_hub.views.develop_dataset.run_evaluation_task.apply_async"):
        response = auth_client.post(
            f"/model-hub/develops/{uem.dataset_id}/edit_and_run_user_eval/{uem.id}/",
            payload,
            format="json",
        )

    assert response.status_code == 200, response.data
    uem.refresh_from_db()
    assert uem.template_id != system_template.id
    copied = EvalTemplate.all_objects.get(id=uem.template_id)

    live = list(
        EvalTemplateVersion.objects.filter(
            eval_template=copied, deleted=False
        ).order_by("version_number")
    )
    assert len(live) == 2
    v1, v2 = live
    assert v1.version_number == 1
    assert v2.version_number == 2
    assert list(_flagged(copied).values_list("id", flat=True)) == [v1.id]
    assert differing_graded_fields(copied, v1) == []
    assert v2.is_default is False
    assert uem.pinned_version_id == v2.id


def test_every_caller_states_make_default():
    calls = []
    for path, relative in _iter_source_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "create_version"
                and ast.unparse(node.func.value) == "EvalTemplateVersion.objects"
            ):
                calls.append((relative, node.lineno, node))

    # 22 includes the external metric versions (model_hub/services/
    # external_metrics.py), the Insights demo seed's Ask evaluators
    # (tracer/management/commands/_insights_demo_ask.py), the decision-tree
    # evaluator create (model_hub/views/dag_eval.py), the remote scorer
    # create (model_hub/views/remote_eval.py), the onboarding demo
    # experiment run (accounts/demo_experiment_run.py), the composite jury
    # config save (model_hub/views/composite_jury.py) and the dataset preview
    # promotion (model_hub/services/dataset_preview_promote.py).
    assert len(calls) == 22, (
        f"expected 22 EvalTemplateVersion.objects.create_version calls, "
        f"found {len(calls)}: {[(str(r), ln) for r, ln, _ in calls]}"
    )

    column_edit_calls = []
    for relative, lineno, call in calls:
        kw = next((k for k in call.keywords if k.arg == "make_default"), None)
        assert kw is not None, f"{relative}:{lineno} missing make_default keyword"
        if relative == _COLUMN_EDIT_PATH:
            column_edit_calls.append((relative, lineno))
        else:
            assert isinstance(kw.value, ast.Constant) and kw.value.value is True, (
                f"{relative}:{lineno} must pass make_default=True, "
                f"got {ast.unparse(kw.value)}"
            )

    assert len(column_edit_calls) == 1


@pytest.mark.parametrize(
    "case",
    [
        "versions_exist_none_flagged",
        "soft_deleted_default_with_unflagged_live",
        "single_no_version",
        "composite_no_live_version",
        "no_config_change",
    ],
)
def test_a_column_edit_leaves_one_default_and_it_is_not_the_columns(
    auth_client, organization, workspace, user, user_template, case
):
    if case == "versions_exist_none_flagged":
        EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            criteria="v1",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
        )
        v2 = EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            criteria="v2",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
        )
        EvalTemplateVersion.objects.filter(eval_template=user_template).update(
            is_default=False
        )

        uem = _make_uem(organization, workspace, user, user_template)
        maybe_pin_new_version(
            uem,
            {"config": {"config": {"system_prompt": "edited for this column"}}},
            user=user,
            organization=organization,
            workspace=workspace,
        )
        uem.save()

        flagged = list(_flagged(user_template))
        assert len(flagged) == 1
        assert flagged[0].id == v2.id
        column_version = uem.pinned_version
        assert column_version is not None
        column_version.refresh_from_db()
        assert column_version.id != v2.id
        assert column_version.is_default is False
        assert EvalTemplateVersion.objects.get_default(user_template).id == v2.id

    elif case == "soft_deleted_default_with_unflagged_live":
        EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            criteria="v1",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
        )
        v2 = EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            criteria="v2",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
        )
        v3 = EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            criteria="v3",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
        )
        EvalTemplateVersion.all_objects.filter(pk=v3.pk).update(deleted=True)

        uem = _make_uem(organization, workspace, user, user_template)
        maybe_pin_new_version(
            uem,
            {"config": {"config": {"system_prompt": "edited for this column"}}},
            user=user,
            organization=organization,
            workspace=workspace,
        )
        uem.save()

        flagged = list(_flagged(user_template))
        assert len(flagged) == 1
        assert flagged[0].id == v2.id
        column_version = uem.pinned_version
        assert column_version is not None
        column_version.refresh_from_db()
        assert column_version.id != v2.id
        assert column_version.is_default is False
        assert EvalTemplateVersion.objects.get_default(user_template).id == v2.id

    elif case == "single_no_version":
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template=user_template, deleted=False
            ).count()
            == 0
        )
        uem = _make_uem(organization, workspace, user, user_template)
        maybe_pin_new_version(
            uem,
            {"config": {"config": {"system_prompt": "edited for this column"}}},
            user=user,
            organization=organization,
            workspace=workspace,
        )
        uem.save()

        live = list(
            EvalTemplateVersion.objects.filter(
                eval_template=user_template, deleted=False
            ).order_by("version_number")
        )
        assert len(live) == 2
        v1, v2 = live
        assert v1.version_number == 1
        assert v2.version_number == 2

        flagged = list(_flagged(user_template))
        assert len(flagged) == 1
        assert flagged[0].id == v1.id

        fresh_row = EvalTemplate.all_objects.get(id=user_template.id)
        assert differing_graded_fields(fresh_row, v1) == []

        assert v2.is_default is False
        assert uem.pinned_version_id == v2.id

    elif case == "composite_no_live_version":
        child_1 = EvalTemplate.no_workspace_objects.create(
            name="default-ver-comp-child-one",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            visible_ui=True,
        )
        child_2 = EvalTemplate.no_workspace_objects.create(
            name="default-ver-comp-child-two",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            eval_tags=["llm"],
            visible_ui=True,
        )
        create_resp = auth_client.post(
            "/model-hub/eval-templates/create-composite/",
            {
                "name": "default-ver-composite-no-versions",
                "description": "Composite without versions",
                "child_template_ids": [str(child_1.id), str(child_2.id)],
            },
            format="json",
        )
        assert create_resp.status_code == 200, create_resp.data
        composite = EvalTemplate.all_objects.get(id=create_resp.data["result"]["id"])
        EvalTemplateVersion.all_objects.filter(eval_template=composite).delete()

        uem = _make_uem(organization, workspace, user, composite)
        maybe_pin_new_version(
            uem,
            {"composite_weight_overrides": {str(child_1.id): 0.7}},
            user=user,
            organization=organization,
            workspace=workspace,
        )
        uem.save()

        live = list(
            EvalTemplateVersion.objects.filter(eval_template=composite, deleted=False)
        )
        assert len(live) == 1
        flagged = list(_flagged(composite))
        assert len(flagged) == 1
        assert flagged[0].id == uem.pinned_version_id
        assert live[0].is_default is True

    else:
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template=user_template, deleted=False
            ).count()
            == 0
        )
        uem = _make_uem(organization, workspace, user, user_template)
        maybe_pin_new_version(
            uem,
            {"run": True},
            user=user,
            organization=organization,
            workspace=workspace,
        )
        uem.save()

        assert (
            EvalTemplateVersion.objects.filter(
                eval_template=user_template, deleted=False
            ).count()
            == 0
        )
        assert uem.pinned_version is None


def test_make_default_false_keeps_every_flag(
    organization, workspace, user, user_template
):
    v1 = EvalTemplateVersion.objects.create_version(
        eval_template=user_template,
        criteria="v1",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
    )
    v2 = EvalTemplateVersion.objects.create_version(
        eval_template=user_template,
        criteria="v2",
        model="turing_large",
        user=user,
        organization=organization,
        workspace=workspace,
        make_default=False,
    )
    v1.refresh_from_db()
    v2.refresh_from_db()

    assert v1.is_default is True
    assert v2.is_default is False
    assert v2.version_number == 2
    assert list(_flagged(user_template).values_list("id", flat=True)) == [v1.id]
    assert EvalTemplateVersion.objects.get_default(user_template).id == v1.id


def _create_v2_payload(**overrides):
    payload = {
        "name": "default-ver-default-path-eval",
        "eval_type": "llm",
        "instructions": "Evaluate if {{response}} matches {{expected}}.",
        "model": "turing_large",
        "output_type": "pass_fail",
        "pass_threshold": 0.5,
        "description": "Default version path test",
        "tags": ["test"],
        "check_internet": False,
    }
    payload.update(overrides)
    return payload


def _make_composite(auth_client, organization, workspace, suffix):
    child_1 = EvalTemplate.no_workspace_objects.create(
        name=f"default-ver-p-child-1-{suffix}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        eval_tags=["llm"],
        visible_ui=True,
    )
    child_2 = EvalTemplate.no_workspace_objects.create(
        name=f"default-ver-p-child-2-{suffix}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        eval_tags=["llm"],
        visible_ui=True,
    )
    resp = auth_client.post(
        "/model-hub/eval-templates/create-composite/",
        {
            "name": f"default-ver-composite-{suffix}",
            "description": "Composite path test",
            "child_template_ids": [str(child_1.id), str(child_2.id)],
        },
        format="json",
    )
    assert resp.status_code == 200, resp.data
    composite = EvalTemplate.all_objects.get(id=resp.data["result"]["id"])
    return composite, child_1, child_2


@pytest.mark.parametrize(
    "path",
    [
        "p1_create_v2",
        "p2_first_publish",
        "p3_save",
        "p4_restore",
        "p5_create_composite",
        "p6_update_composite",
        "p7_custom_eval_create",
        "p8_eval_template_create",
        "p10_backfill",
        "set_default",
        "column_edit",
    ],
)
def test_every_path_leaves_exactly_one_default(
    auth_client, organization, workspace, user, user_template, path
):
    if path == "p1_create_v2":
        resp = auth_client.post(
            "/model-hub/eval-templates/create-v2/",
            _create_v2_payload(name="default-ver-p1-create-v2"),
            format="json",
        )
        assert resp.status_code == 200, resp.data
        tpl = EvalTemplate.all_objects.get(id=resp.data["result"]["id"])
        assert (
            EvalTemplateVersion.objects.filter(eval_template=tpl, deleted=False).count()
            == 1
        )
        assert _flagged(tpl).count() == 1

    elif path == "p2_first_publish":
        create_resp = auth_client.post(
            "/model-hub/eval-templates/create-v2/",
            _create_v2_payload(name="default-ver-p2-draft", is_draft=True),
            format="json",
        )
        assert create_resp.status_code == 200, create_resp.data
        tpl = EvalTemplate.all_objects.get(id=create_resp.data["result"]["id"])
        assert (
            EvalTemplateVersion.objects.filter(eval_template=tpl, deleted=False).count()
            == 0
        )

        pub_resp = auth_client.put(
            f"/model-hub/eval-templates/{tpl.id}/update/",
            {"publish": True},
            format="json",
        )
        assert pub_resp.status_code == 200, pub_resp.data
        assert (
            EvalTemplateVersion.objects.filter(eval_template=tpl, deleted=False).count()
            == 1
        )
        assert _flagged(tpl).count() == 1

    elif path == "p3_save":
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            criteria="v1",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
        )
        resp = auth_client.post(
            f"/model-hub/eval-templates/{user_template.id}/versions/create/",
            {"criteria": "v2 saved"},
            format="json",
        )
        assert resp.status_code == 200, resp.data
        assert resp.data["result"]["is_default"] is True
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template=user_template, deleted=False
            ).count()
            == 2
        )
        flagged = list(_flagged(user_template))
        assert len(flagged) == 1
        assert flagged[0].id != v1.id
        assert str(flagged[0].id) == resp.data["result"]["id"]

    elif path == "p4_restore":
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            criteria="v1",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            criteria="v2",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
        )
        resp = auth_client.post(
            f"/model-hub/eval-templates/{user_template.id}/versions/{v1.id}/restore/",
            {},
            format="json",
        )
        assert resp.status_code == 200, resp.data
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template=user_template, deleted=False
            ).count()
            == 3
        )
        flagged = list(_flagged(user_template))
        assert len(flagged) == 1
        assert str(flagged[0].id) == resp.data["result"]["id"]

    elif path == "p5_create_composite":
        composite, _, _ = _make_composite(auth_client, organization, workspace, "p5")
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template=composite, deleted=False
            ).count()
            == 1
        )
        assert _flagged(composite).count() == 1

    elif path == "p6_update_composite":
        composite, child_1, child_2 = _make_composite(
            auth_client, organization, workspace, "p6"
        )
        v1 = _flagged(composite).get()
        resp = auth_client.patch(
            f"/model-hub/eval-templates/{composite.id}/composite/",
            {
                "description": "Updated composite",
                "child_weights": {str(child_1.id): 2.0, str(child_2.id): 0.5},
            },
            format="json",
        )
        assert resp.status_code == 200, resp.data
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template=composite, deleted=False
            ).count()
            == 2
        )
        flagged = list(_flagged(composite))
        assert len(flagged) == 1
        assert flagged[0].id != v1.id

    elif path == "p7_custom_eval_create":
        resp = auth_client.post(
            "/model-hub/create_custom_evals/",
            {
                "name": "default-ver-p7-custom-eval",
                "description": "Custom eval",
                "template_type": "Futureagi",
                "output_type": "Pass/Fail",
                "required_keys": ["response"],
                "criteria": "Check {{response}} quality",
                "tags": ["custom"],
            },
            format="json",
        )
        assert resp.status_code == 200, resp.data
        payload = resp.json()
        result = payload.get("result") or payload.get("data")
        tpl = EvalTemplate.all_objects.get(id=result["eval_template_id"])
        assert (
            EvalTemplateVersion.objects.filter(eval_template=tpl, deleted=False).count()
            == 1
        )
        assert _flagged(tpl).count() == 1

    elif path == "p8_eval_template_create":
        resp = auth_client.post(
            "/model-hub/eval-template/create/",
            {
                "name": "default-ver-p8-template",
                "owner": OwnerChoices.USER.value,
                "config": {
                    "required_keys": ["response"],
                    "eval_type_id": "OutputEvaluator",
                },
                "eval_tags": ["test"],
            },
            format="json",
        )
        assert resp.status_code == 200, resp.data
        tpl = EvalTemplate.all_objects.get(
            name="default-ver-p8-template", organization=organization
        )
        assert (
            EvalTemplateVersion.objects.filter(eval_template=tpl, deleted=False).count()
            == 1
        )
        assert _flagged(tpl).count() == 1

    elif path == "p10_backfill":
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template=user_template, deleted=False
            ).count()
            == 0
        )
        version = _ensure_default_version(user_template)
        assert version is not None
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template=user_template, deleted=False
            ).count()
            == 1
        )
        flagged = list(_flagged(user_template))
        assert len(flagged) == 1
        assert flagged[0].id == version.id

    elif path == "set_default":
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            criteria="v1",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            criteria="v2",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
        )
        resp = auth_client.put(
            f"/model-hub/eval-templates/{user_template.id}/versions/{v1.id}/set-default/",
            {},
            format="json",
        )
        assert resp.status_code == 200, resp.data
        flagged = list(_flagged(user_template))
        assert len(flagged) == 1
        assert flagged[0].id == v1.id

    else:
        v1 = EvalTemplateVersion.objects.create_version(
            eval_template=user_template,
            criteria="v1",
            model="turing_large",
            user=user,
            organization=organization,
            workspace=workspace,
        )
        uem = _make_uem(organization, workspace, user, user_template)
        maybe_pin_new_version(
            uem,
            {"config": {"config": {"system_prompt": "column override"}}},
            user=user,
            organization=organization,
            workspace=workspace,
        )
        uem.save()
        assert (
            EvalTemplateVersion.objects.filter(
                eval_template=user_template, deleted=False
            ).count()
            == 2
        )
        flagged = list(_flagged(user_template))
        assert len(flagged) == 1
        assert flagged[0].id == v1.id


def test_maybe_pin_new_version_locks_template_before_checking_live(
    organization, workspace, user, user_template
):
    # Single-connection SQL-order regression marker: ensures the parent
    # EvalTemplate row lock is taken before reading EvalTemplateVersion.
    uem = _make_uem(organization, workspace, user, user_template)
    with CaptureQueriesContext(connection) as ctx:
        maybe_pin_new_version(
            uem,
            {"config": {"config": {"system_prompt": "lock order check"}}},
            user=user,
            organization=organization,
            workspace=workspace,
        )

    sqls = [q["sql"].upper() for q in ctx.captured_queries]
    lock_idx = next((i for i, sql in enumerate(sqls) if "FOR UPDATE" in sql), None)
    version_select_idx = next(
        (
            i
            for i, sql in enumerate(sqls)
            if "MODEL_HUB_EVAL_TEMPLATE_VERSION" in sql and sql.startswith("SELECT")
        ),
        None,
    )
    assert lock_idx is not None
    assert version_select_idx is not None
    assert lock_idx < version_select_idx


def test_maybe_pin_new_version_saves_first_version_from_locked_template_row(
    organization, workspace, user, user_template
):
    uem = _make_uem(organization, workspace, user, user_template)
    # Update the template row directly in DB without refreshing uem.template so
    # maybe_pin_new_version must use the freshly locked row when seeding v1.
    EvalTemplate.all_objects.filter(pk=user_template.pk).update(
        criteria="Updated in DB {{response}}"
    )

    maybe_pin_new_version(
        uem,
        {"config": {"config": {"system_prompt": "column edit after db update"}}},
        user=user,
        organization=organization,
        workspace=workspace,
    )
    uem.save()

    v1 = EvalTemplateVersion.objects.get(
        eval_template=user_template, version_number=1, deleted=False
    )
    fresh_row = EvalTemplate.all_objects.get(pk=user_template.pk)
    assert v1.criteria == "Updated in DB {{response}}"
    assert differing_graded_fields(fresh_row, v1) == []
