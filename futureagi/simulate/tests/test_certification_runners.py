"""Case runner registry, committed-suite materialization gate, and refusal parity tests."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.test import override_settings
from django.utils import timezone

from simulate.certification.manifest import (
    list_committed_suite_keys,
    load_suite,
    validate_manifest,
)
from simulate.models import (
    CertificationCampaign,
    CertificationCase,
    HostedHarnessJob,
)
from simulate.services.certification import CertificationError
from simulate.services.certification_credentials import store_credential_set
from simulate.services.certification_runners import (
    RUNNERS,
    CatalogRunner,
    CustomizeRunner,
    DesignRunner,
    HostedAgentRunner,
    HostedJobRunner,
    ImageWorldRunner,
    build_case_job_payload,
    materialize_agent,
    runner_for,
)
from simulate.services.hosted_harness import HostedHarnessError


def test_runner_registry_covers_all_declared_kinds():
    expected = {
        "hosted_job",
        "catalog",
        "hosted_agent",
        "design",
        "customize",
        "image_world",
    }
    assert set(RUNNERS) == expected
    assert isinstance(runner_for({}), HostedJobRunner)
    assert isinstance(runner_for({"runner": "catalog"}), CatalogRunner)
    with pytest.raises(CertificationError) as exc_info:
        runner_for({"runner": "bogus"})
    assert exc_info.value.code == "unknown_runner"


@override_settings(HARNESS_SOURCE_SUBFOLDER_ENABLED=True)
def test_committed_suites_materialize():
    """PR-time gate: every enabled hosted_job case in every committed suite must materialize
    through the real ``HarnessJobCreateSerializer`` (or match its declared refusal code)."""
    suite_keys = list_committed_suite_keys()
    assert "production_agents_v2" in suite_keys

    fake_org = SimpleNamespace(id="00000000-0000-0000-0000-000000000001")
    for suite_key in suite_keys:
        doc = load_suite(suite_key)
        normalized = validate_manifest(
            doc,
            manifest_settings={
                "PRODUCTION_CERTIFICATION_ECHO_BASE_URL": "https://echo.example.test"
            },
        )
        fake_campaign = SimpleNamespace(
            id="00000000-0000-0000-0000-000000000002",
            organization=fake_org,
            suite_key=suite_key,
            suite_digest="sha256:" + "0" * 64,
            deployment_id="gke-release:0000000000000000:snap",
            normalized_suite=normalized,
        )
        enabled_hosted = [
            case
            for case in normalized["cases"]
            if case.get("enabled") and case.get("runner", "hosted_job") == "hosted_job"
        ]
        assert enabled_hosted, f"{suite_key} has no enabled hosted_job cases"

        for spec in enabled_hosted:
            fake_case = SimpleNamespace(case_key=spec["case_key"], spec=spec)
            expect = spec.get("expect") or {"outcome": "completed"}
            if spec.get("verify") == "preflight" and expect.get("outcome") == "refused":
                with pytest.raises(CertificationError) as exc_info:
                    build_case_job_payload(fake_case, fake_campaign, dry_run=True)
                assert exc_info.value.code == expect["code"], (
                    f"{spec['case_key']}: expected {expect['code']}, got {exc_info.value.code}"
                )
            else:
                payload = build_case_job_payload(fake_case, fake_campaign, dry_run=True)
                assert payload["schema_version"] == "futureagi.harness-job.v1"
                assert (
                    payload["metadata"]["certification"]["case_key"] == spec["case_key"]
                )


@pytest.mark.django_db
def test_materialize_agent_merges_sets_and_rejects_alias_conflict(organization):
    store_credential_set(organization, "set-a", {"OPENAI_API_KEY": "val-a"})
    store_credential_set(organization, "set-b", {"ANTHROPIC_API_KEY": "val-b"})
    store_credential_set(organization, "set-conflict", {"OPENAI_API_KEY": "val-c"})

    spec_ok = {
        "case_key": "multi_cred",
        "agent": {"connector": "auto", "credentials": ["set-a", "set-b"]},
    }
    agent = materialize_agent(spec_ok, organization)
    assert set(agent["secret_refs"]) == {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"}

    spec_conflict = {
        "case_key": "conflict_cred",
        "agent": {"connector": "auto", "credentials": ["set-a", "set-conflict"]},
    }
    with pytest.raises(CertificationError) as exc_info:
        materialize_agent(spec_conflict, organization)
    assert exc_info.value.code == "credential_alias_conflict"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("refusal_code", "status_code", "versioning_on"),
    [
        ("secret_in_repo", 422, False),
        ("source_archive_too_large", 413, False),
        ("agent_preflight_failed", 422, True),
    ],
)
def test_refusal_parity_http_vs_runner(
    auth_client, organization, workspace, refusal_code, status_code, versioning_on
):
    """Prove HTTP POST /harness-jobs/ and HostedJobRunner.submit produce identical refusal
    codes, status codes, and 0 HostedHarnessJob rows for all 3 negative refusal codes."""
    store_credential_set(
        organization, "openai-agentcc", {"OPENAI_API_KEY": "sk-test-parity"}
    )
    campaign = CertificationCampaign.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        deployment_id=f"gke-release:parity:{refusal_code}",
        deployment_identity={"alk_snapshot": {"name": "alk", "digest": "d1"}},
        suite_key="production_agents_v2",
        tier="full",
        suite_digest="sha256:" + "a" * 64,
        normalized_suite={
            "defaults": {"artifacts": {"level": "full"}, "max_duration_seconds": 3600}
        },
        idempotency_key=f"cert:parity:{refusal_code}",
    )
    spec = {
        "case_key": f"neg_{refusal_code}",
        "lane": "oss_repos",
        "runner": "hosted_job",
        "verify": "build",
        "expect": {"outcome": "refused", "code": refusal_code},
        "source": {
            "kind": "github",
            "repository": "lastmile-ai/mcp-agent",
            "commit_sha": "f" * 40,
        },
        "agent": {"connector": "auto", "credentials": ["openai-agentcc"]},
        "authorization": {
            "owner": "simulations",
            "automated_production_calls": "approved",
        },
        "scenario_count": 1,
    }
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key=spec["case_key"],
        sequence=0,
        idempotency_key=f"cert:parity:{refusal_code}:case",
        spec=spec,
    )
    payload = build_case_job_payload(case, campaign)

    err = HostedHarnessError(
        refusal_code, f"simulated {refusal_code}", status_code=status_code
    )

    def _raise_refusal(*_args, **_kwargs):
        raise err

    with (
        override_settings(HARNESS_VERSIONING_ENABLED=versioning_on),
        patch(
            "simulate.services.harness_provider._validate_required_credential_files",
            side_effect=_raise_refusal,
        ),
        patch("simulate.services.harness_usage.require_harness_authoring"),
        patch(
            "simulate.services.hosted_harness_ingress._public_base_url",
            return_value="https://api.test",
        ),
    ):
        http_resp = auth_client.post(
            "/simulate/api/harness-jobs/",
            payload,
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"http-parity-{refusal_code}",
        )
        submission = HostedJobRunner().submit(case, campaign)

    assert http_resp.status_code == status_code
    http_body = http_resp.json()
    http_code = http_body.get("code") or http_body.get("error")
    assert http_code == refusal_code

    assert submission.job is None
    assert submission.settled is True
    assert submission.run_after_build is False
    case.refresh_from_db()
    assert case.failure_detail["refusal"] == {
        "code": refusal_code,
        "status": status_code,
    }

    # Zero HostedHarnessJob rows created by either path.
    assert not HostedHarnessJob.no_workspace_objects.filter(
        organization=organization,
        idempotency_key__in=[f"http-parity-{refusal_code}", case.idempotency_key],
    ).exists()


@pytest.mark.django_db
def test_catalog_runner_verifies_system_releases(organization, workspace):
    campaign = CertificationCampaign.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        deployment_id="gke-release:cat:1",
        deployment_identity={},
        suite_key="production_agents_v2",
        tier="full",
        suite_digest="sha256:" + "b" * 64,
        normalized_suite={"defaults": {}},
        idempotency_key="cert:cat:1",
    )
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="ready_env_catalog",
        sequence=0,
        idempotency_key="cert:cat:1:case",
        spec={
            "case_key": "ready_env_catalog",
            "runner": "catalog",
            "flow": {"min_system_releases": 2},
        },
    )
    fake_releases = [
        {
            "id": "r1",
            "name": "Bank",
            "system": True,
            "digest": "d1",
            "suites": [{"id": "s1", "scenario_count": 5}],
        },
        {
            "id": "r2",
            "name": "Retail",
            "system": True,
            "digest": "d2",
            "suites": [{"id": "s2", "scenario_count": 4}],
        },
    ]
    with patch(
        "simulate.services.harness_releases.list_releases", return_value=fake_releases
    ):
        sub = CatalogRunner().submit(case, campaign)
    assert sub.settled is True
    assert sub.job is None
    rec = CatalogRunner().reconcile(case, "completed")
    assert rec["ok"] is True


@pytest.mark.django_db
def test_lane6_runners_delegate_to_existing_platform_services(organization, workspace):
    campaign = CertificationCampaign.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        deployment_id="gke-release:l6:1",
        deployment_identity={},
        suite_key="production_agents_v2",
        tier="full",
        suite_digest="sha256:" + "c" * 64,
        normalized_suite={"defaults": {}},
        idempotency_key="cert:l6:1",
    )
    fake_job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key="l6-fake-job-1",
        request_digest="sha256:" + "0" * 64,
        schema_version="1.4",
        seed=1,
        scenario_count=2,
        artifact_level="full",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessJob.State.QUEUED,
        payload={
            "retry": {
                "max_infrastructure_attempts": 2,
                "initial_backoff_seconds": 5,
                "max_backoff_seconds": 60,
            }
        },
    )

    # DesignRunner
    d_case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="build_from_scratch",
        sequence=0,
        idempotency_key="cert:l6:design",
        spec={
            "case_key": "build_from_scratch",
            "runner": "design",
            "flow": {"name": "returns-desk", "requirements": "Build returns desk"},
            "authorization": {"owner": "simulations"},
        },
    )
    with (
        patch(
            "simulate.services.harness_provider.admit_design_job",
            return_value=(fake_job, True),
        ) as admit_d,
        patch(
            "simulate.services.certification_runners.design.start_gateway_for_job"
        ) as start_gw,
    ):
        sub = DesignRunner().submit(d_case, campaign)
    assert sub.job == fake_job
    assert sub.run_after_build is False
    admit_d.assert_called_once()
    start_gw.assert_called_once()

    # CustomizeRunner
    c_case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="ready_env_customize_banking",
        sequence=1,
        idempotency_key="cert:l6:custom",
        spec={
            "case_key": "ready_env_customize_banking",
            "runner": "customize",
            "flow": {"name": "custom-bank", "change": "Add wire escalation"},
            "authorization": {"owner": "simulations"},
        },
    )
    fake_suite = SimpleNamespace(id="suite-1")
    with (
        patch(
            "simulate.services.certification_runners.customize.resolve_system_release_suite",
            return_value=fake_suite,
        ),
        patch(
            "simulate.services.harness_provider.admit_customization_job",
            return_value=(fake_job, True),
        ) as admit_c,
        patch(
            "simulate.services.certification_runners.customize.start_gateway_for_job"
        ),
    ):
        sub_c = CustomizeRunner().submit(c_case, campaign)
    assert sub_c.job == fake_job
    admit_c.assert_called_once()

    # HostedAgentRunner
    ha_job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key="l6-fake-ha-1",
        request_digest="sha256:" + "0" * 64,
        schema_version="1.4",
        seed=1,
        scenario_count=2,
        artifact_level="full",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        state=HostedHarnessJob.State.COMPLETED,
        payload={},
    )
    ha_case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="ready_env_hosted_agent",
        sequence=2,
        idempotency_key="cert:l6:ha",
        spec={
            "case_key": "ready_env_hosted_agent",
            "runner": "hosted_agent",
            "flow": {"name": "ha"},
        },
    )
    with (
        patch(
            "simulate.services.certification_runners.hosted_agent.resolve_system_release_suite",
            return_value=fake_suite,
        ),
        patch(
            "simulate.services.harness_releases.create_hosted_agent_composition",
            return_value=ha_job,
        ),
    ):
        sub_ha = HostedAgentRunner().submit(ha_case, campaign)
    assert sub_ha.settled is True
    assert HostedAgentRunner().reconcile(ha_case, "completed")["ok"] is True

    # ImageWorldRunner
    iw_case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="container_image",
        sequence=3,
        idempotency_key="cert:l6:iw",
        spec={
            "case_key": "container_image",
            "runner": "image_world",
            "flow": {
                "image_ref": "repo/img@sha256:" + "1" * 64,
                "runtime": "sqlite_mcp",
            },
            "authorization": {"owner": "simulations"},
        },
    )
    fake_insp = SimpleNamespace(pk="insp-1")
    fake_build = SimpleNamespace(existing_job=fake_job, payload=None)
    with (
        patch(
            "simulate.services.harness_image_worlds.inspect_image_world",
            return_value=fake_insp,
        ),
        patch(
            "simulate.services.harness_image_worlds.review_image_world",
            return_value=fake_insp,
        ),
        patch(
            "simulate.services.harness_image_worlds.claim_image_world_build",
            return_value=fake_build,
        ),
        patch(
            "simulate.services.certification_runners.image_world.start_gateway_for_job"
        ),
    ):
        sub_iw = ImageWorldRunner().submit(iw_case, campaign)
    assert sub_iw.job == fake_job


@pytest.mark.django_db
def test_admit_hosted_job_strips_credential_values_and_stores_env_in_vault(
    organization, workspace
):
    """P1-1: Jobs admitted through HostedJobRunner strip credential_values before
    digest/persistence, matching HTTP _submit, and write agent.env to the vault."""
    from simulate.models import HostedHarnessSecret
    from simulate.services.certification_credentials import store_credential_set

    store_credential_set(
        organization,
        "openai-strip-test",
        {"OPENAI_API_KEY": "sk-strip-sentinel"},
    )
    campaign = CertificationCampaign.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        deployment_id="gke-release:strip:1",
        deployment_identity={},
        suite_key="production_agents_v2",
        tier="quick",
        suite_digest="sha256:" + "d" * 64,
        normalized_suite={"defaults": {}},
        idempotency_key="cert:strip:1",
    )
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="strip_env_case",
        sequence=0,
        idempotency_key="cert:strip:1:case",
        spec={
            "case_key": "strip_env_case",
            "runner": "hosted_job",
            "verify": "build",
            "source": {
                "kind": "github",
                "repository": "lastmile-ai/mcp-agent",
                "commit_sha": "f" * 40,
            },
            "agent": {
                "connector": "auto",
                "credentials": ["openai-strip-test"],
                "env": {"APP_MODE": "certification_env_value"},
                "hints": {"certification": {"spoofed": True}},
            },
            "authorization": {
                "owner": "simulations",
                "automated_production_calls": "approved",
            },
            "scenario_count": 1,
        },
    )
    with (
        patch(
            "simulate.services.harness_provider._validate_required_credential_files",
            return_value=None,
        ),
        patch("simulate.services.harness_usage.require_harness_authoring"),
        patch(
            "simulate.services.hosted_harness_ingress._public_base_url",
            return_value="https://api.test",
        ),
        patch(
            "simulate.services.certification_runners.hosted_job.start_gateway_for_job"
        ),
    ):
        sub = HostedJobRunner().submit(case, campaign)

    assert sub.job is not None
    sub.job.refresh_from_db()
    assert "credential_values" not in sub.job.payload
    assert "required_env_names" not in sub.job.payload
    assert "hold_until_checked" not in sub.job.payload
    assert sub.job.payload["metadata"]["certification"]["case_key"] == "strip_env_case"
    assert "spoofed" not in sub.job.payload["metadata"]["certification"]
    # APP_MODE was encrypted in HostedHarnessSecret by admit_hosted_job.
    secret_ref = sub.job.payload["agent"]["secret_refs"]["APP_MODE"]
    assert HostedHarnessSecret.no_workspace_objects.filter(
        organization=organization, name=secret_ref["key"]
    ).exists()


@pytest.mark.django_db
def test_scheduler_unavailable_reraises_even_on_expected_refusal_case(
    organization, workspace
):
    from simulate.services.hosted_harness import SchedulerUnavailable

    campaign = CertificationCampaign.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        deployment_id="gke-release:sched:1",
        deployment_identity={},
        suite_key="production_agents_v2",
        tier="full",
        suite_digest="sha256:" + "e" * 64,
        normalized_suite={"defaults": {}},
        idempotency_key="cert:sched:1",
    )
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="sched_503_case",
        sequence=0,
        idempotency_key="cert:sched:1:case",
        spec={
            "case_key": "sched_503_case",
            "runner": "hosted_job",
            "verify": "build",
            "expect": {"outcome": "refused", "code": "any_refusal"},
            "source": {
                "kind": "github",
                "repository": "lastmile-ai/mcp-agent",
                "commit_sha": "f" * 40,
            },
            "agent": {"connector": "auto", "credentials": []},
            "authorization": {
                "owner": "simulations",
                "automated_production_calls": "approved",
            },
            "scenario_count": 1,
        },
    )
    with (
        patch(
            "simulate.services.hosted_harness_ingress._public_base_url",
            return_value="https://api.test",
        ),
        patch(
            "simulate.services.harness_provider.admit_hosted_job",
            side_effect=SchedulerUnavailable(),
        ),
    ):
        with pytest.raises(SchedulerUnavailable):
            HostedJobRunner().submit(case, campaign)


@pytest.mark.django_db
def test_real_refusal_parity_http_vs_runner_without_stubbed_raise_site(
    auth_client, organization, workspace
):
    """Real refusal parity: unstubbed serializer/admission refusal on an invalid
    phone connector config fails with 0 jobs created on both HTTP and runner."""
    campaign = CertificationCampaign.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        deployment_id="gke-release:realpar:1",
        deployment_identity={},
        suite_key="production_agents_v2",
        tier="full",
        suite_digest="sha256:" + "9" * 64,
        normalized_suite={"defaults": {}},
        idempotency_key="cert:realpar:1",
    )
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="phone_invalid_parity",
        sequence=0,
        idempotency_key="cert:realpar:1:case",
        spec={
            "case_key": "phone_invalid_parity",
            "runner": "hosted_job",
            "verify": "build",
            "expect": {"outcome": "refused"},
            "source": {"kind": "provider"},
            "agent": {
                "connector": "phone",
                "mode": "connect_only",
                "call_direction": "inbound",
                "config": {"phone_number": "not-e164"},
                "credentials": [],
            },
            "authorization": {
                "owner": "simulations",
                "automated_production_calls": "approved",
            },
            "scenario_count": 1,
        },
    )
    raw_http_payload = {
        "schema_version": "futureagi.harness-job.v1",
        "source": {"kind": "provider"},
        "agent": {
            "connector": "phone",
            "mode": "connect_only",
            "call_direction": "inbound",
            "config": {"phone_number": "not-e164"},
            "secret_refs": {},
        },
        "scenario_count": 1,
    }
    http_resp = auth_client.post(
        "/simulate/api/harness-jobs/",
        raw_http_payload,
        format="json",
        HTTP_IDEMPOTENCY_KEY="http-real-parity-phone",
    )
    assert http_resp.status_code == 400

    sub = HostedJobRunner().submit(case, campaign)
    assert sub.job is None
    assert sub.settled is True
    case.refresh_from_db()
    assert case.failure_detail["refusal"]["status"] in (400, 422)
    assert not HostedHarnessJob.no_workspace_objects.filter(
        organization=organization,
        idempotency_key__in=["http-real-parity-phone", case.idempotency_key],
    ).exists()


@pytest.mark.django_db
def test_admission_check_refuses_missing_archive_fixture(organization):
    from simulate.services.certification import CertificationError

    spec = {
        "case_key": "python_chat_unpackaged",
        "source": {
            "kind": "archive",
            "fixture": "python-chat-unpackaged",
            "source_fingerprint": "a" * 64,
        },
        "agent": {"connector": "auto", "credentials": []},
    }
    with patch(
        "simulate.services.certification_fixtures.fixture_exists", return_value=False
    ):
        with pytest.raises(CertificationError) as exc_info:
            HostedJobRunner().check_admission(spec, organization)
    assert exc_info.value.code == "archive_fixture_missing"
    assert "certification_archive_fixture" in exc_info.value.message


@pytest.mark.django_db
def test_admission_check_allows_expected_refusal_negative_case_but_checks_creds(
    organization,
):
    from simulate.services.certification import CertificationError

    bad_phone = {
        "case_key": "phone_connect_bad_e164",
        "source": {"kind": "provider"},
        "agent": {
            "connector": "phone",
            "mode": "connect_only",
            "call_direction": "inbound",
            "config": {"phone_number": "not-e164"},
            "credentials": [],
        },
        "expect": {"outcome": "refused"},
    }
    # Intentionally invalid phone payload passes campaign admission when expect.outcome=refused.
    HostedJobRunner().check_admission(bad_phone, organization)

    # Missing credential set still fails campaign admission even when expect.outcome=refused.
    missing_cred = {
        **bad_phone,
        "agent": {**bad_phone["agent"], "credentials": ["nonexistent-set"]},
    }
    with pytest.raises(CertificationError) as exc_info:
        HostedJobRunner().check_admission(missing_cred, organization)
    assert exc_info.value.code == "credential_set_missing"


@pytest.mark.django_db
def test_admit_hosted_job_directly_strips_all_five_transient_fields(
    organization, workspace
):
    """S1: Direct admit_hosted_job call with all 5 transient fields strips them before
    digest calculation and persistence, moving test_focus into metadata."""
    from simulate.models import HostedHarnessSecret
    from simulate.services.harness_provider import admit_hosted_job, canonical_digest

    base_payload = {
        "schema_version": "futureagi.harness-job.v1",
        "source": {"kind": "remote", "endpoint": "https://echo.example.test/chat"},
        "agent": {
            "connector": "http",
            "config": {"endpoint": "https://echo.example.test/chat"},
            "secret_refs": {},
        },
        "scenario_count": 1,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 4,
            "memory_mb": 8192,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": 3600,
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": [],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 5,
            "max_backoff_seconds": 60,
            "retryable_domains": ["infrastructure"],
        },
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": True,
            "max_artifact_bytes": 0,
        },
        "metadata": {},
    }
    expected_stripped = {
        **base_payload,
        "metadata": {"test_focus": "checkout edge cases"},
    }
    expected_digest = canonical_digest(expected_stripped)

    dirty_payload = {
        **base_payload,
        "metadata": {},
        "credential_values": {"EXTRA_KEY": "sentinel-direct-strip"},
        "required_env_names": ["EXTRA_KEY"],
        "required_env_choices": [["EXTRA_KEY"]],
        "hold_until_checked": True,
        "test_focus": "checkout edge cases",
    }
    with (
        patch(
            "simulate.services.harness_provider._validate_required_credential_files",
            return_value=None,
        ),
        patch("simulate.services.harness_usage.require_harness_authoring"),
    ):
        job, created = admit_hosted_job(
            organization,
            workspace,
            None,
            dirty_payload,
            "direct-strip-idem-1",
            "https://api.test",
        )

    assert created is True
    job.refresh_from_db()
    for field in (
        "credential_values",
        "required_env_names",
        "required_env_choices",
        "hold_until_checked",
        "test_focus",
    ):
        assert field not in job.payload
    assert job.payload["metadata"]["test_focus"] == "checkout edge cases"
    assert job.request_digest == expected_digest
    assert "sentinel-direct-strip" not in str(job.payload)
    extra_ref = job.payload["agent"]["secret_refs"]["EXTRA_KEY"]
    assert HostedHarnessSecret.no_workspace_objects.filter(
        organization=organization, name=extra_ref["key"]
    ).exists()


@pytest.mark.django_db
def test_hosted_job_runner_reuses_existing_job_before_uploading_archive(
    organization, workspace
):
    """S4: When a prior attempt admitted a job but crashed before case.save(), retry
    reuses the existing HostedHarnessJob by idempotency_key without re-uploading."""
    import uuid
    from datetime import timedelta

    from django.utils import timezone

    campaign = CertificationCampaign.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        deployment_id="gke-release:reuse-arch:1",
        deployment_identity={},
        suite_key="production_agents_v2",
        tier="quick",
        suite_digest="sha256:" + "7" * 64,
        normalized_suite={"defaults": {}},
        idempotency_key="cert:reuse-arch:1",
    )
    case_idem = "cert:reuse-arch:1:case"
    existing_job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=case_idem,
        request_digest="sha256:" + "8" * 64,
        schema_version="1.4",
        payload={},
        state=HostedHarnessJob.State.QUEUED,
        seed=1,
        scenario_count=1,
        artifact_level="full",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        current_attempt_number=1,
    )
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="archive_reuse_case",
        sequence=0,
        idempotency_key=case_idem,
        hosted_harness_job=None,
        spec={
            "case_key": "archive_reuse_case",
            "runner": "hosted_job",
            "verify": "build",
            "source": {
                "kind": "archive",
                "fixture": "python-chat-unpackaged",
                "source_fingerprint": "a" * 64,
            },
            "agent": {"connector": "auto", "credentials": []},
            "authorization": {"owner": "simulations"},
        },
    )
    with (
        patch(
            "simulate.services.certification_fixtures.upload_staged_fixture",
            side_effect=AssertionError("must not re-upload archive on retry"),
        ),
        patch(
            "simulate.services.certification_runners.hosted_job.start_gateway_for_job"
        ) as start_mock,
    ):
        sub = HostedJobRunner().submit(case, campaign)

    assert sub.job == existing_job
    case.refresh_from_db()
    assert case.hosted_harness_job_id == existing_job.id
    assert start_mock.call_count == 1


@pytest.mark.django_db
def test_design_runner_advance_client_request_id_fits_column_limit(
    organization, workspace
):
    from simulate.models import (
        HostedHarnessConversation,
        HostedHarnessConversationMessage,
    )

    campaign = CertificationCampaign.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        deployment_id="dep-design-adv",
        deployment_identity={},
        suite_key="production_agents_v2",
        tier="full",
        suite_digest="sha256:" + "9" * 64,
        normalized_suite={"defaults": {}},
        idempotency_key="cert:design-adv:1",
    )
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key="cert:design-adv:job",
        request_digest="sha256:" + "a" * 64,
        schema_version="1.4",
        payload={},
        state=HostedHarnessJob.State.RUNNING,
        seed=1,
        scenario_count=1,
        artifact_level="full",
        max_artifact_bytes=1,
        deadline_at=timezone.now() + timedelta(hours=1),
        current_attempt_number=1,
    )
    conv = HostedHarnessConversation.no_workspace_objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
    )
    msg = HostedHarnessConversationMessage.no_workspace_objects.create(
        conversation=conv,
        sequence=1,
        kind="propose_design",
        content="Design proposal",
        client_request_id="agent-proposal-1",
    )
    # 240-char case.idempotency_key would previously overflow the 128-char column.
    long_case_key = "certification:" + "x" * 226
    assert len(long_case_key) == 240
    case = CertificationCase.no_workspace_objects.create(
        campaign=campaign,
        case_key="build_from_scratch",
        sequence=0,
        idempotency_key=long_case_key,
        hosted_harness_job=job,
        spec={"case_key": "build_from_scratch", "runner": "design"},
    )
    captured = {}

    def _fake_enqueue(j, *, content, client_request_id, kind, reply_to, base_url):
        captured["client_request_id"] = client_request_id
        captured["reply_to"] = reply_to

    with patch(
        "simulate.services.hosted_harness_conversation.enqueue_message",
        side_effect=_fake_enqueue,
    ):
        advanced = DesignRunner().advance(case, campaign)

    assert advanced is True
    assert captured["reply_to"] == msg.id
    assert len(captured["client_request_id"]) <= 128
    assert captured["client_request_id"].startswith("cert-adv:")
    assert captured["client_request_id"].endswith(":1")
