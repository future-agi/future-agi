from types import SimpleNamespace

import pytest

from accounts.models import Organization
from accounts.models.workspace import Workspace
from evaluations.engine.instance import resolve_binding_model
from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.run_prompt import PromptEvalConfig, PromptTemplate
from model_hub.utils.eval_list import _RUN_CONFIG_DEFAULTS, build_run_config_view


@pytest.mark.parametrize(
    "eval_config, template_config, expected",
    [
        (
            {"run_config": {"model": "claude-3-5-sonnet-latest"}},
            {"model": "turing_large"},
            "claude-3-5-sonnet-latest",
        ),
        ({"model": "gpt-4.1"}, {"model": "turing_large"}, "gpt-4.1"),
        (
            {"model": "gpt-4.1", "run_config": {"model": "claude-3-5"}},
            {"model": "turing_large"},
            "claude-3-5",
        ),
        ({}, {"model": "turing_large"}, "turing_large"),
        (None, {"model": "turing_large"}, "turing_large"),
        (
            {"run_config": {"model": ""}, "model": "gpt-4.1"},
            {"model": "turing_large"},
            "gpt-4.1",
        ),
        ({"model": ""}, {"model": "turing_large"}, "turing_large"),
        ({"run_config": None}, {"model": "turing_large"}, "turing_large"),
        ({}, {}, None),
    ],
    ids=[
        "run_config-nested-wins-alone",
        "top-level-model-when-no-nested",
        "run_config-nested-wins-over-top-level",
        "template-default-when-runtime-empty",
        "template-default-when-runtime-none",
        "empty-nested-falls-through-to-top-level",
        "empty-string-top-level-falls-through",
        "none-run-config-falls-through-to-top-level-or-template",
        "no-model-anywhere-returns-none",
    ],
)
def test_resolve_binding_model_precedence(eval_config, template_config, expected):
    template = SimpleNamespace(config=template_config)
    assert resolve_binding_model(eval_config, template) == expected


def test_resolve_binding_model_template_config_none():
    template = SimpleNamespace(config=None)
    assert resolve_binding_model({"model": "gpt-4.1"}, template) == "gpt-4.1"
    assert resolve_binding_model({}, template) is None


def _fake_binding(config=None, error_localizer=False):
    return SimpleNamespace(config=config, error_localizer=error_localizer)


def test_build_run_config_view_shape_defaults():
    result = build_run_config_view(_fake_binding())
    assert set(result.keys()) == set(_RUN_CONFIG_DEFAULTS)
    assert result["agent_mode"] == "agent"
    assert result["check_internet"] is False
    assert result["summary"] == "concise"
    assert result["pass_threshold"] == 0.5
    assert result["error_localizer_enabled"] is False
    assert result["data_injection"] == {}
    assert result["knowledge_bases"] == []
    assert result["tools"] == {}


def test_build_run_config_view_error_localizer_column_wins_over_json():
    binding = _fake_binding(
        config={"run_config": {"error_localizer_enabled": False}}, error_localizer=True
    )
    assert build_run_config_view(binding)["error_localizer_enabled"] is True


def test_build_run_config_view_error_localizer_falls_back_to_nested_run_config():
    binding = _fake_binding(
        config={"run_config": {"error_localizer_enabled": True}},
        error_localizer=False,
    )
    assert build_run_config_view(binding)["error_localizer_enabled"] is True


def test_build_run_config_view_error_localizer_ignores_legacy_top_level_flag():
    binding = _fake_binding(
        config={"error_localizer_enabled": True}, error_localizer=False
    )
    assert build_run_config_view(binding)["error_localizer_enabled"] is False


def test_build_run_config_view_summary_dict_normalized_to_type_string():
    binding = _fake_binding(
        config={"run_config": {"summary": {"type": "detailed", "extra": 1}}}
    )
    assert build_run_config_view(binding)["summary"] == "detailed"


def test_build_run_config_view_summary_dict_without_type_falls_back():
    binding = _fake_binding(config={"run_config": {"summary": {"other": "value"}}})
    assert build_run_config_view(binding)["summary"] == "concise"


def test_build_run_config_view_reads_all_saved_keys():
    binding = _fake_binding(
        config={
            "run_config": {
                "agent_mode": "protect",
                "check_internet": True,
                "summary": "detailed",
                "pass_threshold": 0.75,
                "data_injection": {"full_row": True},
                "knowledge_bases": ["kb-1", "kb-2"],
                "tools": {"web": {"enabled": True}},
            }
        },
        error_localizer=True,
    )
    assert build_run_config_view(binding) == {
        "agent_mode": "protect",
        "check_internet": True,
        "summary": "detailed",
        "pass_threshold": 0.75,
        "error_localizer_enabled": True,
        "data_injection": {"full_row": True},
        "knowledge_bases": ["kb-1", "kb-2"],
        "tools": {"web": {"enabled": True}},
    }


def test_build_run_config_view_passes_through_saved_model_and_choice_keys():
    binding = _fake_binding(
        config={
            "run_config": {
                "model": "turing_small",
                "choice_scores": {"yes": 1, "no": 0},
                "multi_choice": True,
            }
        }
    )
    result = build_run_config_view(binding)
    assert result["model"] == "turing_small"
    assert result["choice_scores"] == {"yes": 1, "no": 0}
    assert result["multi_choice"] is True


def test_build_run_config_view_omits_model_and_choice_keys_when_unsaved():
    # These three are deliberately not in _RUN_CONFIG_DEFAULTS: absent means
    # "no override", which lets the picker fall back to the canonical template
    # model rather than a stripped or stale value.
    result = build_run_config_view(_fake_binding(config={"run_config": {}}))
    assert "model" not in result
    assert "choice_scores" not in result
    assert "multi_choice" not in result


def test_build_run_config_view_preserves_falsy_saved_choice_values():
    binding = _fake_binding(
        config={"run_config": {"model": "", "choice_scores": {}, "multi_choice": False}}
    )
    result = build_run_config_view(binding)
    assert result["model"] == ""
    assert result["choice_scores"] == {}
    assert result["multi_choice"] is False


def test_build_run_config_view_ignores_top_level_run_config_none():
    binding = _fake_binding(config={"run_config": None})
    result = build_run_config_view(binding)
    assert result["agent_mode"] == "agent"
    assert result["pass_threshold"] == 0.5


@pytest.mark.django_db
def test_evaluation_configs_endpoint_returns_template_id_and_eval_type(
    auth_client, user, workspace
):
    template = EvalTemplate.objects.create(
        name="workbench-fixture-llm",
        description="",
        owner=OwnerChoices.USER.value,
        organization=user.organization,
        workspace=workspace,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
        eval_tags=["llm"],
    )
    prompt_template = PromptTemplate.objects.create(
        name="Workbench Prompt",
        organization=user.organization,
        workspace=workspace,
        created_by=user,
    )
    PromptEvalConfig.objects.create(
        name="toxicity_binding",
        eval_template=template,
        prompt_template=prompt_template,
        mapping={"output": "model_output"},
        config={},
    )

    response = auth_client.get(
        f"/model-hub/prompt-templates/{prompt_template.id}/evaluation-configs/"
    )
    assert response.status_code == 200
    row = response.json()["result"]["evaluation_configs"][0]
    assert row["template_id"] == str(template.id)
    assert row["eval_type"] == "llm"


@pytest.mark.django_db
def test_evaluation_configs_endpoint_surfaces_run_config(auth_client, user, workspace):
    template = EvalTemplate.objects.create(
        name="workbench-fixture-runtime",
        description="",
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=None,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
        eval_tags=["llm"],
    )
    prompt_template = PromptTemplate.objects.create(
        name="Workbench Prompt",
        organization=user.organization,
        workspace=workspace,
        created_by=user,
    )
    PromptEvalConfig.objects.create(
        name="toxicity_binding",
        eval_template=template,
        prompt_template=prompt_template,
        mapping={"output": "model_output"},
        config={
            "params": {},
            "run_config": {
                "model": "gpt-4.1",
                "agent_mode": "agent",
                "choice_scores": {"yes": 1, "no": 0},
                "multi_choice": True,
            },
        },
    )

    response = auth_client.get(
        f"/model-hub/prompt-templates/{prompt_template.id}/evaluation-configs/"
    )
    row = response.json()["result"]["evaluation_configs"][0]
    assert row["run_config"]["agent_mode"] == "agent"
    assert row["run_config"]["pass_threshold"] == 0.5
    # Values, not just key presence: the picker reads these back on edit, and
    # the whitelist used to drop all three so the form fell back to template
    # defaults.
    assert row["run_config"]["model"] == "gpt-4.1"
    assert row["run_config"]["choice_scores"] == {"yes": 1, "no": 0}
    assert row["run_config"]["multi_choice"] is True
    assert set(row["run_config"].keys()) == set(_RUN_CONFIG_DEFAULTS) | {
        "model",
        "choice_scores",
        "multi_choice",
    }


@pytest.mark.django_db
def test_evaluation_configs_endpoint_error_localizer_column_wins(
    auth_client, user, workspace
):
    template = EvalTemplate.objects.create(
        name="workbench-fixture-loc",
        description="",
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=None,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
        eval_tags=["llm"],
    )
    prompt_template = PromptTemplate.objects.create(
        name="Workbench Prompt",
        organization=user.organization,
        workspace=workspace,
        created_by=user,
    )
    PromptEvalConfig.objects.create(
        name="loc_binding",
        eval_template=template,
        prompt_template=prompt_template,
        mapping={"output": "model_output"},
        config={"run_config": {"error_localizer_enabled": False}},
        error_localizer=True,
    )

    response = auth_client.get(
        f"/model-hub/prompt-templates/{prompt_template.id}/evaluation-configs/"
    )
    row = response.json()["result"]["evaluation_configs"][0]
    assert row["run_config"]["error_localizer_enabled"] is True


@pytest.mark.django_db
def test_update_evaluation_configs_persists_error_localizer_from_fe(
    auth_client, user, workspace
):
    template = EvalTemplate.objects.create(
        name="workbench-fixture-el-save",
        description="",
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=None,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
        eval_tags=["llm"],
    )
    prompt_template = PromptTemplate.objects.create(
        name="Workbench Prompt",
        organization=user.organization,
        workspace=workspace,
        created_by=user,
    )

    payload = {
        "id": str(template.id),
        "name": "eval_with_localizer",
        "mapping": {"output": "model_output"},
        "config": {},
        "error_localizer": True,
    }
    save_response = auth_client.post(
        f"/model-hub/prompt-templates/{prompt_template.id}/update-evaluation-configs/",
        data=payload,
        format="json",
    )
    assert save_response.status_code == 200, save_response.content

    saved = PromptEvalConfig.objects.get(prompt_template=prompt_template, deleted=False)
    assert saved.error_localizer is True

    read_response = auth_client.get(
        f"/model-hub/prompt-templates/{prompt_template.id}/evaluation-configs/"
    )
    row = read_response.json()["result"]["evaluation_configs"][0]
    assert row["run_config"]["error_localizer_enabled"] is True


def _system_eval_and_prompt(user, workspace, name):
    template = EvalTemplate.objects.create(
        name=name,
        description="",
        owner=OwnerChoices.SYSTEM.value,
        organization=None,
        workspace=None,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
        eval_tags=["llm"],
    )
    prompt_template = PromptTemplate.objects.create(
        name="Workbench Prompt",
        organization=user.organization,
        workspace=workspace,
        created_by=user,
    )
    return template, prompt_template


def _knowledge_base(organization, workspace=None, name="Workbench KB"):
    return KnowledgeBaseFile.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        status=StatusType.COMPLETED.value,
        created_by="Test User",
    )


def _other_org_knowledge_base():
    other_org = Organization.objects.create(name="Other Workbench Organization")
    return _knowledge_base(other_org, name="Other Workbench KB")


def _sibling_workspace_knowledge_base(user):
    sibling = Workspace.objects.create(
        name="Sibling Workbench Workspace",
        organization=user.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    return _knowledge_base(
        user.organization, workspace=sibling, name="Sibling Workbench KB"
    )


@pytest.mark.django_db
def test_update_evaluation_configs_refuses_kb_from_sibling_workspace(
    auth_client, user, workspace
):
    template, prompt_template = _system_eval_and_prompt(
        user, workspace, "workbench-fixture-kb-sibling-create"
    )
    sibling_kb = _sibling_workspace_knowledge_base(user)

    response = auth_client.post(
        f"/model-hub/prompt-templates/{prompt_template.id}/update-evaluation-configs/",
        data={
            "id": str(template.id),
            "name": "eval_with_sibling_kb",
            "mapping": {"output": "model_output"},
            "config": {},
            "kb_id": str(sibling_kb.id),
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    assert "Knowledge base not found" in str(response.json())
    assert not PromptEvalConfig.objects.filter(prompt_template=prompt_template).exists()


@pytest.mark.django_db
def test_update_evaluation_configs_keeps_own_kb_when_sibling_workspace_kb_sent(
    auth_client, user, workspace
):
    template, prompt_template = _system_eval_and_prompt(
        user, workspace, "workbench-fixture-kb-sibling-update"
    )
    own_kb = _knowledge_base(user.organization, workspace=workspace)
    sibling_kb = _sibling_workspace_knowledge_base(user)
    existing = PromptEvalConfig.objects.create(
        name="eval_with_kb",
        eval_template=template,
        prompt_template=prompt_template,
        mapping={"output": "model_output"},
        config={},
        kb=own_kb,
    )

    response = auth_client.post(
        f"/model-hub/prompt-templates/{prompt_template.id}/update-evaluation-configs/",
        data={
            "id": str(template.id),
            "name": "eval_with_kb",
            "mapping": {"output": "model_output"},
            "config": {},
            "kb_id": str(sibling_kb.id),
            "user_eval_id": str(existing.id),
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    assert "Knowledge base not found" in str(response.json())
    existing.refresh_from_db()
    assert existing.kb_id == own_kb.id


@pytest.mark.django_db
def test_update_evaluation_configs_refuses_kb_from_other_organization(
    auth_client, user, workspace
):
    template, prompt_template = _system_eval_and_prompt(
        user, workspace, "workbench-fixture-kb-other-create"
    )
    other_kb = _other_org_knowledge_base()

    response = auth_client.post(
        f"/model-hub/prompt-templates/{prompt_template.id}/update-evaluation-configs/",
        data={
            "id": str(template.id),
            "name": "eval_with_other_kb",
            "mapping": {"output": "model_output"},
            "config": {},
            "kb_id": str(other_kb.id),
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    assert not PromptEvalConfig.objects.filter(prompt_template=prompt_template).exists()


@pytest.mark.django_db
def test_update_evaluation_configs_keeps_own_kb_when_other_org_kb_sent(
    auth_client, user, workspace
):
    template, prompt_template = _system_eval_and_prompt(
        user, workspace, "workbench-fixture-kb-other-update"
    )
    own_kb = _knowledge_base(user.organization, workspace=workspace)
    other_kb = _other_org_knowledge_base()
    existing = PromptEvalConfig.objects.create(
        name="eval_with_kb",
        eval_template=template,
        prompt_template=prompt_template,
        mapping={"output": "model_output"},
        config={},
        kb=own_kb,
    )

    response = auth_client.post(
        f"/model-hub/prompt-templates/{prompt_template.id}/update-evaluation-configs/",
        data={
            "id": str(template.id),
            "name": "eval_with_kb",
            "mapping": {"output": "model_output"},
            "config": {},
            "kb_id": str(other_kb.id),
            "user_eval_id": str(existing.id),
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    existing.refresh_from_db()
    assert existing.kb_id == own_kb.id


@pytest.mark.django_db
def test_update_evaluation_configs_attaches_own_kb(auth_client, user, workspace):
    template, prompt_template = _system_eval_and_prompt(
        user, workspace, "workbench-fixture-kb-own"
    )
    own_kb = _knowledge_base(user.organization, workspace=workspace)

    response = auth_client.post(
        f"/model-hub/prompt-templates/{prompt_template.id}/update-evaluation-configs/",
        data={
            "id": str(template.id),
            "name": "eval_with_own_kb",
            "mapping": {"output": "model_output"},
            "config": {},
            "kb_id": str(own_kb.id),
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    saved = PromptEvalConfig.objects.get(prompt_template=prompt_template, deleted=False)
    assert saved.kb_id == own_kb.id


@pytest.mark.django_db
def test_update_evaluation_configs_persists_and_returns_pinned_version(
    auth_client, user, workspace
):
    template, prompt_template = _system_eval_and_prompt(
        user, workspace, "workbench-fixture-pin-own"
    )
    version = EvalTemplateVersion.objects.create_version(eval_template=template)
    url = f"/model-hub/prompt-templates/{prompt_template.id}/update-evaluation-configs/"
    payload = {
        "id": str(template.id),
        "name": "eval_with_pin",
        "mapping": {"output": "model_output"},
        "config": {},
        "pinned_version_id": str(version.id),
    }

    response = auth_client.post(url, data=payload, format="json")

    assert response.status_code == 200, response.content
    assert response.json()["result"]["pinned_version_id"] == str(version.id)
    saved = PromptEvalConfig.objects.get(prompt_template=prompt_template, deleted=False)
    assert saved.pinned_version_id == version.id
    read = auth_client.get(
        f"/model-hub/prompt-templates/{prompt_template.id}/evaluation-configs/"
    )
    row = read.json()["result"]["evaluation_configs"][0]
    assert row["pinned_version_id"] == str(version.id)

    # Re-saving without a pin clears it (the picker's "Default version").
    payload.pop("pinned_version_id")
    payload["user_eval_id"] = str(saved.id)
    response = auth_client.post(url, data=payload, format="json")
    assert response.status_code == 200, response.content
    saved.refresh_from_db()
    assert saved.pinned_version_id is None


@pytest.mark.django_db
def test_update_evaluation_configs_refuses_pin_from_another_template(
    auth_client, user, workspace
):
    template, prompt_template = _system_eval_and_prompt(
        user, workspace, "workbench-fixture-pin-foreign"
    )
    other_template = EvalTemplate.objects.create(
        name="workbench-fixture-pin-other",
        description="",
        owner=OwnerChoices.USER.value,
        organization=Organization.objects.create(name="Other Pin Organization"),
        workspace=None,
        eval_type="llm",
        config={"eval_type_id": "CustomPromptEvaluator", "output": "Pass/Fail"},
        eval_tags=["llm"],
    )
    foreign_version = EvalTemplateVersion.objects.create_version(
        eval_template=other_template
    )

    response = auth_client.post(
        f"/model-hub/prompt-templates/{prompt_template.id}/update-evaluation-configs/",
        data={
            "id": str(template.id),
            "name": "eval_with_foreign_pin",
            "mapping": {"output": "model_output"},
            "config": {},
            "pinned_version_id": str(foreign_version.id),
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    assert "does not belong" in str(response.json())
    assert not PromptEvalConfig.objects.filter(prompt_template=prompt_template).exists()
