"""Integration tests for own-bucket audio reads through real organizations.

Exercises dataset audio cell updates, row additions, prompt runners, and
evaluation runners against real Organization, Workspace, Project, and Dataset
records without stubbing organization lookups, asserting that own-bucket audio
reads reach the storage client by key only for the active request or dataset
organization. All records, keys, and audio bytes are synthetic.
"""

import base64
import io
import json
import uuid
import wave
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from ee.falcon_ai.agent import AgentLoop
from model_hub.models.ai_model import AIModel
from model_hub.models.api_key import ApiKey
from model_hub.models.choices import (
    CellStatus,
    DataTypeChoices,
    OwnerChoices,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric
from model_hub.models.run_prompt import RunPrompter
from model_hub.views.eval_runner import EvaluationRunner
from model_hub.views.run_prompt import LitellmAPIView, RunPrompts
from tfc.constants.api_calls import APICallStatusChoices
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils import storage as storage_module
from tfc.utils.ssrf_guard import SsrfResponse
from tracer.models.project import Project

pytestmark = pytest.mark.django_db(transaction=True)

PASSWORD = "testpassword123"
HOME_ORG_API_KEY = "synthetic-home-org-value"
ACTIVE_ORG_API_KEY = "synthetic-active-org-value"
STORAGE_BASE = "http://minio:9000"


def _synthetic_wav_bytes(seconds: float = 1.25) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(8000)
        wav_file.writeframes(b"\x01\x00" * int(8000 * seconds))
    return buf.getvalue()


WAV_BYTES = _synthetic_wav_bytes()


def _signed_in_client(user, organization, workspace):
    clear_workspace_context()
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": PASSWORD},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _create_audio_dataset(organization, workspace, user, label):
    dataset = Dataset.no_workspace_objects.create(
        name=f"audio-ds-{label}-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    audio_col = Column.no_workspace_objects.create(
        name="audio_clip",
        dataset=dataset,
        data_type=DataTypeChoices.AUDIO.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order = [str(audio_col.id)]
    dataset.save(update_fields=["column_order"])
    row = Row.no_workspace_objects.create(
        dataset=dataset,
        order=1,
    )
    cell = Cell.no_workspace_objects.create(
        dataset=dataset,
        row=row,
        column=audio_col,
        value=None,
    )
    return dataset, audio_col, row, cell


@pytest.fixture
def real_org_audio_env(monkeypatch):
    """Multi-org user whose home org differs from active request/dataset org."""
    clear_workspace_context()
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    monkeypatch.setenv("S3_ENDPOINT_URL", STORAGE_BASE)
    monkeypatch.setenv("MINIO_URL", "http://localhost:9005")
    monkeypatch.setenv("FALCON_MULTIMODAL_PROVIDER", "openai")
    monkeypatch.setenv("FALCON_MULTIMODAL_MODEL", "gpt-4o")
    monkeypatch.setattr("tfc.settings.settings.MINIO_URL", "http://localhost:9005")
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)
    monkeypatch.setattr("tfc.capabilities.service.is_configured", lambda: False)

    bucket = storage_module.UPLOAD_BUCKET_NAME
    storage_client = MagicMock()
    storage_client.get_object.side_effect = lambda _b, _k: io.BytesIO(WAV_BYTES)
    http_fetch = MagicMock()
    download_audio = MagicMock()

    monkeypatch.setattr(
        "tfc.utils.storage.get_storage_client",
        lambda: storage_client,
    )
    monkeypatch.setattr(
        "tfc.utils.storage.get_audio_duration",
        lambda data: 1.25 if data == WAV_BYTES else 0.0,
    )
    monkeypatch.setattr(
        "tfc.utils.storage._ensure_min_duration",
        lambda data, _seconds: data,
    )
    monkeypatch.setattr(
        "tfc.utils.storage.download_audio_from_url",
        download_audio,
    )
    monkeypatch.setattr(
        "agentic_eval.core.utils.functions.safe_fetch",
        http_fetch,
    )
    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.litellm_response.get_audio_duration",
        lambda data: 1.25 if data == WAV_BYTES else 0.0,
    )
    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.runprompt_handlers.utils.audio_processor.get_audio_duration",
        lambda data: 1.25 if data == WAV_BYTES else 0.0,
    )

    tag = uuid.uuid4().hex[:8]
    home_org = Organization.objects.create(
        name=f"Audio Home Org {tag}",
        ws_enabled=True,
    )
    active_org = Organization.objects.create(
        name=f"Audio Active Org {tag}",
        ws_enabled=True,
    )
    user = User.objects.create_user(
        email=f"audio-multi-org-{tag}@futureagi.com",
        password=PASSWORD,
        name="Synthetic Audio User",
        organization=home_org,
        organization_role=OrganizationRoles.OWNER,
    )
    home_mem, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=home_org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    active_mem, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=active_org,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    home_ws = Workspace.no_workspace_objects.create(
        name="Audio Home Workspace",
        organization=home_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    active_ws = Workspace.no_workspace_objects.create(
        name="Audio Active Workspace",
        organization=active_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=home_ws,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "organization_membership": home_mem,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=active_ws,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "organization_membership": active_mem,
            "is_active": True,
        },
    )

    ApiKey.no_workspace_objects.create(
        organization=home_org,
        workspace=home_ws,
        user=user,
        provider="openai",
        key=HOME_ORG_API_KEY,
    )
    ApiKey.no_workspace_objects.create(
        organization=active_org,
        workspace=active_ws,
        user=user,
        provider="openai",
        key=ACTIVE_ORG_API_KEY,
    )

    home_project = Project.no_workspace_objects.create(
        organization=home_org,
        workspace=home_ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM.value,
        name=f"home-project-{tag}",
        trace_type="observe",
    )
    active_project = Project.no_workspace_objects.create(
        organization=active_org,
        workspace=active_ws,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM.value,
        name=f"active-project-{tag}",
        trace_type="observe",
    )

    home_ds, home_col, home_row, home_cell = _create_audio_dataset(
        home_org,
        home_ws,
        user,
        "home",
    )
    active_ds, active_col, active_row, active_cell = _create_audio_dataset(
        active_org,
        active_ws,
        user,
        "active",
    )

    resource_logs = []

    def fake_resource_log(organization, *_args, workspace=None, **_kwargs):
        resource_logs.append({"org": organization, "workspace": workspace})
        return SimpleNamespace(
            id=uuid.uuid4(),
            status="created",
            save=MagicMock(),
        )

    api_logs = []

    def fake_api_log(organization, *_args, workspace=None, **_kwargs):
        api_logs.append({"org": organization, "workspace": workspace})
        return SimpleNamespace(
            id=uuid.uuid4(),
            config="{}",
            status=APICallStatusChoices.PROCESSING.value,
            save=MagicMock(),
        )

    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request",
        fake_resource_log,
    )
    monkeypatch.setattr(
        "model_hub.views.eval_runner.log_and_deduct_cost_for_api_request",
        fake_api_log,
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.log_and_deduct_cost_for_api_request",
        fake_api_log,
    )
    monkeypatch.setattr(
        "model_hub.views.run_prompt.log_and_deduct_cost_for_api_request",
        fake_api_log,
    )
    monkeypatch.setattr(
        EvaluationRunner,
        "get_few_shot_examples",
        lambda self, *a, **k: [],
    )
    monkeypatch.setattr(
        "model_hub.views.utils.evals.GroundTruthService.resolve_preview_examples",
        lambda **_kwargs: [],
    )

    call_id = uuid.uuid4()
    active_ds_key = f"audio/{active_ds.id}/{uuid.uuid4()}.wav"
    home_ds_key = f"audio/{home_ds.id}/{uuid.uuid4()}.wav"
    active_rec_key = f"call-recordings/{active_project.id}/vapi/{call_id}/stereo.wav"
    home_rec_key = f"call-recordings/{home_project.id}/vapi/{call_id}/stereo.wav"
    active_upload_key = f"tempcust/{active_org.id}/clip.wav"
    home_upload_key = f"tempcust/{home_org.id}/clip.wav"

    def storage_url(object_key: str) -> str:
        return f"{STORAGE_BASE}/{bucket}/{object_key}"

    yield SimpleNamespace(
        bucket=bucket,
        storage_client=storage_client,
        http_fetch=http_fetch,
        download_audio=download_audio,
        user=user,
        home_org=home_org,
        active_org=active_org,
        home_ws=home_ws,
        active_ws=active_ws,
        home_project=home_project,
        active_project=active_project,
        home_ds=home_ds,
        home_col=home_col,
        home_row=home_row,
        home_cell=home_cell,
        active_ds=active_ds,
        active_col=active_col,
        active_row=active_row,
        active_cell=active_cell,
        active_ds_key=active_ds_key,
        home_ds_key=home_ds_key,
        active_rec_key=active_rec_key,
        home_rec_key=home_rec_key,
        active_upload_key=active_upload_key,
        home_upload_key=home_upload_key,
        storage_url=storage_url,
        resource_logs=resource_logs,
        api_logs=api_logs,
    )
    clear_workspace_context()


def test_update_cell_value_view_reads_own_bucket_audio_for_real_dataset_org(
    real_org_audio_env,
):
    """UpdateCellValueView reads active-org keys and refuses user home-org keys."""
    env = real_org_audio_env
    client = _signed_in_client(env.user, env.active_org, env.active_ws)
    endpoint = f"/model-hub/develops/{env.active_ds.id}/update_cell_value/"

    try:
        for own_key in (
            env.active_ds_key,
            env.active_rec_key,
            # A simulated call's recording kept under the organization, and
            # generated speech, which names no organization.
            f"call-recordings/{env.active_org.id}/{uuid.uuid4()}/1_recording.mp3",
            f"tempcust/{uuid.uuid4()}.mp3",
        ):
            env.storage_client.get_object.reset_mock()
            own_url = env.storage_url(own_key)
            resp = client.post(
                endpoint,
                {
                    "row_id": str(env.active_row.id),
                    "column_id": str(env.active_col.id),
                    "new_value": own_url,
                },
                format="json",
            )
            assert resp.status_code == status.HTTP_200_OK, resp.content
            env.storage_client.get_object.assert_called_once_with(
                env.bucket,
                own_key,
            )
            env.active_cell.refresh_from_db()
            assert env.active_cell.value == own_url
            assert env.active_cell.status == CellStatus.PASS.value
            assert env.active_cell.column_metadata == {
                "audio_duration_seconds": 1.25,
            }

        # A legacy cell with dataset=None still resolves org from the dataset row.
        unlinked_row = Row.no_workspace_objects.create(
            dataset=env.active_ds,
            order=2,
        )
        unlinked_cell = Cell.no_workspace_objects.create(
            dataset=None,
            row=unlinked_row,
            column=env.active_col,
            value=None,
        )
        env.storage_client.get_object.reset_mock()
        upload_url = env.storage_url(env.active_upload_key)
        unlinked_resp = client.post(
            endpoint,
            {
                "row_id": str(unlinked_row.id),
                "column_id": str(env.active_col.id),
                "new_value": upload_url,
            },
            format="json",
        )
        assert unlinked_resp.status_code == status.HTTP_200_OK, unlinked_resp.content
        env.storage_client.get_object.assert_called_once_with(
            env.bucket,
            env.active_upload_key,
        )
        unlinked_cell.refresh_from_db()
        assert unlinked_cell.value == upload_url

        # Keys owned by user.organization (home_org) are refused before get_object.
        for home_key in (
            env.home_ds_key,
            env.home_rec_key,
            env.home_upload_key,
            f"call-recordings/{env.home_org.id}/{uuid.uuid4()}/1_recording.mp3",
        ):
            env.storage_client.get_object.reset_mock()
            refused_resp = client.post(
                endpoint,
                {
                    "row_id": str(unlinked_row.id),
                    "column_id": str(env.active_col.id),
                    "new_value": env.storage_url(home_key),
                },
                format="json",
            )
            assert refused_resp.status_code == status.HTTP_400_BAD_REQUEST
            env.storage_client.get_object.assert_not_called()
            unlinked_cell.refresh_from_db()
            assert unlinked_cell.value == upload_url
            assert unlinked_cell.status == CellStatus.PASS.value
    finally:
        clear_workspace_context()

    env.http_fetch.assert_not_called()
    env.download_audio.assert_not_called()


def test_add_data_rows_view_reads_own_bucket_audio_for_real_dataset_org(
    real_org_audio_env,
):
    """AddDataRowsView reads active-org own-bucket audio and refuses home-org keys."""
    env = real_org_audio_env
    client = _signed_in_client(env.user, env.active_org, env.active_ws)
    endpoint = f"/model-hub/develops/{env.active_ds.id}/add_rows/"

    def add_row_payload(audio_url: str) -> dict:
        cell_item = {"column_name": "audio_clip", "value": audio_url}
        return {"rows": [{"cells": [cell_item]}]}

    base_qs = Cell.no_workspace_objects.filter(
        dataset=env.active_ds,
        column=env.active_col,
    )

    try:
        own_url = env.storage_url(env.active_ds_key)
        resp = client.post(
            endpoint,
            add_row_payload(own_url),
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        env.storage_client.get_object.assert_called_once_with(
            env.bucket,
            env.active_ds_key,
        )
        added_cells = list(base_qs.exclude(id=env.active_cell.id))
        assert len(added_cells) == 1
        assert added_cells[0].value == own_url
        assert added_cells[0].column_metadata == {"audio_duration_seconds": 1.25}
        assert env.resource_logs[-1]["org"].id == env.active_org.id

        env.storage_client.get_object.reset_mock()
        refused_resp = client.post(
            endpoint,
            add_row_payload(env.storage_url(env.home_ds_key)),
            format="json",
        )
        assert refused_resp.status_code == status.HTTP_200_OK, refused_resp.content
        env.storage_client.get_object.assert_not_called()
        excluded_ids = [env.active_cell.id, added_cells[0].id]
        refused_cell = base_qs.exclude(id__in=excluded_ids).get()
        assert refused_cell.value == ""
        assert refused_cell.column_metadata == {}
    finally:
        clear_workspace_context()

    env.http_fetch.assert_not_called()
    env.download_audio.assert_not_called()


def test_a_provider_recording_is_read_by_its_link_in_all_three_places(
    real_org_audio_env,
):
    """An older recording filed under the voice provider's call id is given to
    the judge, put into a dataset and attached to a prompt by its link, never
    with our credentials; one filed under another organization's id or project
    is refused in each place, though its link would answer."""
    from ee.evals.llm.agent_evaluator.evaluator import _build_openai_media_blocks

    env = real_org_audio_env
    env.download_audio.return_value = WAV_BYTES
    env.http_fetch.return_value = SsrfResponse(
        200, {"Content-Type": "audio/wav"}, WAV_BYTES, "https://bucket.example.test/"
    )
    client = _signed_in_client(env.user, env.active_org, env.active_ws)

    def link_to(owner: object) -> str:
        host = f"https://{env.bucket}.s3.us-east-1.amazonaws.com"
        return f"{host}/call-recordings/{owner}/{uuid.uuid4()}.mp3"

    def judge(link: str) -> bytes:
        (block,) = _build_openai_media_blocks(
            [link], {link: "audio"}, organization_id=str(env.active_org.id)
        )
        return base64.b64decode(block["input_audio"]["data"])

    def dataset_cell(link: str) -> str:
        cells = Cell.no_workspace_objects.filter(column=env.active_col)
        before = list(cells.values_list("id", flat=True))
        resp = client.post(
            f"/model-hub/develops/{env.active_ds.id}/add_rows/",
            {"rows": [{"cells": [{"column_name": "audio_clip", "value": link}]}]},
            format="json",
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        return cells.exclude(id__in=before).get().value

    def prompt_audio(link: str) -> str | None:
        resp = client.post(
            "/model-hub/upload-file/", {"type": "audio", "links": [link]}, format="json"
        )
        assert resp.status_code == status.HTTP_200_OK, resp.content
        (uploaded,) = resp.json()["result"]
        return uploaded["url"]

    try:
        for provider_call in (uuid.uuid4(), "call_0f0f0f0f0f0f0f0f"):
            link = link_to(provider_call)
            assert judge(link) == WAV_BYTES
            assert dataset_cell(link) == link
            assert prompt_audio(link) == link
            assert env.http_fetch.call_args.args == (link,)
            by_link = call(link, allow_storage_address=True)
            assert env.download_audio.call_args_list == [by_link, by_link]
            env.download_audio.reset_mock()
            env.http_fetch.reset_mock()

        for owner in (env.home_org.id, env.home_project.id):
            link = link_to(owner)
            with pytest.raises(MediaNotAccessibleError):
                judge(link)
            assert dataset_cell(link) == ""
            assert prompt_audio(link) is None
    finally:
        clear_workspace_context()

    env.http_fetch.assert_not_called()
    env.download_audio.assert_not_called()
    env.storage_client.get_object.assert_not_called()


@pytest.mark.parametrize("use_new_handlers", [False, True])
def test_prompt_runners_drive_real_request_and_dataset_orgs_to_storage_read(
    real_org_audio_env,
    monkeypatch,
    use_new_handlers,
):
    """LitellmAPIView and RunPrompts drive real orgs through to get_object."""
    env = real_org_audio_env
    monkeypatch.setenv(
        "USE_NEW_RUNPROMPT_HANDLERS",
        "true" if use_new_handlers else "false",
    )
    monkeypatch.setattr(
        "model_hub.views.run_prompt.handle_media",
        lambda item, _model: item,
    )

    transcriptions = []

    def fake_transcription(**kwargs):
        transcriptions.append(
            {
                "api_key": kwargs.get("api_key"),
                "bytes": kwargs["file"].read(),
            }
        )
        return SimpleNamespace(text="transcribed greeting")

    monkeypatch.setattr("litellm.transcription", fake_transcription)

    prompt_col = Column.no_workspace_objects.create(
        name="transcript_out",
        dataset=env.active_ds,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
    )
    request = SimpleNamespace(
        organization=env.active_org,
        user=env.user,
    )

    def audio_messages(audio_url: str) -> list[dict]:
        part = {"type": "audio_url", "audio_url": {"url": audio_url}}
        return [{"role": "user", "content": [part]}]

    # 1. Request-driven prompt runner (request.organization != user.organization).
    clear_workspace_context()
    env.storage_client.get_object.reset_mock()
    LitellmAPIView().process_row(
        env.active_row,
        {
            "model": "whisper-1",
            "messages": audio_messages(env.storage_url(env.active_rec_key)),
        },
        env.active_ds,
        prompt_col,
        request,
    )
    env.storage_client.get_object.assert_called_once_with(
        env.bucket,
        env.active_rec_key,
    )
    assert len(transcriptions) == 1
    assert transcriptions[0]["api_key"] == ACTIVE_ORG_API_KEY
    assert transcriptions[0]["bytes"] == WAV_BYTES
    cell = Cell.no_workspace_objects.get(
        dataset=env.active_ds,
        column=prompt_col,
        row=env.active_row,
    )
    assert cell.status == CellStatus.PASS.value
    assert cell.value == "transcribed greeting"

    # Request-driven runner refuses audio belonging to user.organization (home_org).
    env.storage_client.get_object.reset_mock()
    transcriptions.clear()
    LitellmAPIView().process_row(
        env.active_row,
        {
            "model": "whisper-1",
            "messages": audio_messages(env.storage_url(env.home_rec_key)),
        },
        env.active_ds,
        prompt_col,
        request,
    )
    env.storage_client.get_object.assert_not_called()
    assert transcriptions == []
    cell.refresh_from_db()
    assert cell.status == CellStatus.ERROR.value

    # 2. Dataset-backed RunPrompts worker runner (RunPrompter.organization).
    prompter_ok = RunPrompter.no_workspace_objects.create(
        name=f"stt-ok-{uuid.uuid4().hex[:8]}",
        dataset=env.active_ds,
        organization=env.active_org,
        workspace=env.active_ws,
        model="whisper-1",
        messages=audio_messages(env.storage_url(env.active_ds_key)),
    )
    worker_col = Column.no_workspace_objects.create(
        name="worker_transcript",
        dataset=env.active_ds,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
        source_id=str(prompter_ok.id),
    )
    env.storage_client.get_object.reset_mock()
    transcriptions.clear()
    runner_ok = RunPrompts(prompter_ok.id)
    runner_ok.load_run_prompt_id()
    runner_ok.is_editing = False
    runner_ok.process_row(env.active_row, worker_col)

    env.storage_client.get_object.assert_called_once_with(
        env.bucket,
        env.active_ds_key,
    )
    assert len(transcriptions) == 1
    assert transcriptions[0]["api_key"] == ACTIVE_ORG_API_KEY
    assert transcriptions[0]["bytes"] == WAV_BYTES
    worker_cell = Cell.no_workspace_objects.get(
        dataset=env.active_ds,
        column=worker_col,
        row=env.active_row,
    )
    assert worker_cell.status == CellStatus.PASS.value
    assert worker_cell.value == "transcribed greeting"

    prompter_refused = RunPrompter.no_workspace_objects.create(
        name=f"stt-refused-{uuid.uuid4().hex[:8]}",
        dataset=env.active_ds,
        organization=env.active_org,
        workspace=env.active_ws,
        model="whisper-1",
        messages=audio_messages(env.storage_url(env.home_ds_key)),
    )
    refused_col = Column.no_workspace_objects.create(
        name="worker_refused",
        dataset=env.active_ds,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
        source_id=str(prompter_refused.id),
    )
    env.storage_client.get_object.reset_mock()
    transcriptions.clear()
    runner_refused = RunPrompts(prompter_refused.id)
    runner_refused.load_run_prompt_id()
    runner_refused.is_editing = False
    runner_refused.process_row(env.active_row, refused_col)

    env.storage_client.get_object.assert_not_called()
    assert transcriptions == []
    refused_worker_cell = Cell.no_workspace_objects.get(
        dataset=env.active_ds,
        column=refused_col,
        row=env.active_row,
    )
    assert refused_worker_cell.status == CellStatus.ERROR.value
    env.http_fetch.assert_not_called()
    env.download_audio.assert_not_called()


def test_eval_runners_drive_real_request_and_dataset_orgs_to_storage_read(
    real_org_audio_env,
    monkeypatch,
):
    """PreviewRunEvalView and EvaluationRunner drive real orgs to get_object."""
    env = real_org_audio_env

    agent_runs = []

    async def fake_agent_run(self, *args, **kwargs):
        agent_runs.append({"file_images": kwargs.get("file_images")})
        verdict = json.dumps({"result": "Pass", "explanation": "clear audio"})
        self.final_turn_content = verdict
        return {
            "content": verdict,
            "tool_calls": [],
            "input_tokens": 8,
            "output_tokens": 4,
            "finish_reason": "stop",
        }

    monkeypatch.setattr(AgentLoop, "run", fake_agent_run)

    # System template has organization=None so only request/dataset org can authorize.
    system_template = EvalTemplate.no_workspace_objects.create(
        name=f"voice-system-{uuid.uuid4().hex[:8]}",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
        eval_type="agent",
        config={
            "eval_type_id": "AgentEvaluator",
            "output": "Pass/Fail",
            "required_keys": ["input_audio"],
            "rule_prompt": "Verify greeting in {{input_audio}}",
            "agent_mode": "quick",
        },
        criteria="Verify greeting in {{input_audio}}",
        model="gpt-4o",
        visible_ui=True,
    )

    # 1. Request-driven PreviewRunEvalView (HTTP X-Organization-ID = active_org).
    env.active_cell.value = env.storage_url(env.active_rec_key)
    env.active_cell.status = CellStatus.PASS.value
    env.active_cell.save(update_fields=["value", "status"])

    client = _signed_in_client(env.user, env.active_org, env.active_ws)
    preview_url = f"/model-hub/develops/{env.active_ds.id}/preview_run_eval/"
    preview_payload = {
        "template_id": str(system_template.id),
        "model": "gpt-4o",
        "config": {"mapping": {"input_audio": str(env.active_col.id)}},
    }
    try:
        env.storage_client.get_object.reset_mock()
        env.api_logs.clear()
        agent_runs.clear()
        ok_resp = client.post(preview_url, preview_payload, format="json")
        assert ok_resp.status_code == status.HTTP_200_OK, ok_resp.content
        ok_items = ok_resp.data["result"]["responses"]
        assert len(ok_items) == 1
        assert ok_items[0]["output"] == "Passed"
        assert ok_items[0]["reason"] == "clear audio"
        env.storage_client.get_object.assert_called_once_with(
            env.bucket,
            env.active_rec_key,
        )
        assert env.api_logs[-1]["org"].id == env.active_org.id
        assert len(agent_runs) == 1
        name, preview_block = agent_runs[0]["file_images"]
        assert name["type"] == "text" and name["text"].startswith("Input ")
        assert preview_block["type"] == "input_audio"
        assert base64.b64decode(preview_block["input_audio"]["data"]) == WAV_BYTES

        # Preview refuses audio belonging to user.organization (home_org).
        env.active_cell.value = env.storage_url(env.home_rec_key)
        env.active_cell.save(update_fields=["value"])
        env.storage_client.get_object.reset_mock()
        agent_runs.clear()
        refused_resp = client.post(preview_url, preview_payload, format="json")
        assert refused_resp.status_code == status.HTTP_200_OK, refused_resp.content
        refused_items = refused_resp.data["result"]["responses"]
        assert len(refused_items) == 1
        assert "output" not in refused_items[0]
        env.storage_client.get_object.assert_not_called()
        assert agent_runs == []
    finally:
        clear_workspace_context()

    # 2. Dataset-driven EvaluationRunner (organization=None on template and metric).
    metric = UserEvalMetric.no_workspace_objects.create(
        name=f"voice-metric-{uuid.uuid4().hex[:8]}",
        organization=None,
        workspace=None,
        template=system_template,
        dataset=env.active_ds,
        config={"mapping": {"input_audio": str(env.active_col.id)}},
        model="gpt-4o",
    )
    eval_col = Column.no_workspace_objects.create(
        name="voice_verdict",
        dataset=env.active_ds,
        data_type=DataTypeChoices.BOOLEAN.value,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
    )

    env.active_cell.value = env.storage_url(env.active_ds_key)
    env.active_cell.save(update_fields=["value"])
    env.storage_client.get_object.reset_mock()
    agent_runs.clear()

    runner = EvaluationRunner(
        user_eval_metric_id=metric.id,
        column=eval_col,
        is_only_eval=True,
    )
    runner.run_evaluation_for_row(env.active_row.id)

    assert runner.organization_id == env.active_org.id
    env.storage_client.get_object.assert_called_once_with(
        env.bucket,
        env.active_ds_key,
    )
    assert len(agent_runs) == 1
    _name, runner_block = agent_runs[0]["file_images"]
    assert runner_block["type"] == "input_audio"
    assert base64.b64decode(runner_block["input_audio"]["data"]) == WAV_BYTES
    eval_cell = Cell.no_workspace_objects.get(
        dataset=env.active_ds,
        column=eval_col,
        row=env.active_row,
    )
    assert eval_cell.status == CellStatus.PASS.value
    assert eval_cell.value == "Passed"

    env.active_cell.value = env.storage_url(env.home_ds_key)
    env.active_cell.save(update_fields=["value"])
    env.storage_client.get_object.reset_mock()
    agent_runs.clear()

    refused_runner = EvaluationRunner(
        user_eval_metric_id=metric.id,
        column=eval_col,
        is_only_eval=True,
    )
    refused_runner.run_evaluation_for_row(env.active_row.id)

    env.storage_client.get_object.assert_not_called()
    assert agent_runs == []
    eval_cell.refresh_from_db()
    assert eval_cell.status == CellStatus.ERROR.value
    env.http_fetch.assert_not_called()
    env.download_audio.assert_not_called()
