"""The agent judge reads a self-hosted MinIO recording by key, for its org only.

A voice simulation on the self-hosted stack binds its call recording as an
object URL on the storage endpoint. The evaluator reads that object with the
storage client for the evaluator's organization; another organization's
evaluator reports the input as not accessible. Media stored under a key that
names no organization is downloaded by its link on hosted storage and read by
key on the self-hosted stack. Keys and bytes are synthetic; no connection is
opened.
"""

import base64
import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core_evals.fi_utils.exceptions import MediaNotAccessibleError
from ee.evals.llm.agent_evaluator.evaluator import (
    AgentEvaluator,
    _build_openai_media_blocks,
)
from tfc.utils.ssrf_guard import SsrfResponse
from tfc.utils.storage import OwnStorageAudioRefused

BUCKET = "fi-content-dev"
ORG = "33333333-3333-4333-8333-333333333333"
OTHER_ORG = "44444444-4444-4444-8444-444444444444"
PROJECT = "55555555-5555-4555-8555-555555555555"
OTHER_PROJECT = "66666666-6666-4666-8666-666666666666"
CALL = "9e9e9e9e-9e9e-4e9e-8e9e-9e9e9e9e9e9e"
AUDIO = b"synthetic-audio"
RECORDING_KEY = f"call-recordings/{PROJECT}/{CALL}.mp3"
RECORDING = f"http://minio:9000/{BUCKET}/{RECORDING_KEY}"
OTHER_RECORDING_KEY = f"call-recordings/{OTHER_PROJECT}/{CALL}.mp3"
OTHER_RECORDING = f"http://minio:9000/{BUCKET}/{OTHER_RECORDING_KEY}"
# The same recording in the platform's own bucket on hosted S3.
HOSTED = f"https://{BUCKET}.s3.amazonaws.com/{RECORDING_KEY}"


class _CapturedEvaluator:
    """Stands in for the evaluator class: keeps the config it is built with."""

    cost = {"total_cost": 0}
    token_usage: dict = {}

    def __init__(self, **kwargs):
        self.kwargs = kwargs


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
            side_effect={PROJECT: ORG, OTHER_PROJECT: OTHER_ORG}.get,
        ),
        patch("tfc.utils.storage._organization_of_call", side_effect={}.get),
        patch(
            "tfc.utils.storage._organization_exists",
            side_effect={ORG, OTHER_ORG}.__contains__,
        ),
        patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool,
        # Stand-ins for the FFmpeg conversion and the silence padding, which
        # need audio tools: each marks the bytes it returns.
        patch("tfc.utils.storage._is_mp3_bytes", return_value=True),
        patch(
            "tfc.utils.storage.convert_to_mp3",
            side_effect=lambda data: (b"mp3:" + data, "mp3"),
        ) as to_mp3,
        patch(
            "tfc.utils.storage._ensure_min_duration",
            side_effect=lambda data, seconds: b"padded:" + data,
        ) as pad,
    ):
        yield MagicMock(client=client, open_pool=open_pool, to_mp3=to_mp3, pad=pad)


def _protect_audio(url, organization):
    from ee.protect.helper import ProtectHelper

    messages = ProtectHelper.build_messages(
        "toxicity", [url], ["audio"], is_flash=False, organization_id=organization
    )
    (audio,) = [
        block for block in messages[0]["content"] if block["type"] == "input_audio"
    ]
    return audio["input_audio"]


def test_protect_reads_the_callers_own_minio_recording_by_key(storage):
    """Protect's audio input in the platform's own bucket is read by key for
    the caller's organization and padded like a download; another
    organization's recording is not read."""
    from ee.protect.helper import ProtectHelper

    audio = _protect_audio(RECORDING, ORG)

    # An MP3 key is not converted again; it is padded to the minimum length.
    assert base64.b64decode(audio["data"]) == b"padded:" + AUDIO
    assert audio["format"] == "mp3"
    storage.to_mp3.assert_not_called()
    storage.pad.assert_called_once_with(AUDIO, 1.0)
    storage.client.get_object.assert_called_once_with(BUCKET, RECORDING_KEY)
    with pytest.raises(OwnStorageAudioRefused):
        ProtectHelper.build_messages(
            "toxicity",
            [OTHER_RECORDING],
            ["audio"],
            is_flash=False,
            organization_id=ORG,
        )
    storage.client.get_object.assert_called_once()
    storage.open_pool.assert_not_called()


def test_protect_converts_an_own_wav_recording_to_mp3(storage):
    """A WAV recording read by key is converted to MP3 before it is labelled
    as MP3, as a downloaded one is."""
    wav = f"http://minio:9000/{BUCKET}/call-recordings/{PROJECT}/{CALL}.wav"

    with patch("tfc.utils.storage._is_mp3_bytes", return_value=False):
        audio = _protect_audio(wav, ORG)

    assert base64.b64decode(audio["data"]) == b"padded:mp3:" + AUDIO
    assert audio["format"] == "mp3"
    storage.to_mp3.assert_called_once_with(AUDIO)
    storage.open_pool.assert_not_called()


@pytest.mark.django_db
def test_a_system_voice_template_reads_the_requesting_orgs_recording(storage):
    """A system template has no organization. Built for a request, the
    evaluator takes the request's organization, so it reads that
    organization's own recording and still turns another's away; with no
    request organization there is none to read for."""
    from accounts.models.organization import Organization
    from accounts.models.user import User
    from accounts.models.workspace import Workspace
    from evaluations.engine.instance import create_eval_instance
    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate
    from tfc.constants.roles import OrganizationRoles

    tag = uuid.uuid4().hex[:8]
    org = Organization.objects.create(id=ORG, name=f"voice-org-{tag}")
    user = User.objects.create_user(
        email=f"voice-{tag}@example.invalid",
        password="testpassword123",
        name="Voice tester",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    Workspace.objects.create(
        name=f"voice-ws-{tag}",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"voice-system-{tag}",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
        eval_type="agent",
        config={
            "eval_type_id": "AgentEvaluator",
            "output": "choices",
            "required_keys": ["input_audio"],
            "rule_prompt": "Is the caller greeted? {{input_audio}}",
        },
        criteria="Is the caller greeted? {{input_audio}}",
        choices=["Yes", "No"],
        choice_scores={"Yes": 1.0, "No": 0.0},
        model="turing_large",
    )

    built, _ = create_eval_instance(_CapturedEvaluator, template, organization_id=ORG)
    organization_id = built.kwargs["organization_id"]
    assert organization_id == ORG

    (block,) = _build_openai_media_blocks(
        [RECORDING], {RECORDING: "audio"}, organization_id=organization_id
    )
    assert block["type"] == "input_audio"
    storage.client.get_object.assert_called_once_with(BUCKET, RECORDING_KEY)
    with pytest.raises(MediaNotAccessibleError):
        _build_openai_media_blocks(
            [OTHER_RECORDING], {OTHER_RECORDING: "audio"}, organization_id=ORG
        )
    storage.client.get_object.assert_called_once()

    # Built with no request organization, the system template has none.
    built, _ = create_eval_instance(_CapturedEvaluator, template)
    assert built.kwargs["organization_id"] is None
    storage.open_pool.assert_not_called()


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


# Media on hosted storage whose key names no organization: speech and an image
# that a prompt column generated, two images of one list cell.
HOSTED_BUCKET = f"https://{BUCKET}.s3.us-east-1.amazonaws.com"
DATASET = "a1a1a1a1-a1a1-4a1a-8a1a-a1a1a1a1a1a1"
SPEECH = f"{HOSTED_BUCKET}/tempcust/{CALL}.mp3"
PICTURE = f"{HOSTED_BUCKET}/tempcust/{CALL}.png"
LISTED = [f"{HOSTED_BUCKET}/images/{DATASET}/{image}" for image in (CALL, PROJECT)]
# An older call recording, filed under the voice provider's own call id, and
# one filed under another organization's id.
PROVIDER_RECORDING = f"{HOSTED_BUCKET}/call-recordings/{CALL}/{DATASET}.mp3"
OTHER_ORG_RECORDING = f"{HOSTED_BUCKET}/call-recordings/{OTHER_ORG}/{DATASET}.mp3"
PNG = b"\x89PNG\r\n\x1a\n"
PNG_BLOCK = {
    "type": "image_url",
    "image_url": {"url": f"data:image/png;base64,{base64.b64encode(PNG).decode()}"},
}
SPEECH_BLOCK = {
    "type": "input_audio",
    "input_audio": {"data": base64.b64encode(AUDIO).decode(), "format": "mp3"},
}


@pytest.fixture
def bucket_links(storage):
    """Our hosted bucket answers its links, with the type of each object."""
    objects = {
        **dict.fromkeys(
            (SPEECH, PROVIDER_RECORDING, OTHER_ORG_RECORDING), ("audio/mpeg", AUDIO)
        ),
        **dict.fromkeys((PICTURE, *LISTED), ("image/png", PNG)),
    }

    def guarded_fetch(url, **kwargs):
        content_type, body = objects[url]
        return SsrfResponse(200, {"Content-Type": content_type}, body, url)

    with patch("agentic_eval.core.utils.functions.safe_fetch", guarded_fetch):
        yield storage


def _judge_blocks(inputs):
    """The media the judge is sent for ``inputs``, found and read as in a run."""
    kept = {}
    urls, url_types, url_to_key = AgentEvaluator.detect_eval_media(
        inputs, raise_on_unfetchable=True, kept_media=kept, organization_id=ORG
    )
    return _build_openai_media_blocks(
        urls, url_types, url_to_key, kept_media=kept, organization_id=ORG
    )


def test_the_judge_gets_speech_and_images_a_prompt_column_generated(bucket_links):
    blocks = _judge_blocks({"speech": SPEECH, "picture": PICTURE})

    assert blocks == [SPEECH_BLOCK, PNG_BLOCK]
    bucket_links.client.get_object.assert_not_called()


def test_the_judge_gets_a_provider_recording_by_its_link(bucket_links):
    assert _judge_blocks({"call": PROVIDER_RECORDING}) == [SPEECH_BLOCK]
    # Filed under another organization's id, it is not read, though its link
    # would answer.
    with pytest.raises(MediaNotAccessibleError):
        _judge_blocks({"call": OTHER_ORG_RECORDING})
    bucket_links.client.get_object.assert_not_called()


def test_the_judge_gets_generated_media_on_the_self_hosted_stack(storage, monkeypatch):
    """Its links are on the storage endpoint, which the URL guard refuses, so
    the media is read with the storage client."""
    monkeypatch.setattr("tfc.utils.storage_client.STORAGE_BACKEND", "minio")
    link = f"http://localhost:9005/{BUCKET}/tempcust/{CALL}"
    storage.client.get_object.return_value.read.side_effect = [AUDIO, b"", PNG, b""]

    blocks = _judge_blocks({"speech": f"{link}.mp3", "picture": f"{link}.png"})

    assert blocks == [SPEECH_BLOCK, PNG_BLOCK]
    storage.open_pool.assert_not_called()


# An image column of a dataset holds a link to an object without an ending.
CELL = f"http://localhost:9005/{BUCKET}/images/{DATASET}/{CALL}"


@pytest.mark.parametrize(
    ("value", "pictures"),
    [(CELL, 1), ([CELL, f"{CELL}2"], 2), (json.dumps([CELL, f"{CELL}2"]), 2)],
    ids=["one", "list", "stored list"],
)
def test_the_judge_gets_an_image_column_of_the_self_hosted_stack(
    storage, monkeypatch, value, pictures
):
    """Its link is refused by the URL guard, so nothing knew that it is a picture: the
    judge was sent the link alone, and gave a verdict."""
    monkeypatch.setattr("tfc.utils.storage_client.STORAGE_BACKEND", "minio")
    storage.client.get_object.return_value.read.side_effect = [PNG, b""] * 9

    assert _judge_blocks({"picture": value}) == [PNG_BLOCK] * pictures
    storage.open_pool.assert_not_called()


@pytest.mark.parametrize("value", [CELL, [CELL]], ids=["one", "list"])
def test_no_verdict_on_an_image_column_that_cannot_be_read(storage, monkeypatch, value):
    monkeypatch.setattr("tfc.utils.storage_client.STORAGE_BACKEND", "minio")
    storage.client.get_object.side_effect = OSError("the store is down")

    with pytest.raises(MediaNotAccessibleError, match="for 'picture'"):
        _judge_blocks({"picture": value})


def test_the_recording_of_another_organization_is_refused_by_name(storage):
    with pytest.raises(MediaNotAccessibleError, match="for 'call'"):
        _judge_blocks({"call": OTHER_RECORDING.removesuffix(".mp3")})

    storage.client.get_object.assert_not_called()


# A list cell reaches the evaluator as a list or as its stored JSON text.
@pytest.mark.parametrize("value", [LISTED, json.dumps(LISTED)])
def test_the_judge_gets_every_image_of_a_list_cell(bucket_links, value):
    assert _judge_blocks({"pictures": value}) == [PNG_BLOCK, PNG_BLOCK]
    bucket_links.client.get_object.assert_not_called()


def test_the_error_localizer_gets_a_single_dataset_image(bucket_links):
    """It builds its blocks from the known types, so no sniff kept the image."""
    _, blocks = AgentEvaluator.build_eval_input_blocks(
        "",
        {"picture": LISTED[0]},
        input_types={"picture": "image"},
        tag_keys=True,
        organization_id=ORG,
    )

    assert blocks == [
        {"type": "text", "text": "<picture>"},
        PNG_BLOCK,
        {"type": "text", "text": "</picture>"},
    ]
    bucket_links.client.get_object.assert_not_called()


@pytest.mark.django_db
def test_an_org_template_keeps_its_workspace_unless_the_request_names_one():
    """Built for its own organization with no workspace in the request, an
    organization's template keeps its workspace, so tool lookups stay in it;
    a workspace the request names is used instead."""
    from accounts.models.organization import Organization
    from accounts.models.user import User
    from accounts.models.workspace import Workspace
    from evaluations.engine.instance import create_eval_instance
    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate
    from tfc.constants.roles import OrganizationRoles

    tag = uuid.uuid4().hex[:8]
    org = Organization.objects.create(id=ORG, name=f"tools-org-{tag}")
    user = User.objects.create_user(
        email=f"tools-{tag}@example.invalid",
        password="testpassword123",
        name="Tools tester",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    workspace, other = (
        Workspace.objects.create(
            name=f"tools-ws-{name}-{tag}",
            organization=org,
            is_default=name == "home",
            is_active=True,
            created_by=user,
        )
        for name in ("home", "other")
    )
    template = EvalTemplate.no_workspace_objects.create(
        name=f"tools-template-{tag}",
        organization=org,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="agent",
        config={
            "eval_type_id": "AgentEvaluator",
            "output": "choices",
            "required_keys": ["input"],
            "rule_prompt": "Is the answer polite? {{input}}",
        },
        criteria="Is the answer polite? {{input}}",
        choices=["Yes", "No"],
        choice_scores={"Yes": 1.0, "No": 0.0},
        model="turing_large",
    )

    built, _ = create_eval_instance(_CapturedEvaluator, template, organization_id=ORG)
    assert built.kwargs["organization_id"] == ORG
    assert built.kwargs["workspace_id"] == str(workspace.id)

    built, _ = create_eval_instance(
        _CapturedEvaluator, template, organization_id=ORG, workspace_id=str(other.id)
    )
    assert built.kwargs["workspace_id"] == str(other.id)


@pytest.mark.django_db
def test_a_deterministic_template_is_built_with_the_requests_organization():
    """A built-in deterministic (Protect) template keeps the request's
    organization, so its audio in the platform's own bucket is read for it;
    with no request organization it gets none."""
    from evaluations.engine.instance import create_eval_instance
    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate

    template = EvalTemplate.no_workspace_objects.create(
        name=f"protect-system-{uuid.uuid4().hex[:8]}",
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
        eval_type="llm",
        config={
            "eval_type_id": "DeterministicEvaluator",
            "output": "choices",
            "required_keys": ["input"],
        },
        criteria="Is the audio toxic? {{input}}",
        choices=["toxic", "non-toxic"],
        model="turing_large",
    )

    built, _ = create_eval_instance(_CapturedEvaluator, template, organization_id=ORG)
    assert built.kwargs["organization_id"] == ORG

    built, _ = create_eval_instance(_CapturedEvaluator, template)
    assert built.kwargs.get("organization_id") is None


def test_protect_mode_builds_its_model_client_for_the_requests_org():
    """Protect and Protect Flash build their model client with the request's
    organization, which their audio reads use."""
    from ee.evals.futureagi.eval_deterministic import evaluator as deterministic

    evaluator = SimpleNamespace(
        _validate_protect_input_types=lambda: None,
        _resolve_protect_metric=lambda eval_name, call_type: "toxicity",
        temperature=0.0,
        max_tokens=16,
        kwargs={"organization_id": ORG},
    )
    with patch.object(deterministic, "LLM") as client:
        client.return_value._get_completion_content.return_value = {"choices": []}
        for call_type in ("protect", "protect_flash"):
            deterministic.DeterministicEvaluator._run_protect_mode(
                evaluator, {}, "Toxicity", call_type
            )

    assert [call.kwargs["org_id"] for call in client.call_args_list] == [ORG, ORG]


def test_protect_reads_a_hosted_s3_recording_of_the_requests_org(storage):
    audio = _protect_audio(HOSTED, ORG)

    assert base64.b64decode(audio["data"]) == b"padded:" + AUDIO
    storage.client.get_object.assert_called_once_with(BUCKET, RECORDING_KEY)
    storage.open_pool.assert_not_called()


def _transcriber(organization):
    """The model client's transcription with its real audio read, and a
    stand-in for the speech-to-text provider."""
    from agentic_eval.core.llm.llm import LLM

    client = SimpleNamespace(org_id=organization)
    client._process_audio_input = lambda audio: LLM._process_audio_input(client, audio)
    client._try_groq_transcription = lambda audio_bytes: f"heard {len(audio_bytes)}"
    return lambda url: LLM.transcribe_audio(client, url)


def test_flash_transcribes_a_hosted_s3_recording_of_the_requests_org(storage):
    text = _transcriber(ORG)(HOSTED)

    assert text == f"heard {len(b'padded:' + AUDIO)}"
    storage.client.get_object.assert_called_once_with(BUCKET, RECORDING_KEY)


@pytest.mark.parametrize("organization", [OTHER_ORG, None])
def test_flash_reports_a_refused_recording_as_an_error_not_text(storage, organization):
    """A recording in the platform's own bucket that the organization may not
    read stops the evaluation; it is never graded as stand-in text."""
    with pytest.raises(OwnStorageAudioRefused):
        _transcriber(organization)(HOSTED)

    storage.client.get_object.assert_not_called()
    storage.open_pool.assert_not_called()
