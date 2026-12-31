"""What an RL session keeps and who may read it: the episode's record, how it ended, the keys
and the tenancy around it. Through the front door, to the faked sandbox of test_rl_front_door."""

import json
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import OrgApiKey
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from simulate.models import HarnessLockedVersion, RlSession
from simulate.services import rl_sessions
from simulate.services.harness_environment import environment_name
from simulate.tests.test_rl_front_door import (  # noqa: F401 - fixtures
    BASE,
    ENV,
    SENTINEL,
    _call,
    _Client,
    _content,
    _create,
    _key,
    _open,
    _sse,
    _tenant,
    provider,
    versioning_on,
)
from tfc.constants.levels import Level

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("provider")]


def _play(trainer):
    """One episode played to its end: a move, then the terminal tool."""
    sid = _open(trainer)
    assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
    _content(
        _call(
            trainer,
            "post",
            "/call",
            sid,
            {"name": "lookup_order", "input": {"order_id": "O1"}},
        )
    )
    _content(
        _call(trainer, "post", "/call", sid, {"name": "end_conversation", "input": {}})
    )
    return sid


def _record(client, sid):
    response = client.get(f"{BASE}/sessions/{sid}")
    assert response.status_code == 200, response.content
    return response.json()


class TestTheRecord:
    def test_a_finished_episode_keeps_its_task_reward_and_moves(self, trainer, lock):
        sid = _play(trainer)
        _call(trainer, "post", "/delete_session", sid)

        record = _record(trainer, sid)
        first = rl_sessions.Playable.of(lock).train_tasks()[0]
        assert record["task"] == first
        assert record["split"] == "train"
        assert record["release"]["environment"]["name"] == ENV
        assert record["status"] == "complete"
        assert record["scored"] is True
        assert record["reward"] == 1.0
        assert [move["tool"] for move in record["moves"]] == [
            "lookup_order",
            "end_conversation",
        ]
        assert record["moves"][0]["arguments"] == json.dumps({"order_id": "O1"})

    def test_the_environments_sessions_are_listed_newest_first(self, trainer, lock):
        first, second = _play(trainer), _play(trainer)
        listed = trainer.get(f"{BASE}/sessions", {"env_name": ENV}).json()["sessions"]
        assert [row["session_id"] for row in listed][:2] == [second, first]
        assert "moves" not in listed[0]

    def test_a_session_closed_before_finishing_is_cancelled_not_zero(
        self, trainer, lock
    ):
        sid = _open(trainer)
        assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
        _call(trainer, "post", "/delete_session", sid)
        record = _record(trainer, sid)
        assert (record["status"], record["reward"], record["scored"]) == (
            "cancelled",
            None,
            False,
        )
        # Not scored, yet it still names the reward its lock pinned.
        assert record["reward_version"] == "futureagi.reward.v2"

    def test_a_grading_failure_is_a_grading_error_never_a_zero(self, lock):
        session = RlSession.no_workspace_objects.create(
            organization=lock.environment.organization,
            locked_version=lock,
            sandbox_token="t",
            last_seen_at=timezone.now(),
            expires_at=timezone.now(),
            task="x",
        )
        answer = {
            "ok": True,
            "output": {
                "blocks": [],
                "reward": None,
                "finished": True,
                "metadata": {
                    "futureagi_grading": {
                        "graded": False,
                        "status": "errored",
                        "code": "judge_undecided",
                    }
                },
            },
        }
        rl_sessions.record_call(
            session.id,
            b'{"name": "end_conversation"}',
            _sse(("end", json.dumps(answer))),
        )
        session.refresh_from_db()
        assert (session.outcome, session.reward) == ("grading_error", None)

    def test_an_episode_stopped_by_its_step_limit_says_so(self, lock):
        session = RlSession.no_workspace_objects.create(
            organization=lock.environment.organization,
            locked_version=lock,
            sandbox_token="t",
            last_seen_at=timezone.now(),
            expires_at=timezone.now(),
            task="x",
        )
        answer = {
            "ok": True,
            "output": {
                "blocks": [],
                "reward": 0.0,
                "finished": True,
                "metadata": {
                    "futureagi_grading": {
                        "graded": True,
                        "status": "failed",
                        "ended": "step_limit",
                        "reward_definition": "futureagi.reward.v1",
                    }
                },
            },
        }
        rl_sessions.record_call(
            session.id, b'{"name": "say"}', _sse(("end", json.dumps(answer)))
        )
        session.refresh_from_db()
        view = rl_sessions.session_view(session)
        assert (view["status"], view["reward"], view["reward_version"]) == (
            "step_limit",
            0.0,
            "futureagi.reward.v1",
        )

    def test_the_record_never_holds_a_hidden_check(self, trainer, lock):
        sid = _play(trainer)
        assert SENTINEL not in json.dumps(_record(trainer, sid))
        assert SENTINEL not in json.dumps(trainer.get(f"{BASE}/sessions").json())


class TestSessionsEnd:
    def test_unlocking_cancels_a_running_session_at_its_next_call(self, trainer, lock):
        sid = _open(trainer)
        assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
        HarnessLockedVersion.no_workspace_objects.filter(id=lock.id).update(
            unlocked_at=timezone.now()
        )

        response = _call(trainer, "post", "/ping", sid)
        assert (response.status_code, response.json()["error"]) == (
            410,
            "session_cancelled",
        )
        assert _record(trainer, sid)["cancel_reason"] == "unlocked"

    def test_deleting_the_environment_cancels_its_sessions(self, trainer, lock):
        from simulate.models import HostedHarnessJob

        live = _open(trainer)
        assert _create(trainer, live, {"split": "train", "index": 0}).status_code == 200
        idle = _open(trainer)
        assert _create(trainer, idle, {"split": "train", "index": 0}).status_code == 200
        HostedHarnessJob.no_workspace_objects.filter(id=lock.environment_id).update(
            deleted=True
        )

        # The next call ends it, naming why; the sweep ends the one nobody calls.
        response = _call(trainer, "post", "/ping", live)
        assert (response.status_code, response.json()["error"]) == (
            410,
            "session_cancelled",
        )
        assert rl_sessions.sweep_sessions()["cancelled_environment_deleted"] == 1
        for sid in (live, idle):
            session = RlSession.no_workspace_objects.get(id=sid)
            assert (session.state, session.cancel_reason, session.outcome) == (
                "closed",
                "environment_deleted",
                "cancelled",
            )

    def test_the_sweep_cancels_sessions_of_a_revoked_key_and_an_unlocked_environment(
        self, trainer, lock
    ):
        sid = _open(trainer)
        assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.api_key_id is not None
        OrgApiKey.no_workspace_objects.filter(id=session.api_key_id).update(
            enabled=False
        )

        result = rl_sessions.sweep_sessions()

        session.refresh_from_db()
        assert result["cancelled_key_revoked"] == 1
        assert (session.state, session.cancel_reason, session.outcome) == (
            "closed",
            "key_revoked",
            "cancelled",
        )

    def test_the_sweep_cancels_sessions_whose_key_was_hard_deleted(self, trainer, lock):
        sid = _open(trainer)
        assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
        session = RlSession.no_workspace_objects.get(id=sid)
        OrgApiKey.all_objects.filter(id=session.api_key_id).delete()

        result = rl_sessions.sweep_sessions()

        session.refresh_from_db()
        assert session.api_key_id is None
        assert result["cancelled_key_revoked"] == 1
        assert (session.state, session.cancel_reason, session.outcome) == (
            "closed",
            "key_revoked",
            "cancelled",
        )

    def test_a_failed_boot_with_no_sandbox_frees_its_place_at_once(
        self, trainer, lock, settings
    ):
        settings.RL_MAX_LIVE_SANDBOXES = 1
        first = _open(trainer)
        booting = RlSession.no_workspace_objects.filter(id=first)
        # Ended while its boot may still make a sandbox: the place is held.
        booting.update(
            state=RlSession.State.CLOSED,
            provider_ref="",
            boot_started_at=timezone.now(),
            ended_at=timezone.now(),
        )
        second = _open(trainer)
        held = _call(trainer, "post", "/create", second, {"split": "train", "index": 0})
        assert (held.status_code, held.json()["error"]) == (429, "rl_session_limit")
        # The boot failed and kept no sandbox: the place is free straight away.
        booting.update(state=RlSession.State.FAILED)
        assert (
            _create(trainer, second, {"split": "train", "index": 0}).status_code == 200
        )

    def test_a_delete_that_keeps_failing_never_holds_back_a_newer_one(
        self, trainer, lock, monkeypatch, request
    ):
        sandboxes = request.getfixturevalue("provider")
        sid = _open(trainer)
        assert _create(trainer, sid, {"split": "train", "index": 0}).status_code == 200
        _call(trainer, "post", "/delete_session", sid)
        newer = RlSession.no_workspace_objects.get(id=sid)
        earlier = newer.ended_at - timedelta(hours=1)
        for index in range(100):
            stuck = RlSession.no_workspace_objects.get(id=sid)
            stuck.pk = uuid.uuid4()
            stuck.provider_ref = f"stuck-{index}"
            stuck.ended_at = earlier
            stuck.save(force_insert=True)
        found = sandboxes.get

        def get(sandbox_id, *, request_timeout=None):
            if sandbox_id.startswith("stuck-"):
                raise RuntimeError("provider is down for this one")
            return found(sandbox_id, request_timeout=request_timeout)

        monkeypatch.setattr(sandboxes, "get", get)

        first = rl_sessions.sweep_sessions()
        newer.refresh_from_db()
        # The batch is full of older ones that all fail; the newer one waits one pass.
        assert (first["sandboxes_deleted"], first["delete_failures"]) == (0, 100)
        assert newer.sandbox_deleted_at is None

        second = rl_sessions.sweep_sessions()
        newer.refresh_from_db()
        assert second["sandboxes_deleted"] == 1
        assert newer.sandbox_deleted_at is not None
        assert sandboxes.deleted == [newer.provider_ref]

    def test_a_lapsed_session_keeps_its_sandbox_place_until_the_sweep_ends_it(
        self, trainer, lock, settings
    ):
        settings.RL_MAX_LIVE_SANDBOXES = 1
        first = _open(trainer)
        assert (
            _create(trainer, first, {"split": "train", "index": 0}).status_code == 200
        )
        RlSession.no_workspace_objects.filter(id=first).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        second = _open(trainer)

        refused = _call(
            trainer, "post", "/create", second, {"split": "train", "index": 0}
        )
        assert (refused.status_code, refused.json()["error"]) == (
            429,
            "rl_session_limit",
        )

        rl_sessions.sweep_sessions()
        assert (
            _create(trainer, second, {"split": "train", "index": 0}).status_code == 200
        )

    def test_a_full_organization_is_refused_retryable_with_retry_after(
        self, trainer, lock, settings
    ):
        settings.RL_MAX_LIVE_SANDBOXES = 0
        sid = _open(trainer)
        response = _call(
            trainer, "post", "/create", sid, {"split": "train", "index": 0}
        )
        assert response.status_code == 429
        assert response.json()["retryable"] is True
        assert response["Retry-After"] == str(rl_sessions.CAPACITY_RETRY_SECONDS)


class TestAccess:
    def test_any_organization_can_list_and_open_a_session_with_no_setting(
        self, trainer, lock
    ):
        assert trainer.get(f"{BASE}/list_environments").json() == [ENV]
        assert _open(trainer)

    def test_a_key_bound_to_another_environment_sees_nothing_here(
        self, lock, user, workspace
    ):
        key = _key(workspace.organization, workspace, user, "rl_trainer")
        key.simulation_environment_id = uuid.uuid4()
        key.save(update_fields=["simulation_environment_id"])
        client = _Client()
        client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")

        assert client.get(f"{BASE}/list_environments").json() == []
        refused = client.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV)
        assert (refused.status_code, refused.json()["error"]) == (
            404,
            "environment_not_found",
        )

    def test_a_key_bound_to_this_environment_plays_it(self, lock, user, workspace):
        key = _key(workspace.organization, workspace, user, "rl_trainer")
        key.simulation_environment_id = lock.environment_id
        key.save(update_fields=["simulation_environment_id"])
        client = _Client()
        client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")
        assert client.get(f"{BASE}/list_environments").json() == [ENV]
        assert _record(client, _play(client))["status"] == "complete"

    def test_a_bound_key_cannot_read_a_session_of_another_environment(
        self, trainer, lock, user, workspace
    ):
        sid = _play(trainer)
        key = _key(workspace.organization, workspace, user, "rl_trainer")
        key.simulation_environment_id = uuid.uuid4()
        key.save(update_fields=["simulation_environment_id"])
        client = _Client()
        client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")
        assert client.get(f"{BASE}/sessions/{sid}").status_code == 404
        assert client.get(f"{BASE}/sessions").json() == {"sessions": []}
        # Every route that names the session by its id refuses it the same way.
        assert (
            client.post(f"{BASE}/delete_session", HTTP_X_SESSION_ID=sid).status_code
            == 404
        )
        played = _call(client, "post", "/create", sid, {"split": "train", "index": 0})
        assert (played.status_code, played.json()["error"]) == (
            404,
            "session_not_found",
        )


class TestTenancy:
    def test_another_organization_can_read_nothing_of_ours(self, trainer, lock):
        sid = _play(trainer)
        other = _tenant()
        assert other.get(f"{BASE}/list_environments").json() == []
        refused = other.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV)
        assert refused.status_code == 404
        read = other.get(f"{BASE}/sessions/{sid}")
        assert (read.status_code, read.json()["error"]) == (404, "session_not_found")
        assert other.get(f"{BASE}/sessions").json() == {"sessions": []}
        assert (
            other.post(f"{BASE}/delete_session", HTTP_X_SESSION_ID=sid).status_code
            == 404
        )
        # Nothing of ours in what it was told.
        assert sid not in json.dumps(other.get(f"{BASE}/sessions").json())

    def test_a_guessed_session_id_reads_as_unknown(self, trainer, lock):
        response = trainer.get(f"{BASE}/sessions/{uuid.uuid4()}")
        assert (response.status_code, response.json()["error"]) == (
            404,
            "session_not_found",
        )
        assert trainer.get(f"{BASE}/sessions/not-a-uuid").status_code == 404

    def test_another_workspaces_key_cannot_read_this_workspaces_sessions(
        self, trainer, lock, user, workspace
    ):
        sid = _play(trainer)
        other = Workspace.objects.create(
            name="Second Workspace",
            organization=workspace.organization,
            is_active=True,
            created_by=user,
        )
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=user,
            workspace=other,
            defaults={
                "role": "Workspace Owner",
                "level": Level.OWNER,
                "is_active": True,
                "organization_membership": OrganizationMembership.no_workspace_objects.get(
                    user=user, organization=workspace.organization
                ),
            },
        )
        key = _key(workspace.organization, other, user)
        neighbour = _Client()
        neighbour.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")
        assert neighbour.get(f"{BASE}/sessions/{sid}").status_code == 404
        assert neighbour.get(f"{BASE}/sessions").json() == {"sessions": []}


class TestRlAccessScreen:
    def test_the_screen_is_for_a_person_or_their_own_key_and_never_a_trainer_key(
        self, lock, user, workspace
    ):
        from simulate.models import HarnessSuiteRelease

        path = f"/simulate/api/rl-access/{lock.environment_id}/"

        def with_key(kind):
            key = _key(workspace.organization, workspace, user, kind)
            return _Client().get(
                path, HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key
            )

        # The owner's own key reads it; the same environment, so the lookup would succeed.
        assert with_key("user").status_code == 200
        refused = with_key("rl_trainer")
        assert refused.status_code == 403
        assert refused.json()["code"] == "rl_trainer_route_refused"
        # No credentials at all, or a trainer's one-header form this route does not read.
        assert _Client().get(path).status_code == 401
        trainer = _key(workspace.organization, workspace, user, "rl_trainer")
        one_header = _Client()
        one_header.credentials(HTTP_X_API_KEY=f"{trainer.api_key}:{trainer.secret_key}")
        assert one_header.get(path).status_code == 401
        ready = HarnessSuiteRelease.objects.first()
        ready_id = ready.id if ready is not None else uuid.uuid4()
        assert (
            _Client().get(f"/simulate/api/rl-access/ready/{ready_id}/").status_code
            == 401
        )

    def test_a_signed_in_user_reads_the_lock_counts_and_sessions(
        self, trainer, lock, user
    ):
        sid = _play(trainer)
        client = _Client()
        client.force_authenticate(user=user)
        body = client.get(
            f"/simulate/api/rl-access/{lock.environment_id}/",
            HTTP_X_WORKSPACE_ID=str(lock.environment.workspace_id),
        ).json()
        body = body.get("result", body)  # the platform's response envelope
        roster = list(rl_sessions.Playable.of(lock).roster.values())
        assert body["locked"] is True
        assert body["lock"]["train_tasks"] == roster.count("train")
        assert body["lock"]["test_tasks"] == roster.count("test")
        assert body["lock"]["served_to_trainers"] is True
        # The name "train my model" asks for, which is the environment's own name.
        assert body["lock"]["model_env_name"] == environment_name(lock.environment)
        assert body["sessions"][0]["session_id"] == sid
        assert SENTINEL not in json.dumps(body)

    def test_a_session_that_never_started_an_episode_is_not_an_attempt_on_the_screen(
        self, trainer, lock, user
    ):
        played = _play(trainer)
        idle = _open(trainer)
        _call(trainer, "post", "/delete_session", idle)
        client = _Client()
        client.force_authenticate(user=user)
        body = client.get(
            f"/simulate/api/rl-access/{lock.environment_id}/",
            HTTP_X_WORKSPACE_ID=str(lock.environment.workspace_id),
        ).json()
        shown = [row["session_id"] for row in body.get("result", body)["sessions"]]
        assert played in shown and idle not in shown

    def test_any_organization_is_offered_the_way_in_with_no_setting(self, lock, user):
        client = _Client()
        client.force_authenticate(user=user)
        body = client.get(
            f"/simulate/api/rl-access/{lock.environment_id}/",
            HTTP_X_WORKSPACE_ID=str(lock.environment.workspace_id),
        ).json()
        body = body.get("result", body)
        assert "rl_enabled" not in body
        assert body["lock"]["served_to_trainers"] is True
        assert None not in (
            body["lock"]["env_name"],
            body["lock"]["model_env_name"],
            body["lock"]["base_url"],
        )

    def test_the_lock_names_itself_and_the_trainer_key_is_shown_masked(
        self, lock, user, workspace
    ):
        environment = lock.environment
        client = _Client()
        client.force_authenticate(user=user)

        def read():
            body = client.get(
                f"/simulate/api/rl-access/{environment.id}/",
                HTTP_X_WORKSPACE_ID=str(environment.workspace_id),
            ).json()
            return body.get("result", body)

        def trainer_key(name, **fields):
            key = _key(workspace.organization, workspace, user, "rl_trainer")
            OrgApiKey.no_workspace_objects.filter(id=key.id).update(name=name, **fields)
            key.refresh_from_db()
            return key

        body = read()
        assert body["lock"]["id"] == str(lock.id)
        assert body["lock"]["locked_at"] == lock.locked_at.isoformat()
        # A person's own key is not a trainer key.
        _key(workspace.organization, workspace, user, "user")
        assert body["trainer_key"] is None and read()["trainer_key"] is None

        # Keys that cannot train here: switched off, expired, deleted, bound to another
        # environment, of another workspace, or of no workspace at all.
        other_ws = Workspace.objects.create(
            organization=workspace.organization,
            name="Other WS",
            is_default=False,
            is_active=True,
            created_by=user,
        )
        trainer_key("off", enabled=False)
        trainer_key("expired", expires_at=timezone.now() - timedelta(minutes=1))
        trainer_key("deleted", deleted=True)
        trainer_key("elsewhere", simulation_environment_id=uuid.uuid4())
        trainer_key("other-workspace", workspace=other_ws)
        trainer_key("no-workspace", workspace=None)
        assert read()["trainer_key"] is None

        # A key for every environment of the workspace, then one bound to this environment,
        # which is shown first even though the workspace key is newer.
        bound = trainer_key("bound", simulation_environment_id=environment.id)
        assert read()["trainer_key"]["scope"] == "environment"
        whole_workspace = trainer_key(
            "whole-workspace", expires_at=timezone.now() + timedelta(days=1)
        )
        shown = read()["trainer_key"]
        assert shown == {
            "id": str(bound.id),
            "name": "bound",
            "api_key": f"{bound.api_key[:4]}**********{bound.api_key[-4:]}",
            "scope": "environment",
            "created_at": bound.created_at.isoformat(),
            "expires_at": None,
        }
        OrgApiKey.no_workspace_objects.filter(id=bound.id).update(enabled=False)
        shown = read()["trainer_key"]
        assert (shown["id"], shown["scope"]) == (str(whole_workspace.id), "workspace")
        assert shown["expires_at"] == whole_workspace.expires_at.isoformat()
        # Never the key itself or its secret, for any key of the organization.
        text = json.dumps(read())
        for key in OrgApiKey.no_workspace_objects.filter(
            organization=workspace.organization
        ):
            assert key.api_key not in text and key.secret_key not in text

        # Unlocked, the card still says whether a trainer key is ready.
        HarnessLockedVersion.no_workspace_objects.filter(id=lock.id).update(
            unlocked_at=timezone.now()
        )
        unlocked = read()
        assert unlocked["lock"] is None
        assert unlocked["trainer_key"]["id"] == str(whole_workspace.id)

    def test_a_key_of_no_workspace_never_reaches_an_environment_of_no_workspace(
        self, lock, user, workspace
    ):
        from simulate.models import HostedHarnessJob

        environment = lock.environment
        HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
            workspace=None
        )
        environment.refresh_from_db()
        assert environment.workspace_id is None
        key = _key(workspace.organization, workspace, user, "rl_trainer")
        OrgApiKey.no_workspace_objects.filter(id=key.id).update(workspace=None)
        assert rl_sessions.trainer_key_of(environment) is None
        # A key bound to the environment itself still reaches it.
        OrgApiKey.no_workspace_objects.filter(id=key.id).update(
            simulation_environment_id=environment.id
        )
        shown = rl_sessions.trainer_key_of(environment)
        assert (shown["id"], shown["scope"]) == (str(key.id), "environment")

    def test_another_organizations_user_gets_not_found(self, lock):
        from accounts.models import User

        other = _tenant()  # noqa: F841 - creates the other organization and its user
        stranger = User.objects.exclude(
            organization=lock.environment.organization
        ).latest("created_at")
        client = _Client()
        client.force_authenticate(user=stranger)
        assert (
            client.get(f"/simulate/api/rl-access/{lock.environment_id}/").status_code
            == 404
        )

    def test_rl_access_reports_rl_availability_and_matches_serializer(
        self, lock, user, monkeypatch
    ):
        from simulate.serializers.rl_access import RlAccessResponseSerializer
        from simulate.serializers.rl_ui import (
            RlUiCompareHeadlineSerializer,
            RlUiCompareTrainingSerializer,
            RlUiWorkspaceRunRowSerializer,
        )
        from simulate.services.hosted_harness import HostedHarnessError

        client = _Client()
        client.force_authenticate(user=user)
        url = f"/simulate/api/rl-access/{lock.environment_id}/"
        ws_header = str(lock.environment.workspace_id)

        def read():
            body = client.get(url, HTTP_X_WORKSPACE_ID=ws_header).json()
            return body.get("result", body)

        # Supported chat environment.
        body = read()
        assert body["rl_available"] is True
        assert body["reason"] is None
        assert body["unavailable_reason"] is None
        serializer = RlAccessResponseSerializer(data=body)
        assert serializer.is_valid(), serializer.errors
        assert set(serializer.validated_data["lock"]) >= {
            "id",
            "locked_at",
            "stale",
            "changed_at",
        }
        assert "trainer_key" in serializer.validated_data

        # Voice environment refused with plain reason.
        monkeypatch.setattr(
            "simulate.services.hosted_harness._resolve_scenario_modality",
            lambda _env, _ctx: "voice",
        )
        voice = read()
        assert voice["rl_available"] is False
        assert voice["reason"] == rl_sessions._VOICE_RL_REFUSAL
        assert voice["unavailable_reason"] == "voice"
        monkeypatch.undo()

        # Computer-use / live-site environment refused with cua_rl_refusal reason.
        cua_msg = "This environment targets live websites; it can run evals but cannot be served for RL."
        monkeypatch.setattr(
            rl_sessions.rl_built,
            "cua_rl_refusal",
            lambda _env: HostedHarnessError(
                "environment_live_site", cua_msg, status_code=409
            ),
        )
        cua = read()
        assert cua["rl_available"] is False
        assert cua["reason"] == cua_msg
        assert cua["unavailable_reason"] == "live_site"
        monkeypatch.undo()
        monkeypatch.setattr(
            rl_sessions.rl_built,
            "cua_rl_refusal",
            lambda _env: HostedHarnessError(
                "environment_cua_uncertified", "not certified", status_code=409
            ),
        )
        assert read()["unavailable_reason"] == "cua_uncertified"
        monkeypatch.undo()

        # Built (TREE_V1) lock refusal surfaced, matching _built_locks/_built_playable.
        from django.core.cache import cache

        cache.clear()
        not_built = rl_sessions.rl_built.not_built()
        calls = 0

        def count_not_built(_lock):
            nonlocal calls
            calls += 1
            return not_built

        monkeypatch.setattr(rl_sessions.rl_built, "refusal", count_not_built)
        # Published-release lock (RELEASE hashes) is not gated by rl_built.refusal.
        assert read()["rl_available"] is True
        assert calls == 0
        lock.environment_version.hash_kind = rl_sessions.HashKind.TREE_V1
        lock.environment_version.save(update_fields=["hash_kind"])
        lock.suite_version.hash_kind = rl_sessions.HashKind.TREE_V1
        lock.suite_version.save(update_fields=["hash_kind"])
        unbuilt = read()
        assert unbuilt["rl_available"] is False
        assert unbuilt["reason"] == not_built.message
        assert unbuilt["unavailable_reason"] == "not_built"
        # Second read hits cache instead of calling rl_built.refusal again.
        assert read()["unavailable_reason"] == "not_built"
        assert calls == 1
        cache.clear()
        compose = HostedHarnessError(
            "environment_compose_unsupported", "a compose app", status_code=422
        )
        monkeypatch.setattr(rl_sessions.rl_built, "refusal", lambda _lock: compose)
        assert read()["unavailable_reason"] == "compose_unsupported"
        assert RlAccessResponseSerializer(data=read()).is_valid()
        # A refusal the tab has no code for is "other", never its raw code.
        cache.clear()
        unknown = HostedHarnessError("pair_validating", "validating", status_code=409)
        monkeypatch.setattr(rl_sessions.rl_built, "refusal", lambda _lock: unknown)
        assert read()["unavailable_reason"] == "other"
        assert RlAccessResponseSerializer(data=read()).is_valid()
        # Every code the tab can return is one the contract lists, and every refusal a
        # lock can be given has a code of its own.
        import inspect
        import re

        listed = set(RlAccessResponseSerializer().fields["unavailable_reason"].choices)
        assert {
            *rl_sessions._UNAVAILABLE_REASONS.values(),
            "voice",
            "not_locked",
            "no_train_tasks",
            "other",
        } == listed
        raised = set(
            re.findall(
                r'"(environment_[a-z_]+)"', inspect.getsource(rl_sessions.rl_built)
            )
        ) - {"environment_unavailable"}
        assert raised and raised <= set(rl_sessions._UNAVAILABLE_REASONS)
        # Retryable refusal and unexpected storage error are skipped on rl-access GET.
        cache.clear()
        transient = HostedHarnessError(
            "environment_unavailable", "retry later", status_code=503, retryable=True
        )
        monkeypatch.setattr(rl_sessions.rl_built, "refusal", lambda _lock: transient)
        assert read()["rl_available"] is True
        cache.clear()

        def boom(_lock):
            raise RuntimeError("s3 boom")

        monkeypatch.setattr(rl_sessions.rl_built, "refusal", boom)
        assert read()["rl_available"] is True
        monkeypatch.undo()

        # No active lock on a supported chat environment -> rl_available=False.
        HarnessLockedVersion.no_workspace_objects.filter(id=lock.id).update(
            unlocked_at=timezone.now()
        )
        no_lock = read()
        assert no_lock["locked"] is False
        assert no_lock["lock"] is None
        assert no_lock["rl_available"] is False
        assert no_lock["reason"] == rl_sessions._UNLOCKED_RL_REFUSAL
        assert no_lock["unavailable_reason"] == "not_locked"
        assert RlAccessResponseSerializer(data=no_lock).is_valid()

        # Nullable serializer contracts accept null values.
        unlocked = RlAccessResponseSerializer(
            data={**body, "locked": False, "lock": None, "trainer_key": None}
        )
        assert unlocked.is_valid(), unlocked.errors
        ws_row = RlUiWorkspaceRunRowSerializer(
            data={
                "environment_id": str(lock.environment_id),
                "environment_name": "env",
                "active_lock": None,
                "run": None,
                "environment_run_count": 0,
            }
        )
        assert ws_row.is_valid(), ws_row.errors
        cmp_train = RlUiCompareTrainingSerializer(
            data={
                "delta": None,
                "verdict": "not enough to tell",
                "verdict_reason": "too_few_scored",
            }
        )
        assert cmp_train.is_valid(), cmp_train.errors
        cmp_head = RlUiCompareHeadlineSerializer(
            data={
                "basis": "training",
                "baseline": "first",
                "delta": None,
                "verdict": None,
                "verdict_reason": "reward_versions_differ",
                "training": {
                    "delta": None,
                    "verdict": None,
                    "verdict_reason": "reward_versions_differ",
                },
            }
        )
        assert cmp_head.is_valid(), cmp_head.errors

    def test_rl_access_denies_other_workspace(self, lock, user, workspace):
        other_ws = Workspace.objects.create(
            organization=workspace.organization,
            name="Other WS 2",
            is_default=False,
            is_active=True,
            created_by=user,
        )
        client = _Client()
        client.force_authenticate(user=user)
        assert (
            client.get(
                f"/simulate/api/rl-access/{lock.environment_id}/",
                HTTP_X_WORKSPACE_ID=str(other_ws.id),
            ).status_code
            == 404
        )


class TestMintingABoundKey:
    def test_an_rl_trainer_key_may_name_one_environment_and_other_types_may_not(self):
        from accounts.serializers.org_api_key import (
            CreateSecretKeySerializer as serializer_class,
        )

        environment_id = str(uuid.uuid4())
        assert serializer_class(
            data={
                "key_name": "t",
                "type": "rl_trainer",
                "simulation_environment_id": environment_id,
            }
        ).is_valid()
        assert serializer_class(data={"key_name": "t", "type": "rl_trainer"}).is_valid()
        assert not serializer_class(
            data={
                "key_name": "t",
                "type": "user",
                "simulation_environment_id": environment_id,
            }
        ).is_valid()
        assert not serializer_class(
            data={"key_name": "t", "type": "coding_agent"}
        ).is_valid()


def test_a_copy_with_no_agent_bound_still_shows_its_releases(lock):
    """A copy made for "train my whole agent" binds no agent of ours; its page must still load."""
    from simulate.services.harness_environment import _composition_section

    environment = lock.environment
    payload = dict(environment.payload or {})
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "release_composition": {
            "environment": [
                {
                    "digest": "sha256:" + "e" * 64,
                    "name": ENV,
                    "object_key": "releases/env",
                }
            ],
            "suite": {
                "digest": "sha256:" + "a" * 64,
                "name": "retail_base",
                "object_key": "releases/suite",
            },
            "binding": None,
        },
    }
    environment.payload = payload
    environment.save(update_fields=["payload", "updated_at"])

    section = _composition_section(environment)
    assert section is not None

    assert section["binding"] is None
    assert section["agent"]["agent_version_id"] is None
    assert section["environment"][0]["name"] == ENV


class TestWeightedRewardRecords:
    """record_call and session_view handling of weighted_reward."""

    @staticmethod
    def _session(lock, *, test_evaluation=None, weighted_reward=""):
        session = rl_sessions.open_session_for(
            rl_sessions.Playable.of(lock),
            organization=lock.environment.organization,
            api_key=None,
            test_evaluation=test_evaluation,
            weighted_reward=weighted_reward,
        )
        session.task = "t1"
        session.save(update_fields=["task"])
        return session

    @staticmethod
    def _finished_answer(block):
        return {
            "ok": True,
            "output": {
                "blocks": [],
                "reward": 0.0,
                "finished": True,
                "metadata": {
                    "futureagi_grading": {
                        "graded": True,
                        "status": "failed",
                        "reward_definition": "futureagi.reward.v2",
                        "weighted_reward": block,
                    }
                },
            },
        }

    def test_record_call_strips_weighted_reward_for_test_evaluation_session(
        self, trainer, lock, settings, monkeypatch
    ):
        from simulate.services import rl_test_trials
        from simulate.tests.test_rl_evaluation_policy_only import _evaluation, _start

        settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
        monkeypatch.setattr(rl_test_trials, "_kick", lambda eid: None)
        evaluation = _evaluation(_start(trainer, {"checkpoint_id": "ckpt-u70"}))
        session = self._session(lock, test_evaluation=evaluation)
        answer = self._finished_answer(
            {
                "definition": rl_sessions.WEIGHTED_REWARD_V1,
                "value": 0.4,
                "reason": "partial",
            }
        )
        rl_sessions.record_call(
            session.id,
            b'{"name": "end_conversation"}',
            _sse(("end", json.dumps(answer))),
        )
        session.refresh_from_db()
        assert session.reward == 0.0
        assert "weighted_reward" not in (session.grading or {})

    def test_record_call_and_session_view_keep_weighted_reward_for_train_session(
        self, lock
    ):
        session = self._session(lock, weighted_reward=rl_sessions.WEIGHTED_REWARD_V1)
        block = {
            "definition": rl_sessions.WEIGHTED_REWARD_V1,
            "value": 0.4,
            "reason": "partial",
        }
        rl_sessions.record_call(
            session.id,
            b'{"name": "end_conversation"}',
            _sse(("end", json.dumps(self._finished_answer(block)))),
        )
        session.refresh_from_db()
        assert session.reward == 0.0
        assert session.grading["weighted_reward"]["value"] == 0.4
        view = rl_sessions.session_view(session)
        assert view["reward"] == 0.0
        assert view["weighted_reward_definition"] == rl_sessions.WEIGHTED_REWARD_V1
        assert view["grading"]["weighted_reward"] == block

    def test_session_view_returns_none_when_session_did_not_ask(self, lock):
        session = self._session(lock)
        view = rl_sessions.session_view(session)
        assert view["weighted_reward_definition"] is None

    @pytest.mark.parametrize(
        "block",
        [
            {
                "definition": rl_sessions.WEIGHTED_REWARD_V1,
                "value": 0.444444,
                "reason": "partial",
                "partial_cap": 0.5,
                "score": {
                    "value": 0.8,
                    "pass_threshold": 0.9,
                    "verifier_id": "cer.v1",
                },
            },
            {
                "definition": rl_sessions.WEIGHTED_REWARD_V1,
                "value": None,
                "reason": "baseline_unreadable",
            },
        ],
    )
    def test_record_call_and_session_view_preserve_scored_and_null_blocks(
        self, lock, block
    ):
        session = self._session(lock, weighted_reward=rl_sessions.WEIGHTED_REWARD_V1)
        rl_sessions.record_call(
            session.id,
            b'{"name": "end_conversation"}',
            _sse(("end", json.dumps(self._finished_answer(block)))),
        )
        session.refresh_from_db()
        assert session.reward == 0.0
        assert session.grading["weighted_reward"] == block
        view = rl_sessions.session_view(session)
        assert view["weighted_reward_definition"] == rl_sessions.WEIGHTED_REWARD_V1
        assert view["grading"]["weighted_reward"] == block

    def test_record_call_logs_warning_when_opted_in_weighted_reward_unavailable(
        self, lock
    ):
        from structlog.testing import capture_logs

        session = self._session(lock, weighted_reward=rl_sessions.WEIGHTED_REWARD_V1)
        answer = self._finished_answer(
            {
                "definition": rl_sessions.WEIGHTED_REWARD_V1,
                "value": None,
                "reason": "computation_failed",
            }
        )
        with capture_logs() as logs:
            rl_sessions.record_call(
                session.id,
                b'{"name": "end_conversation"}',
                _sse(("end", json.dumps(answer))),
            )
        matching = [
            entry
            for entry in logs
            if entry.get("event") == "rl_weighted_reward_unavailable"
            and entry.get("log_level") == "warning"
        ]
        assert matching == [
            {
                "event": "rl_weighted_reward_unavailable",
                "log_level": "warning",
                "session_id": str(session.id),
                "reason": "computation_failed",
            }
        ]

    def test_record_call_does_not_warn_when_weighted_reward_reason_is_ungraded(
        self, lock
    ):
        from structlog.testing import capture_logs

        session = self._session(lock, weighted_reward=rl_sessions.WEIGHTED_REWARD_V1)
        answer = self._finished_answer(
            {
                "definition": rl_sessions.WEIGHTED_REWARD_V1,
                "value": None,
                "reason": "ungraded",
            }
        )
        with capture_logs() as logs:
            rl_sessions.record_call(
                session.id,
                b'{"name": "end_conversation"}',
                _sse(("end", json.dumps(answer))),
            )
        assert not [
            entry
            for entry in logs
            if entry.get("event") == "rl_weighted_reward_unavailable"
        ]

    def test_record_call_strips_subgoal_role_weight_reason_for_ready_locks(
        self, lock, monkeypatch
    ):
        monkeypatch.setattr(rl_sessions, "_allows_failure_sentences", lambda s: False)
        session = self._session(lock, weighted_reward=rl_sessions.WEIGHTED_REWARD_V1)
        answer = self._finished_answer(
            {
                "definition": rl_sessions.WEIGHTED_REWARD_V1,
                "value": 0.25,
                "reason": "partial",
                "sub_goals": {
                    "g1": {
                        "role": "progress",
                        "weight": 2.0,
                        "met": True,
                        "reason": "secret",
                    },
                    "g2": {
                        "role": "guard",
                        "met": False,
                    },
                },
            }
        )
        rl_sessions.record_call(
            session.id,
            b'{"name": "end_conversation"}',
            _sse(("end", json.dumps(answer))),
        )
        session.refresh_from_db()
        assert session.grading["weighted_reward"]["sub_goals"] == {
            "g1": {"met": True},
            "g2": {"met": False},
        }

    def test_redact_stored_grading_direct(self, lock, monkeypatch):
        monkeypatch.setattr(rl_sessions, "_allows_failure_sentences", lambda s: False)
        session = self._session(lock, weighted_reward=rl_sessions.WEIGHTED_REWARD_V1)
        redacted = rl_sessions._redact_stored_grading(
            session,
            {
                "observations": {
                    "sub_goal_reasons": {"g1": "x"},
                    "sub_goals": {"g1": True},
                },
                "weighted_reward": {
                    "value": 0.25,
                    "sub_goals": {
                        "g1": {
                            "role": "progress",
                            "weight": 2.0,
                            "met": True,
                            "reason": "r",
                        }
                    },
                },
            },
        )
        assert redacted["observations"] == {"sub_goals": {"g1": True}}
        assert redacted["weighted_reward"]["sub_goals"] == {"g1": {"met": True}}


class TestRlAccessSplitAndDigestDocs:
    def test_rl_access_separates_training_from_held_out_for_test_only_lock(
        self, lock, user, settings
    ):
        from simulate.models import HarnessLockedVersionMember
        from simulate.serializers.rl_access import RlAccessResponseSerializer

        settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
        settings.RL_TEST_EVALUATION_HOSTED_AGENT = False
        client = _Client()
        client.force_authenticate(user=user)
        url = f"/simulate/api/rl-access/{lock.environment_id}/"
        ws_header = str(lock.environment.workspace_id)

        def read():
            body = client.get(url, HTTP_X_WORKSPACE_ID=ws_header).json()
            return body.get("result", body)

        # Default lock has both train and test tasks -> both training and held-out available.
        mixed = read()
        assert mixed["rl_available"] is True
        assert mixed["unavailable_reason"] is None
        assert mixed["held_out_available"] is True
        assert RlAccessResponseSerializer(data=mixed).is_valid()

        # Test-only lock (0 train, >0 test): cannot train, CAN run held-out evaluation.
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=lock
        ).update(split="test")
        test_only = read()
        assert test_only["rl_available"] is False
        assert test_only["unavailable_reason"] == "no_train_tasks"
        assert "held-out" in (test_only["reason"] or "").lower()
        assert test_only["held_out_available"] is True
        assert test_only["lock"]["train_tasks"] == 0
        assert test_only["lock"]["test_tasks"] > 0
        assert test_only["lock"]["served_to_trainers"] is False
        assert test_only["lock"]["env_name"] is None
        serializer = RlAccessResponseSerializer(data=test_only)
        assert serializer.is_valid(), serializer.errors

        # Train-only lock (>0 train, 0 test): can train, cannot run held-out evaluation.
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=lock
        ).update(split="train")
        train_only = read()
        assert train_only["rl_available"] is True
        assert train_only["unavailable_reason"] is None
        assert train_only["held_out_available"] is False
        assert RlAccessResponseSerializer(data=train_only).is_valid()

        # Empty lock (0 train, 0 test): neither training nor held-out available.
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=lock
        ).delete()
        empty = read()
        assert empty["rl_available"] is False
        assert empty["unavailable_reason"] == "no_train_tasks"
        assert empty["held_out_available"] is False
        assert RlAccessResponseSerializer(data=empty).is_valid()

    def test_held_out_available_matches_rl_ui_support_across_settings_and_modes(
        self, lock, user, settings, monkeypatch
    ):
        from simulate.models import HarnessLockedVersionMember
        from simulate.serializers.rl_access import RlAccessResponseSerializer
        from simulate.services import rl_runs
        from simulate.services.hosted_harness import HostedHarnessError

        client = _Client()
        client.force_authenticate(user=user)
        access_url = f"/simulate/api/rl-access/{lock.environment_id}/"
        support_url = f"/simulate/api/rl-ui/{lock.environment_id}/support/"
        ws_header = str(lock.environment.workspace_id)

        def read_both():
            acc_raw = client.get(access_url, HTTP_X_WORKSPACE_ID=ws_header).json()
            acc = acc_raw.get("result", acc_raw)
            sup_raw = client.get(support_url, HTTP_X_WORKSPACE_ID=ws_header).json()
            sup = sup_raw.get("result", sup_raw)
            return acc, sup

        # Default lock is servable (policy_only supported) and not source-eligible (hosted_agent unsupported).
        monkeypatch.setattr(
            rl_runs,
            "_require_eligible",
            lambda _env: (_ for _ in ()).throw(
                HostedHarnessError(
                    "policy_agent_not_source", "not source", status_code=422
                )
            ),
        )

        # 1. Both settings off -> False on both endpoints.
        settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
        settings.RL_TEST_EVALUATION_HOSTED_AGENT = False
        acc, sup = read_both()
        assert acc["held_out_available"] is False
        assert sup["held_out"]["available"] is False
        assert sup["held_out"]["reason_code"] == "setting_off"

        # 2. Policy-only setting alone -> True for policy-supported env, False when hosted-only setting is set.
        settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
        settings.RL_TEST_EVALUATION_HOSTED_AGENT = False
        acc, sup = read_both()
        assert acc["held_out_available"] is True
        assert sup["held_out"]["available"] is True
        assert sup["held_out"]["reason_code"] is None

        settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
        settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
        acc, sup = read_both()
        assert acc["held_out_available"] is False
        assert sup["held_out"]["available"] is False
        assert sup["held_out"]["reason_code"] == "setting_off"

        # 3. Hosted-only env (source-eligible, NOT servable for policy_only):
        #    True ONLY when RL_TEST_EVALUATION_HOSTED_AGENT is on; False when only policy_only is on.
        monkeypatch.setattr(rl_runs, "_require_eligible", lambda _env: None)
        monkeypatch.setattr(
            rl_sessions.Playable, "servable", property(lambda _self: False)
        )

        settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
        settings.RL_TEST_EVALUATION_HOSTED_AGENT = False
        acc, sup = read_both()
        assert acc["held_out_available"] is False
        assert sup["held_out"]["available"] is False
        assert sup["held_out"]["reason_code"] == "setting_off"

        settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = False
        settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
        acc, sup = read_both()
        assert acc["held_out_available"] is True
        assert sup["held_out"]["available"] is True
        assert sup["held_out"]["reason_code"] is None

        # 4. Train-only lock (0 test tasks) -> False on both endpoints even with both settings on.
        settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
        settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
        HarnessLockedVersionMember.no_workspace_objects.filter(
            locked_version=lock
        ).update(split="train")
        acc, sup = read_both()
        assert acc["held_out_available"] is False
        assert sup["held_out"]["available"] is False
        assert sup["held_out"]["reason_code"] == "no_test_tasks"

        # Serializer help_text explains that deployment evaluation settings gate held_out_available.
        help_text = (
            RlAccessResponseSerializer().fields["held_out_available"].help_text or ""
        ).lower()
        assert "setting" in help_text

    def test_session_api_documents_release_vs_grading_provenance_digests(self):
        from simulate.serializers.rl_access import RlAccessSessionSerializer
        from simulate.views.rl_front_door import SessionView

        serializer = RlAccessSessionSerializer()
        release_help = (serializer.fields["release"].help_text or "").lower()
        grading_help = (serializer.fields["grading"].help_text or "").lower()
        view_doc = (SessionView.__doc__ or "").lower()

        assert "sealed" in release_help and "tree" in release_help
        assert "provenance" in grading_help and "bundle" in grading_help
        assert "provenance" in view_doc and "release" in view_doc
