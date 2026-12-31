"""Organizations from before the pricing update keep their recordings copied."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from django.db import OperationalError

from simulate.temporal.utils import async_storage as storage
from simulate.temporal.utils import rehost_admission as admission
from simulate.temporal.utils.rehost_admission import RecordingRehostRefused
from tfc.utils import upgrade_time

UPDATED = datetime(2026, 1, 2, tzinfo=UTC)
BEFORE = UPDATED - timedelta(days=30)
AFTER = UPDATED + timedelta(days=1)
AUDIO_URL = "https://recordings.example.test/sample.wav"
COPY_URL = "https://storage.example.test/call.mp3"
AUDIO = b"fake-mp3-bytes"
REFUSED = SimpleNamespace(
    allowed=False, error_code="FREE_TIER_LIMIT", reason="Limit reached"
)
ALLOWED = SimpleNamespace(allowed=True, error_code=None, reason=None)


@pytest.fixture
def updated_at(monkeypatch):
    """The pricing update is recorded at ``UPDATED``."""
    monkeypatch.setattr(
        upgrade_time,
        "_applied",
        {("default", *admission.PRICING_UPDATE_MIGRATION): UPDATED},
    )


@pytest.fixture
def billable():
    with patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False):
        yield


@pytest.fixture
def check():
    with patch(
        "ee.usage.services.metering.check_usage", return_value=REFUSED
    ) as check_usage:
        yield check_usage


def _owner(created_at):
    return patch.object(
        admission, "_recording_owner", return_value=(uuid4(), created_at)
    )


def _downloads():
    """Provider download and storage, with no copy stored yet."""
    return (
        patch.object(storage, "_existing_rehosted_audio", return_value=None),
        patch.object(
            storage,
            "safe_fetch",
            return_value=httpx.Response(
                200, content=AUDIO, request=httpx.Request("GET", AUDIO_URL)
            ),
        ),
        patch("tfc.utils.storage.detect_audio_format", return_value="mp3"),
        patch("tfc.utils.storage.upload_audio_to_s3", return_value=COPY_URL),
    )


def test_the_pricing_update_migration_exists():
    app, name = admission.PRICING_UPDATE_MIGRATION
    root = Path(__file__).resolve().parents[2]
    assert (root / "ee" / app / "migrations" / f"{name}.py").is_file()


@pytest.mark.parametrize(
    "created_at,expected", [(BEFORE, True), (UPDATED, False), (AFTER, False)]
)
def test_a_row_is_compared_with_the_time_of_the_update(
    updated_at, created_at, expected
):
    assert admission.existed_before_pricing_update(created_at) is expected


def test_without_a_record_of_the_update_every_row_existed_before():
    with patch("tfc.utils.upgrade_time.migration_applied_at", return_value=None):
        assert admission.existed_before_pricing_update(AFTER) is True


def test_an_existing_organization_over_its_limit_is_copied(updated_at, billable, check):
    existing, fetch, detect, upload = _downloads()
    with _owner(BEFORE), existing, fetch, detect, upload as mock_upload:
        result = storage.convert_audio_url_to_s3_sync(
            "call-1", AUDIO_URL, provider="retell", project_id="proj-1"
        )

    # The size is what the caller meters.
    assert result == (COPY_URL, len(AUDIO))
    mock_upload.assert_called_once()
    check.assert_not_called()


def test_a_new_organization_over_its_limit_is_not_copied(updated_at, billable, check):
    existing, fetch, detect, upload = _downloads()
    with _owner(AFTER), existing, fetch as mock_fetch, detect, upload as mock_upload:
        result = storage.convert_audio_url_to_s3_sync(
            "call-1", AUDIO_URL, provider="retell", project_id="proj-1"
        )

    assert result == (AUDIO_URL, 0)
    mock_fetch.assert_not_called()
    mock_upload.assert_not_called()


def test_an_unavailable_check_refuses_only_a_new_organization(
    updated_at, billable, check
):
    check.side_effect = ConnectionError("redis")
    with _owner(BEFORE):
        admission.require_recording_rehost_admission("proj-1", amount=5)
    with _owner(AFTER), pytest.raises(RecordingRehostRefused) as refused:
        admission.require_recording_rehost_admission("proj-1", amount=5)

    assert refused.value.error_code == "BUDGET_CHECK_UNAVAILABLE"


def test_an_unreadable_owner_does_not_lose_the_recording(billable, check):
    with patch.object(
        admission, "_recording_owner", side_effect=OperationalError("down")
    ):
        admission.require_recording_rehost_admission("proj-1")

    check.assert_not_called()


def test_a_recording_without_an_owner_is_refused(billable, check):
    with (
        patch.object(admission, "_recording_owner", return_value=None),
        pytest.raises(RecordingRehostRefused),
    ):
        admission.require_recording_rehost_admission("proj-1")


def test_an_existing_copy_is_returned_without_asking_for_admission_sync():
    with (
        patch.object(storage, "_existing_rehosted_audio", return_value=(COPY_URL, 7)),
        patch.object(
            admission,
            "require_recording_rehost_admission",
            side_effect=RecordingRehostRefused("LIMIT_REACHED", "Budget reached"),
        ),
        patch.object(storage, "safe_fetch") as mock_fetch,
    ):
        result = storage.convert_audio_url_to_s3_sync(
            "call-1", AUDIO_URL, provider="retell", project_id="proj-1"
        )

    assert result == (COPY_URL, 7)
    mock_fetch.assert_not_called()


@pytest.mark.asyncio
async def test_an_existing_copy_is_returned_without_asking_for_admission_async():
    with (
        patch.object(storage, "_existing_rehosted_audio", return_value=(COPY_URL, 7)),
        patch.object(
            admission,
            "require_recording_rehost_admission",
            side_effect=RecordingRehostRefused("LIMIT_REACHED", "Budget reached"),
        ),
        patch.object(
            storage, "download_audio_from_url_async", new=AsyncMock()
        ) as mock_download,
    ):
        result = await storage.convert_audio_url_to_s3_async_with_size(
            "call-1", AUDIO_URL, provider="retell", project_id="proj-1"
        )

    assert result == (COPY_URL, 7)
    mock_download.assert_not_called()


@pytest.mark.django_db
class TestStoredOwners:
    @pytest.fixture
    def project(self, organization, workspace):
        from model_hub.models.ai_model import AIModel
        from tracer.models.project import Project

        return Project.objects.create(
            name="Voice calls",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )

    @staticmethod
    def _created(organization, created_at):
        type(organization).objects.filter(id=organization.id).update(
            created_at=created_at
        )

    def test_the_recorded_update_tells_a_new_organization(
        self, monkeypatch, billable, check, organization, project
    ):
        """Reads this database's own migration table, which holds the update."""
        monkeypatch.setattr(upgrade_time, "_applied", {})
        updated_at = upgrade_time.migration_applied_at(
            *admission.PRICING_UPDATE_MIGRATION
        )
        assert isinstance(updated_at, datetime)

        with pytest.raises(RecordingRehostRefused) as refused:
            admission.require_recording_rehost_admission(str(project.id))
        assert refused.value.error_code == REFUSED.error_code

        self._created(organization, updated_at - timedelta(seconds=1))
        admission.require_recording_rehost_admission(str(project.id))

    def test_the_age_of_the_projects_organization_decides(
        self, updated_at, billable, check, organization, project
    ):
        self._created(organization, BEFORE)
        admission.require_recording_rehost_admission(str(project.id))
        check.assert_not_called()

        self._created(organization, AFTER)
        with pytest.raises(RecordingRehostRefused):
            admission.require_recording_rehost_admission(str(project.id), amount=3)
        check.assert_called_once_with(str(organization.id), "observe_add", amount=3)

    def test_the_age_of_the_calls_organization_decides(
        self, updated_at, billable, check, organization, workspace
    ):
        from simulate.models import RunTest, Scenarios
        from simulate.models.test_execution import CallExecution, TestExecution

        run_test = RunTest.objects.create(
            name="Voice run", organization=organization, workspace=workspace
        )
        scenario = Scenarios.objects.create(
            name="Scenario",
            source="test",
            organization=organization,
            workspace=workspace,
        )
        call = CallExecution.objects.create(
            test_execution=TestExecution.objects.create(run_test=run_test),
            scenario=scenario,
        )

        self._created(organization, BEFORE)
        admission.require_recording_rehost_admission(
            None, call_execution_id=str(call.id)
        )
        check.assert_not_called()

        self._created(organization, AFTER)
        check.return_value = ALLOWED
        admission.require_recording_rehost_admission(
            None, call_execution_id=str(call.id)
        )
        check.assert_called_once_with(
            str(organization.id), "voice_recording_storage", amount=0
        )

    def test_a_deleted_project_is_refused_whatever_its_age(
        self, updated_at, billable, check, organization, project
    ):
        self._created(organization, BEFORE)
        type(project).objects.filter(id=project.id).update(deleted=True)

        with pytest.raises(RecordingRehostRefused):
            admission.require_recording_rehost_admission(str(project.id))
