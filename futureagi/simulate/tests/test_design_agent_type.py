"""A design's agent type is decided by the builder: unset at creation, recorded on completion."""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from simulate.models import HostedHarnessConversation, HostedHarnessJob
from simulate.serializers.harness_release import HarnessDesignRequestSerializer
from simulate.services import harness_designs as designs
from simulate.services.harness_environment import agent_type, eval_modality
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job


def _design_job(organization, key, modality):
    payload = designs.design_payload(
        organization, name="desk", requirements="", modality=modality
    )
    job, _ = create_hosted_job(organization, payload, idempotency_key=key)
    return job


@pytest.mark.django_db
@pytest.mark.parametrize("given,stored", [(None, None), ("voice", "voice")])
def test_modality_is_stored_as_given(organization, given, stored):
    job = _design_job(organization, f"m-{given}", given)
    assert job.payload["metadata"]["design"]["modality"] == stored


def test_request_modality_is_optional_and_nullable():
    base = {"name": "A", "requirements": "r", "idempotency_key": "k"}
    for extra, expected in (
        ({}, None),
        ({"modality": None}, None),
        ({"modality": "voice"}, "voice"),
    ):
        s = HarnessDesignRequestSerializer(data={**base, **extra})
        assert s.is_valid(), s.errors
        assert s.validated_data["modality"] == expected
    assert not HarnessDesignRequestSerializer(
        data={**base, "modality": "browser"}
    ).is_valid()


@pytest.mark.django_db
@pytest.mark.parametrize("modality", [None, "voice"])
def test_continuing_keeps_the_modality(organization, monkeypatch, modality):
    job = _design_job(organization, f"c-{modality}", modality)
    job.state = HostedHarnessJob.State.FAILED
    job.failure = {"code": "design_waiting"}
    job.save(update_fields=["state", "failure"])
    HostedHarnessConversation.no_workspace_objects.update_or_create(
        job=job,
        defaults={
            "organization": organization,
            "latest_workspace_object_key": "checkpoints/x",
        },
    )
    payload = designs.continued_payload(organization, job)
    assert payload["metadata"]["design"]["modality"] == modality


@pytest.mark.django_db
def test_an_undecided_design_has_no_guessed_type(organization):
    job = _design_job(organization, "undecided", None)
    assert job.payload["metadata"]["design"]["modality"] is None
    assert agent_type(job) is None
    assert (
        eval_modality(job) == "text"
    )  # no crash; evals need a decided type to offer voice
    decided = _design_job(organization, "decided", "voice")
    assert agent_type(decided) == "voice" and eval_modality(decided) == "voice"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "written,before,after",
    [
        ({"modality": "voice"}, None, "voice"),
        ({"modality": "chat"}, "voice", "chat"),
        ({"modality": "browser"}, "voice", "voice"),
        ({}, None, None),
    ],
)
def test_complete_design_records_the_approved_type(
    organization, tmp_path, monkeypatch, written, before, after
):
    job = _design_job(organization, f"done-{before}-{after}-{len(written)}", before)
    attempt = SimpleNamespace(
        id=uuid4(), job_id=job.id, attempt_number=job.current_attempt_number
    )
    (tmp_path / "result.json").write_text(
        json.dumps({"status": "completed", "attempt_id": str(attempt.id), **written})
    )
    environment = SimpleNamespace(id=uuid4(), digest="d", name="e")
    suite = SimpleNamespace(id=uuid4(), digest="d", name="s", personas=[1])
    monkeypatch.setattr(
        designs, "register_release", lambda *a, **k: (environment, suite)
    )
    monkeypatch.setattr(designs, "_expected_design", lambda *a: None)
    monkeypatch.setattr(designs, "design_world_outputs", lambda *a, **k: [])
    monkeypatch.setattr(
        designs.HarnessEnvironmentRelease.no_workspace_objects,
        "select_related",
        lambda *a: SimpleNamespace(get=lambda **k: None),
    )
    finished = designs.complete_design(attempt, tmp_path)
    finished.refresh_from_db()
    assert finished.state == HostedHarnessJob.State.COMPLETED
    assert finished.payload["metadata"]["design"]["modality"] == after


@pytest.mark.django_db
def test_complete_design_keeps_real_and_integer_samples_apart(
    organization, tmp_path, monkeypatch
):
    job = _design_job(organization, "done-numbers", None)
    attempt = SimpleNamespace(
        id=uuid4(), job_id=job.id, attempt_number=job.current_attempt_number
    )
    (tmp_path / "result.json").write_text(
        json.dumps({"status": "completed", "attempt_id": str(attempt.id)})
    )
    sample = [[1e16, 10**16, -1.5e18, "1e+16", 1e300]]
    # The world output a sealed design adds, under the id design_world_outputs
    # gives it.
    world = [
        {
            "id": "release-environment",
            "kind": "environment",
            "title": "World",
            "data": {"tables": [{"name": "n", "sample": sample}]},
        }
    ]
    environment = SimpleNamespace(id=uuid4(), digest="d", name="e")
    suite = SimpleNamespace(id=uuid4(), digest="d", name="s", personas=[1])
    monkeypatch.setattr(
        designs, "register_release", lambda *a, **k: (environment, suite)
    )
    monkeypatch.setattr(designs, "_expected_design", lambda *a: None)
    monkeypatch.setattr(designs, "design_world_outputs", lambda *a, **k: world)
    monkeypatch.setattr(
        designs.HarnessEnvironmentRelease.no_workspace_objects,
        "select_related",
        lambda *a: SimpleNamespace(get=lambda **k: None),
    )
    finished = designs.complete_design(attempt, tmp_path)
    # The caller keeps the Python values it passed in, not the cache encoding.
    assert finished.stage_outputs[-1]["data"]["tables"][0]["sample"] == sample
    finished.refresh_from_db()
    (stored,) = finished.stage_outputs[-1]["data"]["tables"][0]["sample"]
    # Every value is kept exactly.
    assert json.loads(json.dumps(stored), parse_float=Decimal) == json.loads(
        json.dumps(sample[0]), parse_float=Decimal
    )
    # Where a REAL shares its JSON integer form with a signed 64-bit INTEGER, it
    # reads back as a float beside the integer. Past that range readers take the
    # integer form as a REAL.
    assert [type(cell) for cell in stored[:4]] == [float, int, float, str]
    assert stored[:4] == sample[0][:4]


WAV = b"RIFF\x24\x00\x00\x00WAVEfmt "
MP3_ID3 = b"ID3\x04\x00\x00\x00\x00\x00\x00"
MP3_FRAME = b"\xff\xfb\x90\x00" + b"\x00" * 8
M4A = b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00"


@pytest.mark.parametrize(
    "name,body,content_type",
    [
        ("a.wav", WAV, "audio/wav"),
        ("a.mp3", MP3_ID3, "audio/mpeg"),
        ("b.MP3", MP3_FRAME, "audio/mpeg"),
        ("a.m4a", M4A, "audio/mp4"),
    ],
)
def test_audio_documents_are_accepted(name, body, content_type):
    assert designs.document_type(name, body) == content_type


@pytest.mark.parametrize(
    "name,body",
    [("fake.wav", b"not audio at all"), ("fake.mp3", b"hello"), ("fake.m4a", WAV)],
)
def test_audio_with_wrong_bytes_is_refused(name, body):
    with pytest.raises(HostedHarnessError) as refused:
        designs.document_type(name, body)
    assert refused.value.code == "document_unsupported"


@pytest.mark.django_db
def test_audio_is_stored_and_skipped_by_source_capture(organization, monkeypatch):
    from simulate.services import harness_sources

    stored = {}
    monkeypatch.setattr(designs, "put_private", lambda k, b, t: stored.update({k: b}))
    document = designs.store_design_document(
        organization, None, None, name="call.wav", body=WAV
    )
    assert document.content_type == "audio/wav" and stored
    owner = SimpleNamespace(organization=organization, workspace_id=None)
    assert harness_sources.capture_documents(owner, [document.id]) == ()


def _template_suite(organization, channel):
    from simulate.models import HarnessEnvironmentRelease, HarnessSuiteRelease

    env = HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=organization,
        name="desk",
        manifest={"metadata": {"catalogue": {"channel": channel}}},
        digest=f"sha256:{channel}-env",
        object_key=f"t/{channel}/env",
    )
    return HarnessSuiteRelease.no_workspace_objects.create(
        organization=organization,
        name="desk-suite",
        environment=env,
        digest=f"sha256:{channel}-suite",
        manifest={},
        object_key=f"t/{channel}/suite",
        personas=[{"scenario_key": "a"}],
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "channel,given,stored",
    [("voice", None, "voice"), ("chat", None, "chat"), ("voice", "chat", "chat")],
)
def test_a_copy_from_a_template_keeps_the_templates_type(
    organization, channel, given, stored
):
    payload = designs.design_payload(
        organization,
        name="desk",
        requirements="",
        modality=given,
        template_suite=_template_suite(organization, channel),
    )
    assert payload["metadata"]["design"]["modality"] == stored
