"""Gateway log ingestion drops malformed/NUL key ids individually without failing
the rest of a mixed batch, and never attributes logs via inactive (revoked,
expired, or soft-deleted) keys or marks inactive keys as used."""

import pytest
from rest_framework import status
from structlog.testing import capture_logs

from accounts.models import Organization
from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.views import webhook as webhook_module

WEBHOOK_URL = "/agentcc/webhook/logs/"
WEBHOOK_SECRET = "synthetic-webhook-secret"


def _entry(request_id: str, **fields) -> dict:
    return {
        "request_id": request_id,
        "model": "gpt-4o-mini",
        "provider": "openai",
        "status_code": 200,
        **fields,
    }


def _stored_orgs() -> dict:
    return dict(
        AgentccRequestLog.no_workspace_objects.values_list(
            "request_id", "organization_id"
        )
    )


def _post_logs(api_client, logs: list[dict]):
    return api_client.post(
        WEBHOOK_URL,
        {"logs": logs},
        format="json",
        HTTP_X_WEBHOOK_SECRET=WEBHOOK_SECRET,
    )


@pytest.fixture
def other_org(db):
    return Organization.objects.create(name="Other Gateway Org")


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestGatewayWebhookInactiveAndNulKeys:
    @pytest.fixture(autouse=True)
    def _configure_webhook_secret(self, monkeypatch):
        monkeypatch.setattr(webhook_module, "AGENTCC_WEBHOOK_SECRET", WEBHOOK_SECRET)

    @pytest.mark.parametrize(
        "bad_fields",
        [
            {"auth_key_id": "bad\x00key"},
            {"api_key_id": "bad\x00key"},
            {"auth_key_id": "bad\x00key", "metadata": {"org_id": "USE_ORG"}},
            {"auth_key_id": "key-owner", "api_key_id": "bad\x00key"},
            {"auth_key_id": ["not-a-string"]},
            {"auth_key_id": 12345},
        ],
        ids=[
            "nul-in-auth-key-id",
            "nul-in-api-key-id",
            "nul-auth-key-with-metadata-org",
            "valid-auth-key-with-nul-api-key",
            "list-auth-key-id",
            "int-auth-key-id",
        ],
    )
    def test_malformed_or_nul_key_id_drops_alone_and_rest_of_batch_ingests(
        self, api_client, organization, other_org, bad_fields
    ):
        owner_key = AgentccAPIKey.objects.create(
            gateway_key_id="key-owner",
            name="owner-active",
            organization=organization,
            status=AgentccAPIKey.ACTIVE,
        )
        other_key = AgentccAPIKey.objects.create(
            gateway_key_id="key-other",
            name="other-active",
            organization=other_org,
            status=AgentccAPIKey.ACTIVE,
        )

        entry_fields = dict(bad_fields)
        if entry_fields.get("metadata") == {"org_id": "USE_ORG"}:
            entry_fields["metadata"] = {"org_id": str(organization.id)}

        with capture_logs() as logs:
            resp = _post_logs(
                api_client,
                [
                    _entry(
                        "owner-1",
                        auth_key_id="key-owner",
                        metadata={"org_id": str(organization.id)},
                    ),
                    _entry("bad-1", **entry_fields),
                    _entry(
                        "other-1",
                        api_key_id="key-other",
                        metadata={"org_id": str(other_org.id)},
                    ),
                ],
            )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        body = resp.json()
        assert body["status"] is True
        assert body["result"]["ingested"] == 2
        assert _stored_orgs() == {
            "owner-1": organization.id,
            "other-1": other_org.id,
        }

        owner_key.refresh_from_db()
        other_key.refresh_from_db()
        assert owner_key.last_used_at is not None
        assert other_key.last_used_at is not None

        skipped = [
            log
            for log in logs
            if log.get("event") == "log_ingestion_skipped_malformed_key_id"
        ]
        assert len(skipped) == 1
        assert skipped[0]["log_count"] == 1

    @pytest.mark.parametrize("inactive_kind", ["revoked", "expired", "deleted"])
    def test_inactive_key_does_not_place_logs_or_update_last_used_at(
        self, api_client, organization, inactive_kind
    ):
        active_key = AgentccAPIKey.objects.create(
            gateway_key_id="key-active",
            name="active-key",
            organization=organization,
            status=AgentccAPIKey.ACTIVE,
        )
        status_by_kind = {
            "revoked": AgentccAPIKey.REVOKED,
            "expired": AgentccAPIKey.EXPIRED,
            "deleted": AgentccAPIKey.ACTIVE,
        }
        inactive_key = AgentccAPIKey.objects.create(
            gateway_key_id="key-inactive",
            name="inactive-key",
            organization=organization,
            status=status_by_kind[inactive_kind],
        )
        if inactive_kind == "deleted":
            inactive_key.delete()

        with capture_logs() as logs:
            resp = _post_logs(
                api_client,
                [
                    _entry("inactive-1", auth_key_id="key-inactive"),
                    _entry(
                        "active-1",
                        auth_key_id="key-active",
                        metadata={"org_id": str(organization.id)},
                    ),
                ],
            )

        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.json()["result"]["ingested"] == 1
        assert _stored_orgs() == {"active-1": organization.id}

        active_key.refresh_from_db()
        assert active_key.last_used_at is not None
        stored_inactive = AgentccAPIKey.all_objects.get(pk=inactive_key.pk)
        assert stored_inactive.last_used_at is None

        skipped = [
            log for log in logs if log.get("event") == "log_ingestion_skipped_no_org"
        ]
        assert len(skipped) == 1
        assert skipped[0]["log_count"] == 1

    @pytest.mark.parametrize(
        "inactive_status", [AgentccAPIKey.REVOKED, AgentccAPIKey.EXPIRED]
    )
    def test_inactive_key_with_metadata_org_fallback_still_never_updates_last_used_at(
        self, api_client, organization, inactive_status
    ):
        inactive_key = AgentccAPIKey.objects.create(
            gateway_key_id="key-inflight-inactive",
            name="inflight-inactive",
            organization=organization,
            status=inactive_status,
        )

        entry = _entry(
            "inflight-1",
            auth_key_id="key-inflight-inactive",
            metadata={"org_id": str(organization.id)},
        )
        resp = _post_logs(api_client, [entry])

        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.json()["result"]["ingested"] == 1
        assert _stored_orgs() == {"inflight-1": organization.id}
        inactive_key.refresh_from_db()
        assert inactive_key.last_used_at is None

    def test_reissued_key_id_attributes_and_updates_only_the_active_org_key(
        self, api_client, organization, other_org
    ):
        deleted_key = AgentccAPIKey.objects.create(
            gateway_key_id="key-reissued",
            name="old-deleted",
            organization=organization,
            status=AgentccAPIKey.ACTIVE,
        )
        deleted_key.delete()

        active_other_key = AgentccAPIKey.objects.create(
            gateway_key_id="key-reissued",
            name="new-active",
            organization=other_org,
            status=AgentccAPIKey.ACTIVE,
        )

        entry = _entry(
            "reissued-1",
            auth_key_id="key-reissued",
            metadata={"org_id": str(other_org.id)},
        )
        resp = _post_logs(api_client, [entry])

        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.json()["result"]["ingested"] == 1
        assert _stored_orgs() == {"reissued-1": other_org.id}
        active_other_key.refresh_from_db()
        assert active_other_key.last_used_at is not None
        assert AgentccAPIKey.all_objects.get(pk=deleted_key.pk).last_used_at is None
