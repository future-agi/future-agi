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


def test_authoring_egress_domains_for_non_website_job_omits_url_gym_provider_hosts() -> (
    None
):
    job = SimpleNamespace(
        payload={"source": {"kind": "github", "repository": "acme/agent"}, "metadata": {}}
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
        payload={"source": {"kind": "github", "repository": "acme/agent"}, "metadata": {}},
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
            _make_sandbox(
                {provenance_path: json.dumps(provenance_v1).encode("utf-8")}
            ),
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

    from_archive = authoring_stage_outputs_from_archive(buf.getvalue())
    by_kind = {item["kind"]: item for item in from_archive}
    assert by_kind["url_gym_provenance"]["data"]["track"] == "clone"
    assert by_kind["url_gym_provenance"]["id"] == URL_GYM_PROVENANCE_STAGE_OUTPUT_ID
