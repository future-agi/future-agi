"""A scan nobody waits for is stopped: it ends as stopped, its sandbox is deleted,
and a result that comes back afterwards never overwrites the stop."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.urls import reverse

from accounts.models.user import User
from accounts.models.workspace import Workspace
from simulate.models import AgentScan
from simulate.services import agent_reading_sandbox
from simulate.services.agent_reading_sandbox import (
    SCAN_SANDBOX_KEY,
    SCAN_STOPPED,
    ScanStopped,
    _finish_scan,
    _sandbox,
    scan_source,
    stop_scan,
)
from simulate.tests.test_agent_reading_jobs import _Provider
from simulate.tests.test_agent_reading_jobs import (  # noqa: F401
    simulator as simulator,
)
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

Status = AgentScan.Status
COMMIT = "c" * 40
FOUND_REPORT = {"status": "found", "agents": [{"name": "support"}]}


def _scan(organization, workspace, status=Status.RUNNING, by=None, **source):
    return AgentScan.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=by,
        source={
            "kind": "github",
            "repository": "acme/agent",
            "commit_sha": COMMIT,
            **source,
        },
        status=status,
    )


def _stop_url(scan_id):
    return reverse("simulate:agents-scan-stop", kwargs={"scan_id": scan_id})


@pytest.fixture
def provider():
    fake = MagicMock()
    fake.get.return_value = SimpleNamespace(id="sandbox-1")
    with patch.object(agent_reading_sandbox, "_provider", return_value=fake):
        yield fake


@pytest.fixture
def reading(monkeypatch):
    monkeypatch.setattr(
        agent_reading_sandbox, "require_harness_authoring", lambda _organization: None
    )
    monkeypatch.setattr(
        agent_reading_sandbox,
        "acquire_source_archive",
        lambda *_args, **_kwargs: (b"archive", COMMIT),
    )
    billed = []
    monkeypatch.setattr(
        agent_reading_sandbox,
        "record_agent_reading_usage",
        lambda **kwargs: billed.append(kwargs),
    )

    def runs(run_reading):
        monkeypatch.setattr(agent_reading_sandbox, "run_reading", run_reading)
        return billed

    return runs


def _stopped(scan):
    scan.refresh_from_db()
    assert scan.status == Status.FAILED
    assert scan.failure["code"] == SCAN_STOPPED
    assert scan.failure["message"] == "This scan was stopped."
    assert scan.failure["retryable"] is True
    assert scan.finished_at is not None
    return scan


class TestStopScan:
    def test_a_running_scan_is_stopped_and_its_sandbox_deleted(
        self, organization, workspace, provider
    ):
        scan = _scan(organization, workspace, **{SCAN_SANDBOX_KEY: "sandbox-1"})

        assert stop_scan(scan) is True

        _stopped(scan)
        provider.get.assert_called_once_with("sandbox-1", request_timeout=30)
        provider.delete.assert_called_once_with(
            provider.get.return_value, timeout=30, wait=False
        )

    def test_a_scan_with_no_sandbox_yet_is_stopped_without_one(
        self, organization, workspace, provider
    ):
        scan = _scan(organization, workspace, status=Status.PENDING)

        assert stop_scan(scan) is True

        _stopped(scan)
        provider.get.assert_not_called()
        provider.delete.assert_not_called()

    @pytest.mark.parametrize(
        "status", [Status.FOUND, Status.NONE, Status.ERROR, Status.FAILED]
    )
    def test_a_finished_scan_is_left_alone(
        self, organization, workspace, provider, status
    ):
        scan = _scan(
            organization, workspace, status=status, **{SCAN_SANDBOX_KEY: "sandbox-1"}
        )
        AgentScan.no_workspace_objects.filter(id=scan.id).update(report=FOUND_REPORT)

        assert stop_scan(scan) is False

        scan.refresh_from_db()
        assert scan.status == status
        assert scan.report == FOUND_REPORT
        assert scan.failure is None
        provider.get.assert_not_called()
        provider.delete.assert_not_called()

    @pytest.mark.parametrize("broken", ["get", "delete"])
    def test_a_sandbox_that_cannot_be_deleted_still_leaves_the_scan_stopped(
        self, organization, workspace, provider, broken
    ):
        getattr(provider, broken).side_effect = RuntimeError("provider down")
        scan = _scan(organization, workspace, **{SCAN_SANDBOX_KEY: "sandbox-1"})

        assert stop_scan(scan) is True

        _stopped(scan)


class TestFinishScan:
    def test_a_late_result_never_overwrites_a_stop(
        self, organization, workspace, provider
    ):
        scan = _scan(organization, workspace)
        stop_scan(scan)

        _finish_scan(scan, Status.FOUND, report=FOUND_REPORT)

        assert _stopped(scan).report is None

    def test_a_running_scan_takes_its_result(self, organization, workspace):
        scan = _scan(organization, workspace)

        _finish_scan(scan, Status.FOUND, report=FOUND_REPORT)

        scan.refresh_from_db()
        assert scan.status == Status.FOUND
        assert scan.report == FOUND_REPORT


class TestScanSource:
    def test_the_sandbox_is_kept_on_the_scan_while_it_reads(
        self, organization, workspace, reading
    ):
        scan = _scan(organization, workspace, status=Status.PENDING)
        seen = {}

        def run_reading(_archive, _document, *, on_created, **_kwargs):
            on_created(SimpleNamespace(id="sandbox-7"))
            seen.update(AgentScan.no_workspace_objects.get(id=scan.id).source)
            return None, {"status": "none", "agents": []}, None

        reading(run_reading)

        scan_source(scan.id)

        assert seen[SCAN_SANDBOX_KEY] == "sandbox-7"
        assert seen["commit_sha"] == COMMIT
        scan.refresh_from_db()
        assert scan.status == Status.NONE

    def test_a_scan_stopped_while_its_sandbox_starts_ends_quietly(
        self, organization, workspace, reading, provider
    ):
        scan = _scan(organization, workspace, status=Status.PENDING)

        def run_reading(_archive, _document, *, on_created, **_kwargs):
            stop_scan(scan)
            on_created(SimpleNamespace(id="sandbox-7"))
            raise AssertionError("the reading must not start")

        billed = reading(run_reading)

        scan_source(scan.id)

        stopped = _stopped(scan)
        assert stopped.report is None
        assert SCAN_SANDBOX_KEY not in stopped.source
        assert billed == []

    def test_a_reading_that_fails_after_a_stop_ends_quietly(
        self, organization, workspace, reading, provider
    ):
        scan = _scan(organization, workspace, status=Status.PENDING)

        def run_reading(_archive, _document, *, on_created, **_kwargs):
            on_created(SimpleNamespace(id="sandbox-7"))
            stop_scan(scan)
            raise RuntimeError("the sandbox went away")

        reading(run_reading)

        scan_source(scan.id)

        _stopped(scan)
        provider.get.assert_called_once_with("sandbox-7", request_timeout=30)
        provider.delete.assert_called_once()

    def test_a_reading_that_fails_on_a_running_scan_still_raises(
        self, organization, workspace, reading
    ):
        scan = _scan(organization, workspace, status=Status.PENDING)

        def run_reading(*_args, **_kwargs):
            raise RuntimeError("the sandbox went away")

        reading(run_reading)

        with pytest.raises(RuntimeError, match="the sandbox went away"):
            scan_source(scan.id)

        scan.refresh_from_db()
        assert scan.status == Status.RUNNING

    def test_a_result_that_comes_back_after_a_stop_is_dropped(
        self, organization, workspace, reading, provider
    ):
        scan = _scan(organization, workspace, status=Status.PENDING)

        def run_reading(_archive, _document, *, on_created, **_kwargs):
            on_created(SimpleNamespace(id="sandbox-7"))
            stop_scan(scan)
            return None, FOUND_REPORT, None

        reading(run_reading)

        scan_source(scan.id)

        assert _stopped(scan).report is None

    def test_a_stopped_scan_is_never_read(self, organization, workspace, reading):
        scan = _scan(organization, workspace, status=Status.PENDING)
        AgentScan.no_workspace_objects.filter(id=scan.id).update(
            status=Status.FAILED, failure={"code": SCAN_STOPPED}
        )

        def run_reading(*_args, **_kwargs):
            raise AssertionError("a stopped scan must not be read")

        reading(run_reading)

        scan_source(scan.id)

        scan.refresh_from_db()
        assert scan.status == Status.FAILED


class TestSandboxStart:
    def test_a_sandbox_whose_scan_was_stopped_is_deleted_before_any_upload(
        self, simulator, monkeypatch
    ):
        fake = _Provider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: fake)

        def stopped(_sandbox):
            raise ScanStopped("scan-1")

        with pytest.raises(ScanStopped):
            with _sandbox(
                b"source",
                {"job_id": "job-1"},
                {},
                on_created=stopped,
                organization_id="org-1",
            ):
                raise AssertionError("the reading must not start")

        assert fake.sandbox.uploads == {}
        assert fake.sandbox.commands == []
        assert fake.deleted is True

    def test_the_new_sandbox_is_handed_over_before_the_source(
        self, simulator, monkeypatch
    ):
        fake = _Provider()
        monkeypatch.setattr(agent_reading_sandbox, "_provider", lambda: fake)
        handed = []

        def created(sandbox):
            handed.append((sandbox, dict(sandbox.uploads)))

        with _sandbox(
            b"source",
            {"job_id": "job-1"},
            {},
            on_created=created,
            organization_id="org-1",
        ):
            pass

        assert handed == [(fake.sandbox, {})]


class TestStopApi:
    def test_the_starter_stops_a_running_scan(
        self, auth_client, user, organization, workspace, provider
    ):
        scan = _scan(
            organization, workspace, by=user, **{SCAN_SANDBOX_KEY: "sandbox-1"}
        )

        response = auth_client.post(_stop_url(scan.id), {}, format="json")

        assert response.status_code == 200, response.content
        assert response.json() == {"id": str(scan.id), "status": "failed"}
        _stopped(scan)
        provider.delete.assert_called_once()

    def test_stopping_a_finished_scan_answers_its_status(
        self, auth_client, user, organization, workspace, provider
    ):
        scan = _scan(organization, workspace, status=Status.FOUND, by=user)

        response = auth_client.post(_stop_url(scan.id), {}, format="json")

        assert response.status_code == 200, response.content
        assert response.json()["status"] == "found"
        scan.refresh_from_db()
        assert scan.status == Status.FOUND

    def test_another_users_scan_is_not_found(
        self, auth_client, organization, workspace, provider
    ):
        someone = User.objects.create_user(
            email="someone-else@futureagi.com",
            password="testpassword123",
            name="Someone",
            organization=organization,
            organization_role=OrganizationRoles.MEMBER,
        )
        scan = _scan(organization, workspace, by=someone)

        response = auth_client.post(_stop_url(scan.id), {}, format="json")

        assert response.status_code == 404
        assert response.json()["code"] == "scan_not_found"
        scan.refresh_from_db()
        assert scan.status == Status.RUNNING

    def test_a_scan_in_another_workspace_is_not_found(
        self, auth_client, user, organization, provider
    ):
        elsewhere = Workspace.objects.create(
            name="Elsewhere", organization=organization, created_by=user
        )
        scan = _scan(organization, elsewhere, by=user)

        response = auth_client.post(_stop_url(scan.id), {}, format="json")

        assert response.status_code == 404
        scan.refresh_from_db()
        assert scan.status == Status.RUNNING

    def test_a_body_with_fields_is_refused(
        self, auth_client, user, organization, workspace, provider
    ):
        scan = _scan(organization, workspace, by=user)

        response = auth_client.post(
            _stop_url(scan.id), {"reason": "bored"}, format="json"
        )

        assert response.status_code == 400
        scan.refresh_from_db()
        assert scan.status == Status.RUNNING
