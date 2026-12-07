"""Template criteria and config are read only for templates the caller may see.

Built-in templates (system owner, no organization, no workspace) are visible to
everyone. Any other template must be in the caller's workspace, or be an
organization-level row (no workspace) of the caller's organization.
"""

import inspect
import json
import uuid
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from rest_framework import status

from accounts.models import Organization, Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.eval_groups import EvalGroup, History
from model_hub.models.evals_metric import (
    EvalGroundTruth,
    EvalTemplate,
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.run_prompt import (
    PromptEvalConfig,
    PromptTemplate,
    PromptVersion,
)
from model_hub.services.eval_group import _get_eval_templates_for_group
from model_hub.views import separate_evals
from simulate.models import RunTest, Scenarios, SimulateEvalConfig
from simulate.models.simulator_agent import SimulatorAgent

CRITERIA = "Synthetic visibility criteria"
DESCRIPTION = "Synthetic visibility description"
CONFIG = {
    "required_keys": ["output"],
    "output": "Pass/Fail",
    "eval_type_id": "CustomPromptEvaluator",
    "choices_map": {"Yes": "pass"},
}
SHOWN = ("own", "builtin")
HIDDEN = ("sibling", "other_org", "other_org_system")


def _template(key, /, **stored):
    """Create a template, then store ``stored`` on the row directly (bypasses
    the save() defaults that fill organization and workspace)."""
    slug = key.replace("_", "-")
    template = EvalTemplate.no_workspace_objects.create(
        name=f"vis-{slug}-{uuid.uuid4().hex[:8]}",
        owner=OwnerChoices.USER.value,
        criteria=CRITERIA,
        description=DESCRIPTION,
        config=dict(CONFIG),
        eval_tags=["llm"],
        visible_ui=True,
    )
    EvalTemplate.no_workspace_objects.filter(id=template.id).update(**stored)
    template.refresh_from_db()
    return template


@pytest.fixture
def other_org(db):
    return Organization.objects.create(name="Visibility Other Org")


@pytest.fixture
def sibling_workspace(db, organization, user):
    return Workspace.objects.create(
        name="Visibility Sibling Workspace",
        organization=organization,
        created_by=user,
    )


@pytest.fixture
def templates(organization, workspace, other_org, sibling_workspace):
    return {
        "own": _template("own", organization=organization, workspace=workspace),
        "builtin": _template(
            "builtin",
            owner=OwnerChoices.SYSTEM.value,
            organization=None,
            workspace=None,
        ),
        "sibling": _template(
            "sibling", organization=organization, workspace=sibling_workspace
        ),
        "other_org": _template("other_org", organization=other_org, workspace=None),
        "other_org_system": _template(
            "other_org_system",
            owner=OwnerChoices.SYSTEM.value,
            organization=other_org,
            workspace=None,
        ),
    }


# Template detail, version history and the eval config reader


@pytest.mark.django_db
class TestTemplateReaders:
    @pytest.mark.parametrize("key", SHOWN)
    def test_detail_shows_readable_template(self, auth_client, templates, key):
        response = auth_client.get(
            f"/model-hub/eval-templates/{templates[key].id}/detail/"
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["instructions"] == CRITERIA

    @pytest.mark.parametrize("key", HIDDEN)
    def test_detail_hides_unreadable_template(self, auth_client, templates, key):
        response = auth_client.get(
            f"/model-hub/eval-templates/{templates[key].id}/detail/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert CRITERIA not in response.content.decode()

    def test_detail_hides_deleted_template(self, auth_client, templates):
        EvalTemplate.all_objects.filter(id=templates["own"].id).update(deleted=True)
        response = auth_client.get(
            f"/model-hub/eval-templates/{templates['own'].id}/detail/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize("key", SHOWN)
    def test_versions_shown_for_readable_template(self, auth_client, templates, key):
        response = auth_client.get(
            f"/model-hub/eval-templates/{templates[key].id}/versions/"
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["template_id"] == str(templates[key].id)

    @pytest.mark.parametrize("key", HIDDEN)
    def test_versions_hidden_for_unreadable_template(self, auth_client, templates, key):
        response = auth_client.get(
            f"/model-hub/eval-templates/{templates[key].id}/versions/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize("key", SHOWN)
    def test_eval_config_shows_readable_template(self, auth_client, templates, key):
        response = auth_client.get(
            "/model-hub/get-eval-config", {"eval_id": str(templates[key].id)}
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["eval"]["criteria"] == CRITERIA

    @pytest.mark.parametrize("key", HIDDEN)
    def test_eval_config_hides_unreadable_template(self, auth_client, templates, key):
        response = auth_client.get(
            "/model-hub/get-eval-config", {"eval_id": str(templates[key].id)}
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert CRITERIA not in response.content.decode()


# Eval groups: members are matched against the caller, not only the group


def _group(organization, workspace, members, *, is_sample, user):
    group = EvalGroup.no_workspace_objects.create(
        name=f"vis-group-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        is_sample=is_sample,
    )
    EvalGroup.no_workspace_objects.filter(id=group.id).update(
        organization=organization, workspace=workspace
    )
    group.refresh_from_db()
    group.eval_templates.add(*members)
    History.no_workspace_objects.bulk_create(
        [
            History(
                source_id=group.id,
                source_type="EVAL_GROUP",
                action="ADD",
                action_by=user,
                organization=organization,
                workspace=workspace,
                reference_id=member.id,
            )
            for member in members
        ]
    )
    return group


@pytest.fixture
def groups(organization, workspace, other_org, sibling_workspace, templates, user):
    """Each case: the group and the member ids the caller may read."""
    return {
        "other_org_sample": (
            _group(
                other_org,
                None,
                [
                    templates["other_org"],
                    templates["other_org_system"],
                    templates["builtin"],
                ],
                is_sample=True,
                user=user,
            ),
            {templates["builtin"].id},
        ),
        "sibling_workspace_sample": (
            _group(
                organization,
                sibling_workspace,
                [templates["sibling"], templates["builtin"]],
                is_sample=True,
                user=user,
            ),
            {templates["builtin"].id},
        ),
        "own": (
            _group(
                organization,
                workspace,
                [templates["own"], templates["builtin"]],
                is_sample=False,
                user=user,
            ),
            {templates["own"].id, templates["builtin"].id},
        ),
    }


GROUP_CASES = ["other_org_sample", "sibling_workspace_sample", "own"]


@pytest.fixture
def prompt_template(organization, workspace, user):
    prompt = PromptTemplate.no_workspace_objects.create(
        name="Visibility prompt",
        organization=organization,
        workspace=workspace,
        created_by=user,
        variable_names={"name": ["Ada"]},
    )
    PromptVersion.no_workspace_objects.create(
        original_template=prompt,
        template_version="v1",
        prompt_config_snapshot={
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "Hi {{name}}"}]},
            ],
            "configuration": {
                "model": "gpt-4o-mini",
                "model_detail": {"type": "chat"},
            },
        },
        variable_names={"name": ["Ada"]},
        is_draft=True,
    )
    return prompt


@pytest.mark.django_db
class TestEvalGroupMembers:
    @pytest.mark.parametrize("case", GROUP_CASES)
    def test_apply_selects_readable_members_only(
        self, case, groups, organization, workspace
    ):
        group, expected = groups[case]
        selected = _get_eval_templates_for_group(group, None, organization, workspace)
        assert {template.id for template in selected} == expected

    @pytest.mark.parametrize("case", GROUP_CASES)
    def test_apply_endpoint_binds_readable_members_only(
        self, case, groups, auth_client, prompt_template
    ):
        group, expected = groups[case]
        response = auth_client.post(
            "/model-hub/eval-groups/apply-eval-group/",
            {
                "eval_group_id": str(group.id),
                "page_id": "PROMPT",
                "filters": {"prompt_template_id": str(prompt_template.id)},
                "mapping": {"output": "name"},
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        bound = {item["eval_template_id"] for item in response.json()["result"]}
        assert bound == {str(template_id) for template_id in expected}
        stored = PromptEvalConfig.no_workspace_objects.filter(
            prompt_template=prompt_template
        ).values_list("eval_template_id", flat=True)
        assert set(stored) == set(expected)

    @pytest.mark.parametrize("case", GROUP_CASES)
    def test_group_detail_lists_readable_members_only(self, case, groups, auth_client):
        group, expected = groups[case]
        response = auth_client.get(f"/model-hub/eval-groups/{group.id}/")
        assert response.status_code == status.HTTP_200_OK, response.content
        members = response.json()["result"]["members"]
        listed = {item["eval_template_id"] for item in members}
        assert listed == {str(template_id) for template_id in expected}

    @pytest.mark.parametrize("case", GROUP_CASES)
    def test_group_list_counts_readable_members_only(self, case, groups, auth_client):
        group, expected = groups[case]
        response = auth_client.get("/model-hub/eval-groups/", {"page_size": 50})
        assert response.status_code == status.HTTP_200_OK, response.content
        listed = {item["id"]: item for item in response.json()["result"]["data"]}
        assert listed[str(group.id)]["evals_count"] == len(expected)


# Prompt evaluation configs


@pytest.fixture
def prompt_eval_configs(prompt_template, templates, user):
    return {
        key: PromptEvalConfig.no_workspace_objects.create(
            name=f"vis-config-{key}",
            prompt_template=prompt_template,
            eval_template=template,
            user=user,
            mapping={"output": "name"},
            config={"params": {}},
        )
        for key, template in templates.items()
    }


def _assert_config_shown(item):
    assert item["config"] == CONFIG
    assert item["eval_required_keys"] == ["output"]


def _assert_config_hidden(item):
    assert item["config"] is None
    assert item["params"] == {}
    assert item["eval_required_keys"] == []


@pytest.mark.django_db
class TestPromptEvalConfigs:
    def test_evaluation_configs_show_readable_templates_only(
        self, auth_client, prompt_template, prompt_eval_configs
    ):
        response = auth_client.get(
            f"/model-hub/prompt-templates/{prompt_template.id}/evaluation-configs/"
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        items = {
            item["name"]: item
            for item in response.json()["result"]["evaluation_configs"]
        }
        for key in SHOWN:
            _assert_config_shown(items[f"vis-config-{key}"])
        for key in HIDDEN:
            item = items[f"vis-config-{key}"]
            _assert_config_hidden(item)
            assert item["function_params_schema"] == {}
            assert item["run_config"] is None
            assert item["eval_template_id"] == str(
                prompt_eval_configs[key].eval_template_id
            )

    def test_evaluations_show_readable_templates_only(
        self, auth_client, prompt_template, prompt_eval_configs, monkeypatch
    ):
        monkeypatch.setattr(
            "model_hub.views.prompt_template.track_running_eval_count",
            lambda *args, **kwargs: True,
        )
        response = auth_client.get(
            f"/model-hub/prompt-templates/{prompt_template.id}/evaluations/",
            {"versions": json.dumps(["v1"])},
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        items = {
            item["name"]: item
            for item in response.json()["result"]["v1"]["eval_names"]
        }
        for key in SHOWN:
            _assert_config_shown(items[f"vis-config-{key}"])
        for key in HIDDEN:
            item = items[f"vis-config-{key}"]
            _assert_config_hidden(item)
            assert item["reverse_output"] is False


# A non-default workspace: organization-level rows are shared by every
# workspace of the organization, and another organization's system-owner row
# is never shown.


@pytest.fixture
def org_level(organization):
    return _template("org_level", organization=organization, workspace=None)


@pytest.fixture
def sibling_prompt(organization, sibling_workspace, user):
    return PromptTemplate.no_workspace_objects.create(
        name="Visibility sibling prompt",
        organization=organization,
        workspace=sibling_workspace,
        created_by=user,
        variable_names={"name": ["Ada"]},
    )


@pytest.fixture
def sibling_client(auth_client, sibling_workspace):
    auth_client.set_workspace(sibling_workspace)
    return auth_client


def _listed_ids(client, owner_filter="all"):
    response = client.post(
        "/model-hub/eval-templates/list/",
        {"search": "vis-", "page_size": 100, "owner_filter": owner_filter},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return {item["id"] for item in response.json()["result"]["items"]}


def _searched_ids(client):
    response = client.post(
        "/model-hub/get-eval-template-names", {"search_text": "vis-"}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return {item["id"] for item in response.json()["result"]}


@pytest.mark.django_db
class TestFromNonDefaultWorkspace:
    def test_org_level_template_is_readable(self, sibling_client, org_level):
        base = f"/model-hub/eval-templates/{org_level.id}"
        detail = sibling_client.get(f"{base}/detail/")
        assert detail.status_code == status.HTTP_200_OK, detail.content
        assert detail.data["result"]["instructions"] == CRITERIA
        versions = sibling_client.get(f"{base}/versions/")
        assert versions.status_code == status.HTTP_200_OK, versions.content
        config = sibling_client.get(
            "/model-hub/get-eval-config", {"eval_id": str(org_level.id)}
        )
        assert config.status_code == status.HTTP_200_OK, config.content
        assert config.data["result"]["eval"]["criteria"] == CRITERIA

    def test_other_org_system_template_is_hidden(self, sibling_client, templates):
        hidden = templates["other_org_system"]
        base = f"/model-hub/eval-templates/{hidden.id}"
        for path in (f"{base}/detail/", f"{base}/versions/"):
            response = sibling_client.get(path)
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert CRITERIA not in response.content.decode()
        config = sibling_client.get(
            "/model-hub/get-eval-config", {"eval_id": str(hidden.id)}
        )
        assert config.status_code == status.HTTP_400_BAD_REQUEST
        assert CRITERIA not in config.content.decode()

    def test_list_and_name_search_follow_the_same_rule(
        self, sibling_client, templates, org_level
    ):
        shown = {
            str(org_level.id),
            str(templates["builtin"].id),
            str(templates["sibling"].id),
        }
        hidden = {
            str(templates[key].id) for key in ("own", "other_org", "other_org_system")
        }
        for ids in (_listed_ids(sibling_client), _searched_ids(sibling_client)):
            assert shown <= ids
            assert not hidden & ids

    def test_eval_group_takes_org_level_and_refuses_other_org_system(
        self, sibling_client, templates, org_level
    ):
        accepted = sibling_client.post(
            "/model-hub/eval-groups/",
            {"name": "vis-group-org-level", "eval_template_ids": [str(org_level.id)]},
            format="json",
        )
        assert accepted.status_code == status.HTTP_200_OK, accepted.content
        group = EvalGroup.no_workspace_objects.get(name="vis-group-org-level")
        members = group.eval_templates.values_list("id", flat=True)
        assert list(members) == [org_level.id]

        refused = sibling_client.post(
            "/model-hub/eval-groups/",
            {
                "name": "vis-group-other-org-system",
                "eval_template_ids": [str(templates["other_org_system"].id)],
            },
            format="json",
        )
        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        assert not EvalGroup.no_workspace_objects.filter(
            name="vis-group-other-org-system"
        ).exists()

    def test_prompt_eval_config_takes_org_level_and_refuses_other_org_system(
        self, sibling_client, templates, org_level, sibling_prompt
    ):
        url = (
            f"/model-hub/prompt-templates/{sibling_prompt.id}"
            "/update-evaluation-configs/"
        )
        accepted = sibling_client.post(
            url, {"id": str(org_level.id), "name": "vis-bind-org-level"}, format="json"
        )
        assert accepted.status_code == status.HTTP_200_OK, accepted.content
        refused = sibling_client.post(
            url,
            {"id": str(templates["other_org_system"].id), "name": "vis-bind-other"},
            format="json",
        )
        assert refused.status_code == status.HTTP_400_BAD_REQUEST
        bound = PromptEvalConfig.no_workspace_objects.filter(
            prompt_template=sibling_prompt
        ).values_list("eval_template_id", flat=True)
        assert list(bound) == [org_level.id]

    def test_ground_truth_on_org_level_template_is_usable(
        self, sibling_client, templates, org_level, organization, sibling_workspace
    ):
        def _ground_truth(template):
            return EvalGroundTruth.no_workspace_objects.create(
                eval_template=template,
                name=f"vis-gt-{uuid.uuid4().hex[:8]}",
                columns=["output", "expected"],
                data=[{"output": "synthetic", "expected": "pass"}],
                row_count=1,
                organization=organization,
                workspace=sibling_workspace,
            )

        usable = _ground_truth(org_level)
        base = f"/model-hub/ground-truth/{usable.id}"
        setup = sibling_client.put(
            f"{base}/setup/",
            {
                "variable_mapping": {"output": "output"},
                "role_mapping": {"output": "expected"},
                "max_examples": 3,
                "enabled": True,
            },
            format="json",
        )
        assert setup.status_code == status.HTTP_200_OK, setup.content
        for path in (f"{base}/data/", f"{base}/status/"):
            response = sibling_client.get(path)
            assert response.status_code == status.HTTP_200_OK, response.content
        deleted = sibling_client.delete(f"{base}/")
        assert deleted.status_code == status.HTTP_200_OK, deleted.content
        usable.refresh_from_db()
        assert usable.deleted

        # A row in the caller's workspace on another organization's template
        # is not found.
        refused = _ground_truth(templates["other_org_system"])
        response = sibling_client.get(f"/model-hub/ground-truth/{refused.id}/data/")
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "synthetic" not in response.content.decode()


# Save-as-template on a dataset metric copies only a template the caller may read


@pytest.mark.django_db
class TestDatasetMetricSaveAsTemplate:
    @pytest.mark.parametrize("key", HIDDEN)
    def test_hidden_source_template_is_not_copied(
        self, auth_client, templates, key, organization, workspace
    ):
        dataset = Dataset.no_workspace_objects.create(
            name="vis-save-as-dataset", organization=organization, workspace=workspace
        )
        metric = UserEvalMetric.objects.create(
            name="vis-save-as-metric",
            template=templates[key],
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            config={},
        )
        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/",
            {
                "name": "vis-save-as-copy",
                "config": {"mapping": {"output": "Output Column"}},
                "save_as_template": True,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
        body = response.content.decode()
        assert "Eval template not found" in body
        assert CRITERIA not in body
        metric.refresh_from_db()
        assert metric.template_id == templates[key].id
        copies = EvalTemplate.no_workspace_objects.filter(name="vis-save-as-copy")
        assert not copies.exists()

    @pytest.mark.parametrize("key", HIDDEN)
    def test_ordinary_edit_of_hidden_source_template_creates_no_version(
        self, auth_client, templates, key, organization, workspace
    ):
        dataset = Dataset.no_workspace_objects.create(
            name="vis-edit-dataset", organization=organization, workspace=workspace
        )
        metric = UserEvalMetric.objects.create(
            name="vis-edit-metric",
            template=templates[key],
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            config={},
        )
        versions = EvalTemplateVersion.all_objects.filter(eval_template=templates[key])
        before = versions.count()
        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/",
            {
                "config": {"mapping": {"output": "Output Column"}},
                "save_as_template": False,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
        body = response.content.decode()
        assert "Eval template not found" in body
        assert CRITERIA not in body
        assert versions.count() == before
        metric.refresh_from_db()
        assert metric.template_id == templates[key].id
        assert metric.pinned_version_id is None


# Ground truth and composite detail resolve the template with the same rule


@pytest.mark.django_db
class TestTemplateAccessorForRequest:
    @pytest.mark.parametrize("key", SHOWN)
    def test_ground_truth_list_finds_readable_template(
        self, auth_client, templates, key
    ):
        response = auth_client.get(
            f"/model-hub/eval-templates/{templates[key].id}/ground-truth/"
        )
        assert response.status_code == status.HTTP_200_OK, response.content

    @pytest.mark.parametrize("key", HIDDEN)
    def test_ground_truth_list_refuses_unreadable_template(
        self, auth_client, templates, key
    ):
        response = auth_client.get(
            f"/model-hub/eval-templates/{templates[key].id}/ground-truth/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_composite_detail_refuses_other_org_system_composite(
        self, auth_client, templates
    ):
        hidden = templates["other_org_system"]
        EvalTemplate.no_workspace_objects.filter(id=hidden.id).update(
            template_type="composite"
        )
        response = auth_client.get(f"/model-hub/eval-templates/{hidden.id}/composite/")
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert DESCRIPTION not in response.content.decode()

    @pytest.mark.parametrize("key", SHOWN)
    def test_eval_log_reader_lookup_finds_readable_template(
        self, templates, key, organization, workspace, user
    ):
        request = SimpleNamespace(
            user=user, organization=organization, workspace=workspace
        )
        found = separate_evals._get_accessible_eval_template_for_request(
            templates[key].id, request
        )
        assert found.id == templates[key].id

    @pytest.mark.parametrize("key", HIDDEN)
    def test_eval_log_reader_refuses_unreadable_template(
        self, monkeypatch, templates, key, organization, workspace, user
    ):
        # Only the read wrapper and the log model are stubbed; the template
        # lookup runs against the database before either is used.
        monkeypatch.setattr(separate_evals, "APICallLog", SimpleNamespace())
        monkeypatch.setattr(
            separate_evals, "_bounded_eval_log_read", lambda _deadline: nullcontext()
        )
        request = SimpleNamespace(
            user=user,
            organization=organization,
            workspace=workspace,
            validated_query_data={
                "eval_template_id": str(templates[key].id),
                "page_size": 10,
                "current_page_index": 0,
                "source": "logs",
                "search": {},
                "filters": [],
                "sort": [],
            },
        )
        response = inspect.unwrap(separate_evals.GetAPICallLogDetailsView.get)(
            separate_evals.GetAPICallLogDetailsView(), request
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert CRITERIA not in str(response.data)


# The main list and name search never show another organization's system rows


@pytest.mark.django_db
class TestOtherOrgSystemRowsInListAndSearch:
    @pytest.mark.parametrize("owner_filter", ["all", "system"])
    def test_list_omits_other_org_system_rows(
        self, auth_client, templates, owner_filter
    ):
        ids = _listed_ids(auth_client, owner_filter)
        assert str(templates["builtin"].id) in ids
        assert str(templates["other_org_system"].id) not in ids

    def test_name_search_omits_other_org_system_rows(self, auth_client, templates):
        ids = _searched_ids(auth_client)
        assert str(templates["builtin"].id) in ids
        assert str(templates["other_org_system"].id) not in ids


# Prompt simulation create binds only templates the caller may read


@pytest.fixture
def simulation_inputs(organization, workspace):
    agent = SimulatorAgent.objects.create(
        name="Visibility simulator", organization=organization
    )
    scenario = Scenarios.objects.create(
        name="Visibility scenario",
        description="Synthetic scenario",
        scenario_type="graph",
        organization=organization,
        simulator_agent=agent,
    )
    prompt = PromptTemplate.no_workspace_objects.create(
        name="Visibility simulation prompt",
        organization=organization,
        workspace=workspace,
    )
    version = PromptVersion.no_workspace_objects.create(
        original_template=prompt,
        template_version="v1",
        prompt_config_snapshot=[{"role": "user", "content": "Hi"}],
        is_default=True,
    )
    return prompt, version, scenario


@pytest.mark.django_db
class TestPromptSimulationTemplates:
    def _create(self, client, simulation_inputs, template):
        prompt, version, scenario = simulation_inputs
        return client.post(
            f"/simulate/prompt-templates/{prompt.id}/simulations/",
            {
                "name": f"vis-run-{uuid.uuid4().hex[:8]}",
                "prompt_version_id": str(version.id),
                "scenario_ids": [str(scenario.id)],
                "evaluations_config": [
                    {"template_id": str(template.id), "name": "vis-sim-eval"}
                ],
            },
            format="json",
        )

    def test_readable_template_is_bound(
        self, auth_client, simulation_inputs, templates
    ):
        builtin = templates["builtin"]
        response = self._create(auth_client, simulation_inputs, builtin)
        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert SimulateEvalConfig.no_workspace_objects.filter(
            eval_template=builtin
        ).exists()

    def test_other_org_system_template_is_refused(
        self, auth_client, simulation_inputs, templates
    ):
        hidden = templates["other_org_system"]
        runs_before = RunTest.no_workspace_objects.count()
        response = self._create(auth_client, simulation_inputs, hidden)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "evaluations_config" in response.content.decode()
        assert RunTest.no_workspace_objects.count() == runs_before
        assert not SimulateEvalConfig.no_workspace_objects.filter(
            eval_template=hidden
        ).exists()
