"""The agent judge reads a self-hosted MinIO recording by key, for its org only.

A voice simulation on the self-hosted stack binds its call recording as an
object URL on the storage endpoint. The evaluator reads that object with the
storage client for the evaluator's organization; another organization's
evaluator reports the input as not accessible. Keys and bytes are synthetic;
no connection is opened.
"""

from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from ee.evals.llm.agent_evaluator.evaluator import _build_openai_media_blocks

BUCKET = "fi-content-dev"
ORG = "33333333-3333-4333-8333-333333333333"
OTHER_ORG = "44444444-4444-4444-8444-444444444444"
PROJECT = "55555555-5555-4555-8555-555555555555"
CALL = "9e9e9e9e-9e9e-4e9e-8e9e-9e9e9e9e9e9e"
AUDIO = b"synthetic-audio"
RECORDING_KEY = f"call-recordings/{PROJECT}/{CALL}.mp3"
RECORDING = f"http://minio:9000/{BUCKET}/{RECORDING_KEY}"


@pytest.fixture
def storage(monkeypatch):
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://minio:9000")
    monkeypatch.setenv("MINIO_URL", "http://localhost:9005")
    monkeypatch.setattr("tfc.settings.settings.MINIO_URL", "http://localhost:9005")
    client = MagicMock()
    client.get_object.return_value.read.side_effect = [AUDIO, b""]
    with (
        patch("tfc.utils.storage.UPLOAD_BUCKET_NAME", BUCKET),
        patch("tfc.utils.storage.get_storage_client", return_value=client),
        patch(
            "tfc.utils.storage._organization_of_project",
            side_effect={PROJECT: ORG}.get,
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
    ):
        yield MagicMock(client=client, open_pool=open_pool)


def test_the_judge_gets_the_minio_recording_of_its_own_org(storage):
    url_types = {RECORDING: "audio"}

    (block,) = _build_openai_media_blocks([RECORDING], url_types, organization_id=ORG)

    assert block["type"] == "input_audio"
    assert block["input_audio"]["format"] == "mp3"
    storage.client.get_object.assert_called_once_with(BUCKET, RECORDING_KEY)
    storage.open_pool.assert_not_called()


@pytest.mark.parametrize("organization", [OTHER_ORG, None])
def test_another_or_no_org_gets_the_input_reported_as_not_accessible(
    storage, organization
):
    with pytest.raises(MediaNotAccessibleError):
        _build_openai_media_blocks(
            [RECORDING], {RECORDING: "audio"}, organization_id=organization
        )

    storage.client.get_object.assert_not_called()
    storage.open_pool.assert_not_called()
