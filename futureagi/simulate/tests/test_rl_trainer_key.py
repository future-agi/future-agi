"""An RL trainer's API key calls the RL front door and nothing else.

The front door never serves the held-out test split, but the regular simulation API
does. A trainer handed only this key cannot reach the test split by either path.
"""

import base64
import uuid
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import PermissionDenied

from accounts.authentication import LangfuseBasicAuthentication
from accounts.models.user import OrgApiKey
from simulate.tests.test_coding_agent_key import MINT_URL, _job, _run

RL = "/simulate/api/rl/v1"


@pytest.fixture(autouse=True)
def _hosted(settings):
    settings.HARNESS_PROVIDER = "hosted"


@pytest.fixture
def trainer_key(user, workspace):
    return OrgApiKey.no_workspace_objects.create(
        name="trainer",
        organization=workspace.organization,
        type="rl_trainer",
        minted_by=user,
    )


@pytest.fixture
def user_key(user, workspace):
    return OrgApiKey.no_workspace_objects.create(
        name="person", organization=workspace.organization, type="user", user=user
    )


@pytest.fixture
def run(db, workspace):
    return _run(_job(workspace))


def _call(client, key, method, path):
    return getattr(client, method)(
        path,
        {},
        format="json",
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
    )


def _off_the_front_door(run):
    return [
        # Starts a run of any split, the test split included.
        (
            "post",
            reverse(
                "simulate:harness-environment-run",
                kwargs={"pk": run.job.environment_id},
            ),
        ),
        # A run's results.
        ("get", reverse("simulate:harness-job-detail", kwargs={"pk": run.job.id})),
        ("get", f"/simulate/test-executions/{run.execution.id}/"),
        # Unrelated routes.
        ("get", "/simulate/scenarios/"),
        ("get", "/accounts/user-info/"),
        ("get", "/accounts/key/get_secret_keys/"),
    ]


@pytest.mark.integration
@pytest.mark.django_db
class TestRoutes:
    def test_every_route_off_the_front_door_is_refused(
        self, api_client, trainer_key, user_key, run
    ):
        for method, path in _off_the_front_door(run):
            refused = _call(api_client, trainer_key, method, path)
            assert refused.status_code == status.HTTP_403_FORBIDDEN, path
            assert refused.json()["code"] == "rl_trainer_route_refused", path
            # A person's key still gets past authentication on the same call.
            served = _call(api_client, user_key, method, path)
            assert served.status_code not in (401, 403), (path, served.content)

    def test_a_person_s_key_reads_the_run_it_is_refused(
        self, api_client, trainer_key, user_key, run
    ):
        path = reverse("simulate:harness-job-detail", kwargs={"pk": run.job.id})
        assert _call(api_client, user_key, "get", path).status_code == 200

    def test_langfuse_and_mcp_refuse_it(self, trainer_key):
        from mcp_server import mcp_app

        encoded = base64.b64encode(
            f"{trainer_key.api_key}:{trainer_key.secret_key}".encode()
        ).decode("ascii")
        request = MagicMock(spec=[])
        request.method = "GET"
        request.path = "/api/public/health"
        request.headers = {}
        request.GET = {}
        request.META = {"HTTP_AUTHORIZATION": f"Basic {encoded}"}

        with pytest.raises(PermissionDenied):
            LangfuseBasicAuthentication().authenticate(request)
        assert (
            mcp_app._authenticate_and_set_context(
                trainer_key.api_key, trainer_key.secret_key
            )
            is None
        )


@pytest.mark.integration
@pytest.mark.django_db
class TestOnTheFrontDoor:
    def _list(self, api_client, key):
        return api_client.get(
            f"{RL}/list_environments",
            HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}",
        )

    def test_it_is_served(self, api_client, trainer_key):
        assert self._list(api_client, trainer_key).status_code == 200

    def test_an_expired_key_is_refused(self, api_client, trainer_key):
        OrgApiKey.no_workspace_objects.filter(id=trainer_key.id).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        response = self._list(api_client, trainer_key)
        assert response.status_code == 401
        body = response.json()
        assert body["error"] == "api_key_expired"
        assert body["code"] == "api_key_expired"
        trainer_key.refresh_from_db()
        assert not trainer_key.enabled

    def test_a_disabled_key_is_refused(self, api_client, trainer_key):
        OrgApiKey.no_workspace_objects.filter(id=trainer_key.id).update(enabled=False)
        assert self._list(api_client, trainer_key).status_code == 401


@pytest.mark.integration
@pytest.mark.django_db
class TestMinting:
    def test_it_acts_as_its_minter_and_names_no_user(
        self, auth_client, user, workspace
    ):
        response = auth_client.post(
            MINT_URL, {"key_name": "trainer", "type": "rl_trainer"}, format="json"
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        key = OrgApiKey.no_workspace_objects.get(id=response.json()["result"]["key_id"])
        assert key.type == "rl_trainer"
        # Its user is null, so a build that predates the kind refuses it. Its workspace
        # is the minter's, as a person's key's is.
        assert (key.user_id, key.minted_by_id) == (None, user.id)
        assert key.workspace_id == workspace.id

    def test_it_may_be_bound_only_to_an_environment_its_minter_can_see(
        self, auth_client
    ):
        # Binding is optional (simulate/tests/test_rl_session_records.py tests a bound key);
        # an environment the minter cannot see is not found, never bound.
        response = auth_client.post(
            MINT_URL,
            {
                "key_name": "trainer",
                "type": "rl_trainer",
                "simulation_environment_id": str(uuid.uuid4()),
            },
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_its_minter_lists_and_disables_it(self, auth_client, trainer_key, user):
        listed = auth_client.get("/accounts/key/get_secret_keys/")
        disabled = auth_client.post(
            "/accounts/key/disable_key/", {"key_id": str(trainer_key.id)}, format="json"
        )

        rows = {row["id"]: row for row in listed.json()["result"]["table"]}
        assert rows[str(trainer_key.id)]["created_by"] == user.name
        assert rows[str(trainer_key.id)]["type"] == "rl_trainer"
        assert disabled.status_code == status.HTTP_200_OK, disabled.content
        trainer_key.refresh_from_db()
        assert not trainer_key.enabled

    @pytest.mark.parametrize("owner", ["user", "both", "nobody"])
    def test_the_database_refuses_a_key_that_names_a_user_or_no_minter(
        self, user, workspace, owner
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            OrgApiKey.no_workspace_objects.create(
                organization=workspace.organization,
                type="rl_trainer",
                user=user if owner in ("user", "both") else None,
                minted_by=user if owner == "both" else None,
            )
