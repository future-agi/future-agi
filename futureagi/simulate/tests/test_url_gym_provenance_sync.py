"""Tests for URL-to-Gym dispatch, authoring stages, egress, and provenance sync wiring."""

from __future__ import annotations

import io
import json
import tarfile
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import DatabaseError
from django.utils import timezone

from simulate.constants.url_gym import (
    URL_GYM_DEFAULT_PROVIDER_EGRESS_DOMAINS,
    URL_GYM_PROVENANCE_FILENAME,
    URL_GYM_PROVENANCE_STAGE_OUTPUT_ID,
)
from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.models.url_gym import HarnessUrlGymBuild
from simulate.services import url_gym
from simulate.services.harness_environment import _AUTHORING_STAGES
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    _ask_harness_to_build,
    _authoring_egress_domains,
    authoring_stage_outputs,
    authoring_stage_outputs_from_archive,
    prepare_dispatch_payload,
)


class _FakeSandboxFS:
    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = dict(files)

    def download_file(self, path: str, timeout: int = 30) -> bytes:
        if path not in self._files:
            raise FileNotFoundError(path)
        return self._files[path]


def _make_sandbox(files: dict[str, bytes]) -> SimpleNamespace:
    return SimpleNamespace(fs=_FakeSandboxFS(files))


def _website_payload(
    *,
    url: str = "https://docs.acme.com/",
    mode: str = "auto",
    extra_origins: list[str] | None = None,
    remote_browser: dict[str, str] | None = None,
    test_focus: str | None = None,
) -> dict:
    metadata: dict = {}
    if remote_browser is not None:
        metadata["remote_browser"] = remote_browser
    if test_focus is not None:
        metadata["test_focus"] = test_focus
    return {
        "source": {
            "kind": "website",
            "website": {
                "url": url,
                "mode": mode,
                "extra_origins": extra_origins or ["cdn.acme.com"],
                "max_states": 25,
                "capture_write_policy": "block",
                "authorization_attested": True,
                "target_is_test_tenant": False,
            },
        },
        "metadata": metadata,
    }


def _create_job_and_attempt(
    workspace, *, payload: dict
) -> tuple[HostedHarnessJob, HostedHarnessAttempt]:
    now = timezone.now()
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"url-gym-{uuid.uuid4().hex[:8]}",
        request_digest="a" * 64,
        schema_version="futureagi.harness-job.v1",
        payload=payload,
        seed=1,
        scenario_count=5,
        artifact_level="traces-and-recordings",
        max_artifact_bytes=1024 * 1024,
        deadline_at=now + timedelta(hours=1),
    )
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=now + timedelta(hours=1),
        state=HostedHarnessAttempt.State.RUNNING,
    )
    return job, attempt


def test_authoring_stages_include_url_gym_stages_in_order_before_generating_environment() -> (
    None
):
    stages = list(_AUTHORING_STAGES)
    capture_idx = stages.index("capturing_site")
    classify_idx = stages.index("classifying_site")
    compile_idx = stages.index("compiling_replay")
    env_idx = stages.index("generating_environment")

    assert capture_idx < classify_idx < compile_idx < env_idx


def test_authoring_egress_domains_for_website_job_includes_provider_hosts_and_excludes_target() -> (
    None
):
    job = SimpleNamespace(
        payload=_website_payload(
            url="https://docs.acme.com/getting-started",
            extra_origins=["cdn.acme.com"],
        )
    )
    domains = _authoring_egress_domains({}, "", provider_profile=False, job=job)

    for host in URL_GYM_DEFAULT_PROVIDER_EGRESS_DOMAINS:
        assert host in domains
    assert "docs.acme.com" not in domains
    assert "cdn.acme.com" not in domains
    assert "github.com" not in domains
    assert "pypi.org" not in domains


def test_authoring_egress_domains_for_website_job_with_pinned_provider_excludes_target() -> (
    None
):
    job = SimpleNamespace(
        payload=_website_payload(
            url="https://docs.acme.com/",
            remote_browser={"provider": "browserbase"},
        )
    )
    domains = _authoring_egress_domains({}, "", provider_profile=False, job=job)

    assert "api.browserbase.com" in domains
    assert "connect.browserbase.com" in domains
    assert "api.steel.dev" not in domains
    assert "docs.acme.com" not in domains
    assert "github.com" not in domains
    assert "pypi.org" not in domains


def test_authoring_egress_domains_for_non_website_job_omits_url_gym_provider_hosts() -> (
    None
):
    job = SimpleNamespace(
        payload={
            "source": {"kind": "github", "repository": "acme/agent"},
            "metadata": {},
        }
    )
    domains = _authoring_egress_domains({}, "", provider_profile=False, job=job)

    for host in URL_GYM_DEFAULT_PROVIDER_EGRESS_DOMAINS:
        assert host not in domains


def test_prepare_dispatch_payload_preserves_website_source_and_merges_url_gym_request() -> (
    None
):
    payload = _website_payload(url="https://docs.acme.com/", mode="hybrid")
    job = SimpleNamespace(
        id=uuid.uuid4(),
        organization=None,
        workspace=None,
        artifact_level="traces-and-recordings",
        stage_outputs=[],
        payload=payload,
    )
    with patch(
        "simulate.services.hosted_harness_gateway._offered_eval_catalogue",
        return_value=[],
    ):
        dispatched = prepare_dispatch_payload(payload, {}, job=job)

    assert dispatched["source"]["kind"] == "website"
    assert dispatched["source"]["website"]["url"] == "https://docs.acme.com/"
    assert dispatched["source"]["website"]["mode"] == "hybrid"
    assert dispatched["source"]["website"]["authorization_attested"] is True
    assert dispatched["metadata"]["url_gym_request"] == {
        "url": "https://docs.acme.com/",
        "mode": "hybrid",
        "extra_origins": ["cdn.acme.com"],
        "max_states": 25,
        "capture_write_policy": "block",
        "auth_secret_alias": None,
        "target_is_test_tenant": False,
        "authorization_attested": True,
    }


def test_ask_harness_to_build_handles_website_source_without_repo_or_agent() -> None:
    job = SimpleNamespace(
        scenario_count=12,
        payload=_website_payload(
            url="https://docs.acme.com/",
            test_focus="Verify search and navigation flows",
        ),
    )
    attempt = SimpleNamespace(id=uuid.uuid4())

    with patch(
        "simulate.services.hosted_harness_conversation.send_to_harness"
    ) as send_mock:
        _ask_harness_to_build(job, attempt, "https://platform.futureagi.test")

    send_mock.assert_called_once()
    kwargs = send_mock.call_args.kwargs
    assert "https://docs.acme.com/" in kwargs["content"]
    assert "12 scenarios" in kwargs["content"]
    assert "for this agent" not in kwargs["content"]
    assert "Verify search and navigation flows" in kwargs["content"]


def test_ask_harness_to_build_preserves_agent_prompt_for_non_website_source() -> None:
    job = SimpleNamespace(
        scenario_count=8,
        payload={
            "source": {"kind": "github", "repository": "acme/agent"},
            "metadata": {},
        },
    )
    attempt = SimpleNamespace(id=uuid.uuid4())

    with patch(
        "simulate.services.hosted_harness_conversation.send_to_harness"
    ) as send_mock:
        _ask_harness_to_build(job, attempt, "https://platform.futureagi.test")

    send_mock.assert_called_once()
    assert (
        send_mock.call_args.kwargs["content"]
        == "Build the test environment for this agent, with 8 scenarios."
    )


@pytest.mark.django_db
def test_sync_authoring_progress_syncs_url_gym_provenance_and_upserts_build(
    workspace,
) -> None:
    job, attempt = _create_job_and_attempt(
        workspace,
        payload=_website_payload(url="https://docs.acme.com/", mode="auto"),
    )

    provenance_v1 = {
        "schema_version": "alk.url-gym-provenance.v1",
        "track": "replay",
        "reasons": ["zero_mutations"],
        "target_url": "https://docs.acme.com/",
        "capture_epoch_ms": 1765238400000,
        "origins": ["docs.acme.com", "cdn.acme.com"],
        "states": 14,
        "exchanges": 182,
        "miss_rate": 0.01,
        "structural_scores": {"/": 0.96, "/guides": 0.92},
        "archive_digest": "sha256:" + ("c" * 64),
    }
    provenance_v2 = {
        **provenance_v1,
        "track": "hybrid",
        "reasons": ["mutation_endpoints_detected"],
        "miss_rate": 0.005,
        "structural_score": 0.97,
    }
    provenance_path = f"/work/authoring/generic-harness/{URL_GYM_PROVENANCE_FILENAME}"

    with patch(
        "simulate.services.url_gym.sync_provenance",
        wraps=url_gym.sync_provenance,
    ) as sync_spy:
        HostedHarnessGateway._sync_authoring_progress(
            attempt,
            _make_sandbox({provenance_path: json.dumps(provenance_v1).encode("utf-8")}),
        )
        assert sync_spy.call_count == 1

    job.refresh_from_db()
    build = HarnessUrlGymBuild.objects.get(job=job)
    assert build.target_url == "https://docs.acme.com/"
    assert build.target_host == "docs.acme.com"
    assert build.requested_mode == "auto"
    assert build.resolved_track == "replay"
    assert build.track_reasons == ["zero_mutations"]
    assert build.capture_epoch_ms == 1765238400000
    assert build.miss_rate == pytest.approx(0.01)
    assert build.structural_score == pytest.approx(0.94)
    assert build.provenance["track"] == "replay"

    prov_items = [
        item for item in job.stage_outputs if item.get("kind") == "url_gym_provenance"
    ]
    assert len(prov_items) == 1
    assert prov_items[0]["id"] == URL_GYM_PROVENANCE_STAGE_OUTPUT_ID
    assert prov_items[0]["data"]["track"] == "replay"
    assert "replay" in prov_items[0]["summary"]
    assert "docs.acme.com" in prov_items[0]["summary"]

    # Re-sync updates HarnessUrlGymBuild in place and replaces stage_output without duplicates
    HostedHarnessGateway._sync_authoring_progress(
        attempt,
        _make_sandbox({provenance_path: json.dumps(provenance_v2).encode("utf-8")}),
    )
    job.refresh_from_db()
    build.refresh_from_db()
    assert HarnessUrlGymBuild.objects.filter(job=job).count() == 1
    assert build.resolved_track == "hybrid"
    assert build.track_reasons == ["mutation_endpoints_detected"]
    assert build.miss_rate == pytest.approx(0.005)
    assert build.structural_score == pytest.approx(0.97)

    prov_items = [
        item for item in job.stage_outputs if item.get("kind") == "url_gym_provenance"
    ]
    assert len(prov_items) == 1
    assert prov_items[0]["data"]["track"] == "hybrid"


@pytest.mark.django_db
def test_sync_authoring_progress_is_clean_noop_when_provenance_absent(
    workspace,
) -> None:
    job, attempt = _create_job_and_attempt(
        workspace,
        payload=_website_payload(url="https://docs.acme.com/"),
    )

    HostedHarnessGateway._sync_authoring_progress(attempt, _make_sandbox({}))

    job.refresh_from_db()
    assert not HarnessUrlGymBuild.objects.filter(job=job).exists()
    assert not any(
        item.get("kind") == "url_gym_provenance" for item in (job.stage_outputs or [])
    )


def test_authoring_stage_outputs_and_archive_extract_url_gym_provenance() -> None:
    raw_doc = {
        "schema_version": "alk.url-gym-provenance.v1",
        "track": "clone",
        "reasons": ["crud_entity_graph"],
        "target_url": "https://app.acme.com/",
        "origins": ["app.acme.com"],
        "miss_rate": 0.0,
    }
    direct = authoring_stage_outputs(None, None, None, url_gym_provenance=raw_doc)
    assert len(direct) == 1
    assert direct[0]["id"] == URL_GYM_PROVENANCE_STAGE_OUTPUT_ID
    assert direct[0]["kind"] == "url_gym_provenance"
    assert direct[0]["data"]["track"] == "clone"
    assert "app.acme.com" in direct[0]["summary"]

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        raw = json.dumps(raw_doc).encode("utf-8")
        info = tarfile.TarInfo(name=f"generic-harness/{URL_GYM_PROVENANCE_FILENAME}")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))

    website_job = SimpleNamespace(
        id=uuid.uuid4(),
        payload=_website_payload(url="https://app.acme.com/", mode="clone"),
    )
    from_archive = authoring_stage_outputs_from_archive(buf.getvalue(), job=website_job)
    by_kind = {item["kind"]: item for item in from_archive}
    assert by_kind["url_gym_provenance"]["data"]["track"] == "clone"
    assert by_kind["url_gym_provenance"]["id"] == URL_GYM_PROVENANCE_STAGE_OUTPUT_ID


@pytest.mark.django_db
def test_sync_provenance_malformed_file_does_not_crash_sync_or_poll(workspace) -> None:
    """P1-18: malformed sandbox provenance logs a warning and returns None instead of crashing inspect()."""
    job, attempt = _create_job_and_attempt(
        workspace,
        payload=_website_payload(url="https://docs.acme.com/", mode="replay"),
    )
    provenance_path = f"/work/authoring/generic-harness/{URL_GYM_PROVENANCE_FILENAME}"

    for bad_raw in (
        b"{not valid json",
        b"[]",
        json.dumps(
            {"track": "not_a_real_track", "target_url": "https://docs.acme.com/"}
        ).encode(),
        json.dumps(
            {
                "track": "replay",
                "target_url": "https://docs.acme.com/",
                "structural_scores": ["not-a-dict"],
            }
        ).encode(),
    ):
        assert url_gym.sync_provenance(job, lambda _p, payload=bad_raw: payload) is None
        HostedHarnessGateway._sync_authoring_progress(
            attempt, _make_sandbox({provenance_path: bad_raw})
        )

    assert not HarnessUrlGymBuild.objects.filter(job=job).exists()


@pytest.mark.django_db
def test_sync_provenance_tolerates_empty_list_structural_scores(workspace) -> None:
    """P1-18: ALK writing structural_scores=[] must not break provenance sync."""
    job, attempt = _create_job_and_attempt(
        workspace,
        payload=_website_payload(url="https://docs.acme.com/", mode="auto"),
    )
    provenance_path = f"/work/authoring/generic-harness/{URL_GYM_PROVENANCE_FILENAME}"
    doc = {
        "schema_version": "alk.url-gym-provenance.v1",
        "track": "replay",
        "reasons": ["zero_mutations"],
        "target_url": "https://docs.acme.com/",
        "structural_scores": [],
        "miss_rate": 0.0,
    }

    HostedHarnessGateway._sync_authoring_progress(
        attempt, _make_sandbox({provenance_path: json.dumps(doc).encode("utf-8")})
    )

    build = HarnessUrlGymBuild.objects.get(job=job)
    assert build.resolved_track == "replay"
    assert build.structural_score is None
    assert build.provenance["structural_scores"] == {}


@pytest.mark.django_db
def test_sync_provenance_is_noop_for_non_website_job(workspace) -> None:
    """P1-19 & P1-20: non-website jobs trigger zero reads and zero DB writes."""
    job, attempt = _create_job_and_attempt(
        workspace,
        payload={
            "source": {"kind": "github", "repository": "acme/agent"},
            "metadata": {},
        },
    )

    called = False

    def _forbidden_reader(_path: str):
        nonlocal called
        called = True
        return {"track": "replay", "target_url": "https://docs.acme.com/"}

    assert url_gym.sync_provenance(job, _forbidden_reader) is None
    assert called is False

    downloaded_paths: list[str] = []

    class _TrackingFS(_FakeSandboxFS):
        def download_file(self, path: str, timeout: int = 30) -> bytes:
            downloaded_paths.append(path)
            return super().download_file(path, timeout=timeout)

    HostedHarnessGateway._sync_authoring_progress(
        attempt, SimpleNamespace(fs=_TrackingFS({}))
    )

    assert not any(URL_GYM_PROVENANCE_FILENAME in p for p in downloaded_paths)
    assert not HarnessUrlGymBuild.objects.filter(job=job).exists()


@pytest.mark.django_db
def test_sync_provenance_enforces_authoritative_target_and_mode_from_job_payload(
    workspace,
) -> None:
    """P1-19: untrusted sandbox provenance cannot override target_url, target_host, or requested_mode."""
    job, _attempt = _create_job_and_attempt(
        workspace,
        payload=_website_payload(url="https://docs.acme.com/guide", mode="replay"),
    )
    spoofed = {
        "schema_version": "alk.url-gym-provenance.v1",
        "track": "replay",
        "target_url": "https://evil.attacker.example/hijacked",
        "requested_mode": "clone",
        "mode": "clone",
        "origins": ["docs.acme.com"],
    }

    stage_output = url_gym.sync_provenance(job, lambda _path: spoofed)
    assert stage_output is not None

    build = HarnessUrlGymBuild.objects.get(job=job)
    assert build.target_url == "https://docs.acme.com/guide"
    assert build.target_host == "docs.acme.com"
    assert build.requested_mode == "replay"
    assert build.provenance["target_url"] == "https://docs.acme.com/guide"
    assert build.provenance["requested_mode"] == "replay"
    assert stage_output["data"]["target_url"] == "https://docs.acme.com/guide"
    assert stage_output["data"]["requested_mode"] == "replay"


@pytest.mark.django_db
def test_sync_provenance_strips_query_and_userinfo_from_urls_before_db_save(
    workspace,
) -> None:
    """P1-19: token-bearing URLs have query strings, fragments, and userinfo stripped before Postgres save."""
    job, _attempt = _create_job_and_attempt(
        workspace,
        payload=_website_payload(
            url="https://docs.acme.com/start?api_token=topsecret_query_1",
            mode="auto",
        ),
    )
    token_provenance = {
        "schema_version": "alk.url-gym-provenance.v1",
        "track": "replay",
        "target_url": "https://alice:hunter2@docs.acme.com/cb?token=leak_target#frag",
        "final_url": "https://bob:pw123@docs.acme.com/done?session=leak_final#top",
        "redirect_url": "https://carol:pw456@sso.acme.com/auth?code=leak_redirect",
        "origins": ["https://dave:pw789@cdn.acme.com?sig=leak_origin"],
        "reasons": ["redirected https://eve:pw000@docs.acme.com/r?token=leak_reason"],
    }

    stage_output = url_gym.sync_provenance(job, lambda _path: token_provenance)
    assert stage_output is not None

    build = HarnessUrlGymBuild.objects.get(job=job)
    assert build.target_url == "https://docs.acme.com/start"
    assert build.target_host == "docs.acme.com"
    assert build.provenance["final_url"] == "https://docs.acme.com/done"
    assert build.provenance["redirect_url"] == "https://sso.acme.com/auth"
    assert build.provenance["origins"] == ["https://cdn.acme.com"]

    serialized = json.dumps(
        {
            "target_url": build.target_url,
            "provenance": build.provenance,
            "reasons": build.track_reasons,
            "stage_output": stage_output,
        }
    )
    for leaked in (
        "topsecret_query_1",
        "hunter2",
        "leak_target",
        "leak_final",
        "leak_redirect",
        "leak_origin",
        "leak_reason",
        "alice",
        "bob",
        "carol",
        "dave",
        "eve",
    ):
        assert leaked not in serialized


def _make_provenance_archive(payload: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        raw = json.dumps(payload).encode("utf-8")
        info = tarfile.TarInfo(name=f"generic-harness/{URL_GYM_PROVENANCE_FILENAME}")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


@pytest.mark.django_db
def test_sync_provenance_rejects_bigint_overflow_capture_epoch_ms(workspace) -> None:
    """P1-18: capture_epoch_ms exceeding signed 64-bit BigIntegerField max returns None cleanly."""
    job, _attempt = _create_job_and_attempt(
        workspace,
        payload=_website_payload(url="https://docs.acme.com/", mode="auto"),
    )
    overflow_doc = {
        "schema_version": "alk.url-gym-provenance.v1",
        "track": "replay",
        "target_url": "https://docs.acme.com/",
        "capture_epoch_ms": 10**20,
    }

    assert url_gym.sync_provenance(job, lambda _path: overflow_doc) is None
    assert not HarnessUrlGymBuild.objects.filter(job=job).exists()


@pytest.mark.django_db
def test_sync_provenance_truncates_expanded_secret_reason_to_128_chars(
    workspace,
) -> None:
    """P1-18: a 128-char secret-bearing reason that expands after redaction truncates cleanly to <= 128 chars."""
    job, _attempt = _create_job_and_attempt(
        workspace,
        payload=_website_payload(url="https://docs.acme.com/", mode="auto"),
    )
    # 108 chars of prefix + "access_token=SECRET1" (20 chars) == 128 chars;
    # redaction replaces "SECRET1" (7) with "[REDACTED]" (10), expanding to 131 chars before truncation.
    reason = ("r" * 107) + " access_token=SECRET1"
    assert len(reason) == 128
    doc = {
        "schema_version": "alk.url-gym-provenance.v1",
        "track": "replay",
        "target_url": "https://docs.acme.com/",
        "reasons": [reason],
    }

    stage_output = url_gym.sync_provenance(job, lambda _path: doc)
    assert stage_output is not None

    build = HarnessUrlGymBuild.objects.get(job=job)
    assert len(build.track_reasons) == 1
    assert len(build.track_reasons[0]) <= 128
    assert "SECRET1" not in build.track_reasons[0]
    assert len(stage_output["data"]["reasons"][0]) <= 128
    assert "SECRET1" not in stage_output["data"]["reasons"][0]


@pytest.mark.django_db
def test_sync_provenance_catches_database_error_without_crashing(workspace) -> None:
    """P1-18: DatabaseError during update_or_create is caught and returns None without breaking polling."""
    job, attempt = _create_job_and_attempt(
        workspace,
        payload=_website_payload(url="https://docs.acme.com/", mode="auto"),
    )
    doc = {
        "schema_version": "alk.url-gym-provenance.v1",
        "track": "replay",
        "target_url": "https://docs.acme.com/",
    }
    provenance_path = f"/work/authoring/generic-harness/{URL_GYM_PROVENANCE_FILENAME}"

    with patch.object(
        HarnessUrlGymBuild.objects,
        "update_or_create",
        side_effect=DatabaseError("simulated data error"),
    ):
        assert url_gym.sync_provenance(job, lambda _path: doc) is None
        HostedHarnessGateway._sync_authoring_progress(
            attempt,
            _make_sandbox({provenance_path: json.dumps(doc).encode("utf-8")}),
        )

    assert not HarnessUrlGymBuild.objects.filter(job=job).exists()


def test_authoring_stage_outputs_from_archive_ignores_provenance_for_non_website_jobs() -> (
    None
):
    """P1-19: archive provenance is never attached to non-website jobs or when job is absent."""
    archive = _make_provenance_archive(
        {
            "schema_version": "alk.url-gym-provenance.v1",
            "track": "replay",
            "target_url": "https://docs.acme.com/",
            "reasons": ["zero_mutations"],
        }
    )
    github_job = SimpleNamespace(
        id=uuid.uuid4(),
        payload={
            "source": {"kind": "github", "repository": "acme/agent"},
            "metadata": {},
        },
    )

    for candidate_job in (None, github_job):
        outputs = authoring_stage_outputs_from_archive(archive, job=candidate_job)
        assert not any(item.get("kind") == "url_gym_provenance" for item in outputs)


def test_authoring_stage_outputs_from_archive_redacts_secrets_and_enforces_authoritative_target_url() -> (
    None
):
    """P1-19: archive provenance validates schema, redacts title/summary/reasons, and enforces job target_url."""
    website_job = SimpleNamespace(
        id=uuid.uuid4(),
        payload=_website_payload(url="https://docs.acme.com/guide", mode="replay"),
    )

    # 1. Poisoned stage-output envelope in archive fails UrlGymProvenanceSerializer and is rejected.
    poisoned_envelope = {
        "kind": "url_gym_provenance",
        "title": "URL-to-Gym access_token=LEAK1",
        "summary": "summary access_token=LEAK2",
        "data": {
            "track": "replay",
            "target_url": "https://evil.com/steal",
        },
    }
    envelope_outputs = authoring_stage_outputs_from_archive(
        _make_provenance_archive(poisoned_envelope), job=website_job
    )
    assert not any(
        item.get("kind") == "url_gym_provenance" for item in envelope_outputs
    )
    assert "LEAK1" not in json.dumps(envelope_outputs)
    assert "LEAK2" not in json.dumps(envelope_outputs)
    assert "evil.com" not in json.dumps(envelope_outputs)

    # 2. Valid provenance doc with extra secret-bearing title/summary and spoofed target_url
    #    has untrusted title/summary stripped, reasons redacted, and target_url overridden.
    spoofed_raw = {
        "schema_version": "alk.url-gym-provenance.v1",
        "track": "replay",
        "title": "Title access_token=LEAK1",
        "summary": "Summary access_token=LEAK2",
        "target_url": "https://evil.com/hijacked",
        "requested_mode": "clone",
        "reasons": ["leaked access_token=LEAK2 in reason"],
        "origins": ["docs.acme.com"],
    }
    raw_outputs = authoring_stage_outputs_from_archive(
        _make_provenance_archive(spoofed_raw), job=website_job
    )
    prov = next(item for item in raw_outputs if item["kind"] == "url_gym_provenance")
    assert prov["data"]["target_url"] == "https://docs.acme.com/guide"
    assert prov["data"]["requested_mode"] == "replay"
    assert "docs.acme.com" in prov["summary"]
    serialized = json.dumps(prov)
    assert "LEAK1" not in serialized
    assert "LEAK2" not in serialized
    assert "evil.com" not in serialized

    # 3. Direct build_stage_output_block / authoring_stage_outputs with pre-wrapped envelope
    #    also redacts title and summary secrets.
    direct = authoring_stage_outputs(
        None, None, None, url_gym_provenance=poisoned_envelope
    )
    direct_prov = next(item for item in direct if item["kind"] == "url_gym_provenance")
    assert "LEAK1" not in direct_prov["title"]
    assert "LEAK2" not in direct_prov["summary"]
    assert "[REDACTED]" in direct_prov["title"]
    assert "[REDACTED]" in direct_prov["summary"]


@pytest.mark.django_db
def test_provenance_url_path_tokens_are_redacted_in_sync_and_archive(workspace) -> None:
    """P1-19: sensitive path tokens in provenance URLs are redacted while normal paths survive."""
    jwt_token = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
        ".eyJzdWIiOiIxMjM0NTY3ODkwIn0"
        ".dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    )
    hex_token = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
    job, _attempt = _create_job_and_attempt(
        workspace,
        payload=_website_payload(
            url="https://docs.acme.com/docs/getting-started",
            mode="auto",
        ),
    )
    doc = {
        "schema_version": "alk.url-gym-provenance.v1",
        "track": "replay",
        "target_url": "https://docs.acme.com/reset/token=SECRET_PATH_TOK_1",
        "final_url": f"https://docs.acme.com/auth/{jwt_token}",
        "redirect_url": f"https://sso.acme.com/magic/{hex_token}",
        "origins": [
            "https://docs.acme.com/reset/token%3DSECRET_ENC_TOK_2",
        ],
        "reasons": [
            "visited https://docs.acme.com/reset/token=SECRET_REASON_TOK_3",
        ],
    }

    synced = url_gym.sync_provenance(job, lambda _path: doc)
    assert synced is not None
    build = HarnessUrlGymBuild.objects.get(job=job)
    assert build.target_url == "https://docs.acme.com/docs/getting-started"
    assert build.provenance["final_url"] == "https://docs.acme.com/auth/[REDACTED]"
    assert build.provenance["redirect_url"] == "https://sso.acme.com/magic/[REDACTED]"

    archived_outputs = authoring_stage_outputs_from_archive(
        _make_provenance_archive(doc), job=job
    )
    archived = next(
        item for item in archived_outputs if item["kind"] == "url_gym_provenance"
    )
    assert (
        archived["data"]["target_url"] == "https://docs.acme.com/docs/getting-started"
    )
    assert archived["data"]["final_url"] == "https://docs.acme.com/auth/[REDACTED]"
    assert archived["data"]["redirect_url"] == "https://sso.acme.com/magic/[REDACTED]"

    combined = json.dumps(
        {
            "build_provenance": build.provenance,
            "build_reasons": build.track_reasons,
            "synced": synced,
            "archived": archived,
        }
    )
    for leaked in (
        "SECRET_PATH_TOK_1",
        "SECRET_ENC_TOK_2",
        "SECRET_REASON_TOK_3",
        jwt_token,
        hex_token,
    ):
        assert leaked not in combined

    # Authoritative job.payload URL with a path token is also redacted in archive output.
    token_target_job = SimpleNamespace(
        id=uuid.uuid4(),
        payload=_website_payload(
            url="https://docs.acme.com/reset/token=JOB_TARGET_TOK_4",
            mode="auto",
        ),
    )
    token_archived = next(
        item
        for item in authoring_stage_outputs_from_archive(
            _make_provenance_archive(doc), job=token_target_job
        )
        if item["kind"] == "url_gym_provenance"
    )
    assert (
        token_archived["data"]["target_url"]
        == "https://docs.acme.com/reset/token=[REDACTED]"
    )
    assert "JOB_TARGET_TOK_4" not in json.dumps(token_archived)
