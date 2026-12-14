"""Scans and readings that fail: a scan always ends, users read fixed messages,
two connects of one source make one agent, and a reading runs off the shared
thread."""

import asyncio
import threading
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import AgentDefinition, AgentScan
from simulate.services import agent_reading_sandbox
from simulate.services.agent_connect import (
    connect_agent,
    connect_lock_name,
    start_scan,
)
from simulate.services.agent_reading_sandbox import (
    SCAN_TIMED_OUT,
    SCAN_UNAVAILABLE,
    _crashed,
    expire_stale_scan,
    fail_scan,
)
from simulate.services.harness_github import GitHubResponse
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tasks.agent_scans import SCAN_DEADLINE_SECONDS, scan_agent_source
from simulate.temporal.activities import agent_version as activities

pytestmark = pytest.mark.django_db

run_scan = scan_agent_source._original_func

SCAN = "/simulate/agents/scan/"
CONNECT = "/simulate/agents/connect/"
COMMIT = "a" * 40
IN_A_FOLDER = {
    "kind": "github",
    "repository": "acme/agent",
    "ref": "main",
    "commit_sha": COMMIT,
    "subfolder": "agents/support",
}
PRIVATE_UNCONNECTED = {
    "kind": "github",
    "repository": "acme/agent",
    "ref": "main",
    "commit_sha": COMMIT,
    "visibility": "private",
    "installation_id": "4242",
}
AVAILABILITY = "/simulate/agents/connect/availability/"
PUBLIC = {
    "kind": "github",
    "repository": "acme/agent",
    "ref": "main",
    "commit_sha": COMMIT,
}
LOOKUP = "simulate.services.harness_agent_changes.github_repository"


@pytest.fixture
def keep_connection():
    with patch("simulate.tasks.agent_scans.close_old_connections"):
        yield


@pytest.fixture
def scan(organization, workspace):
    return AgentScan.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        source={"kind": "github", "repository": "acme/agent"},
        status=AgentScan.Status.RUNNING,
    )


def _aged(scan, seconds):
    AgentScan.no_workspace_objects.filter(id=scan.id).update(
        created_at=timezone.now() - timedelta(seconds=seconds)
    )
    scan.refresh_from_db()
    return scan


class TestReadingSwitch:
    @pytest.fixture(autouse=True)
    def reading_off(self, settings):
        settings.HARNESS_AGENT_READING_ENABLED = False

    def test_a_scan_is_refused_while_reading_is_off(
        self, organization, workspace, user
    ):
        from simulate.services.agent_connect import start_scan
        from simulate.services.hosted_harness import HostedHarnessError

        with pytest.raises(HostedHarnessError) as refused:
            start_scan(
                organization=organization,
                workspace=workspace,
                user=user,
                source={"kind": "github", "repository": "acme/agent", "ref": "main"},
            )

        assert refused.value.code == "reading_unavailable"
        assert refused.value.status_code == 422
        assert not AgentScan.objects.exists()

    def test_a_connect_is_refused_while_reading_is_off(
        self, organization, workspace, user
    ):
        from simulate.models import AgentDefinition
        from simulate.services.agent_connect import connect_agent
        from simulate.services.hosted_harness import HostedHarnessError

        before = AgentDefinition.objects.count()
        with pytest.raises(HostedHarnessError) as refused:
            connect_agent(
                organization=organization,
                workspace=workspace,
                user=user,
                source={"kind": "github", "repository": "acme/agent", "ref": "main"},
                name="Harbor",
            )

        assert refused.value.code == "reading_unavailable"
        assert AgentDefinition.objects.count() == before

    def test_availability_says_reading_is_off(self, auth_client):
        response = auth_client.get(AVAILABILITY)

        assert response.status_code == 200
        assert response.json()["reading_enabled"] is False

    def test_availability_says_reading_is_on(self, auth_client, settings):
        settings.HARNESS_AGENT_READING_ENABLED = True

        response = auth_client.get(AVAILABILITY)

        assert response.status_code == 200
        assert response.json()["reading_enabled"] is True

    def test_availability_needs_a_signed_in_user(self, api_client):
        assert api_client.get(AVAILABILITY).status_code in (401, 403)


def _connect(organization, workspace, user, source):
    connect_agent(
        organization=organization,
        workspace=workspace,
        user=user,
        source=source,
        name="Harbor",
    )


def _scan(organization, workspace, user, source):
    start_scan(organization=organization, workspace=workspace, user=user, source=source)


class TestSourceChecks:
    @pytest.fixture(autouse=True)
    def reading_on(self, settings):
        settings.HARNESS_AGENT_READING_ENABLED = True
        settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = False

    @pytest.mark.parametrize("start", [_connect, _scan], ids=["connect", "scan"])
    @pytest.mark.parametrize(
        ("source", "code"),
        [
            (IN_A_FOLDER, "subfolder_unsupported"),
            (PRIVATE_UNCONNECTED, "github_installation_not_connected"),
        ],
        ids=["folder", "private"],
    )
    def test_a_refused_source_makes_no_agent_and_no_scan(
        self, organization, workspace, user, start, source, code
    ):
        agents = AgentDefinition.objects.count()

        with pytest.raises(HostedHarnessError) as refused:
            start(organization, workspace, user, dict(source))

        assert refused.value.code == code
        assert refused.value.status_code == 422
        assert AgentDefinition.objects.count() == agents
        assert not AgentScan.objects.exists()

    @pytest.mark.parametrize("start", [_connect, _scan], ids=["connect", "scan"])
    @pytest.mark.parametrize(
        ("answer", "code", "status_code"),
        [
            (
                GitHubResponse("ok", {"id": 7, "private": True}),
                "github_repository_private",
                422,
            ),
            (GitHubResponse("not_found"), "github_repository_not_found", 422),
            (GitHubResponse("rate_limited"), "github_rate_limited", 429),
            (GitHubResponse("not_connected"), "github_not_connected", 422),
            (GitHubResponse("revoked"), "github_installation_revoked", 422),
            (GitHubResponse("error"), "source_unreachable", 503),
        ],
        ids=["private", "missing", "rate-limited", "not-connected", "revoked", "error"],
    )
    def test_a_repository_said_to_be_public_is_checked_with_github_first(
        self, organization, workspace, user, start, answer, code, status_code
    ):
        agents = AgentDefinition.objects.count()

        with patch(LOOKUP, return_value=answer) as lookup:
            with pytest.raises(HostedHarnessError) as refused:
                start(organization, workspace, user, dict(PUBLIC))

        assert lookup.call_args.args[0] == "acme/agent"
        assert refused.value.code == code
        assert refused.value.status_code == status_code
        assert AgentDefinition.objects.count() == agents
        assert not AgentScan.objects.exists()

    def test_a_repository_github_says_is_public_is_scanned(
        self, organization, workspace, user
    ):
        answer = GitHubResponse("ok", {"id": 7, "private": False})
        with (
            patch(LOOKUP, return_value=answer),
            patch("simulate.tasks.agent_scans.schedule_agent_scan"),
        ):
            _scan(organization, workspace, user, dict(PUBLIC))

        assert AgentScan.objects.count() == 1

    @pytest.mark.parametrize(
        "answered", [{"id": 7, "private": False}, {"private": False}]
    )
    def test_a_scan_keeps_the_repository_id_github_returned_not_the_clients(
        self, organization, workspace, user, answered
    ):
        with (
            patch(LOOKUP, return_value=GitHubResponse("ok", answered)),
            patch("simulate.tasks.agent_scans.schedule_agent_scan"),
        ):
            _scan(organization, workspace, user, {**PUBLIC, "repository_id": 999})

        [scan] = AgentScan.objects.all()
        assert scan.source.get("repository_id") == answered.get("id")

    def test_a_private_repository_skips_the_public_check(
        self, organization, workspace, user
    ):
        with patch(LOOKUP) as lookup, pytest.raises(HostedHarnessError):
            _scan(organization, workspace, user, dict(PRIVATE_UNCONNECTED))

        lookup.assert_not_called()

    def test_the_connect_api_refuses_a_folder(self, auth_client):
        agents = AgentDefinition.objects.count()

        response = auth_client.post(
            CONNECT, {**IN_A_FOLDER, "name": "Harbor"}, format="json"
        )

        assert response.status_code == 422
        assert response.json()["code"] == "subfolder_unsupported"
        assert AgentDefinition.objects.count() == agents


class TestStuckScans:
    def test_a_scan_past_every_attempt_reads_as_failed(self, auth_client, scan):
        _aged(scan, SCAN_DEADLINE_SECONDS + 60)

        body = auth_client.get(f"{SCAN}{scan.id}/").json()

        assert body["status"] == "failed"
        assert body["failure"] == {
            "code": SCAN_TIMED_OUT,
            "message": "We couldn't read this source. Try again.",
            "retryable": True,
        }
        scan.refresh_from_db()
        assert scan.status == AgentScan.Status.FAILED
        assert scan.finished_at is not None

    def test_a_scan_still_in_time_keeps_running(self, scan):
        _aged(scan, 60)

        assert expire_stale_scan(scan).status == AgentScan.Status.RUNNING

    def test_a_finished_scan_is_never_failed(self, scan):
        AgentScan.no_workspace_objects.filter(id=scan.id).update(
            status=AgentScan.Status.FOUND
        )

        assert fail_scan(scan.id) is False
        scan.refresh_from_db()
        assert scan.status == AgentScan.Status.FOUND

    def test_the_last_attempt_fails_the_scan_and_still_raises(
        self, scan, keep_connection
    ):
        with patch.object(
            agent_reading_sandbox, "scan_source", side_effect=RuntimeError("down")
        ):
            with pytest.raises(RuntimeError):
                run_scan(str(scan.id))

        scan.refresh_from_db()
        assert scan.status == AgentScan.Status.FAILED
        assert scan.failure["code"] == SCAN_UNAVAILABLE

    def test_the_last_attempt_keeps_the_reason_the_source_could_not_be_read(
        self, scan, keep_connection
    ):
        limited = HostedHarnessError(
            "github_rate_limited",
            "GitHub's request limit is reached; try again in 1 minute",
            status_code=429,
            retryable=True,
        )
        with patch.object(agent_reading_sandbox, "scan_source", side_effect=limited):
            with pytest.raises(HostedHarnessError):
                run_scan(str(scan.id))

        scan.refresh_from_db()
        assert scan.status == AgentScan.Status.FAILED
        assert scan.failure["code"] == "github_rate_limited"
        assert scan.failure["message"] == (
            "GitHub's request limit is reached; try again in 1 minute"
        )
        assert scan.failure["retryable"] is True

    def test_an_attempt_with_retries_left_leaves_the_scan_running(
        self, scan, keep_connection
    ):
        info = SimpleNamespace(attempt=1, retry_policy=None)
        with (
            patch.object(
                agent_reading_sandbox, "scan_source", side_effect=RuntimeError("down")
            ),
            patch("simulate.tasks.agent_scans.try_activity_info", return_value=info),
        ):
            with pytest.raises(RuntimeError):
                run_scan(str(scan.id))

        scan.refresh_from_db()
        assert scan.status == AgentScan.Status.RUNNING


class TestMessages:
    def test_a_crashed_reading_never_shows_its_output(self):
        run = SimpleNamespace(
            exit_code=1, output="Traceback ... AGENTCC_API_KEY=sk-live-123"
        )

        failure = _crashed(run)

        assert "sk-live-123" not in failure["message"]
        assert "Traceback" not in failure["message"]
        assert failure["details"] == {"exit_code": 1}


class TestConnectLock:
    def test_one_source_has_one_lock_whatever_its_case(self):
        names = {
            connect_lock_name("org", "ws", {"kind": "github", "repository": repo})
            for repo in ("Acme/Agent", "acme/agent")
        }

        assert len(names) == 1

    def test_each_folder_and_upload_has_its_own_lock(self):
        names = {
            connect_lock_name("org", "ws", source)
            for source in (
                {"kind": "github", "repository": "acme/agent"},
                {"kind": "github", "repository": "acme/agent", "subfolder": "a"},
                {"kind": "archive", "archive_artifact_id": "1"},
                {"kind": "archive", "archive_artifact_id": "2"},
            )
        }

        assert len(names) == 4

    @pytest.mark.parametrize(
        "source",
        [
            {"kind": "github", "repository": "acme/agent"},
            {"kind": "archive", "archive_artifact_id": "1"},
        ],
        ids=["github", "archive"],
    )
    def test_every_entry_in_one_source_shares_its_lock(self, source):
        names = {
            connect_lock_name("org", "ws", {**source, "entry": entry})
            for entry in (None, "support/agent.py", "billing/agent.py")
        }

        assert len(names) == 1

    def test_a_blank_branch_and_a_named_one_share_the_lock(self):
        names = {
            connect_lock_name(
                "org",
                "ws",
                {"kind": "github", "repository": "acme/agent", **fields},
            )
            for fields in (
                {},
                {"ref": "main", "entry": "agent.py"},
                {"ref": "dev"},
                {"subfolder": "/"},
            )
        }

        assert len(names) == 1

    def test_one_folder_written_three_ways_has_one_lock(self):
        names = {
            connect_lock_name(
                "org",
                "ws",
                {"kind": "github", "repository": "acme/agent", "subfolder": folder},
            )
            for folder in ("agent", "agent/", "/agent", "./agent")
        }

        assert len(names) == 1

    def test_another_workspace_has_its_own_lock(self):
        source = {"kind": "github", "repository": "acme/agent"}

        assert connect_lock_name("org", "a", source) != connect_lock_name(
            "org", "b", source
        )


class TestReadingThread:
    def test_two_steps_run_side_by_side(self):
        started = threading.Barrier(2, timeout=5)

        def step():
            started.wait()
            return threading.get_ident()

        async def both():
            return await asyncio.gather(
                activities._run_db(step), activities._run_db(step)
            )

        first, second = asyncio.run(both())

        assert first != second

    def test_a_failed_version_is_recorded_with_its_code(self, monkeypatch):
        from simulate.services import agent_version_steps
        from simulate.temporal.types.agent_version import AgentVersionFailure

        calls = []
        monkeypatch.setattr(
            agent_version_steps,
            "fail",
            lambda version_id, **kwargs: calls.append((version_id, kwargs)),
        )

        asyncio.run(
            activities.fail_agent_version(
                AgentVersionFailure(
                    version_id="v1",
                    code="agent_reading_unavailable",
                    message="Reading the agent couldn't finish.",
                    retryable=True,
                )
            )
        )

        assert calls == [
            (
                "v1",
                {
                    "code": "agent_reading_unavailable",
                    "message": "Reading the agent couldn't finish.",
                    "retryable": True,
                },
            )
        ]
