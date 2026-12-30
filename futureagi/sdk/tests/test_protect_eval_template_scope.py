"""POST /sdk/api/v1/eval/ runs the templates of the caller's workspace only.

``config`` names each rule by ``eval_id``, which is not unique across
organizations. The view resolves it among the built-in templates and those of
the request's workspace, and runs the rows it resolved.

Only ``evaluations.engine.run_eval`` (the evaluator itself) is stubbed; the
view, ``_run_protect``, template lookup and API key authentication are real.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import Organization, Workspace
from accounts.tests.legacy_org_helpers import key_headers, user_key
from model_hub.models.evals_metric import EvalTemplate
from sdk.tests import test_standalone_eval_multi as multi
from sdk.utils import evaluations

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

api_key = multi.api_key
sdk_client = multi.sdk_client

UNKNOWN_EVAL_ID = 993999


def _template(name, eval_id, *, organization=None, workspace=None, owner="user"):
    """A template saved in exactly this organization and workspace."""
    template = EvalTemplate.no_workspace_objects.create(
        name=name,
        eval_id=eval_id,
        description=f"Synthetic guardrail {name}",
        config={
            "eval_type_id": "CustomCodeEval",
            "required_keys": ["text"],
            "output": "Pass/Fail",
        },
        owner=owner,
        organization=organization,
        workspace=workspace,
    )
    # Saving fills an empty organization or workspace from the test's context.
    EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(
        organization=organization, workspace=workspace
    )
    template.refresh_from_db()
    return template


@pytest.fixture
def scopes(user, organization, workspace):
    """The caller's default workspace, a second one, and another organization."""
    other_org = Organization.objects.create(name="Protect Scope Other Org")
    return SimpleNamespace(
        own={"organization": organization, "workspace": workspace},
        legacy={"organization": organization, "workspace": None},
        sibling={
            "organization": organization,
            "workspace": Workspace.objects.create(
                name="Protect Scope Sibling",
                organization=organization,
                is_default=False,
                is_active=True,
                created_by=user,
            ),
        },
        other_org={
            "organization": other_org,
            "workspace": Workspace.objects.create(
                name="Protect Scope Other Workspace",
                organization=other_org,
                is_default=True,
                is_active=True,
                created_by=user,
            ),
        },
        other_org_legacy={"organization": other_org, "workspace": None},
    )


@pytest.fixture
def templates(scopes):
    """One template per scope, each with an eval_id of its own."""
    rows = [
        ("scope_own", scopes.own, "user"),
        ("scope_builtin", {}, "system"),
        ("scope_legacy", scopes.legacy, "user"),
        ("scope_sibling", scopes.sibling, "user"),
        ("scope_other_org", scopes.other_org, "user"),
        ("scope_other_org_system", scopes.other_org, "system"),
        ("scope_other_org_legacy", scopes.other_org_legacy, "user"),
        ("scope_orgless_user", {}, "user"),
    ]
    return {
        name: _template(name, 993001 + index, owner=owner, **scope)
        for index, (name, scope, owner) in enumerate(rows)
    }


def _run(client, *eval_ids):
    """Post one rule per eval_id; return the response and the names that ran."""
    names = EvalTemplate.no_workspace_objects.values_list("name", flat=True)
    fake = multi._FakeRunEval(dict.fromkeys(names, "Passed"))
    with patch("evaluations.engine.run_eval", side_effect=fake):
        response = multi._post(client, {str(eval_id): {} for eval_id in eval_ids})
    return response, [call["name"] for call in fake.calls]


def _assert_unknown(response, eval_id):
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["result"] == f"Unknown or ambiguous eval_id: {eval_id}."


@pytest.mark.parametrize("name", ["scope_own", "scope_builtin", "scope_legacy"])
def test_a_template_in_scope_runs(sdk_client, templates, name):
    response, ran = _run(sdk_client, templates[name].eval_id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert ran == [name]
    [evaluation] = response.json()["result"][0]["evaluations"]
    assert (evaluation["name"], evaluation["output"]) == (name, "Passed")


@pytest.mark.parametrize(
    "name",
    [
        "scope_sibling",
        "scope_other_org",
        "scope_other_org_system",
        "scope_other_org_legacy",
        "scope_orgless_user",
    ],
)
def test_a_template_out_of_scope_is_unknown_and_runs_nothing(
    sdk_client, templates, name
):
    missing, _ = _run(sdk_client, UNKNOWN_EVAL_ID)
    _assert_unknown(missing, UNKNOWN_EVAL_ID)

    eval_id = templates[name].eval_id
    response, ran = _run(sdk_client, eval_id)
    _assert_unknown(response, eval_id)
    assert ran == []

    # A rule in scope beside it does not run either.
    response, ran = _run(sdk_client, templates["scope_builtin"].eval_id, eval_id)
    _assert_unknown(response, eval_id)
    assert ran == []


@pytest.mark.parametrize("name", ["scope_own", "scope_legacy"])
def test_a_key_of_another_workspace_runs_only_its_own_templates(
    sdk_client, user, organization, scopes, templates, name
):
    key = user_key(user, organization, scopes.sibling["workspace"])
    sdk_client.credentials(**key_headers(key))

    response, ran = _run(sdk_client, templates["scope_sibling"].eval_id)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert ran == ["scope_sibling"]

    response, ran = _run(sdk_client, templates[name].eval_id)
    _assert_unknown(response, templates[name].eval_id)
    assert ran == []


def test_a_shared_eval_id_runs_the_visible_template(sdk_client, scopes, templates):
    """Templates saved elsewhere never make a built-in rule ambiguous."""
    shared = templates["scope_builtin"].eval_id
    _template("shared_sibling", shared, **scopes.sibling)
    _template("shared_other_org", shared, **scopes.other_org)
    _template("shared_other_org_system", shared, owner="system", **scopes.other_org)

    response, ran = _run(sdk_client, shared)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert ran == ["scope_builtin"]

    # With several rules, each one is first checked for a Protect model.
    with patch(
        "sdk.views.evaluations._validate_protect_standalone_template"
    ) as validate:
        response, ran = _run(sdk_client, shared, templates["scope_own"].eval_id)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert ran == ["scope_builtin", "scope_own"]
    checked = sorted(call.args[0].name for call in validate.call_args_list)
    assert checked == ["scope_builtin", "scope_own"]


def test_two_visible_templates_with_one_eval_id_stay_ambiguous(
    sdk_client, scopes, templates
):
    shared = templates["scope_builtin"].eval_id
    _template("shared_own", shared, **scopes.own)

    response, ran = _run(sdk_client, shared)
    _assert_unknown(response, shared)
    assert ran == []


def _run_directly(user, workspace, eval_id, **kwargs):
    """Call ``_run_protect`` without the view; return the names that ran."""
    names = EvalTemplate.no_workspace_objects.values_list("name", flat=True)
    fake = multi._FakeRunEval(dict.fromkeys(names, "Passed"))
    with patch("evaluations.engine.run_eval", side_effect=fake):
        evaluations._run_protect(
            {"input": "synthetic input"},
            {},
            False,
            eval_id,
            user,
            "synthetic-sdk-uuid",
            workspace=workspace,
            **kwargs,
        )
    return [call["name"] for call in fake.calls]


@pytest.mark.parametrize("name", ["scope_own", "scope_builtin", "scope_legacy"])
def test_a_direct_call_finds_an_eval_id_in_scope(user, workspace, templates, name):
    assert _run_directly(user, workspace, templates[name].eval_id) == [name]


@pytest.mark.parametrize("name", ["scope_sibling", "scope_other_org"])
def test_a_direct_call_does_not_find_an_eval_id_out_of_scope(
    user, workspace, templates, name
):
    with pytest.raises(EvalTemplate.DoesNotExist):
        _run_directly(user, workspace, templates[name].eval_id)


def test_a_direct_call_runs_the_resolved_template_without_a_lookup(
    user, workspace, templates
):
    ran = _run_directly(
        user, workspace, UNKNOWN_EVAL_ID, eval_template=templates["scope_own"]
    )
    assert ran == ["scope_own"]
