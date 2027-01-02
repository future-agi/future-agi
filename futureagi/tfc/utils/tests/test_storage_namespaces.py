"""Which namespaces of the upload bucket the audio readers take as input.

Each media namespace is read for its owner's organization, and, as before,
when no organization is known. Every other namespace, private or not, is not
read. Ids and bytes are synthetic.
"""

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tfc.utils.storage import (
    _MEDIA_NAMESPACES,
    OwnStorageAudioRefused,
    audio_bytes_from_url_or_base64,
    own_storage_audio_refused,
    own_storage_key_of_other_org,
)
from tfc.utils.storage_client import PRIVATE_PREFIXES

ORG = "33333333-3333-4333-8333-333333333333"
OTHER_ORG = "44444444-4444-4444-8444-444444444444"
PROJECT = "11111111-1111-4111-8111-111111111111"
OTHER_PROJECT = "22222222-2222-4222-8222-222222222222"
DATASET = "5a5a5a5a-5a5a-4a5a-8a5a-5a5a5a5a5a5a"
OTHER_DATASET = "5b5b5b5b-5b5b-4b5b-8b5b-5b5b5b5b5b5b"
CALL = "6a6a6a6a-6a6a-4a6a-8a6a-6a6a6a6a6a6a"
OTHER_CALL = "6b6b6b6b-6b6b-4b6b-8b6b-6b6b6b6b6b6b"
# An id no project, dataset or call has.
UNKNOWN = "7c7c7c7c-7c7c-4c7c-8c7c-7c7c7c7c7c7c"
JOB = "8d8d8d8d-8d8d-4d8d-8d8d-8d8d8d8d8d8d"
UPLOAD = "9e9e9e9e-9e9e-4e9e-8e9e-9e9e9e9e9e9e"
DIGEST = "0f" * 32
BUCKET = "fi-content-dev"
OWN = f"http://minio:9000/{BUCKET}/"
AUDIO = b"synthetic-audio"
# The organization of each project, dataset and simulated call stored.
PROJECT_ORGS: dict[str, str] = {PROJECT: ORG, OTHER_PROJECT: OTHER_ORG}
DATASET_ORGS: dict[str, str] = {DATASET: ORG, OTHER_DATASET: OTHER_ORG}
CALL_ORGS: dict[str, str] = {CALL: ORG, OTHER_CALL: OTHER_ORG}

# One key of ORG's in each media namespace, as its writer names it.
OWN_ORG_MEDIA: dict[tuple[str, ...], str] = {
    # tfc.utils.storage upload_key_prefix (uploads, generated audio).
    ("tempcust",): f"tempcust/{ORG}/{UPLOAD}.mp3",
    ("tempaudio",): f"tempaudio/{ORG}/{UPLOAD}.mp3",
    # simulate.temporal.utils.async_storage (rehosted recordings).
    ("call-recordings",): f"call-recordings/{PROJECT}/vapi/call-1/stereo.mp3",
    # simulate.services.hosted_harness_ingestion (hosted harness recordings).
    ("alk-harness",): f"alk-harness/{ORG}/{JOB}/{DIGEST}",
    # simulate.services.alk_simulate_ingestion (recordings of an SDK run).
    ("alk-sim", "recordings"): f"alk-sim/recordings/{CALL}/combined/{DIGEST}.wav",
    # model_hub dataset audio cells (file_upload, develop_dataset, hugginface).
    ("audio",): f"audio/{DATASET}/{UPLOAD}",
}
# Keys written before keys named an owner: still read with an organization.
UNOWNED: tuple[str, ...] = (
    f"tempcust/{UPLOAD}.mp3",
    f"tempaudio/{UPLOAD}",
    f"call-recordings/{UNKNOWN}/1700000000_stereo.mp3",
    "call-recordings/unknown-project/vapi/call-1/recording.mp3",
)
# Media keys that are not ORG's.
OTHER_ORG_MEDIA: tuple[str, ...] = (
    f"tempcust/{OTHER_ORG}/{UPLOAD}.mp3",
    f"tempaudio/{OTHER_ORG}/{UPLOAD}.mp3",
    f"call-recordings/{OTHER_PROJECT}/vapi/call-1/stereo.mp3",
    f"alk-harness/{OTHER_ORG}/{JOB}/{DIGEST}",
    f"alk-sim/recordings/{OTHER_CALL}/combined/{DIGEST}.wav",
    f"audio/{OTHER_DATASET}/{UPLOAD}",
    # Where every key names its owner: an owner no row has, or no owner.
    f"alk-sim/recordings/{UNKNOWN}/combined/{DIGEST}.wav",
    f"audio/{UNKNOWN}/{UPLOAD}",
    f"alk-harness/job-1/{DIGEST}",
    f"alk-harness/{DIGEST}",
    "audio/synthetic.wav",
)
# Keys the audio readers never take: private namespaces, other features'
# files, and namespaces no writer uses.
NOT_MEDIA: tuple[str, ...] = (
    *(f"{prefix}{ORG}/{UPLOAD}.mp3" for prefix in PRIVATE_PREFIXES),
    # Design documents (audio among them) of another organization and of the
    # reader's own: private inputs of a harness design, not evaluation media.
    f"harness-design-documents/{OTHER_ORG}/{UPLOAD}.mp3",
    f"harness-design-documents/{ORG}/{UPLOAD}.wav",
    f"knowledge-base/{UPLOAD}/notes.pdf",
    f"compare/{UPLOAD}/page_1.json",
    f"datasets/{ORG}/{UPLOAD}/notes.csv",
    f"documents/{DATASET}/{UPLOAD}",
    f"images/{DATASET}/{UPLOAD}",
    f"falcon-ai/{ORG}/{UPLOAD}/notes.png",
    f"harness-customizations/{ORG}/{JOB}/{DIGEST}.tar.gz",
    f"environment-contracts/{ORG}/{UPLOAD}/{UPLOAD}.json",
    f"insights-evidence/{UPLOAD}/unit.json.gz",
    f"alk-sim/{CALL}/combined/{DIGEST}.wav",
    "calls/recording.mp3",
    f"{ORG}/{UPLOAD}.mp3",
)


@pytest.fixture
def storage() -> Iterator[SimpleNamespace]:
    """The upload bucket at OWN, holding synthetic audio under every key, and
    owner lookups answered from PROJECT_ORGS, DATASET_ORGS and CALL_ORGS."""

    def get_object(bucket: str, key: str) -> MagicMock:
        response: MagicMock = MagicMock()
        response.read.side_effect = [AUDIO, b""]
        return response

    client: MagicMock = MagicMock()
    client.get_object.side_effect = get_object
    lookups: SimpleNamespace = SimpleNamespace(
        project=MagicMock(side_effect=PROJECT_ORGS.get),
        dataset=MagicMock(side_effect=DATASET_ORGS.get),
        call=MagicMock(side_effect=CALL_ORGS.get),
    )
    with (
        patch.dict("os.environ", {"S3_ENDPOINT_URL": "http://minio:9000"}),
        patch("tfc.utils.storage.UPLOAD_BUCKET_NAME", BUCKET),
        patch("tfc.utils.storage.get_storage_client", return_value=client),
        patch("tfc.utils.storage._organization_of_project", lookups.project),
        patch("tfc.utils.storage._organization_of_dataset", lookups.dataset),
        patch("tfc.utils.storage._organization_of_call", lookups.call),
        # Padding short clips needs the audio extra; nothing here is padded.
        patch("tfc.utils.storage._ensure_min_duration", lambda audio, _: audio),
        patch("tfc.utils.storage._ssrf_safe_get") as safe_get,
        patch("tfc.utils.storage.download_audio_from_url") as download,
    ):
        yield SimpleNamespace(
            client=client, lookups=lookups, safe_get=safe_get, download=download
        )


def _read(key: str, organization_id: str | None) -> bytes:
    return audio_bytes_from_url_or_base64(
        f"{OWN}{key}",
        min_duration_seconds=None,
        pad_silence=False,
        organization_id=organization_id,
    )


def _assert_nothing_read(storage: SimpleNamespace) -> None:
    storage.client.get_object.assert_not_called()
    storage.safe_get.assert_not_called()
    storage.download.assert_not_called()


def test_each_media_namespace_has_a_key_here_and_none_is_private():
    assert set(OWN_ORG_MEDIA) == set(_MEDIA_NAMESPACES)
    for namespace in _MEDIA_NAMESPACES:
        prefix: str = "/".join(namespace) + "/"
        assert not prefix.startswith(PRIVATE_PREFIXES), prefix


@pytest.mark.parametrize("key", list(OWN_ORG_MEDIA.values()))
def test_a_media_key_of_the_readers_organization_is_read(storage, key):
    assert _read(key, ORG) == AUDIO
    storage.client.get_object.assert_called_once_with(BUCKET, key)
    storage.safe_get.assert_not_called()
    storage.download.assert_not_called()


@pytest.mark.parametrize("key", [*OTHER_ORG_MEDIA, *UNOWNED])
def test_a_media_key_of_another_organization_is_refused_before_any_read(storage, key):
    with pytest.raises(ValueError):
        _read(key, ORG)
    _assert_nothing_read(storage)


# A simulated call's recording in each form its writers give it, with ORG's id
# and OTHER_ORG's id for the segment that names the owner.
@pytest.mark.parametrize(
    ("form", "own", "other"),
    [
        # LiveKit and Vapi: under the organization, whatever call follows.
        (f"call-recordings/{{}}/{CALL}/1700000000_recording.mp3", ORG, OTHER_ORG),
        # Vapi, Retell and Bland, for an agent with no project.
        ("call-recordings/unknown-project/vapi/{}/v1-recording.wav", CALL, OTHER_CALL),
        # Under the call, when the writer knew no organization.
        ("call-recordings/{}/1700000000_recording.mp3", CALL, OTHER_CALL),
    ],
)
def test_a_call_recording_is_read_only_for_the_calls_organization(
    storage, form, own, other
):
    for key, reader in (
        (form.format(own), OTHER_ORG),
        (form.format(other), ORG),
        (form.format(UNKNOWN), ORG),
    ):
        with pytest.raises(OwnStorageAudioRefused):
            _read(key, reader)
    _assert_nothing_read(storage)

    assert _read(form.format(own), ORG) == AUDIO
    storage.client.get_object.assert_called_once_with(BUCKET, form.format(own))


@pytest.mark.parametrize("key", [*OWN_ORG_MEDIA.values(), *UNOWNED, *OTHER_ORG_MEDIA])
def test_a_media_key_is_read_as_before_when_no_organization_is_known(storage, key):
    assert _read(key, None) == AUDIO
    storage.client.get_object.assert_called_once_with(BUCKET, key)
    storage.lookups.project.assert_not_called()
    storage.lookups.dataset.assert_not_called()
    storage.lookups.call.assert_not_called()


@pytest.mark.parametrize("organization_id", [ORG, None])
@pytest.mark.parametrize("key", NOT_MEDIA)
def test_a_key_in_no_media_namespace_is_never_read(storage, key, organization_id):
    with pytest.raises(ValueError):
        _read(key, organization_id)
    _assert_nothing_read(storage)


@pytest.mark.parametrize("prefix", PRIVATE_PREFIXES)
def test_every_private_namespace_is_refused(prefix):
    for organization_id in (ORG, None):
        key: str = f"{prefix}{ORG}/{UPLOAD}.mp3"
        assert own_storage_audio_refused(key, organization_id), key


@pytest.mark.parametrize("organization_id", [ORG, None])
@pytest.mark.parametrize("key", ["/".join(name) for name in _MEDIA_NAMESPACES])
def test_an_object_named_as_a_namespace_is_in_none(storage, key, organization_id):
    # ``tempcust`` or ``alk-sim/recordings`` at the bucket's root: no segment
    # follows the namespace, so it is not a media key.
    assert own_storage_audio_refused(key, organization_id)
    with pytest.raises(OwnStorageAudioRefused):
        _read(key, organization_id)
    _assert_nothing_read(storage)


# --------------------------------------------------------------------------- #
# The readers' own call sites: each still reads its organization's audio.
# --------------------------------------------------------------------------- #
class _Sent(Exception):
    """Raised where a transcription would call its provider."""


def _run_prompt(key: str) -> SimpleNamespace:
    """A run of ORG's whose input audio is the object at ``key``."""
    return SimpleNamespace(
        model="whisper-1",
        organization_id=ORG,
        _get_input_audio_from_messages=lambda: f"{OWN}{key}",
    )


def test_litellm_transcription_reads_its_organizations_audio(storage):
    from agentic_eval.core_evals.run_prompt import litellm_response

    key: str = OWN_ORG_MEDIA[("call-recordings",)]
    with (
        patch.object(litellm_response, "detect_audio_format", return_value="mp3"),
        patch.object(
            litellm_response,
            "audio_credential_kwargs",
            return_value={"api_key": "synthetic"},
        ),
        patch.object(litellm_response.litellm, "transcription", side_effect=_Sent),
    ):
        with pytest.raises(_Sent):
            litellm_response.RunPrompt._transcription_response(
                _run_prompt(key), 0.0, "synthetic"
            )
        storage.client.get_object.assert_called_once_with(BUCKET, key)

        with pytest.raises(ValueError):
            litellm_response.RunPrompt._transcription_response(
                _run_prompt(OTHER_ORG_MEDIA[2]), 0.0, "synthetic"
            )
    storage.client.get_object.assert_called_once_with(BUCKET, key)


def test_deepgram_transcription_reads_its_organizations_audio(storage):
    from agentic_eval.core_evals.run_prompt.other_services import deepgram_response
    from tfc.utils.media_tools import MediaToolUnavailable

    key: str = OWN_ORG_MEDIA[("alk-sim", "recordings")]
    unavailable: MediaToolUnavailable = MediaToolUnavailable("synthetic decoding")
    # Conversion is where a read stops here.
    with patch.object(deepgram_response, "require_ffmpeg", side_effect=unavailable):
        with pytest.raises(MediaToolUnavailable):
            deepgram_response._load_and_convert_audio(_run_prompt(key))
        storage.client.get_object.assert_called_once_with(BUCKET, key)

        # A refused read gives its own reason; the URL is not handed on to
        # conversion as if it were audio.
        with pytest.raises(OwnStorageAudioRefused) as refused:
            deepgram_response._load_and_convert_audio(_run_prompt(OTHER_ORG_MEDIA[4]))
    assert str(refused.value) == "Audio file is not available to this organization"
    storage.client.get_object.assert_called_once_with(BUCKET, key)


def test_elevenlabs_transcription_reads_its_organizations_audio(storage):
    from agentic_eval.core_evals.run_prompt.other_services import (
        elevenlabs_response,
    )

    key: str = OWN_ORG_MEDIA[("tempaudio",)]
    sdk: SimpleNamespace = SimpleNamespace(ElevenLabs=MagicMock(side_effect=_Sent))
    with patch("tfc.utils.lazy_extras.load_extra", return_value=sdk):
        with pytest.raises(_Sent):
            elevenlabs_response.elevenlabs_transcription_response(
                _run_prompt(key), 0.0, "synthetic"
            )
        storage.client.get_object.assert_called_once_with(BUCKET, key)

        with pytest.raises(ValueError):
            elevenlabs_response.elevenlabs_transcription_response(
                _run_prompt(OTHER_ORG_MEDIA[1]), 0.0, "synthetic"
            )
    storage.client.get_object.assert_called_once_with(BUCKET, key)
    sdk.ElevenLabs.assert_called_once()


def test_speech_to_text_reads_its_organizations_audio(storage):
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import (
        audio_processor,
    )

    key: str = OWN_ORG_MEDIA[("alk-harness",)]
    with patch.object(audio_processor, "detect_audio_format", return_value="mp3"):
        audio, extension = audio_processor.AudioProcessor.normalize_audio_for_stt(
            f"{OWN}{key}", organization_id=ORG
        )
    assert (audio, extension) == (AUDIO, "mp3")
    storage.client.get_object.assert_called_once_with(BUCKET, key)

    with pytest.raises(ValueError):
        audio_processor.AudioProcessor.normalize_audio_for_stt(
            f"{OWN}{OTHER_ORG_MEDIA[0]}", organization_id=ORG
        )
    storage.client.get_object.assert_called_once_with(BUCKET, key)


def test_standard_stt_handler_forwards_context_organization_id(storage):
    from agentic_eval.core_evals.run_prompt.runprompt_handlers import (
        ModelHandlerContext,
    )
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.handlers.stt_handler import (
        StandardSTTHandler,
    )
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils import (
        audio_processor,
    )

    own_key: str = OWN_ORG_MEDIA[("alk-harness",)]
    context = ModelHandlerContext(
        model="whisper-1",
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "input_audio", "input_audio": {"data": f"{OWN}{own_key}"}}
                ],
            }
        ],
        organization_id=ORG,
        api_key="synthetic-key",
        provider="openai",
    )
    handler = StandardSTTHandler(context)
    handler._adapter = SimpleNamespace(
        _get_input_audio_from_messages=lambda: f"{OWN}{own_key}"
    )
    with (
        patch.object(audio_processor, "detect_audio_format", return_value="mp3"),
        patch(
            "litellm.transcription", return_value=SimpleNamespace(text="ok")
        ) as transcribe,
    ):
        handler._execute_transcription("synthetic-key")
    storage.client.get_object.assert_called_once_with(BUCKET, own_key)
    transcribe.assert_called_once()

    other_context = ModelHandlerContext(
        model="whisper-1",
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_audio",
                        "input_audio": {"data": f"{OWN}{OTHER_ORG_MEDIA[0]}"},
                    }
                ],
            }
        ],
        organization_id=ORG,
        api_key="synthetic-key",
        provider="openai",
    )
    other_handler = StandardSTTHandler(other_context)
    other_handler._adapter = SimpleNamespace(
        _get_input_audio_from_messages=lambda: f"{OWN}{OTHER_ORG_MEDIA[0]}"
    )
    with (
        patch.object(audio_processor, "detect_audio_format", return_value="mp3"),
        patch("litellm.transcription") as transcribe_blocked,
        pytest.raises(ValueError),
    ):
        other_handler._execute_transcription("synthetic-key")
    storage.client.get_object.assert_called_once_with(BUCKET, own_key)
    transcribe_blocked.assert_not_called()


@pytest.mark.parametrize(
    ("preprocessor", "error"),
    [
        ("dead_air_detection", "_dead_air_error"),
        ("audio_signal_metrics", "_audio_metrics_error"),
    ],
)
def test_audio_evaluations_read_a_recording(storage, preprocessor, error):
    from evaluations.engine.preprocessing import preprocess_inputs

    key: str = OWN_ORG_MEDIA[("call-recordings",)]
    out: dict = preprocess_inputs(
        preprocessor, {"input_audio": f"{OWN}{key}"}, organization_id=ORG
    )
    # The synthetic bytes may not decode; what matters is that they were read.
    assert not str(out.get(error, "")).startswith("Could not load audio")
    storage.client.get_object.assert_called_once_with(BUCKET, key)

    design: str = f"harness-design-documents/{ORG}/{UPLOAD}.mp3"
    out = preprocess_inputs(
        preprocessor, {"input_audio": f"{OWN}{design}"}, organization_id=ORG
    )
    assert str(out.get(error, "")).startswith("Could not load audio")
    storage.client.get_object.assert_called_once_with(BUCKET, key)


class _Decoded(Exception):
    """Raised where the localizers start decoding what they read."""


def test_call_audio_localization_reads_the_call_recording(storage):
    conversation_audio = pytest.importorskip("ee.evals.localizer.conversation_audio")
    turns: list[dict] = [
        {"speaker_role": "assistant", "start_time": 0.0, "end_time": 1.0},
    ]
    key: str = OWN_ORG_MEDIA[("alk-sim", "recordings")]
    with (
        patch.object(conversation_audio, "require_ffmpeg"),
        patch("pydub.AudioSegment.from_file", side_effect=_Decoded),
    ):
        with pytest.raises(_Decoded):
            conversation_audio.create_utterance_segments(f"{OWN}{key}", turns)
        storage.client.get_object.assert_called_once_with(BUCKET, key)

        design: str = f"harness-design-documents/{ORG}/{UPLOAD}.mp3"
        with pytest.raises(ValueError):
            conversation_audio.create_utterance_segments(f"{OWN}{design}", turns)
    storage.client.get_object.assert_called_once_with(BUCKET, key)


def test_audio_localization_reads_the_evaluated_audio(storage):
    error_localizer = pytest.importorskip("ee.evals.localizer.error_localizer")
    from tfc.utils.media_tools import MediaToolUnavailable

    key: str = OWN_ORG_MEDIA[("audio",)]
    unavailable: MediaToolUnavailable = MediaToolUnavailable("synthetic decoding")
    with patch.object(error_localizer, "require_ffmpeg", side_effect=unavailable):
        # Read first; decoding is where this stops.
        with pytest.raises(MediaToolUnavailable):
            error_localizer._create_audio_segments(f"{OWN}{key}")
        storage.client.get_object.assert_called_once_with(BUCKET, key)

        # Refused before any read: no segments.
        design: str = f"harness-design-documents/{ORG}/{UPLOAD}.mp3"
        assert error_localizer._create_audio_segments(f"{OWN}{design}") == {}
    storage.client.get_object.assert_called_once_with(BUCKET, key)


# --------------------------------------------------------------------------- #
# The readers that pass no organization, each through its own entry point,
# with the key shapes they are handed: each still reads them.
# --------------------------------------------------------------------------- #
def _assert_read_without_owner_lookups(storage: SimpleNamespace, key: str) -> None:
    storage.client.get_object.assert_called_once_with(BUCKET, key)
    storage.safe_get.assert_not_called()
    storage.download.assert_not_called()
    storage.lookups.project.assert_not_called()
    storage.lookups.dataset.assert_not_called()
    storage.lookups.call.assert_not_called()


# The audio segments the localizers cut and store: tempaudio/<uuid>
# (conversation_audio and error_localizer upload_audio_to_s3 object_key).
@pytest.mark.parametrize("key", [f"tempaudio/{UPLOAD}"])
def test_call_audio_localization_reads_its_segment_audio(storage, key):
    conversation_audio = pytest.importorskip("ee.evals.localizer.conversation_audio")
    turns: list[dict] = [
        {"speaker_role": "assistant", "start_time": 0.0, "end_time": 1.0},
    ]
    with (
        patch.object(conversation_audio, "require_ffmpeg"),
        patch("pydub.AudioSegment.from_file", side_effect=_Decoded),
        pytest.raises(_Decoded),
    ):
        # create_utterance_segments reads before decoding, with no organization.
        conversation_audio.create_utterance_segments(f"{OWN}{key}", turns)
    _assert_read_without_owner_lookups(storage, key)


# Evaluated audio the error localizer is given: its own stored segments
# (tempaudio/<uuid>) and uploads written before keys named an organization
# (tempcust/<uuid>, with or without an extension).
@pytest.mark.parametrize(
    "key", [f"tempaudio/{UPLOAD}", f"tempcust/{UPLOAD}", f"tempcust/{UPLOAD}.mp3"]
)
def test_audio_localization_reads_audio_it_is_given(storage, key):
    error_localizer = pytest.importorskip("ee.evals.localizer.error_localizer")
    from tfc.utils.media_tools import MediaToolUnavailable

    unavailable: MediaToolUnavailable = MediaToolUnavailable("synthetic decoding")
    with (
        patch.object(error_localizer, "require_ffmpeg", side_effect=unavailable),
        pytest.raises(MediaToolUnavailable),
    ):
        # _create_audio_segments reads first, with no organization.
        error_localizer._create_audio_segments(f"{OWN}{key}")
    _assert_read_without_owner_lookups(storage, key)


# The recordings and uploads the audio evaluations score: a call recording
# kept under its call (call-recordings/<call>/<file>, the LiveKit and Vapi
# writers) and an upload under its organization (tempcust/<org>/<uuid>.<ext>).
@pytest.mark.parametrize(
    "key",
    [
        f"call-recordings/{CALL}/1700000000_recording.mp3",
        f"tempcust/{ORG}/{UPLOAD}.mp3",
    ],
)
@pytest.mark.parametrize(
    ("preprocessor", "error"),
    [
        ("dead_air_detection", "_dead_air_error"),
        ("audio_signal_metrics", "_audio_metrics_error"),
    ],
)
def test_audio_evaluations_read_the_audio_they_score(storage, key, preprocessor, error):
    from evaluations.engine.preprocessing import preprocess_inputs

    out: dict = preprocess_inputs(
        preprocessor, {"input_audio": f"{OWN}{key}"}, organization_id=ORG
    )
    # The synthetic bytes may not decode; what matters is that they were read.
    assert not str(out.get(error, "")).startswith("Could not load audio")
    storage.client.get_object.assert_called_once_with(BUCKET, key)
    storage.safe_get.assert_not_called()
    storage.download.assert_not_called()
    if key.startswith("call-recordings/"):
        storage.lookups.call.assert_called_with(CALL)


# --------------------------------------------------------------------------- #
# Owner lookups against the database.
# --------------------------------------------------------------------------- #
@pytest.mark.django_db
def test_a_dataset_names_its_organization_even_once_deleted():
    from accounts.models import Organization
    from model_hub.models.develop_dataset import Dataset

    reader: Organization = Organization.objects.create(name="Synthetic reader org")
    owner: Organization = Organization.objects.create(name="Synthetic owner org")
    dataset: Dataset = Dataset.objects.create(
        name="synthetic-audio", organization=owner
    )
    Dataset._base_manager.filter(id=dataset.id).update(deleted=True)

    key: str = f"audio/{dataset.id}/{UPLOAD}"
    assert own_storage_key_of_other_org(key, reader.id)
    assert not own_storage_key_of_other_org(key, owner.id)
    # A dataset id no dataset has is not the reader's.
    assert own_storage_key_of_other_org(f"audio/{UNKNOWN}/{UPLOAD}", owner.id)
