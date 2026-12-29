"""Training on a ready environment straight from the catalogue: no copy and no lock of the
organization's own; the release's own stable split, and sessions record the release."""

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from simulate.models import HarnessEnvironmentRelease, HarnessSuiteRelease, RlSession
from simulate.selectors import rl_ready
from simulate.services import harness_releases, rl_sessions
from simulate.tests.test_rl_front_door import (
    BASE,
    ENV,
    _call,
    _Client,
    _content,
    _create,
    _open,
)
from simulate.tests.test_rl_front_door import provider as _provider_fixture

pytestmark = pytest.mark.django_db

# A ready release is reached only by its own name, never by an organization's environment name.
READY = f"{ENV}@retail_base"

provider = _provider_fixture


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True


def _manifest(count, prefix="t"):
    return {
        "scenarios": [
            {
                "key": f"{prefix}{index:02d}",
                "origin": "authored",
                "path": f"scenarios/{prefix}{index:02d}",
            }
            for index in range(count)
        ]
    }


@pytest.fixture
def ready(monkeypatch):
    """A ready environment in the catalogue: a system environment and suite release."""
    archives = {
        "ready/env": b"environment release archive",
        "ready/suite": b"suite release archive",
    }
    monkeypatch.setattr(harness_releases, "_download", archives.__getitem__)
    environment = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=None,
        digest="sha256:" + "1" * 64,
        name=ENV,
        object_key="ready/env",
        manifest={},
    )
    suite = HarnessSuiteRelease.no_workspace_objects.create(
        organization=None,
        digest="sha256:" + "2" * 64,
        name="retail_base",
        environment=environment,
        object_key="ready/suite",
        manifest=_manifest(20),
    )
    # A save under a tenant scope fills in its organization and workspace; the seed command
    # runs with none, so a ready release belongs to no organization or workspace.
    HarnessEnvironmentRelease.no_workspace_objects.filter(id=environment.id).update(
        organization=None, workspace=None
    )
    HarnessSuiteRelease.no_workspace_objects.filter(id=suite.id).update(
        organization=None, workspace=None
    )
    return HarnessSuiteRelease.no_workspace_objects.select_related("environment").get(
        id=suite.id
    )


class TestReleaseSplit:
    def test_a_ready_release_has_a_stable_split_with_a_real_test_set(self, ready):
        first = rl_sessions.release_roster(ready)
        second = rl_sessions.release_roster(
            HarnessSuiteRelease.no_workspace_objects.get(id=ready.id)
        )

        assert first == second
        assert [suite.id for suite in rl_sessions.ready_suites()] == [ready.id]
        assert set(first) == {f"t{index:02d}" for index in range(20)}
        assert list(first.values()).count("test") >= 4
        assert "train" in first.values()

    def test_a_release_too_small_for_a_test_set_is_not_offered(self, ready):
        HarnessSuiteRelease.no_workspace_objects.filter(id=ready.id).update(
            manifest=_manifest(5)
        )

        assert list(rl_sessions.ready_suites()) == []

    def test_an_organization_s_own_release_is_not_a_ready_one(self, ready, workspace):
        HarnessSuiteRelease.no_workspace_objects.filter(id=ready.id).update(
            organization=workspace.organization
        )

        assert list(rl_sessions.ready_suites()) == []


class TestTrainingWithoutACopy:
    def test_an_organization_with_no_lock_sees_the_ready_environment(
        self, trainer, ready
    ):
        assert trainer.get(f"{BASE}/list_environments").json() == [READY]
        checked = trainer.get(f"{BASE}/check_key", {"env_name": READY}).json()[
            "environment"
        ]
        assert (checked["ready"], checked["lock"]) == (True, None)
        assert checked["train_tasks"] == list(
            rl_sessions.release_roster(ready).values()
        ).count("train")

    def test_a_session_on_it_records_the_release_and_no_lock(
        self, trainer, ready, provider, workspace
    ):
        sid = _open(trainer, READY)
        assert (
            _create(trainer, sid, {"split": "train", "index": 0}, env=READY).status_code
            == 200
        )
        _content(
            _call(
                trainer,
                "post",
                "/call",
                sid,
                {"name": "end_conversation", "input": {}},
                env=READY,
            )
        )

        session = RlSession.no_workspace_objects.get(id=sid)
        assert session.locked_version is None
        assert (session.environment_release_id, session.suite_release_id) == (
            ready.environment_id,
            ready.id,
        )
        assert session.organization_id == workspace.organization_id
        record = trainer.get(f"{BASE}/sessions/{sid}").json()
        assert record["release"]["environment"]["digest"] == ready.environment.digest
        assert record["release"]["lock"] is None
        assert record["task"] == rl_sessions.Playable.of_release(ready).train_tasks()[0]

    def test_a_test_task_is_still_refused(self, trainer, ready, provider):
        sid = _open(trainer, READY)
        roster = rl_sessions.release_roster(ready)
        test_task = next(key for key, split in roster.items() if split == "test")

        response = _create(
            trainer, sid, {"split": "train", "task_spec": test_task}, env=READY
        )

        assert response.status_code in (403, 404)

    def test_a_key_bound_to_one_environment_does_not_reach_ready_ones(
        self, ready, user, workspace
    ):
        import uuid

        from simulate.tests.test_rl_front_door import _key

        key = _key(workspace.organization, workspace, user, "rl_trainer")
        key.simulation_environment_id = uuid.uuid4()
        key.save(update_fields=["simulation_environment_id"])
        client = _Client()
        client.credentials(HTTP_X_API_KEY=f"{key.api_key}:{key.secret_key}")

        assert client.get(f"{BASE}/list_environments").json() == []


class TestReadyAccessScreen:
    def test_the_catalogue_tab_reads_the_release_split_and_this_organization_s_sessions(
        self, trainer, ready, provider, user, workspace
    ):
        sid = _open(trainer, READY)
        assert (
            _create(trainer, sid, {"split": "train", "index": 0}, env=READY).status_code
            == 200
        )
        client = _Client()
        client.force_authenticate(user=user)

        response = client.get(
            f"/simulate/api/rl-access/ready/{ready.id}/",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

        assert response.status_code == 200, response.content
        body = response.json()
        body = body.get("result", body)
        splits = list(rl_sessions.release_roster(ready).values())
        assert (body["train_tasks"], body["test_tasks"]) == (
            splits.count("train"),
            splits.count("test"),
        )
        assert body["env_name"] == READY
        assert [row["session_id"] for row in body["sessions"]] == [sid]

    def test_a_release_that_is_not_ready_is_not_found(self, ready, user, workspace):
        HarnessSuiteRelease.no_workspace_objects.filter(id=ready.id).update(
            manifest=_manifest(3)
        )
        client = _Client()
        client.force_authenticate(user=user)

        response = client.get(
            f"/simulate/api/rl-access/ready/{ready.id}/",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )

        assert response.status_code == 404


class TestReadySessionsSafety:
    def test_a_ready_session_opens_and_its_episode_is_charged(
        self, trainer, ready, provider, monkeypatch, django_capture_on_commit_callbacks
    ):
        from simulate.services import harness_usage

        emitted: list[Any] = []
        monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
        monkeypatch.setattr(
            harness_usage,
            "check_harness_action",
            lambda organization_id, action: {"allowed": True},
        )
        monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)

        sid = _open(trainer, READY)
        assert (
            _create(trainer, sid, {"split": "train", "index": 0}, env=READY).status_code
            == 200
        )
        provider.server.usage = 90
        with django_capture_on_commit_callbacks(execute=True):
            _content(
                _call(
                    trainer,
                    "post",
                    "/call",
                    sid,
                    {"name": "end_conversation", "input": {}},
                    env=READY,
                )
            )

        assert [(event.event_type, event.amount) for event in emitted] == [
            ("text_call", 90)
        ]

    def test_a_plain_name_never_reaches_a_ready_release(self, trainer, ready):
        response = trainer.post(
            f"{BASE}/create_session",
            HTTP_X_DEPLOYMENT=ENV,
            HTTP_ACCEPT="text/event-stream",
        )

        assert response.status_code == 404
        assert response.json()["error"] == "environment_not_found"
        assert not RlSession.no_workspace_objects.exists()

    def test_an_unlocked_copy_of_a_ready_world_is_refused_not_served_the_ready_one(
        self, trainer, ready, lock
    ):
        """A copy started from a ready world locks the ready world's own releases. Once it is
        unlocked, its name is refused; it never falls back to the ready release it shares a
        name with."""
        from django.utils import timezone

        from simulate.models import HarnessLockedVersion

        for version, digest in (
            (lock.environment_version, ready.environment.digest),
            (lock.suite_version, ready.digest),
        ):
            version.hash = digest
            version.save(update_fields=["hash"])
        HarnessEnvironmentRelease.no_workspace_objects.exclude(
            id=ready.environment_id
        ).update(deleted=True)
        HarnessSuiteRelease.no_workspace_objects.exclude(id=ready.id).update(
            deleted=True
        )
        assert ENV in trainer.get(f"{BASE}/list_environments").json()
        HarnessLockedVersion.no_workspace_objects.filter(id=lock.id).update(
            unlocked_at=timezone.now()
        )

        response = trainer.post(
            f"{BASE}/create_session",
            HTTP_X_DEPLOYMENT=ENV,
            HTTP_ACCEPT="text/event-stream",
        )

        assert response.status_code == 410
        assert response.json()["error"] == "environment_unlocked"
        assert not RlSession.no_workspace_objects.exists()
        assert trainer.get(f"{BASE}/list_environments").json() == [READY]

    def test_a_session_whose_release_was_removed_is_told_so(
        self, trainer, ready, provider
    ):
        sid = _open(trainer, READY)
        assert (
            _create(trainer, sid, {"split": "train", "index": 0}, env=READY).status_code
            == 200
        )
        RlSession.no_workspace_objects.filter(id=sid).update(suite_release=None)

        response = _call(trainer, "get", "/prompt", sid, env=READY)

        assert response.status_code == 410
        assert response.json()["error"] == "release_removed"

    def test_another_organization_s_sessions_on_the_same_release_stay_hidden(
        self, trainer, ready, provider, user, workspace
    ):
        from simulate.tests.test_rl_front_door import _tenant

        other = _tenant()
        mine, theirs = _open(trainer, READY), _open(other, READY)
        assert (
            _create(
                trainer, mine, {"split": "train", "index": 0}, env=READY
            ).status_code
            == 200
        )
        assert (
            _create(
                other, theirs, {"split": "train", "index": 0}, env=READY
            ).status_code
            == 200
        )
        assert (
            RlSession.no_workspace_objects.get(id=theirs).organization_id
            != workspace.organization_id
        )
        client = _Client()
        client.force_authenticate(user=user)

        body = client.get(
            f"/simulate/api/rl-access/ready/{ready.id}/",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        ).json()
        body = body.get("result", body)

        shown = [row["session_id"] for row in body["sessions"]]
        assert mine in shown
        assert theirs not in shown
        assert (
            trainer.get(f"{BASE}/sessions").json()["sessions"][0]["session_id"] == mine
        )
        assert theirs not in [
            row["session_id"]
            for row in trainer.get(f"{BASE}/sessions").json()["sessions"]
        ]

    def test_withheld_world_not_listed(self, trainer, ready, settings):
        settings.RL_READY_WITHHELD = [ENV]
        listed = trainer.get(f"{BASE}/list_environments").json()
        assert READY not in listed

    def test_withheld_world_session_refused(self, trainer, ready, settings):
        settings.RL_READY_WITHHELD = [ENV]
        response = trainer.post(f"{BASE}/{READY}/tasks", {"split": "train"})
        assert response.status_code == 404

    def test_withheld_full_ready_name_matches(self, trainer, ready, settings):
        settings.RL_READY_WITHHELD = [READY]
        listed = trainer.get(f"{BASE}/list_environments").json()
        assert READY not in listed
        response = trainer.post(f"{BASE}/{READY}/tasks", {"split": "train"})
        assert response.status_code == 404

    def test_withheld_world_keeps_running_sessions_visible_in_ready_rl_access(
        self, trainer, ready, provider, settings, user, workspace
    ):
        session_id = _open(trainer, READY)
        assert (
            _create(
                trainer, session_id, {"split": "train", "index": 0}, env=READY
            ).status_code
            == 200
        )

        settings.RL_READY_WITHHELD = [READY]
        client = _Client()
        client.force_authenticate(user=user)
        response = client.get(
            f"/simulate/api/rl-access/ready/{ready.id}/",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        assert response.status_code == 200
        body = response.json()
        body = body.get("result", body)
        assert [row["session_id"] for row in body["sessions"]] == [session_id]

        # Once no live sessions remain on the withheld world, the access view 404s.
        RlSession.no_workspace_objects.filter(id=session_id).update(
            state=RlSession.State.CLOSED
        )
        after_close = client.get(
            f"/simulate/api/rl-access/ready/{ready.id}/",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
        assert after_close.status_code == 404

    def test_ready_access_release_selector_filters_withheld_without_live_sessions(
        self, trainer, ready, provider, settings, user, workspace
    ):
        fake_request = SimpleNamespace(
            user=user,
            organization=workspace.organization,
            workspace=workspace,
            auth=None,
            META={},
        )
        # Not withheld: visible even with no live sessions.
        found = rl_ready.ready_access_release(fake_request, ready.id)
        assert found is not None
        assert found[0].id == ready.id
        assert list(found[1]) == []

        session_id = _open(trainer, READY)
        assert (
            _create(
                trainer, session_id, {"split": "train", "index": 0}, env=READY
            ).status_code
            == 200
        )

        # Withheld with a live session: still returned with that session.
        settings.RL_READY_WITHHELD = [READY]
        found_live = rl_ready.ready_access_release(fake_request, ready.id)
        assert found_live is not None
        assert [s.id for s in found_live[1]] == [uuid.UUID(session_id)]

        # Withheld with only closed sessions: filtered out (returns None).
        RlSession.no_workspace_objects.filter(id=session_id).update(
            state=RlSession.State.CLOSED
        )
        assert rl_ready.ready_access_release(fake_request, ready.id) is None
