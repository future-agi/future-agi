"""A scan of code already scanned in the last week takes the earlier result and starts
no sandbox; anything else about the code, its place or the earlier scan starts afresh."""

import io
import tarfile
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from accounts.models.workspace import Workspace
from simulate.models import AgentScan
from simulate.services import agent_reading_sandbox
from simulate.services.agent_connect import (
    SCAN_CONTENT_KEY,
    SCAN_REUSE_DAYS,
    start_scan,
)
from simulate.services.agent_reading_sandbox import (
    SCAN_SANDBOX_KEY,
    scan_job_document,
)
from simulate.services.harness_github import GitHubResponse

pytestmark = pytest.mark.django_db

SCHEDULE = "simulate.tasks.agent_scans.schedule_agent_scan"
LOOKUP = "simulate.services.harness_agent_changes.github_repository"
BRANCH_HEAD = "simulate.services.agent_versions.branch_head_of"
GET_ARCHIVE = "simulate.services.harness_versioning.archives.get_archive"
ARCHIVE_EXISTS = "simulate.services.harness_versioning.archives.archive_exists"
COMMIT = "a" * 40
OTHER_COMMIT = "b" * 40
REPORT = {
    "status": "found",
    "agents": [{"name": "support", "entry": "agent.py", "env_names": ["A_KEY"]}],
}
GITHUB = {
    "kind": "github",
    "repository": "acme/agent",
    "ref": "main",
    "commit_sha": COMMIT,
}


@pytest.fixture(autouse=True)
def reading_on(settings):
    settings.HARNESS_AGENT_READING_ENABLED = True
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = True
    settings.HARNESS_PREFLIGHT_SOURCE_INSPECTION_ENABLED = False
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.ALK_DAYTONA_SNAPSHOT = "alk-hosted-v1"
    settings.ALK_DAYTONA_SNAPSHOT_DIGEST = "sha256:rev1"
    settings.ALK_DAYTONA_DOCKERFILE = ""
    settings.ALK_HOSTED_SOURCE_OVERLAY = ""


@pytest.fixture(autouse=True)
def public_repository():
    with patch(LOOKUP, return_value=GitHubResponse("ok", {"id": 7, "private": False})):
        yield


@pytest.fixture
def scanned(organization, workspace, user, django_capture_on_commit_callbacks):
    def scan(source, *, in_workspace=None):
        with (
            patch(SCHEDULE) as schedule,
            django_capture_on_commit_callbacks(execute=True),
        ):
            started = start_scan(
                organization=organization,
                workspace=in_workspace or workspace,
                user=user,
                source=dict(source),
            )
        return started, schedule

    return scan


def _settled(scan, status=AgentScan.Status.FOUND, days_ago=0):
    AgentScan.no_workspace_objects.filter(id=scan.id).update(
        status=status,
        report=REPORT,
        finished_at=timezone.now() - timedelta(days=days_ago),
    )
    scan.refresh_from_db()
    return scan


def _archive(files, mtime):
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as archive:
        for path, content in files.items():
            member = tarfile.TarInfo(path)
            member.size = len(content)
            member.mtime = mtime
            archive.addfile(member, io.BytesIO(content))
    return body.getvalue()


def _upload(artifact_id, folder=""):
    source = {"kind": "archive", "archive_artifact_id": artifact_id}
    if folder:
        source["subfolder"] = folder
    return source


@pytest.fixture
def uploads():
    stored = {}

    def get_archive(key):
        for artifact_id, body in stored.items():
            if artifact_id in key:
                return body
        raise AssertionError(f"no upload stored at {key}")

    with (
        patch(ARCHIVE_EXISTS, return_value=True),
        patch(GET_ARCHIVE, side_effect=get_archive),
    ):
        yield stored


class TestGitHubReuse:
    def test_the_same_commit_and_folder_take_the_earlier_result(self, scanned, user):
        first, schedule = scanned({**GITHUB, "subfolder": "agents/support"})
        schedule.assert_called_once_with(first.id)
        _settled(first)

        again, schedule = scanned({**GITHUB, "subfolder": "agents/support"})

        schedule.assert_not_called()
        assert again.id != first.id
        assert again.status == AgentScan.Status.FOUND
        assert again.report == REPORT
        assert again.started_at is not None
        assert again.finished_at is not None
        assert again.created_by_id == user.id
        assert again.source[SCAN_CONTENT_KEY] == first.source[SCAN_CONTENT_KEY]

    def test_a_repository_named_in_another_case_is_the_same_code(self, scanned):
        first, _ = scanned(GITHUB)
        _settled(first)

        again, schedule = scanned({**GITHUB, "repository": "Acme/Agent"})

        schedule.assert_not_called()
        assert again.status == AgentScan.Status.FOUND

    @pytest.mark.parametrize(
        "changed",
        [
            {"subfolder": "agents/billing"},
            {"commit_sha": OTHER_COMMIT},
            {"repository": "acme/other"},
        ],
        ids=["folder", "commit", "repository"],
    )
    def test_other_code_is_scanned_afresh(self, scanned, changed):
        first, _ = scanned({**GITHUB, "subfolder": "agents/support"})
        _settled(first)

        again, schedule = scanned({**GITHUB, "subfolder": "agents/support", **changed})

        schedule.assert_called_once_with(again.id)
        assert again.status == AgentScan.Status.PENDING
        assert again.report is None
        assert again.source[SCAN_CONTENT_KEY] != first.source[SCAN_CONTENT_KEY]

    def test_another_workspace_scans_afresh(self, scanned, organization, user):
        first, _ = scanned(GITHUB)
        _settled(first)
        elsewhere = Workspace.objects.create(
            name="Elsewhere", organization=organization, created_by=user
        )

        again, schedule = scanned(GITHUB, in_workspace=elsewhere)

        schedule.assert_called_once_with(again.id)
        assert again.status == AgentScan.Status.PENDING

    @pytest.mark.parametrize(
        ("days_ago", "reused"),
        [(SCAN_REUSE_DAYS - 1, True), (SCAN_REUSE_DAYS + 1, False)],
        ids=["inside-the-week", "older"],
    )
    def test_only_a_scan_from_the_last_week_is_reused(self, scanned, days_ago, reused):
        first, _ = scanned(GITHUB)
        _settled(first, days_ago=days_ago)

        again, schedule = scanned(GITHUB)

        assert schedule.called is not reused
        assert (again.status == AgentScan.Status.FOUND) is reused

    @pytest.mark.parametrize(
        "status",
        [
            AgentScan.Status.NONE,
            AgentScan.Status.ERROR,
            AgentScan.Status.FAILED,
        ],
    )
    def test_an_earlier_scan_that_found_nothing_is_not_reused(self, scanned, status):
        first, _ = scanned(GITHUB)
        _settled(first, status=status)

        again, schedule = scanned(GITHUB)

        schedule.assert_called_once_with(again.id)
        assert again.status == AgentScan.Status.PENDING

    def test_an_earlier_scan_still_running_is_not_reused(self, scanned):
        first, _ = scanned(GITHUB)
        AgentScan.no_workspace_objects.filter(id=first.id).update(
            status=AgentScan.Status.RUNNING, report=REPORT
        )

        again, schedule = scanned(GITHUB)

        schedule.assert_called_once_with(again.id)

    def test_a_branch_is_keyed_by_the_commit_it_points_at(self, scanned):
        branch = {key: value for key, value in GITHUB.items() if key != "commit_sha"}
        with patch(BRANCH_HEAD, return_value=COMMIT):
            first, _ = scanned(branch)
            _settled(first)
            again, schedule = scanned(branch)

        schedule.assert_not_called()
        assert again.status == AgentScan.Status.FOUND

        with patch(BRANCH_HEAD, return_value=OTHER_COMMIT):
            moved, schedule = scanned(branch)

        schedule.assert_called_once_with(moved.id)

    def test_a_branch_head_that_cannot_be_read_scans_afresh_with_no_key(self, scanned):
        branch = {key: value for key, value in GITHUB.items() if key != "commit_sha"}
        with patch(BRANCH_HEAD, side_effect=RuntimeError("github down")):
            first, _ = scanned(branch)
            _settled(first)
            again, schedule = scanned(branch)

        schedule.assert_called_once_with(again.id)
        assert SCAN_CONTENT_KEY not in first.source
        assert SCAN_CONTENT_KEY not in again.source

    def test_legacy_unversioned_and_runtimeless_github_keys_are_bypassed(
        self, scanned, organization, workspace, user
    ):
        for stale_key in (
            f"github:acme/agent:{COMMIT}:",
            f"v2:github:acme/agent:{COMMIT}:",
        ):
            AgentScan.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                created_by=user,
                source={**GITHUB, SCAN_CONTENT_KEY: stale_key},
                status=AgentScan.Status.FOUND,
                report=REPORT,
                started_at=timezone.now(),
                finished_at=timezone.now(),
            )

        fresh, schedule = scanned(GITHUB)

        schedule.assert_called_once_with(fresh.id)
        assert fresh.status == AgentScan.Status.PENDING
        expected_key = (
            f"v2:daytona|alk-hosted-v1|sha256:rev1:github:acme/agent:{COMMIT}:"
        )
        assert fresh.source[SCAN_CONTENT_KEY] == expected_key
        _settled(fresh)

        reused, schedule = scanned(GITHUB)

        schedule.assert_not_called()
        assert reused.status == AgentScan.Status.FOUND
        assert reused.source[SCAN_CONTENT_KEY] == expected_key


class TestArchiveReuse:
    def test_the_same_files_saved_at_other_times_share_a_key(self, scanned, uploads):
        first_id, second_id = str(uuid.uuid4()), str(uuid.uuid4())
        files = {"agent.py": b"print('hi')\n", "lib/tools.py": b"X = 1\n"}
        uploads[first_id] = _archive(files, mtime=1_700_000_000)
        uploads[second_id] = _archive(files, mtime=1_800_000_000)
        assert uploads[first_id] != uploads[second_id]

        first, _ = scanned(_upload(first_id))
        _settled(first)
        again, schedule = scanned(_upload(second_id))

        schedule.assert_not_called()
        assert again.status == AgentScan.Status.FOUND
        assert again.report == REPORT
        assert again.source["archive_artifact_id"] == second_id
        assert again.source[SCAN_CONTENT_KEY] == first.source[SCAN_CONTENT_KEY]

    def test_other_file_contents_scan_afresh(self, scanned, uploads):
        first_id, second_id = str(uuid.uuid4()), str(uuid.uuid4())
        uploads[first_id] = _archive({"agent.py": b"print('hi')\n"}, mtime=1)
        uploads[second_id] = _archive({"agent.py": b"print('bye')\n"}, mtime=1)

        first, _ = scanned(_upload(first_id))
        _settled(first)
        again, schedule = scanned(_upload(second_id))

        schedule.assert_called_once_with(again.id)
        assert again.source[SCAN_CONTENT_KEY] != first.source[SCAN_CONTENT_KEY]

    def test_the_same_files_in_another_folder_scan_afresh(self, scanned, uploads):
        first_id, second_id = str(uuid.uuid4()), str(uuid.uuid4())
        files = {"a/agent.py": b"A\n", "b/agent.py": b"B\n"}
        uploads[first_id] = _archive(files, mtime=1)
        uploads[second_id] = _archive(files, mtime=1)

        first, _ = scanned(_upload(first_id, folder="a"))
        _settled(first)
        again, schedule = scanned(_upload(second_id, folder="b"))

        schedule.assert_called_once_with(again.id)

    def test_an_upload_that_cannot_be_read_scans_afresh_with_no_key(
        self, scanned, uploads
    ):
        artifact_id = str(uuid.uuid4())
        uploads[artifact_id] = b"not a tarball"

        first, _ = scanned(_upload(artifact_id))
        _settled(first)
        again, schedule = scanned(_upload(artifact_id))

        schedule.assert_called_once_with(again.id)
        assert SCAN_CONTENT_KEY not in again.source

    def test_legacy_unversioned_and_runtimeless_archive_keys_are_bypassed(
        self, scanned, uploads, organization, workspace, user
    ):
        import hashlib

        first_id, second_id = str(uuid.uuid4()), str(uuid.uuid4())
        content = b"export const ok = true;\n"
        files = {"src/main.ts": content}
        uploads[first_id] = _archive(files, mtime=1_700_000_000)
        uploads[second_id] = _archive(files, mtime=1_800_000_000)
        file_sha = hashlib.sha256(content).hexdigest()
        legacy_digest = hashlib.sha256(f"src/main.ts:{file_sha}".encode()).hexdigest()
        for stale_key in (
            f"archive:{legacy_digest}:",
            f"v2:archive:{legacy_digest}:",
        ):
            AgentScan.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                created_by=user,
                source={**_upload(first_id), SCAN_CONTENT_KEY: stale_key},
                status=AgentScan.Status.FOUND,
                report=REPORT,
                started_at=timezone.now(),
                finished_at=timezone.now(),
            )

        fresh, schedule = scanned(_upload(first_id))

        schedule.assert_called_once_with(fresh.id)
        assert fresh.status == AgentScan.Status.PENDING
        expected_key = f"v2:daytona|alk-hosted-v1|sha256:rev1:archive:{legacy_digest}:"
        assert fresh.source[SCAN_CONTENT_KEY] == expected_key
        _settled(fresh)

        reused, schedule = scanned(_upload(second_id))

        schedule.assert_not_called()
        assert reused.status == AgentScan.Status.FOUND
        assert reused.source[SCAN_CONTENT_KEY] == expected_key


class TestRuntimeCacheIsolation:
    def test_e2b_build_promotion_invalidates_github_and_archive_scans(
        self, scanned, uploads, settings
    ):
        settings.HOSTED_SANDBOX_PROVIDER = "e2b"
        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-1"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-1"

        artifact_id = str(uuid.uuid4())
        uploads[artifact_id] = _archive(
            {"src/main.ts": b"export const x = 1;\n"}, mtime=1
        )

        first_gh, schedule = scanned(GITHUB)
        schedule.assert_called_once_with(first_gh.id)
        assert first_gh.source[SCAN_CONTENT_KEY].startswith(
            "v2:e2b|alk-hosted:build-1|build-1:github:"
        )
        _settled(first_gh)

        first_arch, schedule = scanned(_upload(artifact_id))
        schedule.assert_called_once_with(first_arch.id)
        assert first_arch.source[SCAN_CONTENT_KEY].startswith(
            "v2:e2b|alk-hosted:build-1|build-1:archive:"
        )
        _settled(first_arch)

        settings.ALK_E2B_TEMPLATE_REFERENCE = "alk-hosted:build-2"
        settings.ALK_E2B_TEMPLATE_BUILD_ID = "build-2"

        promoted_gh, schedule = scanned(GITHUB)
        schedule.assert_called_once_with(promoted_gh.id)
        assert promoted_gh.status == AgentScan.Status.PENDING
        assert promoted_gh.source[SCAN_CONTENT_KEY].startswith(
            "v2:e2b|alk-hosted:build-2|build-2:github:"
        )
        _settled(promoted_gh)

        reused_gh, schedule = scanned(GITHUB)
        schedule.assert_not_called()
        assert reused_gh.status == AgentScan.Status.FOUND
        assert (
            reused_gh.source[SCAN_CONTENT_KEY] == promoted_gh.source[SCAN_CONTENT_KEY]
        )

        promoted_arch, schedule = scanned(_upload(artifact_id))
        schedule.assert_called_once_with(promoted_arch.id)
        assert promoted_arch.status == AgentScan.Status.PENDING
        assert promoted_arch.source[SCAN_CONTENT_KEY].startswith(
            "v2:e2b|alk-hosted:build-2|build-2:archive:"
        )
        _settled(promoted_arch)

        reused_arch, schedule = scanned(_upload(artifact_id))
        schedule.assert_not_called()
        assert reused_arch.status == AgentScan.Status.FOUND
        assert (
            reused_arch.source[SCAN_CONTENT_KEY]
            == promoted_arch.source[SCAN_CONTENT_KEY]
        )

    @pytest.mark.parametrize(
        ("setting_name", "new_value"),
        [
            ("ALK_DAYTONA_SNAPSHOT_DIGEST", "sha256:rev2"),
            ("ALK_DAYTONA_SNAPSHOT", "alk-hosted-v2"),
        ],
        ids=["digest", "snapshot"],
    )
    def test_daytona_runtime_change_invalidates_cached_scan(
        self, scanned, settings, setting_name, new_value
    ):
        first, _ = scanned(GITHUB)
        _settled(first)

        setattr(settings, setting_name, new_value)
        again, schedule = scanned(GITHUB)

        schedule.assert_called_once_with(again.id)
        assert again.status == AgentScan.Status.PENDING
        assert again.source[SCAN_CONTENT_KEY] != first.source[SCAN_CONTENT_KEY]

    @pytest.mark.parametrize(
        "digest",
        ["", "sha256:rev1"],
        ids=["empty-digest", "with-digest"],
    )
    def test_daytona_dockerfile_mode_fails_closed(self, scanned, settings, digest):
        settings.HOSTED_SANDBOX_PROVIDER = "daytona"
        settings.ALK_DAYTONA_DOCKERFILE = "Dockerfile"
        settings.ALK_DAYTONA_SNAPSHOT_DIGEST = digest

        first, schedule = scanned(GITHUB)
        schedule.assert_called_once_with(first.id)
        assert SCAN_CONTENT_KEY not in first.source
        _settled(first)

        again, schedule = scanned(GITHUB)
        schedule.assert_called_once_with(again.id)
        assert again.status == AgentScan.Status.PENDING
        assert SCAN_CONTENT_KEY not in again.source

    @pytest.mark.parametrize(
        "runtime_settings",
        [
            {
                "HOSTED_SANDBOX_PROVIDER": "daytona",
                "ALK_DAYTONA_SNAPSHOT": "alk-hosted-v1",
                "ALK_DAYTONA_SNAPSHOT_DIGEST": "sha256:rev1",
                "ALK_DAYTONA_DOCKERFILE": "",
            },
            {
                "HOSTED_SANDBOX_PROVIDER": "e2b",
                "ALK_E2B_TEMPLATE_REFERENCE": "alk-hosted:build-1",
                "ALK_E2B_TEMPLATE_BUILD_ID": "build-1",
            },
        ],
        ids=["daytona", "e2b"],
    )
    def test_source_overlay_fails_closed(self, scanned, settings, runtime_settings):
        for key, value in runtime_settings.items():
            setattr(settings, key, value)
        settings.ALK_HOSTED_SOURCE_OVERLAY = "/tmp/alk-overlay"

        first, schedule = scanned(GITHUB)
        schedule.assert_called_once_with(first.id)
        assert SCAN_CONTENT_KEY not in first.source
        _settled(first)

        again, schedule = scanned(GITHUB)
        schedule.assert_called_once_with(again.id)
        assert again.status == AgentScan.Status.PENDING
        assert SCAN_CONTENT_KEY not in again.source

    @pytest.mark.parametrize(
        "overrides",
        [
            {
                "HOSTED_SANDBOX_PROVIDER": "daytona",
                "ALK_DAYTONA_SNAPSHOT": "",
                "ALK_DAYTONA_DOCKERFILE": "",
            },
            {
                "HOSTED_SANDBOX_PROVIDER": "e2b",
                "ALK_E2B_TEMPLATE_REFERENCE": "alk-hosted",
                "ALK_E2B_TEMPLATE_BUILD_ID": "",
            },
            {
                "HOSTED_SANDBOX_PROVIDER": "e2b",
                "ALK_E2B_TEMPLATE_REFERENCE": "",
                "ALK_E2B_TEMPLATE_BUILD_ID": "build-1",
            },
            {
                "HOSTED_SANDBOX_PROVIDER": "unsupported",
            },
        ],
        ids=["daytona-empty", "e2b-no-build", "e2b-no-ref", "invalid-provider"],
    )
    def test_unpinned_or_invalid_runtime_fails_closed(
        self, scanned, settings, overrides
    ):
        for key, value in overrides.items():
            setattr(settings, key, value)

        first, schedule = scanned(GITHUB)
        schedule.assert_called_once_with(first.id)
        assert SCAN_CONTENT_KEY not in first.source
        _settled(first)

        again, schedule = scanned(GITHUB)
        schedule.assert_called_once_with(again.id)
        assert again.status == AgentScan.Status.PENDING
        assert SCAN_CONTENT_KEY not in again.source


class TestJobDocument:
    @pytest.mark.parametrize(
        "source",
        [
            GITHUB,
            {"kind": "archive", "archive_artifact_id": str(uuid.uuid4())},
        ],
        ids=["github", "archive"],
    )
    def test_the_scan_bookkeeping_never_reaches_the_sandbox(
        self, organization, workspace, source
    ):
        scan = AgentScan.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            source={
                **source,
                SCAN_CONTENT_KEY: "github:acme/agent:key:",
                SCAN_SANDBOX_KEY: "sandbox-1",
            },
        )

        with patch.object(
            agent_reading_sandbox, "stored_upload_name", return_value=None
        ):
            document = scan_job_document(scan)

        assert SCAN_CONTENT_KEY not in document["source"]
        assert SCAN_SANDBOX_KEY not in document["source"]
