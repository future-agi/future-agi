"""Regression tests for evaluator template visibility in eval lists and table views."""

import uuid
from contextlib import contextmanager

import pytest
from django.urls import reverse
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import DataTypeChoices, OwnerChoices, SourceChoices
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.experiments import ExperimentsTable
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _make_org_and_user(
    suffix: str,
    *,
    is_default_ws: bool = False,
    org_role: str = OrganizationRoles.ADMIN,
    org_level: int = Level.ADMIN,
):
    org = Organization.objects.create(name=f"EvalListVis Org {suffix}")
    user = User.objects.create_user(
        email=f"evallistvis-{suffix}-{uuid.uuid4().hex[:6]}@example.com",
        password="test-password-123!",
        organization=org,
        role=org_role,
        is_active=True,
    )
    ws = Workspace.objects.create(
        name=f"EvalListVis WS {suffix}",
        organization=org,
        is_default=is_default_ws,
        created_by=user,
    )
    OrganizationMembership.objects.create(
        user=user,
        organization=org,
        role=org_role,
        level=org_level,
        is_active=True,
    )
    WorkspaceMembership.objects.create(
        user=user,
        workspace=ws,
        role=OrganizationRoles.WORKSPACE_ADMIN,
        level=Level.WORKSPACE_ADMIN,
        is_active=True,
    )
    return org, ws, user


@contextmanager
def _auth_client(user, org, ws=None):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    if ws is not None:
        client.set_workspace(ws)
        client.credentials(
            HTTP_X_ORGANIZATION_ID=str(org.id),
            HTTP_X_WORKSPACE_ID=str(ws.id),
        )
    else:
        client.credentials(HTTP_X_ORGANIZATION_ID=str(org.id))
    try:
        yield client
    finally:
        client.stop_workspace_injection()


@pytest.mark.django_db
class TestEvalListAndExperimentTableVisibility:
    """Verify eval lists and experiment tables enforce template visibility."""

    def test_get_evals_list_filters_unreadable_templates(self):
        org_a, ws_a1, user_a = _make_org_and_user("list-a")
        ws_a2 = Workspace.objects.create(
            name="EvalListVis WS Sibling",
            organization=org_a,
            is_default=False,
            created_by=user_a,
        )
        org_b, ws_b, _ = _make_org_and_user("list-b")

        dataset = Dataset.no_workspace_objects.create(
            name="EvalListVis Dataset",
            organization=org_a,
            workspace=ws_a1,
            user=user_a,
        )

        own_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"own_tpl_{uuid.uuid4().hex[:6]}",
            owner=OwnerChoices.USER.value,
            organization=org_a,
            workspace=ws_a1,
            visible_ui=True,
            config={"output": "score", "required_keys": ["input"]},
            description="Own workspace template",
        )
        sibling_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"sibling_tpl_{uuid.uuid4().hex[:6]}",
            owner=OwnerChoices.USER.value,
            organization=org_a,
            workspace=ws_a2,
            visible_ui=True,
            config={"output": "score", "required_keys": ["secret_key"]},
            description="Sibling workspace template",
        )
        foreign_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"foreign_tpl_{uuid.uuid4().hex[:6]}",
            owner=OwnerChoices.USER.value,
            organization=org_b,
            workspace=ws_b,
            visible_ui=True,
            config={"output": "score", "required_keys": ["foreign_key"]},
            description="Foreign organization template",
        )
        deleted_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"deleted_tpl_{uuid.uuid4().hex[:6]}",
            owner=OwnerChoices.USER.value,
            organization=org_a,
            workspace=ws_a1,
            visible_ui=True,
            deleted=True,
            config={"output": "score", "required_keys": ["deleted_key"]},
            description="Deleted template",
        )
        system_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"system_tpl_{uuid.uuid4().hex[:6]}",
            owner=OwnerChoices.SYSTEM.value,
            organization=None,
            workspace=None,
            visible_ui=True,
            config={"output": "score", "required_keys": ["input"]},
            description="Built-in template",
        )

        for label, tpl in [
            ("own-metric", own_tpl),
            ("sibling-metric", sibling_tpl),
            ("foreign-metric", foreign_tpl),
            ("deleted-metric", deleted_tpl),
            ("system-metric", system_tpl),
        ]:
            UserEvalMetric.no_workspace_objects.create(
                name=label,
                dataset=dataset,
                template=tpl,
                organization=org_a,
                workspace=ws_a1,
                user=user_a,
                show_in_sidebar=True,
                config={"mapping": {"input": "col_1"}},
            )

        url = reverse("get-evals-list", kwargs={"dataset_id": dataset.id})
        with _auth_client(user_a, org_a, ws_a1) as client:
            resp = client.get(url, {"eval_type": "user"})

        assert resp.status_code == status.HTTP_200_OK
        items = resp.json()["result"]["evals"]
        returned_names = {item["name"] for item in items}
        assert "own-metric" in returned_names
        assert "system-metric" in returned_names
        assert "sibling-metric" not in returned_names
        assert "foreign-metric" not in returned_names
        assert "deleted-metric" not in returned_names

    def test_get_evals_list_finds_a_tag_in_every_spelling(self):
        """The chips send RED_TEAMING; built-ins store 'Red Teaming', evaluators
        made on the page 'red_teaming'. A saved evaluator has no tags of its own:
        its template's count."""
        org, ws, user = _make_org_and_user("evtags")
        dataset = Dataset.no_workspace_objects.create(
            name="Tags", organization=org, workspace=ws, user=user
        )
        for name, owner, tags in (
            ("built_in_red", OwnerChoices.SYSTEM.value, ["Red Teaming"]),
            ("made_red", OwnerChoices.USER.value, ["red_teaming"]),
            ("made_other", OwnerChoices.USER.value, ["RAG"]),
        ):
            built_in = owner == OwnerChoices.SYSTEM.value
            template = EvalTemplate.no_workspace_objects.create(
                name=f"evtags_{name}",
                owner=owner,
                organization=None if built_in else org,
                workspace=None if built_in else ws,
                visible_ui=True,
                config={"output": "score", "required_keys": ["input"]},
                eval_tags=tags,
            )
            UserEvalMetric.no_workspace_objects.create(
                name=f"saved_{name}",
                dataset=dataset,
                template=template,
                organization=org,
                workspace=ws,
                user=user,
                show_in_sidebar=True,
                config={"mapping": {"input": "col_1"}},
            )

        url = reverse("get-evals-list", kwargs={"dataset_id": dataset.id})
        with _auth_client(user, org, ws) as client:
            chips = client.get(url, {"eval_tags": ["RED_TEAMING"]})
            saved = client.get(url, {"eval_type": "user", "eval_tags": "RED_TEAMING"})

        assert chips.status_code == status.HTTP_200_OK, chips.content
        names = {item["name"] for item in chips.json()["result"]["evals"]}
        assert "evtags_built_in_red" in names
        assert "evtags_made_other" not in names
        assert saved.status_code == status.HTTP_200_OK, saved.content
        assert {item["name"] for item in saved.json()["result"]["evals"]} == {
            "saved_built_in_red",
            "saved_made_red",
        }

    def test_get_evals_list_experiment_scope_filters_unreadable_templates(self):
        org_a, ws_a1, user_a = _make_org_and_user("explist-a")
        ws_a2 = Workspace.objects.create(
            name="EvalListVis Exp WS Sibling",
            organization=org_a,
            is_default=False,
            created_by=user_a,
        )
        org_b, ws_b, _ = _make_org_and_user("explist-b")

        dataset = Dataset.no_workspace_objects.create(
            name="EvalListVis Exp Dataset",
            organization=org_a,
            workspace=ws_a1,
            user=user_a,
        )
        base_col = Column.no_workspace_objects.create(
            name="input",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        experiment = ExperimentsTable.no_workspace_objects.create(
            name="EvalListVis Experiment",
            dataset=dataset,
            column=base_col,
            user=user_a,
        )

        own_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"exp_own_{uuid.uuid4().hex[:6]}",
            owner=OwnerChoices.USER.value,
            organization=org_a,
            workspace=ws_a1,
            visible_ui=True,
            config={"output": "score"},
        )
        sibling_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"exp_sib_{uuid.uuid4().hex[:6]}",
            owner=OwnerChoices.USER.value,
            organization=org_a,
            workspace=ws_a2,
            visible_ui=True,
            config={"output": "score"},
        )
        foreign_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"exp_for_{uuid.uuid4().hex[:6]}",
            owner=OwnerChoices.USER.value,
            organization=org_b,
            workspace=ws_b,
            visible_ui=True,
            config={"output": "score"},
        )

        own_m = UserEvalMetric.no_workspace_objects.create(
            name="exp-own",
            dataset=dataset,
            template=own_tpl,
            organization=org_a,
            workspace=ws_a1,
            user=user_a,
            show_in_sidebar=True,
        )
        sib_m = UserEvalMetric.no_workspace_objects.create(
            name="exp-sibling",
            dataset=dataset,
            template=sibling_tpl,
            organization=org_a,
            workspace=ws_a1,
            user=user_a,
            show_in_sidebar=True,
        )
        for_m = UserEvalMetric.no_workspace_objects.create(
            name="exp-foreign",
            dataset=dataset,
            template=foreign_tpl,
            organization=org_a,
            workspace=ws_a1,
            user=user_a,
            show_in_sidebar=True,
        )
        experiment.user_eval_template_ids.add(own_m, sib_m, for_m)

        url = reverse("get-evals-list", kwargs={"dataset_id": dataset.id})
        with _auth_client(user_a, org_a, ws_a1) as client:
            resp = client.get(
                url,
                {"eval_type": "user", "experiment_id": str(experiment.id)},
            )

        assert resp.status_code == status.HTTP_200_OK
        returned_names = {item["name"] for item in resp.json()["result"]["evals"]}
        assert returned_names == {"exp-own"}

    def test_experiment_table_hides_unreadable_template_config(self):
        org_a, ws_a1, user_a = _make_org_and_user("table-a")
        ws_a2 = Workspace.objects.create(
            name="EvalTableVis WS Sibling",
            organization=org_a,
            is_default=False,
            created_by=user_a,
        )
        org_b, ws_b, _ = _make_org_and_user("table-b")

        dataset = Dataset.no_workspace_objects.create(
            name="EvalTableVis Dataset",
            organization=org_a,
            workspace=ws_a1,
            user=user_a,
        )
        base_col = Column.no_workspace_objects.create(
            name="input",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        experiment = ExperimentsTable.no_workspace_objects.create(
            name="EvalTableVis Experiment",
            dataset=dataset,
            column=base_col,
            user=user_a,
        )

        own_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"tbl_own_{uuid.uuid4().hex[:6]}",
            owner=OwnerChoices.USER.value,
            organization=org_a,
            workspace=ws_a1,
            config={
                "output": "categorical",
                "choices_map": {"pass": 1, "fail": 0},
            },
        )
        sibling_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"tbl_sib_{uuid.uuid4().hex[:6]}",
            owner=OwnerChoices.USER.value,
            organization=org_a,
            workspace=ws_a2,
            config={
                "output": "categorical",
                "choices_map": {"internal_label": 1},
            },
        )
        foreign_tpl = EvalTemplate.no_workspace_objects.create(
            name=f"tbl_for_{uuid.uuid4().hex[:6]}",
            owner=OwnerChoices.USER.value,
            organization=org_b,
            workspace=ws_b,
            config={
                "output": "categorical",
                "choices_map": {"other_org_label": 1},
            },
        )

        own_m = UserEvalMetric.no_workspace_objects.create(
            name="tbl-own-eval",
            dataset=dataset,
            template=own_tpl,
            organization=org_a,
            workspace=ws_a1,
            user=user_a,
        )
        sib_m = UserEvalMetric.no_workspace_objects.create(
            name="tbl-sibling-eval",
            dataset=dataset,
            template=sibling_tpl,
            organization=org_a,
            workspace=ws_a1,
            user=user_a,
        )
        for_m = UserEvalMetric.no_workspace_objects.create(
            name="tbl-foreign-eval",
            dataset=dataset,
            template=foreign_tpl,
            organization=org_a,
            workspace=ws_a1,
            user=user_a,
        )
        experiment.user_eval_template_ids.add(own_m, sib_m, for_m)

        for col_name, metric in [
            ("tbl-own-eval", own_m),
            ("tbl-sibling-eval", sib_m),
            ("tbl-foreign-eval", for_m),
        ]:
            Column.no_workspace_objects.create(
                name=col_name,
                dataset=dataset,
                data_type=DataTypeChoices.TEXT.value,
                source=SourceChoices.EVALUATION.value,
                source_id=str(metric.id),
            )

        url = reverse("experiments-list", kwargs={"experiment_id": experiment.id})
        with _auth_client(user_a, org_a, ws_a1) as client:
            resp = client.get(url, {"column_config_only": "true"})

        assert resp.status_code == status.HTTP_200_OK
        col_by_name = {c["name"]: c for c in resp.json()["result"]["column_config"]}

        own_col = col_by_name["tbl-own-eval"]
        assert own_col["choices_map"] == {"pass": 1, "fail": 0}
        assert own_col["output_type"] == "categorical"
        assert own_col["eval_template_id"] == str(own_tpl.id)

        for hidden_name in ("tbl-sibling-eval", "tbl-foreign-eval"):
            hidden_col = col_by_name[hidden_name]
            assert hidden_col["choices_map"] == {}
            assert hidden_col["output_type"] is None
            assert hidden_col["eval_template_id"] is None

    def test_member_of_second_workspace_sees_attached_eval_without_workspace(self):
        """The eval picker offers an evaluator with no workspace in every
        workspace, so an evaluation that uses one stays listed there."""
        org, ws, member = _make_org_and_user(
            "unassigned", org_role=OrganizationRoles.MEMBER, org_level=Level.MEMBER
        )
        sibling_ws = Workspace.objects.create(
            name="EvalListVis WS Unassigned Sibling",
            organization=org,
            is_default=False,
            created_by=member,
        )
        dataset = Dataset.no_workspace_objects.create(
            name="EvalListVis Unassigned Dataset",
            organization=org,
            workspace=ws,
            user=member,
        )
        base_col = Column.no_workspace_objects.create(
            name="input",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        experiment = ExperimentsTable.no_workspace_objects.create(
            name="EvalListVis Unassigned Experiment",
            dataset=dataset,
            column=base_col,
            user=member,
        )
        columns = {}
        templates = {}
        for name, template_ws in (("unassigned", None), ("sibling", sibling_ws)):
            template = EvalTemplate.no_workspace_objects.create(
                name=f"{name}_tpl_{uuid.uuid4().hex[:6]}",
                owner=OwnerChoices.USER.value,
                organization=org,
                workspace=template_ws,
                visible_ui=True,
                description=f"{name} evaluator",
                config={"output": "categorical", "choices_map": {"pass": 1}},
            )
            template.refresh_from_db()
            assert template.workspace_id == getattr(template_ws, "id", None)
            metric = UserEvalMetric.no_workspace_objects.create(
                name=name,
                dataset=dataset,
                template=template,
                organization=org,
                workspace=ws,
                user=member,
                show_in_sidebar=True,
                config={"mapping": {"input": str(base_col.id)}},
            )
            experiment.user_eval_template_ids.add(metric)
            templates[name] = template
            columns[name] = Column.no_workspace_objects.create(
                name=name,
                dataset=dataset,
                data_type=DataTypeChoices.TEXT.value,
                source=SourceChoices.EVALUATION.value,
                source_id=str(metric.id),
            )

        list_url = reverse("get-evals-list", kwargs={"dataset_id": dataset.id})
        table_url = reverse("experiments-list", kwargs={"experiment_id": experiment.id})
        with _auth_client(member, org, ws) as client:
            dataset_list = client.get(list_url, {"eval_type": "user"})
            experiment_list = client.get(
                list_url, {"eval_type": "user", "experiment_id": str(experiment.id)}
            )
            table = client.get(table_url, {"column_config_only": "true"})
            detail = client.get(
                reverse(
                    "experiments-v2-detail", kwargs={"experiment_id": experiment.id}
                )
            )
            configs = {
                name: client.get(
                    reverse("column-config", kwargs={"column_id": column.id})
                ).json()["result"]
                for name, column in columns.items()
            }

        for response in (dataset_list, experiment_list):
            assert response.status_code == status.HTTP_200_OK
            names = {item["name"] for item in response.json()["result"]["evals"]}
            assert names == {"unassigned"}

        assert table.status_code == status.HTTP_200_OK
        table_columns = {c["name"]: c for c in table.json()["result"]["column_config"]}
        assert table_columns["unassigned"]["choices_map"] == {"pass": 1}
        assert table_columns["unassigned"]["eval_template_id"] == str(
            templates["unassigned"].id
        )
        assert table_columns["sibling"]["choices_map"] == {}

        assert detail.status_code == status.HTTP_200_OK
        # The experiment edit form loads the mapping from here.
        settings = {
            metric["name"]: metric["config"]
            for metric in detail.json()["result"]["user_eval_metrics"]
        }
        assert settings["unassigned"]["mapping"] == {"input": str(base_col.id)}
        assert settings["sibling"] is None

        assert configs["unassigned"]["description"] == "unassigned evaluator"
        assert "config" in configs["unassigned"]
        assert configs["sibling"]["description"] is None
        assert "config" not in configs["sibling"]
