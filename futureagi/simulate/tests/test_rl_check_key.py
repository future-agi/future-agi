"""Checking an RL key without opening a session: what it can train on, and nothing started."""

import uuid

import pytest

from simulate.models import RlSession
from simulate.services import rl_sessions
from simulate.tests.test_rl_front_door import BASE, ENV, _Client, _key

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


class TestCheckKey:
    def test_a_key_sees_what_it_can_train_on_and_no_session_is_opened(
        self, trainer, lock
    ):
        response = trainer.get(f"{BASE}/check_key", {"env_name": ENV})

        assert response.status_code == 200, response.content
        body = response.json()
        playable = rl_sessions.Playable.of(lock)
        assert body["ok"] is True
        assert body["environments"] == [ENV]
        assert body["environment"]["env_name"] == ENV
        assert body["environment"]["train_tasks"] == len(playable.train_tasks())
        assert body["environment"]["lock"] == lock.label
        assert body["environment"]["release"]["environment"]["name"] == ENV
        assert not RlSession.no_workspace_objects.exists()

    def test_without_a_name_it_lists_the_environments_only(self, trainer, lock):
        body = trainer.get(f"{BASE}/check_key").json()

        assert (body["environments"], body["environment"]) == ([ENV], None)

    def test_an_unknown_environment_is_not_found(self, trainer, lock):
        response = trainer.get(f"{BASE}/check_key", {"env_name": "nope"})

        assert (response.status_code, response.json()["error"]) == (
            404,
            "environment_not_found",
        )

    def test_an_organization_not_allowed_is_refused(self, trainer, lock, settings):
        settings.RL_ALLOWED_ORGANIZATIONS = ""

        response = trainer.get(f"{BASE}/check_key")

        assert (response.status_code, response.json()["error"]) == (
            403,
            "rl_not_enabled",
        )

    def test_a_disabled_key_is_refused(self, lock, user, workspace):
        key = _key(workspace.organization, workspace, user)
        key.enabled = False
        key.save(update_fields=["enabled"])
        client = _Client()
        client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")

        assert client.get(f"{BASE}/check_key").status_code in (401, 403)

    def test_a_key_bound_to_another_environment_reaches_nothing(
        self, lock, user, workspace
    ):
        key = _key(workspace.organization, workspace, user, "rl_trainer")
        key.simulation_environment_id = uuid.uuid4()
        key.save(update_fields=["simulation_environment_id"])
        client = _Client()
        client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")

        body = client.get(f"{BASE}/check_key").json()

        assert body["environments"] == []
        assert body["bound_environment_id"] == str(key.simulation_environment_id)
        assert client.get(f"{BASE}/check_key", {"env_name": ENV}).status_code == 404
