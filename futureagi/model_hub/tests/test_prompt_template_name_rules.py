"""A prompt is fetched by name, so its name is unique in its workspace, is not
blank and fits the column, whichever endpoint sets it."""

import pytest

from accounts.models.workspace import Workspace
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tfc.utils.api_errors import ApiErrorCode
from tfc.utils.error_codes import get_error_message

pytestmark = pytest.mark.django_db

URL = "/model-hub/prompt-templates/"
CONFIG = {
    "messages": [{"role": "user", "content": [{"type": "text", "text": "Hi"}]}],
    "configuration": {"model": "gpt-4o-mini"},
}


@pytest.fixture
def make_prompt(organization, workspace, user):
    def make(name, **kwargs):
        template = PromptTemplate.no_workspace_objects.create(
            **{
                "name": name,
                "organization": organization,
                "workspace": workspace,
                "created_by": user,
                **kwargs,
            }
        )
        PromptVersion.no_workspace_objects.create(
            original_template=template,
            template_version="v1",
            is_default=True,
            is_draft=False,
            prompt_config_snapshot=CONFIG,
            variable_names={},
        )
        return template

    return make


@pytest.fixture
def set_name(auth_client, make_prompt):
    """Give a prompt a name through one of the endpoints that take one."""

    def call(endpoint, name):
        if endpoint == "create":
            return auth_client.post(URL, {"name": name}, format="json")
        if endpoint == "create-draft":
            body = {"name": name, "prompt_config": [CONFIG]}
            return auth_client.post(f"{URL}create-draft/", body, format="json")
        target = f"{URL}{make_prompt('renamed').id}/"
        if endpoint == "patch":
            return auth_client.patch(target, {"name": name}, format="json")
        return auth_client.post(f"{target}save-name/", {"name": name}, format="json")

    return call


ENDPOINTS = pytest.mark.parametrize(
    "endpoint", ["create", "create-draft", "patch", "save-name"]
)


@ENDPOINTS
@pytest.mark.parametrize("name", ["support-reply", "  support-reply  "])
def test_taken_name_is_refused_and_the_first_prompt_stays_reachable(
    auth_client, make_prompt, set_name, endpoint, name
):
    original = make_prompt("support-reply")

    response = set_name(endpoint, name)

    assert response.status_code == 400
    assert response.json()["code"] == "TEMPLATE_ALREADY_EXIST"
    assert get_error_message("TEMPLATE_ALREADY_EXIST") in response.json()["message"]
    named = PromptTemplate.no_workspace_objects.filter(name="support-reply")
    assert list(named) == [original]
    for path, query in (
        ("prompt-labels/get-by-name/", {"version": "v1"}),
        ("prompt-templates/get-template-by-name/", {}),
    ):
        found = auth_client.get(
            f"/model-hub/{path}", {"name": "support-reply", **query}
        )
        assert found.status_code == 200, found.content


@ENDPOINTS
def test_free_names_are_accepted(make_prompt, set_name, organization, user, endpoint):
    """Another case, a deleted prompt and another workspace do not take a name."""
    make_prompt("Support-Reply")
    make_prompt("support-reply").delete()
    other = Workspace.objects.create(
        name="Second", organization=organization, is_active=True, created_by=user
    )
    make_prompt("support-reply", workspace=other)

    assert set_name(endpoint, "support-reply").status_code in (200, 201)


@ENDPOINTS
@pytest.mark.parametrize("name", ["   ", "\t\n"])
def test_blank_name_is_refused(set_name, endpoint, name):
    response = set_name(endpoint, name)

    assert response.status_code == 400
    names = PromptTemplate.no_workspace_objects.values_list("name", flat=True)
    assert set(names) <= {"renamed"}


@ENDPOINTS
def test_too_long_name_is_refused_without_database_text(set_name, endpoint):
    response = set_name(endpoint, "x" * 3000)

    assert response.status_code == 400
    assert "2000" in response.json()["message"]
    assert "character varying" not in response.content.decode()


def test_empty_name_still_asks_create_draft_for_an_automatic_one(set_name):
    response = set_name("create-draft", "")

    assert response.status_code == 200
    assert response.json()["result"]["name"] == "Untitled-1"


def test_prompts_that_already_share_a_name_can_be_edited_and_run(
    auth_client, make_prompt
):
    first, _ = make_prompt("shared"), make_prompt("shared")
    target = f"{URL}{first.id}/"

    lookup = auth_client.get(f"{URL}get-template-by-name/", {"name": "shared"})
    assert lookup.status_code == 400
    assert lookup.json()["code"] == ApiErrorCode.AMBIGUOUS_NAME.value

    same = {"name": "shared", "description": "kept"}
    assert auth_client.patch(target, same, format="json").status_code == 200
    saved = auth_client.post(
        f"{target}run_template/", {"prompt_config": [CONFIG]}, format="json"
    )
    assert saved.status_code == 200, saved.content
    renamed = auth_client.post(f"{target}save-name/", {"name": "own"}, format="json")
    assert renamed.status_code == 200


@pytest.mark.parametrize("value", [{}, {"evaluation_configs": None}])
def test_new_draft_without_evaluation_configs(auth_client, make_prompt, value):
    template = make_prompt("drafts")

    response = auth_client.post(
        f"{URL}{template.id}/add-new-draft/",
        {"new_prompts": [{"prompt_config": [CONFIG], **value}]},
        format="json",
    )

    assert response.status_code == 200, response.content
    draft = PromptVersion.no_workspace_objects.get(
        original_template=template, template_version="v2"
    )
    assert draft.is_draft
    assert draft.evaluation_configs == []
    assert draft.variable_names == {}
