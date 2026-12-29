from __future__ import annotations

import uuid

import pytest
from rest_framework.test import APIClient

from accounts.models.workspace import Workspace
from simulate.models import SimulateEvalConfig
from simulate.services.harness_eval_suggestions import SUGGESTED_EVALS_KEY
from simulate.services.hosted_harness import HostedHarnessError, _select_platform_evals
from simulate.tests.test_harness_environment_evals import (  # noqa: F401
    ENVIRONMENTS,
    _add,
    _assert_catalog_key,
    _detail,
    _template,
    env_client,
    environment,
)

pytestmark = pytest.mark.django_db

NAME = "no_misselling"


@pytest.fixture
def added(env_client, environment, workspace):  # noqa: F811
    _assert_catalog_key(NAME, listed=True)
    _template(NAME, ["conversation"], tags=("Conversation",))
    response = _add(env_client, environment, workspace, NAME)
    assert response.status_code == 201, response.content
    return SimulateEvalConfig.objects.get(
        run_test=environment.run_test, deleted=False, name=NAME
    )


def _requirement(client, job, workspace, config_id, body):
    return client.patch(
        f"{ENVIRONMENTS}/{job.id}/evaluations/{config_id}/requirement/",
        body,
        format="json",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )


def _selected(client, job, workspace):
    response = _detail(client, job, workspace)
    assert response.status_code == 200, response.content
    return {row["name"]: row for row in response.json()["evaluations"]["selected"]}


class TestRequirement:
    def test_an_eval_is_not_required_until_someone_says_so(
        self,
        env_client,  # noqa: F811
        environment,  # noqa: F811
        workspace,
        added,
    ):
        row = _selected(env_client, environment, workspace)[NAME]

        assert row["required"] is False
        assert 0 <= row["pass_threshold"] <= 1

    def test_required_and_its_score_are_saved_and_shown(
        self,
        env_client,  # noqa: F811
        environment,  # noqa: F811
        workspace,
        added,
    ):
        response = _requirement(
            env_client,
            environment,
            workspace,
            added.id,
            {"required": True, "pass_threshold": 0.8},
        )

        assert response.status_code == 200, response.content
        added.refresh_from_db()
        assert added.config["required"] is True
        row = _selected(env_client, environment, workspace)[NAME]
        assert (row["required"], row["pass_threshold"]) == (True, 0.8)

    @pytest.mark.parametrize(
        ("required_rule", "required", "optional"),
        [(True, True, True), (True, False, False), (False, True, False)],
    )
    def test_an_eval_is_optional_only_when_the_rule_is_on_and_another_is_required(
        self,
        settings,
        env_client,  # noqa: F811
        environment,  # noqa: F811
        workspace,
        added,
        required_rule,
        required,
        optional,
    ):
        settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = required_rule
        other = "conversation_coherence"
        _assert_catalog_key(other, listed=True)
        _template(other, ["conversation"], tags=("Conversation",))
        assert _add(env_client, environment, workspace, other).status_code == 201
        _requirement(
            env_client, environment, workspace, added.id, {"required": required}
        )

        rows = _selected(env_client, environment, workspace)

        assert rows[other]["optional"] is optional
        assert rows[NAME]["optional"] is False

    def test_either_may_be_changed_alone(
        self,
        env_client,  # noqa: F811
        environment,  # noqa: F811
        workspace,
        added,
    ):
        _requirement(env_client, environment, workspace, added.id, {"required": True})
        response = _requirement(
            env_client, environment, workspace, added.id, {"pass_threshold": 0.3}
        )

        assert response.status_code == 200, response.content
        row = _selected(env_client, environment, workspace)[NAME]
        assert (row["required"], row["pass_threshold"]) == (True, 0.3)

    @pytest.mark.parametrize(
        "body",
        [{}, {"pass_threshold": 1.5}, {"pass_threshold": -0.1}, {"weight": 2}],
    )
    def test_a_body_that_changes_nothing_valid_is_refused(
        self,
        env_client,  # noqa: F811
        environment,  # noqa: F811
        workspace,
        added,
        body,
    ):
        before = dict(added.config or {})

        response = _requirement(env_client, environment, workspace, added.id, body)

        assert response.status_code == 400, response.content
        added.refresh_from_db()
        assert dict(added.config or {}) == before

    def test_an_eval_that_is_not_this_environments_is_not_found(
        self,
        env_client,  # noqa: F811
        environment,  # noqa: F811
        workspace,
        added,
    ):
        response = _requirement(
            env_client, environment, workspace, uuid.uuid4(), {"required": True}
        )

        assert response.status_code == 404, response.content

    def test_another_workspace_cannot_change_it(
        self,
        env_client,  # noqa: F811
        environment,  # noqa: F811
        user,
        added,
    ):
        other = Workspace.objects.create(
            name="Other Workspace",
            organization=user.organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )

        response = _requirement(
            env_client, environment, other, added.id, {"required": True}
        )

        assert response.status_code == 404, response.content
        added.refresh_from_db()
        assert "required" not in (added.config or {})

    def test_an_outsider_cannot_change_it(
        self,
        environment,  # noqa: F811
        workspace,
        added,
    ):
        response = _requirement(
            APIClient(), environment, workspace, added.id, {"required": True}
        )

        assert response.status_code in (401, 403), response.content
        added.refresh_from_db()
        assert "required" not in (added.config or {})

    def test_an_eval_can_be_added_already_required(
        self,
        env_client,  # noqa: F811
        environment,  # noqa: F811
        workspace,
    ):
        _assert_catalog_key(NAME, listed=True)
        _template(NAME, ["conversation"], tags=("Conversation",))

        response = env_client.post(
            f"{ENVIRONMENTS}/{environment.id}/evaluations/",
            {"name": NAME, "required": True, "pass_threshold": 0.7},
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

        assert response.status_code == 201, response.content
        row = _selected(env_client, environment, workspace)[NAME]
        assert (row["required"], row["pass_threshold"]) == (True, 0.7)


class TestSuggestions:
    @pytest.fixture(autouse=True)
    def template(self):
        _assert_catalog_key(NAME, listed=True)
        return _template(NAME, ["conversation"], tags=("Conversation",))

    def test_a_build_only_suggests_its_evals_while_suggestions_are_on(
        self,
        settings,
        env_client,  # noqa: F811
        environment,  # noqa: F811
        workspace,
    ):
        settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
        bound = SimulateEvalConfig.objects.filter(
            run_test=environment.run_test, deleted=False
        ).count()

        _select_platform_evals(
            environment, environment.run_test, {"chosen_evals": [NAME]}, "voice"
        )

        environment.refresh_from_db()
        assert environment.payload["metadata"][SUGGESTED_EVALS_KEY] == [NAME]
        assert (
            SimulateEvalConfig.objects.filter(
                run_test=environment.run_test, deleted=False
            ).count()
            == bound
        )
        detail = _detail(env_client, environment, workspace).json()["evaluations"]
        suggested = {row["name"]: row for row in detail["suggested"]}
        assert suggested[NAME]["required"] is False
        assert NAME not in {row["name"] for row in detail["selected"]}

    def test_an_added_suggestion_is_no_longer_suggested(
        self,
        settings,
        env_client,  # noqa: F811
        environment,  # noqa: F811
        workspace,
    ):
        settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = True
        _select_platform_evals(
            environment, environment.run_test, {"chosen_evals": [NAME]}, "voice"
        )

        added = _add(env_client, environment, workspace, NAME)

        assert added.status_code == 201, added.content
        detail = _detail(env_client, environment, workspace).json()["evaluations"]
        assert NAME not in {row["name"] for row in detail["suggested"]}
        assert NAME in {row["name"] for row in detail["selected"]}

    def test_a_build_binds_its_evals_while_suggestions_are_off(
        self,
        settings,
        environment,  # noqa: F811
    ):
        settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = False

        _select_platform_evals(
            environment, environment.run_test, {"chosen_evals": [NAME]}, "voice"
        )

        environment.refresh_from_db()
        assert SUGGESTED_EVALS_KEY not in environment.payload["metadata"]
        assert SimulateEvalConfig.objects.filter(
            run_test=environment.run_test, deleted=False, name=NAME
        ).exists()

    @pytest.mark.parametrize("suggesting", [True, False])
    def test_an_eval_never_offered_is_refused(
        self,
        settings,
        environment,  # noqa: F811
        suggesting,
    ):
        settings.HARNESS_EVAL_SUGGESTIONS_ENABLED = suggesting

        with pytest.raises(HostedHarnessError) as refused:
            _select_platform_evals(
                environment,
                environment.run_test,
                {"chosen_evals": ["never_offered_eval"]},
                "voice",
            )

        assert (refused.value.code, refused.value.status_code) == (
            "eval_selection_unknown",
            400,
        )
        environment.refresh_from_db()
        assert SUGGESTED_EVALS_KEY not in environment.payload["metadata"]
