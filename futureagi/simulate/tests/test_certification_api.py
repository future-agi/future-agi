"""Certification campaign API contract tests.

Covers the plan's API guarantees: Idempotency-Key required, org allowlist
gate, tenant scoping, idempotent re-admission, cancel, and secret rejection
in deployment_identity. Temporal calls are mocked — no workflow is started.
"""

import hashlib
import json
from unittest.mock import patch

import pytest
from django.test import override_settings
from django.utils import timezone

from simulate.models import CertificationCampaign, CertificationCase
from simulate.serializers.certification import CertificationCampaignCreateSerializer
from simulate.services.certification_credentials import store_credential_set

BASE = "/simulate/api/certification-campaigns/"
CONFIG_SHA = "49d97932bda309f9b5db84b8d19b9fb977d11d6b9eec090d494db0d9fd24865e"
CREDENTIALS = "agent-one-credentials"


@pytest.fixture(autouse=True)
def _agent_credentials(request):
    """Store the suite's credential set for any test that has an organization."""
    if "organization" in request.fixturenames:
        organization = request.getfixturevalue("organization")
        store_credential_set(organization, CREDENTIALS, {"VAPI_API_KEY": "vapi-test"})


def _deployment_identity(**overrides):
    stable = {
        "namespace": "futureagi",
        "helm_release": {"name": "futureagi-application", "revision": 42},
        "components": [
            {
                "name": "futureagi-application-backend",
                "images": {"application": "repo/backend@sha256:" + "1" * 64},
            },
            {
                "name": "futureagi-application-temporal-worker-simulation-runner",
                "images": {"application": "repo/runner@sha256:" + "2" * 64},
            },
        ],
    }
    value = {
        **stable,
        "kind": "gke_release",
        "release_digest": hashlib.sha256(
            json.dumps(stable, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "alk_snapshot": {"name": "alk-production", "digest": "build-123"},
    }
    value.update(overrides)
    return value


def _deployment_id(identity):
    return (
        f"gke-release:{identity['release_digest'][:16]}:"
        f"{identity['alk_snapshot']['digest']}"
    )


def test_deployment_identity_accepts_immutable_sidecar_images():
    identity = _deployment_identity()
    identity["components"][0]["images"]["token-refresher"] = (
        "repo/token-refresher@sha256:" + "3" * 64
    )
    stable = {key: identity[key] for key in ("namespace", "helm_release", "components")}
    identity["release_digest"] = hashlib.sha256(
        json.dumps(stable, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    serializer = CertificationCampaignCreateSerializer(
        data={
            "deployment_id": _deployment_id(identity),
            "deployment_identity": identity,
        }
    )
    assert serializer.is_valid(), serializer.errors


def _enabled_suite_doc():
    return {
        "version": 2,
        "suite_key": "test_agents_v2",
        "lanes": ["voice_providers"],
        "defaults": {"artifacts": {"level": "full"}, "max_duration_seconds": 3600},
        "authorization": {
            "futureagi": {
                "owner": "cert-team",
                "automated_production_calls": "approved",
                "approved_by": "production-certification-reviewer",
                "approved_at": "2026-10-01T00:00:00Z",
                "target_ownership": "futureagi",
                "target_endpoint_reviewed": True,
            }
        },
        "cases": [
            {
                "case_key": "agent_one__primary",
                "lane": "voice_providers",
                "name": "Agent One",
                "enabled": True,
                "tiers": ["quick", "full"],
                "source": {
                    "kind": "provider",
                },
                "agent": {
                    "connector": "vapi",
                    "mode": "connect_only",
                    "credentials": [CREDENTIALS],
                    "config": {
                        "assistant_id": "8ea1e33d-c4b7-4288-8e3c-50fa2cb539fa",
                        "inbound": True,
                    },
                },
                "verify": "simulate",
                "simulate": {
                    "scenario_count": 2,
                    "seed": 42,
                    "run_test_id": "l2_audio_room_speak_l2",
                },
                "authorization": "futureagi",
            }
        ],
    }


def _post(client, org, payload=None, idem="key-1"):
    identity = _deployment_identity()
    body = {
        "deployment_id": _deployment_id(identity),
        "deployment_identity": identity,
        "suite_key": "test_agents_v2",
    }
    body.update(payload or {})
    return client.post(BASE, body, format="json", HTTP_IDEMPOTENCY_KEY=idem)


@pytest.mark.django_db(transaction=True)
def test_create_requires_idempotency_key(auth_client, organization):
    with override_settings(PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)):
        resp = auth_client.post(
            BASE,
            {
                "deployment_id": _deployment_id(_deployment_identity()),
                "deployment_identity": _deployment_identity(),
                "suite_key": "x",
            },
            format="json",
        )
    assert resp.status_code == 400
    assert "Idempotency-Key" in resp.json()["detail"]


@pytest.mark.django_db(transaction=True)
def test_create_rejected_for_non_allowlisted_org(auth_client):
    resp = _post(auth_client, None)
    assert resp.status_code == 403


@pytest.mark.django_db(transaction=True)
def test_create_rejects_secret_material_in_identity(auth_client, organization):
    with override_settings(PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)):
        resp = _post(
            auth_client,
            organization,
            {"deployment_identity": {"api_key": "sk-live-abc123"}},
        )
    assert resp.status_code == 400


@pytest.mark.django_db(transaction=True)
def test_create_admits_campaign_once_and_materializes_cases(auth_client, organization):
    with (
        override_settings(PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)),
        patch(
            "simulate.services.certification.load_suite",
            return_value=_enabled_suite_doc(),
        ),
        patch(
            "simulate.temporal.client.start_certification_workflow",
            return_value="cert-wf-1",
        ) as start_wf,
    ):
        resp = _post(auth_client, organization)
        assert resp.status_code == 201, resp.json()
        campaign_id = resp.json()["id"]
        assert resp.json()["cases_total"] == 1
        assert len(resp.json()["cases"]) == 1
        body = json.dumps(resp.json())
        for leaked in ("secret_ref", CREDENTIALS, "vapi-test", "harness-vapi_api_key"):
            assert leaked not in body

        # Exact-once: same deployment+suite returns the existing campaign.
        resp2 = _post(auth_client, organization, idem="key-2")
        assert resp2.status_code == 200
        assert resp2.json()["id"] == campaign_id

        assert CertificationCampaign.objects.count() == 1
        assert CertificationCase.objects.count() == 1
        assert start_wf.call_count == 2


@pytest.mark.django_db(transaction=True)
def test_workflow_start_failure_returns_retryable_service_error(
    auth_client, organization
):
    settings = override_settings(
        PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)
    )
    suite = patch(
        "simulate.services.certification.load_suite",
        return_value=_enabled_suite_doc(),
    )
    with (
        settings,
        suite,
        patch(
            "simulate.temporal.client.start_certification_workflow",
            side_effect=RuntimeError("temporal unavailable"),
        ),
    ):
        failed = _post(auth_client, organization)

    assert failed.status_code == 503
    assert failed.json()["code"] == "workflow_unavailable"
    assert CertificationCampaign.objects.count() == 1

    with (
        settings,
        suite,
        patch(
            "simulate.temporal.client.start_certification_workflow",
            return_value="cert-wf-retried",
        ) as start,
    ):
        retried = _post(auth_client, organization, idem="retry-key")

    assert retried.status_code == 200
    start.assert_called_once_with(retried.json()["id"])


@pytest.mark.django_db(transaction=True)
def test_quick_and_full_are_distinct_campaigns(auth_client, organization):
    with (
        override_settings(PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)),
        patch(
            "simulate.services.certification.load_suite",
            return_value=_enabled_suite_doc(),
        ),
        patch("simulate.temporal.client.start_certification_workflow"),
    ):
        quick = _post(auth_client, organization, {"tier": "quick"}, idem="quick-key")
        CertificationCampaign.objects.filter(id=quick.json()["id"]).update(
            state=CertificationCampaign.State.COMPLETED,
            finished_at=timezone.now(),
        )
        full = _post(auth_client, organization, {"tier": "full"}, idem="full-key")

    assert quick.status_code == 201, quick.json()
    assert full.status_code == 201, full.json()
    assert quick.json()["id"] != full.json()["id"]
    assert CertificationCampaign.objects.count() == 2


@pytest.mark.django_db(transaction=True)
def test_duplicate_admission_rejects_conflicting_identity(auth_client, organization):
    with (
        override_settings(PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)),
        patch(
            "simulate.services.certification.load_suite",
            return_value=_enabled_suite_doc(),
        ),
        patch("simulate.temporal.client.start_certification_workflow"),
    ):
        assert _post(auth_client, organization).status_code == 201
        conflict = _deployment_identity(kind="different_release_kind")
        response = _post(
            auth_client,
            organization,
            {"deployment_identity": conflict},
            idem="key-2",
        )
    assert response.status_code == 409
    assert response.json()["code"] == "deployment_identity_conflict"


@pytest.mark.django_db(transaction=True)
def test_create_authenticates_with_deployment_header_contract(
    api_client, organization, workspace, user
):
    from accounts.models import OrgApiKey

    key = OrgApiKey.no_workspace_objects.create(
        name="certification workflow",
        organization=organization,
        workspace=workspace,
        type="user",
        user=user,
    )
    with (
        override_settings(PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)),
        patch(
            "simulate.services.certification.load_suite",
            return_value=_enabled_suite_doc(),
        ),
        patch("simulate.temporal.client.start_certification_workflow"),
    ):
        # Exact 4-key payload sent by deployment#415 scripts/certification/request_campaign.py.
        response = api_client.post(
            BASE,
            {
                "deployment_id": _deployment_id(_deployment_identity()),
                "deployment_identity": _deployment_identity(),
                "suite_key": "test_agents_v1",
                "tier": "quick",
            },
            format="json",
            HTTP_X_API_KEY=key.api_key,
            HTTP_X_SECRET_KEY=key.secret_key,
            HTTP_X_WORKSPACE_ID=str(workspace.id),
            HTTP_IDEMPOTENCY_KEY="header-contract",
        )
    assert response.status_code == 201, response.json()


@override_settings(
    HARNESS_PROVIDER="hosted",
    HOSTED_SANDBOX_PROVIDER="daytona",
    ALK_DAYTONA_DOCKERFILE="",
    ALK_DAYTONA_SNAPSHOT="alk-production",
    ALK_DAYTONA_SNAPSHOT_DIGEST="build-123",
)
def test_harness_health_exposes_configured_snapshot_only_for_allowlisted_org(
    auth_client, organization
):
    non_allowlisted = auth_client.get("/simulate/api/harness-jobs/health/")
    assert non_allowlisted.status_code == 200
    assert "snapshot" not in non_allowlisted.json()

    with override_settings(PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)):
        allowlisted = auth_client.get("/simulate/api/harness-jobs/health/")
    assert allowlisted.status_code == 200
    assert allowlisted.json()["snapshot"] == {
        "name": "alk-production",
        "digest": "build-123",
    }


@pytest.mark.django_db(transaction=True)
def test_retrieve_scoped_to_requesting_org(auth_client, organization):
    from rest_framework.test import APIClient

    from accounts.models import Organization, User

    with (
        override_settings(PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)),
        patch(
            "simulate.services.certification.load_suite",
            return_value=_enabled_suite_doc(),
        ),
        patch("simulate.temporal.client.start_certification_workflow"),
    ):
        resp = _post(auth_client, organization)
        campaign_id = resp.json()["id"]

        # Same-org retrieve works.
        detail = auth_client.get(f"{BASE}{campaign_id}/")
        assert detail.status_code == 200
        assert detail.json()["id"] == campaign_id

        # Another org cannot see it.
        other_org = Organization.objects.create(name="Other Org")
        other_user = User.objects.create_user(
            email="other@futureagi.com",
            password="x",
            name="Other",
            organization=other_org,
        )
        other_client = APIClient()
        other_client.force_authenticate(user=other_user)
        assert other_client.get(f"{BASE}{campaign_id}/").status_code == 404


@pytest.mark.django_db(transaction=True)
def test_cancel_signals_workflow_and_sets_state(auth_client, organization):
    with (
        override_settings(PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)),
        patch(
            "simulate.services.certification.load_suite",
            return_value=_enabled_suite_doc(),
        ),
        patch("simulate.temporal.client.start_certification_workflow"),
        patch("simulate.temporal.client.cancel_certification_workflow") as cancel_wf,
    ):
        resp = _post(auth_client, organization)
        campaign_id = resp.json()["id"]

        cancel = auth_client.post(f"{BASE}{campaign_id}/cancel/", {}, format="json")
        assert cancel.status_code == 200
        assert cancel.json()["state"] in ("canceling", "canceled")
        cancel_wf.assert_called_once()

        rejected = auth_client.post(
            f"{BASE}{campaign_id}/cancel/", {"reason": "unsupported"}, format="json"
        )
        assert rejected.status_code == 400

        # Second cancel on a finished campaign conflicts.
        campaign = CertificationCampaign.no_workspace_objects.get(id=campaign_id)
        campaign.state = CertificationCampaign.State.CANCELED
        campaign.save(update_fields=["state"])
        assert (
            auth_client.post(
                f"{BASE}{campaign_id}/cancel/", {}, format="json"
            ).status_code
            == 409
        )


@pytest.mark.django_db(transaction=True)
def test_campaign_reads_never_contain_credential_values(auth_client, organization):
    from simulate.models import CertificationNotification
    from simulate.services.certification import enqueue_notification
    from simulate.services.certification_credentials import (
        GOOGLE_ADC_ALIAS,
        store_credential_set,
    )

    sentinel_key = "vapi-sentinel-secret-998877"
    sentinel_proj = "proj-sentinel-secret-554433"
    sentinel_adc = json.dumps(
        {
            "type": "service_account",
            "project_id": sentinel_proj,
            "client_email": "cert-sentinel@test.iam.gserviceaccount.com",
            "private_key": "sentinel-private-key-material-112233",
        },
        separators=(",", ":"),
    )
    store_credential_set(
        organization,
        CREDENTIALS,
        {
            "VAPI_API_KEY": sentinel_key,
            "GOOGLE_CLOUD_PROJECT": sentinel_proj,
            GOOGLE_ADC_ALIAS: sentinel_adc,
        },
    )
    sentinels = (
        sentinel_key,
        sentinel_proj,
        "sentinel-private-key-material-112233",
        "cert-sentinel@test.iam.gserviceaccount.com",
    )

    with (
        override_settings(PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)),
        patch(
            "simulate.services.certification.load_suite",
            return_value=_enabled_suite_doc(),
        ),
        patch("simulate.temporal.client.start_certification_workflow"),
        patch("simulate.temporal.client.cancel_certification_workflow"),
    ):
        created = _post(auth_client, organization)
        assert created.status_code == 201, created.json()
        campaign_id = created.json()["id"]

        campaign = CertificationCampaign.no_workspace_objects.get(id=campaign_id)
        enqueue_notification(
            campaign,
            None,
            CertificationNotification.EventKind.CAMPAIGN_STARTED,
            {"suite_key": campaign.suite_key, "deployment_id": campaign.deployment_id},
        )

        retrieved = auth_client.get(f"{BASE}{campaign_id}/")
        listed = auth_client.get(BASE)
        canceled = auth_client.post(f"{BASE}{campaign_id}/cancel/", {}, format="json")

        assert retrieved.status_code == 200
        assert listed.status_code == 200
        assert canceled.status_code == 200

        responses_blob = b"\n".join(
            [created.content, retrieved.content, listed.content, canceled.content]
        ).decode("utf-8")
        campaign.refresh_from_db()
        db_blob = json.dumps(
            {
                "normalized_suite": campaign.normalized_suite,
                "cases": [c.spec for c in campaign.cases.all()],
                "notifications": [n.payload for n in campaign.notifications.all()],
            }
        )
        for sentinel in sentinels:
            assert sentinel not in responses_blob
            assert sentinel not in db_blob


@pytest.mark.django_db(transaction=True)
def test_scheduled_iso_week_creates_distinct_campaigns_and_validates_format(
    auth_client, organization
):
    with (
        override_settings(PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)),
        patch(
            "simulate.services.certification.load_suite",
            return_value=_enabled_suite_doc(),
        ),
        patch("simulate.temporal.client.start_certification_workflow"),
    ):
        week1_id_doc = _deployment_identity(schedule_period="week-2026-W51")
        week1_dep_id = f"{_deployment_id(week1_id_doc)}:week-2026-W51"
        first = _post(
            auth_client,
            organization,
            {"deployment_id": week1_dep_id, "deployment_identity": week1_id_doc},
            idem="sched-w51-1",
        )
        assert first.status_code == 201, first.json()
        assert first.json()["tier"] == "full"

        # Same week twice returns the same campaign (200).
        replay = _post(
            auth_client,
            organization,
            {"deployment_id": week1_dep_id, "deployment_identity": week1_id_doc},
            idem="sched-w51-2",
        )
        assert replay.status_code == 200
        assert replay.json()["id"] == first.json()["id"]

        # Complete first campaign so a new week can start cleanly.
        CertificationCampaign.objects.filter(id=first.json()["id"]).update(
            state=CertificationCampaign.State.COMPLETED,
            finished_at=timezone.now(),
        )

        # Next week on the exact same release creates a distinct campaign (201).
        week2_id_doc = _deployment_identity(schedule_period="week-2026-W52")
        week2_dep_id = f"{_deployment_id(week2_id_doc)}:week-2026-W52"
        second = _post(
            auth_client,
            organization,
            {"deployment_id": week2_dep_id, "deployment_identity": week2_id_doc},
            idem="sched-w52-1",
        )
        assert second.status_code == 201, second.json()
        assert second.json()["id"] != first.json()["id"]

        # Complete second campaign and test daily period (day-YYYY-MM-DD).
        CertificationCampaign.objects.filter(id=second.json()["id"]).update(
            state=CertificationCampaign.State.COMPLETED,
            finished_at=timezone.now(),
        )
        day_id_doc = _deployment_identity(schedule_period="day-2026-12-22")
        day_dep_id = f"{_deployment_id(day_id_doc)}:day-2026-12-22"
        daily = _post(
            auth_client,
            organization,
            {"deployment_id": day_dep_id, "deployment_identity": day_id_doc},
            idem="sched-day-1",
        )
        assert daily.status_code == 201, daily.json()

        # Suffix without schedule_period in identity -> 400.
        plain_doc = _deployment_identity()
        suffix_only = _post(
            auth_client,
            organization,
            {
                "deployment_id": f"{_deployment_id(plain_doc)}:week-2026-W52",
                "deployment_identity": plain_doc,
            },
            idem="bad-suffix-only",
        )
        assert suffix_only.status_code == 400

        # schedule_period without matching suffix on deployment_id -> 400.
        key_only = _post(
            auth_client,
            organization,
            {
                "deployment_id": _deployment_id(week1_id_doc),
                "deployment_identity": week1_id_doc,
            },
            idem="bad-key-only",
        )
        assert key_only.status_code == 400

        # Malformed, non-existent, non-ASCII, or >1 day future periods -> 400.
        for bad_period in (
            None,
            "2026-W52",
            "week-2026-W00",
            "week-2026-W54",
            "week-2025-W53",
            "week-2099-W01",
            "day-2026-02-30",
            "day-2099-01-01",
            "day-٢٠٢٦-12-22",
            123,
        ):
            bad_doc = _deployment_identity(schedule_period=bad_period)
            bad = _post(
                auth_client,
                organization,
                {
                    "deployment_id": f"{_deployment_id(bad_doc)}:{bad_period}",
                    "deployment_identity": bad_doc,
                },
                idem=f"bad-{bad_period}",
            )
            assert bad.status_code == 400, f"expected 400 for {bad_period!r}"


@pytest.mark.django_db(transaction=True)
def test_api_selection_lanes_and_case_keys_validation(auth_client, organization):
    with (
        override_settings(PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)),
        patch(
            "simulate.services.certification.load_suite",
            return_value=_enabled_suite_doc(),
        ),
        patch("simulate.temporal.client.start_certification_workflow"),
    ):
        bad_lane = _post(
            auth_client,
            organization,
            {"lanes": ["nonexistent_lane"]},
            idem="bad-lane-1",
        )
        assert bad_lane.status_code == 422

        bad_key = _post(
            auth_client,
            organization,
            {"case_keys": ["nonexistent_case"]},
            idem="bad-key-1",
        )
        assert bad_key.status_code == 422

        ok = _post(
            auth_client,
            organization,
            {
                "tier": "quick",
                "lanes": ["voice_providers"],
                "case_keys": ["agent_one__primary"],
            },
            idem="sel-ok-1",
        )
        assert ok.status_code == 201, ok.json()
        assert ok.json()["tier"] == "quick"
        assert ok.json()["cases_total"] == 1


@pytest.mark.django_db(transaction=True)
def test_api_non_uuid_pk_returns_404_and_list_filters(auth_client, organization):
    bad_get = auth_client.get("/simulate/api/certification-campaigns/not-a-uuid/")
    assert bad_get.status_code == 404

    bad_cancel = auth_client.post(
        "/simulate/api/certification-campaigns/not-a-uuid/cancel/",
        {},
        format="json",
    )
    assert bad_cancel.status_code == 404

    bad_limit = auth_client.get("/simulate/api/certification-campaigns/?limit=999")
    assert bad_limit.status_code == 400

    bad_tier = auth_client.get("/simulate/api/certification-campaigns/?tier=bogus")
    assert bad_tier.status_code == 400

    ok_filtered = auth_client.get(
        "/simulate/api/certification-campaigns/?limit=10&tier=quick"
    )
    assert ok_filtered.status_code == 200
    assert isinstance(ok_filtered.json(), list)


@pytest.mark.django_db(transaction=True)
def test_failed_campaign_rerun_semantics_and_completed_idempotency(
    auth_client, organization
):
    with (
        override_settings(PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)),
        patch(
            "simulate.services.certification.load_suite",
            return_value=_enabled_suite_doc(),
        ),
        patch(
            "simulate.temporal.client.start_certification_workflow",
            return_value="cert-wf-rerun",
        ) as start_wf,
    ):
        # 1. POST with key A -> 201, attempt 1
        first = _post(auth_client, organization, idem="key-A")
        assert first.status_code == 201, first.json()
        assert first.json()["attempt"] == 1
        first_id = first.json()["id"]
        assert start_wf.call_count == 1

        # 2. Force the campaign to failed.
        CertificationCampaign.no_workspace_objects.filter(id=first_id).update(
            state=CertificationCampaign.State.FAILED,
            finished_at=timezone.now(),
        )

        # 3. POST with key A again -> 200, same id, no workflow started.
        retry_same = _post(auth_client, organization, idem="key-A")
        assert retry_same.status_code == 200, retry_same.json()
        assert retry_same.json()["id"] == first_id
        assert start_wf.call_count == 1

        # 4. POST with key B -> 201, new id, attempt == 2, workflow started.
        rerun = _post(auth_client, organization, idem="key-B")
        assert rerun.status_code == 201, rerun.json()
        assert rerun.json()["id"] != first_id
        assert rerun.json()["attempt"] == 2
        rerun_id = rerun.json()["id"]
        assert start_wf.call_count == 2

        # 5. POST with key B again -> 200, same attempt-2 id.
        CertificationCampaign.no_workspace_objects.filter(id=rerun_id).update(
            state=CertificationCampaign.State.COMPLETED_WITH_FAILURES,
            finished_at=timezone.now(),
        )
        retry_b = _post(auth_client, organization, idem="key-B")
        assert retry_b.status_code == 200, retry_b.json()
        assert retry_b.json()["id"] == rerun_id
        assert start_wf.call_count == 2

        # 5b. Replaying an older key A after attempt 2 fails still returns attempt 1 (no attempt 3).
        retry_old = _post(auth_client, organization, idem="key-A")
        assert retry_old.status_code == 200, retry_old.json()
        assert retry_old.json()["id"] == first_id
        assert start_wf.call_count == 2

        # 6. A completed campaign with a fresh key C returns 200 with no new attempt.
        CertificationCampaign.no_workspace_objects.filter(id=rerun_id).update(
            state=CertificationCampaign.State.COMPLETED,
            finished_at=timezone.now(),
        )
        after_pass = _post(auth_client, organization, idem="key-C")
        assert after_pass.status_code == 200, after_pass.json()
        assert after_pass.json()["id"] == rerun_id
        assert after_pass.json()["attempt"] == 2
        assert start_wf.call_count == 2
        assert CertificationCampaign.no_workspace_objects.count() == 2

        # 7. Reusing an existing Idempotency-Key for a different tier or selection returns 422.
        reused = _post(auth_client, organization, {"tier": "quick"}, idem="key-A")
        assert reused.status_code == 422, reused.json()
        assert reused.json()["code"] == "idempotency_key_reused"
        assert CertificationCampaign.no_workspace_objects.count() == 2


@pytest.mark.django_db(transaction=True)
def test_active_campaign_conflict_includes_active_campaign_metadata(
    auth_client, organization
):
    with (
        override_settings(PRODUCTION_CERTIFICATION_ORG_ALLOWLIST=str(organization.id)),
        patch(
            "simulate.services.certification.load_suite",
            return_value=_enabled_suite_doc(),
        ),
        patch("simulate.temporal.client.start_certification_workflow"),
    ):
        first = _post(auth_client, organization, {"tier": "quick"}, idem="active-1")
        assert first.status_code == 201, first.json()
        first_body = first.json()

        other_identity = _deployment_identity(
            alk_snapshot={"name": "alk-production", "digest": "build-999"}
        )
        conflict = _post(
            auth_client,
            organization,
            {
                "tier": "quick",
                "deployment_id": _deployment_id(other_identity),
                "deployment_identity": other_identity,
            },
            idem="active-2",
        )
        assert conflict.status_code == 409, conflict.json()
        payload = conflict.json()
        assert payload["code"] == "campaign_active"
        active = payload["active_campaign"]
        assert active["id"] == first_body["id"]
        assert active["tier"] == "quick"
        assert active["state"] == first_body["state"]
        assert active["deployment_id"] == first_body["deployment_id"]
        assert active["created_at"]
        assert "started_at" in active
