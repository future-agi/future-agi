"""Unit and integration tests for agentcc ops modules: retention, keys, retirement, batches."""

from __future__ import annotations

import hashlib
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
import redis
from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import CommandError
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from accounts.models import Organization
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import (
    AgentccAPIKey,
    AgentccBatchJob,
    AgentccDelegatedGrant,
    AgentccOrgConfig,
    AgentccRequestLog,
    AgentccSavedLogRetention,
)
from agentcc.services import (
    auth_bridge,
    batch_access,
    batch_cancellations,
    batch_jobs,
    batch_submission_recovery,
    delegation_snapshot,
    key_issuance,
    key_revocation_authority,
    key_transactions,
    retention,
    retirement_733,
)
from agentcc.services.gateway_client import GatewayClientError
from tfc.temporal.schedules.agentcc_batches import poll_agentcc_batches_activity

pytestmark = [pytest.mark.django_db, pytest.mark.integration]


class TestRetentionOps:
    def test_retention_policy_parsing_and_budget_floor_days(self):
        assert retention.retention_policy(None) == retention.RetentionPolicy(None, None)
        assert retention.retention_policy(
            {"retention": {"request_log_days": True}}
        ) == (retention.RetentionPolicy(None, None))
        assert retention.retention_policy(
            {"retention": {"request_log_days": 30.0}}
        ) == retention.RetentionPolicy(30, 30)
        assert retention.retention_policy(
            {"retention": {"request_log_days": 30, "attempt_days": 7}}
        ) == retention.RetentionPolicy(30, 7)

        assert retention.retention_floor_days({}) == 0
        assert (
            retention.retention_floor_days({"org_limit": 10, "org_period": "daily"})
            == 1
        )
        assert (
            retention.retention_floor_days({"org_limit": 10, "org_period": "weekly"})
            == 7
        )
        assert (
            retention.retention_floor_days({"org_limit": 10, "org_period": "monthly"})
            == 31
        )
        assert (
            retention.retention_floor_days({"org_limit": 10, "org_period": "total"})
            is None
        )

    def test_purge_org_and_expired_request_records_with_error_isolation(
        self, organization, settings
    ):
        # Where the private part of Cloud lies beside this one, only the switch deletes.
        settings.RETENTION_DELETES_DATA = True
        now = timezone.now()
        AgentccOrgConfig.no_workspace_objects.create(
            organization=organization,
            version=1,
            is_active=True,
            privacy={"retention": {"request_log_days": 7}},
        )
        AgentccSavedLogRetention.objects.create(
            organization=organization, request_log_days=7
        )
        old_log = AgentccRequestLog.objects.create(
            organization=organization,
            request_id="req-ret-old",
            model="gpt-4o",
            provider="openai",
            started_at=now - timedelta(days=10),
        )
        fresh_log = AgentccRequestLog.objects.create(
            organization=organization,
            request_id="req-ret-fresh",
            model="gpt-4o",
            provider="openai",
            started_at=now - timedelta(days=2),
        )

        with patch(
            "agentcc.services.retention.resolve_org_gateway_log_policy_days",
            return_value=None,
        ):
            result = retention.purge_expired_request_records(now=now)
            again = retention.purge_expired_request_records(now=now)
        assert result[str(organization.pk)]["logs"] == 1
        assert again[str(organization.pk)]["logs"] == 0
        # Rolled up into the spend ledger and removed.
        assert not AgentccRequestLog._base_manager.filter(pk=old_log.pk).exists()
        assert AgentccRequestLog._base_manager.filter(pk=fresh_log.pk).exists()

        # Verify per-org failure isolation raises RetentionPurgeError after processing others.
        other_org = Organization.objects.create(name="Retention Other Org")
        AgentccOrgConfig.no_workspace_objects.create(
            organization=other_org,
            version=1,
            is_active=True,
            privacy={"retention": {"request_log_days": 7}},
        )
        AgentccSavedLogRetention.objects.create(
            organization=other_org, request_log_days=7
        )
        seen = []

        def flaky_purge(org, policy, *, now=None, batch_size=5000):
            seen.append(org.pk)
            if org.pk == organization.pk:
                raise RuntimeError("boom")
            return {"logs": 0, "outcomes": 0, "attempts": 0}

        with (
            patch(
                "agentcc.services.retention.resolve_org_gateway_log_policy_days",
                return_value=None,
            ),
            patch(
                "agentcc.services.retention.purge_org_request_records",
                side_effect=flaky_purge,
            ),
            pytest.raises(retention.RetentionPurgeError),
        ):
            retention.purge_expired_request_records(now=now)
        assert organization.pk in seen
        assert other_org.pk in seen


class TestKeyTransactionsAndIssuance:
    def test_require_boundary_refuses_ambient_transaction(self):
        with transaction.atomic():
            with pytest.raises(key_issuance.KeyTransactionUnavailable):
                key_transactions.require_key_transaction_boundary()

    @pytest.mark.django_db(transaction=True)
    def test_key_creation_transaction_commits_then_activates_or_fails_closed(
        self, organization, user
    ):
        OrganizationMembership.objects.get_or_create(
            user=user,
            organization=organization,
            defaults={"is_active": True, "deleted": False},
        )
        fake_gw = MagicMock()
        fake_gw.import_committed_key.return_value = True
        fake_gw.revoke_key_confirmed.return_value = True

        with patch.object(auth_bridge, "get_gateway_client", return_value=fake_gw):
            with key_transactions.key_creation_transaction() as issuance:
                api_key, raw_key = issuance.provision_key(
                    name="tx-happy",
                    owner=user.email,
                    user=user,
                    organization=organization,
                    metadata={"org_id": "forged", "env": "prod"},
                )

        assert raw_key.startswith(auth_bridge.GATEWAY_KEY_SCHEME)
        assert issuance.committed is True
        assert issuance.provisioned is True
        api_key.refresh_from_db()
        assert api_key.status == AgentccAPIKey.ACTIVE
        assert api_key.metadata["org_id"] == str(organization.pk)
        assert api_key.metadata["env"] == "prod"
        fake_gw.import_committed_key.assert_called_once()

        # Gateway failure marks row failed and triggers compensating revoke.
        failing_gw = MagicMock()
        failing_gw.import_committed_key.return_value = False
        failing_gw.revoke_key_confirmed.return_value = True

        with patch.object(auth_bridge, "get_gateway_client", return_value=failing_gw):
            with key_transactions.key_creation_transaction() as fail_issuance:
                failed_key, _ = fail_issuance.provision_key(
                    name="tx-fail",
                    owner=user.email,
                    user=user,
                    organization=organization,
                )

        assert fail_issuance.committed is True
        assert fail_issuance.provisioned is False
        failed_key.refresh_from_db()
        assert failed_key.status == getattr(AgentccAPIKey, "FAILED", "failed")
        failing_gw.revoke_key_confirmed.assert_called_once_with(
            failed_key.gateway_key_id
        )

        # Standalone revoke marks REVOKED, records audit, and pushes revocation.
        revoke_gw = MagicMock()
        revoke_gw.revoke_key_confirmed.return_value = True
        with (
            patch.object(auth_bridge, "get_gateway_client", return_value=revoke_gw),
            patch("agentcc.services.key_transactions.record_key_event") as audit_mock,
        ):
            revoked, gw_failed = key_transactions.revoke_key_with_audit(api_key, user)
        assert revoked.status == AgentccAPIKey.REVOKED
        assert gw_failed is False
        audit_mock.assert_called_once()
        revoke_gw.revoke_key_confirmed.assert_called_once_with(api_key.gateway_key_id)


class TestKeyRevocationAuthority:
    def test_validate_billing_redis_database_checks_db_index(self):
        with override_settings(REDIS_URL="redis://localhost:6379/4"):
            key_revocation_authority._fallback_validate_billing_redis_database(
                {"AGENTCC_REDIS_DB": "4", "REDIS_URL": "redis://localhost:6379/4"}
            )
            with pytest.raises(ImproperlyConfigured):
                key_revocation_authority._fallback_validate_billing_redis_database(
                    {"AGENTCC_REDIS_DB": "5", "REDIS_URL": "redis://localhost:6379/4"}
                )
            with pytest.raises(ImproperlyConfigured):
                key_revocation_authority._fallback_validate_billing_redis_database(
                    {"AGENTCC_REDIS_DB": "-1", "REDIS_URL": "redis://localhost:6379/4"}
                )
        # Dedicated AGENTCC_BILLING_REDIS_URL matching AGENTCC_REDIS_DB passes
        # even while Django's shared REDIS_URL stays on DB 0 (PCERT-4).
        from agentcc.hosted import validate_billing_redis_database

        with override_settings(
            REDIS_URL="redis://redis:6379/0",
            AGENTCC_BILLING_REDIS_URL="redis://redis:6379/6",
        ):
            env_ok = {
                "AGENTCC_REDIS_DB": "6",
                "REDIS_URL": "redis://redis:6379/0",
                "AGENTCC_BILLING_REDIS_URL": "redis://redis:6379/6",
            }
            validate_billing_redis_database(env_ok)
            key_revocation_authority._fallback_validate_billing_redis_database(env_ok)
            env_bad = {
                "AGENTCC_REDIS_DB": "6",
                "REDIS_URL": "redis://redis:6379/0",
                "AGENTCC_BILLING_REDIS_URL": "redis://redis:6379/5",
            }
            with pytest.raises(ImproperlyConfigured):
                validate_billing_redis_database(env_bad)
            with pytest.raises(ImproperlyConfigured):
                key_revocation_authority._fallback_validate_billing_redis_database(
                    env_bad
                )

    def test_revocation_authority_prefers_billing_redis_url_over_shared(self):
        fake_client = MagicMock()
        fake_client.sismember.return_value = True
        with (
            override_settings(
                REDIS_URL="redis://redis:6379/0",
                AGENTCC_BILLING_REDIS_URL="redis://redis:6379/6",
            ),
            patch.dict(
                "os.environ",
                {
                    "AGENTCC_REDIS_DB": "6",
                    "REDIS_URL": "redis://redis:6379/0",
                    "AGENTCC_BILLING_REDIS_URL": "redis://redis:6379/6",
                },
                clear=False,
            ),
            patch("redis.Redis.from_url", return_value=fake_client) as mock_from_url,
        ):
            assert (
                key_revocation_authority.credential_is_revoked("legacy-id", "") is True
            )
        mock_from_url.assert_called_once()
        assert mock_from_url.call_args.args[0] == "redis://redis:6379/6"

    def test_credential_is_revoked_checks_legacy_and_hash_and_fails_closed(self):
        valid_hash = hashlib.sha256(b"pk-synthetic-test-key").hexdigest()
        fake_client = MagicMock()
        fake_client.sismember.side_effect = lambda key, val: (
            (key == key_revocation_authority.LEGACY_REVOCATIONS and val == "legacy-id")
            or (
                key == key_revocation_authority.CREDENTIAL_REVOCATIONS
                and val == valid_hash.lower()
            )
        )

        with (
            override_settings(REDIS_URL="redis://localhost:6379/0"),
            patch.dict("os.environ", {}, clear=False),
            patch("redis.Redis.from_url", return_value=fake_client),
        ):
            assert (
                key_revocation_authority.credential_is_revoked("legacy-id", "") is True
            )
            assert (
                key_revocation_authority.credential_is_revoked(
                    "other-id", valid_hash.upper()
                )
                is True
            )
            assert (
                key_revocation_authority.credential_is_revoked("clean-id", "0" * 64)
                is False
            )
            with pytest.raises(key_revocation_authority.RevocationAuthorityUnavailable):
                key_revocation_authority.credential_is_revoked("clean-id", "not-hex")

        # Empty key_id fails closed.
        with pytest.raises(key_revocation_authority.RevocationAuthorityUnavailable):
            key_revocation_authority.credential_is_revoked("", valid_hash)

        # Missing REDIS_URL fails closed.
        with (
            override_settings(REDIS_URL=""),
            pytest.raises(key_revocation_authority.RevocationAuthorityUnavailable),
        ):
            key_revocation_authority.credential_is_revoked("k1", valid_hash)

        # Unreachable Redis fails closed without leaking credentials or URL.
        broken_client = MagicMock()
        broken_client.sismember.side_effect = redis.exceptions.ConnectionError(
            "secret-password@10.0.0.9:6379"
        )
        with (
            override_settings(REDIS_URL="redis://:secret-password@10.0.0.9:6379/0"),
            patch("redis.Redis.from_url", return_value=broken_client),
            pytest.raises(
                key_revocation_authority.RevocationAuthorityUnavailable
            ) as err,
        ):
            key_revocation_authority.credential_is_revoked("k1", valid_hash)
        assert "secret-password" not in str(err.value)
        assert "10.0.0.9" not in str(err.value)


class TestRetirement733AndReadback:
    def test_load_adapter_fails_clearly_when_uninstalled(self):
        with (
            patch(
                "agentcc.services.retirement_733.import_module", side_effect=ImportError
            ),
            pytest.raises(CommandError, match="accounts.services.retirement_733"),
        ):
            retirement_733.load_adapter()

    def test_selected_keys_and_retire_selected_keys_with_readback(
        self, organization, user
    ):
        batch_key = AgentccAPIKey.objects.create(
            organization=organization,
            gateway_key_id="key-retire-batch",
            name="console-batch-001",
            owner="playground",
            user=user,
            status=AgentccAPIKey.ACTIVE,
        )
        adopted_key = AgentccAPIKey.objects.create(
            organization=organization,
            gateway_key_id="key-retire-adopted",
            name="legacy-sync",
            owner="",
            user=None,
            key_hash="",
            status=AgentccAPIKey.ACTIVE,
        )
        personal_key = AgentccAPIKey.objects.create(
            organization=organization,
            gateway_key_id="key-keep-personal",
            name="personal-prod-key",
            owner=user.email,
            user=user,
            key_hash="a" * 64,
            status=AgentccAPIKey.ACTIVE,
        )

        selected_ids = set(
            retirement_733.selected_keys().values_list("gateway_key_id", flat=True)
        )
        assert "key-retire-batch" in selected_ids
        assert "key-retire-adopted" in selected_ids
        assert "key-keep-personal" not in selected_ids

        # Refuses when issuance_is_off is False.
        on_adapter = MagicMock()
        on_adapter.issuance_is_off.return_value = False
        with pytest.raises(CommandError, match="not switched off"):
            retirement_733.retire_selected_keys(on_adapter)

        # Dry run counts selected keys without revoking or recording.
        off_adapter = MagicMock()
        off_adapter.issuance_is_off.return_value = True
        dry = retirement_733.retire_selected_keys(off_adapter, dry_run=True)
        assert dry["selected"] >= 2
        assert dry["revoked"] == []
        off_adapter.record.assert_not_called()

        # Live run revokes locally and verifies via gateway list_keys readback.
        fake_gw = MagicMock()
        fake_gw.revoke_key.return_value = {}
        fake_gw.list_keys.return_value = {
            "data": [
                {"id": "key-retire-batch", "status": "revoked"},
                {"id": "key-retire-adopted", "status": "active"},
            ]
        }
        with patch.object(auth_bridge, "get_gateway_client", return_value=fake_gw):
            report = retirement_733.retire_selected_keys(off_adapter, dry_run=False)

        assert "key-retire-batch" in report["revoked"]
        assert "key-retire-adopted" in report["pending"]
        batch_key.refresh_from_db()
        adopted_key.refresh_from_db()
        personal_key.refresh_from_db()
        assert batch_key.status == AgentccAPIKey.REVOKED
        assert adopted_key.status == AgentccAPIKey.REVOKED
        assert personal_key.status == AgentccAPIKey.ACTIVE
        assert off_adapter.record.call_count >= 2


class TestBatchJobsAndDelegationOps:
    @pytest.mark.django_db(transaction=True)
    def test_batch_job_lifecycle_poll_lost_and_temporal_activity(
        self, organization, user
    ):
        minted = AgentccAPIKey.objects.create(
            organization=organization,
            gateway_key_id="key-batch-1",
            name="console-batch-1",
            owner=user.email,
            user=user,
            status=AgentccAPIKey.ACTIVE,
        )
        job = batch_jobs.record_submitted(
            organization,
            {"batch_id": "batch-live-1", "status": "processing", "total": 4},
            api_key=minted,
            user=user,
        )
        assert batch_jobs.job_for(organization, "batch-live-1").pk == job.pk
        assert batch_jobs.is_delegated_job(job) is False

        lost_job = AgentccBatchJob.objects.create(
            organization=organization,
            created_by=user,
            gateway_batch_id="batch-lost-1",
            gateway_key_id="dlg_grant123",
            status=AgentccBatchJob.PROCESSING,
            total=2,
        )
        assert batch_jobs.is_delegated_job(lost_job) is True

        fake_gw = MagicMock()

        def fake_get_batch(batch_id, org_id=None):
            if batch_id == "batch-live-1":
                return {"batch_id": batch_id, "status": "completed", "total": 4}
            raise GatewayClientError("not found", status_code=404)

        fake_gw.get_batch.side_effect = fake_get_batch
        fake_gw.revoke_key.return_value = {}

        with (
            patch(
                "agentcc.services.batch_jobs.get_gateway_client", return_value=fake_gw
            ),
            patch("agentcc.services.webhook_delivery.deliver_webhook_events"),
        ):
            res = poll_agentcc_batches_activity()

        assert res["checked"] >= 2
        assert res["notified"] >= 2
        assert res["lost"] >= 1
        job.refresh_from_db()
        lost_job.refresh_from_db()
        minted.refresh_from_db()
        assert job.status == AgentccBatchJob.COMPLETED
        assert job.notified is True
        assert minted.status == AgentccAPIKey.REVOKED
        assert lost_job.status == AgentccBatchJob.FAILED
        assert lost_job.notified is True

    def test_batch_access_cancellations_recovery_and_delegation_snapshot(
        self, organization, user
    ):
        assert batch_cancellations.retry_cancellations(MagicMock()) == 0
        assert batch_submission_recovery.recover_submissions(MagicMock()) == 0

        # Authorized job lookup fails closed for unauthenticated request.
        anon_req = MagicMock(organization=organization, user=None)
        assert batch_access.authorized_job(anon_req, "missing-batch") is None

        # Delegation snapshot returns revoked_batch_grants cleanly even when no grants exist.
        grant = AgentccDelegatedGrant.objects.create(
            organization=organization,
            grantor=user,
            agent_id="agent-ops-1",
            scopes=["batch:read"],
            expires_at=timezone.now() + timedelta(hours=1),
        )
        assert "agent-ops-1" in str(grant)
        snap = delegation_snapshot.delegation_snapshot()
        assert isinstance(snap, dict)
