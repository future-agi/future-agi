"""Unit and integration tests for the managed-credits settled-entries ledger."""

from __future__ import annotations

import io
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization
from agentcc.models.settled_entries import (
    AgentccSettledEntriesConsumer,
    AgentccSettledEntriesCursor,
    AgentccSettledEntryQuarantine,
    AgentccSettledEntrySequence,
    SettledEntriesRevision,
)
from agentcc.services import settled_entries as stream
from ee.usage.models.managed_credits import ManagedCreditEntry
from tfc.temporal.schedules.agentcc_managed import (
    publish_settled_entries_backlog_activity,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

LIST_URL = "/agentcc/managed-credits/settled-entries/"
ACK_URL = "/agentcc/managed-credits/settled-entries/ack/"
RECOVER_URL = "/agentcc/managed-credits/settled-entries/recover/"


def _subject(organization, subject_org_id="ee-org-1"):
    return {"orgId": subject_org_id, "faOrgId": str(organization.pk)}


def _create_spend(
    organization,
    *,
    request_id: str,
    idempotency_key: str,
    amount_micros: int = -250_000,
    model: str = "gpt-4o-mini",
    provider: str = "openai",
    occurred_at=None,
):
    return ManagedCreditEntry.objects.create(
        organization=organization,
        kind=ManagedCreditEntry.Kind.SPEND,
        amount_micros=amount_micros,
        idempotency_key=idempotency_key,
        request_id=request_id,
        model=model,
        provider=provider,
        occurred_at=occurred_at or timezone.now(),
    )


class TestSettledEntriesConsumerAndPublication:
    def test_provision_and_set_revision_lifecycle(self, organization):
        consumer = stream.provision_consumer(
            organization,
            subject_org_id="ee-org-alpha",
            consumer_id="consumer-alpha",
        )
        assert consumer.contract_revision == SettledEntriesRevision.R21B
        assert consumer.epoch == 1
        assert AgentccSettledEntriesConsumer.objects.filter(
            organization=organization, consumer_id="consumer-alpha"
        ).exists()

        # Re-provisioning with identical values is idempotent.
        again = stream.provision_consumer(
            organization,
            subject_org_id="ee-org-alpha",
            consumer_id="consumer-alpha",
        )
        assert again.pk == consumer.pk
        assert again.epoch == 1

        # Moving contract revision bumps epoch and resets progress.
        updated = stream.set_contract_revision(consumer, SettledEntriesRevision.R21C)
        assert updated.contract_revision == SettledEntriesRevision.R21C
        assert updated.epoch == 2
        assert updated.checkpoint_sequence == 0
        assert updated.has_progress is False

    def test_management_command_provision_set_revision_and_quarantine(
        self, organization
    ):
        out = io.StringIO()
        call_command(
            "agentcc_settled_entries_consumer",
            "provision",
            "--org",
            str(organization.pk),
            "--subject-org-id",
            "ee-org-cli",
            "--consumer-id",
            "consumer-cli",
            stdout=out,
        )
        provisioned = json.loads(out.getvalue())
        assert provisioned["consumer_id"] == "consumer-cli"
        assert provisioned["contract_revision"] == "r2.1b"
        assert provisioned["epoch"] == 1

        rev_out = io.StringIO()
        call_command(
            "agentcc_settled_entries_consumer",
            "set-revision",
            "--consumer-id",
            "consumer-cli",
            "--revision",
            "r2.1d",
            stdout=rev_out,
        )
        revised = json.loads(rev_out.getvalue())
        assert revised["contract_revision"] == "r2.1d"
        assert revised["epoch"] == 2

        # Create an ineligible spend row (invalid request_id -> request_id)
        bad = _create_spend(
            organization,
            request_id="req with spaces",
            idempotency_key="settle-bad-req-cli",
            amount_micros=-100,
        )
        stream.publish_backlogs()

        q_out = io.StringIO()
        call_command(
            "agentcc_settled_entries_consumer",
            "quarantine",
            "--org",
            str(organization.pk),
            stdout=q_out,
        )
        q_data = json.loads(q_out.getvalue())
        assert q_data["count"] == 1
        assert q_data["by_reason"] == {"request_id": 1}
        assert q_data["entries"][0]["entry_id"] == str(bad.pk)

        with pytest.raises(CommandError):
            call_command(
                "agentcc_settled_entries_consumer",
                "set-revision",
                "--consumer-id",
                "does-not-exist",
                "--revision",
                "r2.1c",
            )

    @pytest.mark.django_db(transaction=True)
    def test_temporal_schedule_activity_executes_publish_backlogs(self, organization):
        stream.provision_consumer(
            organization,
            subject_org_id="ee-org-sched",
            consumer_id="consumer-sched",
        )
        entry = _create_spend(
            organization,
            request_id="req-sched-1",
            idempotency_key="settle-sched-1",
            amount_micros=-42_000,
        )

        result = publish_settled_entries_backlog_activity()
        assert result.get("skipped") is not True
        assert result["organizations"] >= 1
        assert result["published"] >= 1
        assert AgentccSettledEntrySequence.objects.filter(
            organization=organization, entry_id=entry.pk
        ).exists()


class TestSettledEntriesStreamFlow:
    def test_list_pin_replay_ack_and_quarantine(self, organization):
        stream.provision_consumer(
            organization,
            subject_org_id="ee-org-flow",
            consumer_id="consumer-flow",
        )
        good_1 = _create_spend(
            organization,
            request_id="req-good-1",
            idempotency_key="settle-good-1",
            amount_micros=-120_000,
        )
        bad = _create_spend(
            organization,
            request_id="bad request id with spaces",
            idempotency_key="settle-bad-req",
            amount_micros=-10_000,
        )
        good_2 = _create_spend(
            organization,
            request_id="req-good-2",
            idempotency_key="settle-good-2",
            amount_micros=-330_000,
        )

        subj = _subject(organization, "ee-org-flow")
        raw_page_1 = stream.list_entries(organization, subj, None)
        page_1 = json.loads(raw_page_1)

        # Replay of bootstrap call with cursor=None returns byte-identical payload.
        assert stream.list_entries(organization, subj, None) == raw_page_1

        assert len(page_1["entries"]) == 2
        assert [e["requestId"] for e in page_1["entries"]] == [
            "req-good-1",
            "req-good-2",
        ]
        assert page_1["entries"][0]["actual"] == {
            "unit": "usd_micros",
            "micros": 120_000,
        }
        assert page_1["caughtUp"] is True
        assert AgentccSettledEntryQuarantine.objects.filter(
            organization=organization, entry_id=bad.pk, reason="request_id"
        ).exists()
        assert (
            AgentccSettledEntrySequence.objects.filter(
                organization=organization, entry_id__in=[good_1.pk, good_2.pk]
            ).count()
            == 2
        )

        # Mismatched pageId on ack is refused with ack_conflict.
        with pytest.raises(stream.Refusal) as exc_info:
            stream.ack(organization, subj, page_1["cursor"], "page-wrong-id")
        assert exc_info.value.code == "ack_conflict"

        # Valid ACK advances checkpoint and is idempotently replayable.
        ack_1_raw = stream.ack(organization, subj, page_1["cursor"], page_1["pageId"])
        ack_1 = json.loads(ack_1_raw)
        assert ack_1["ackedThroughSequence"] == "2"
        assert ack_1["replayed"] is False

        ack_1_replay = json.loads(
            stream.ack(organization, subj, page_1["cursor"], page_1["pageId"])
        )
        assert ack_1_replay["ackedThroughSequence"] == "2"
        assert ack_1_replay["replayed"] is True

        # Reading with the ACKed nextCursor when caught up returns an empty page.
        page_2 = json.loads(
            stream.list_entries(organization, subj, ack_1["nextCursor"])
        )
        assert page_2["entries"] == []
        assert page_2["caughtUp"] is True

        # Expired cursor is refused with settled_entries_cursor_expired.
        AgentccSettledEntriesCursor.objects.filter(token=page_2["cursor"]).update(
            expires_at=timezone.now() - timedelta(minutes=5)
        )
        with pytest.raises(stream.Refusal) as expired_exc:
            stream.list_entries(organization, subj, page_2["cursor"])
        assert expired_exc.value.code == "cursor_expired"

    def test_recover_full_replay_and_idempotency(self, organization):
        stream.provision_consumer(
            organization,
            subject_org_id="ee-org-rec",
            consumer_id="consumer-rec",
        )
        _create_spend(
            organization,
            request_id="req-rec-1",
            idempotency_key="settle-rec-1",
            amount_micros=-50_000,
        )
        subj = _subject(organization, "ee-org-rec")
        page = json.loads(stream.list_entries(organization, subj, None))
        stream.ack(organization, subj, page["cursor"], page["pageId"])

        rec_raw = stream.recover(
            organization,
            subj,
            "recovery-001",
            {"kind": "checkpoint_lost"},
        )
        rec = json.loads(rec_raw)
        assert rec["recoveryId"] == "recovery-001"
        assert rec["replayFromSequence"] == "0"
        assert rec["coversThroughSequence"] == "1"
        assert rec["replayed"] is False
        assert rec["cursor"]

        # Same recoveryId and same input replays with replayed=True and same cursor.
        rec_replay = json.loads(
            stream.recover(
                organization, subj, "recovery-001", {"kind": "checkpoint_lost"}
            )
        )
        assert rec_replay["cursor"] == rec["cursor"]
        assert rec_replay["replayed"] is True

        # Same recoveryId with different reason is an idempotency conflict.
        with pytest.raises(stream.Refusal) as conflict:
            stream.recover(
                organization,
                subj,
                "recovery-001",
                {"kind": "cursor_expired", "cursor": page["cursor"]},
            )
        assert conflict.value.code == "idempotency_conflict"

        # Reading via recoveryCursor replays entry 1 from sequence 0.
        replayed_page = json.loads(
            stream.list_entries(organization, subj, rec["cursor"])
        )
        assert [e["requestId"] for e in replayed_page["entries"]] == ["req-rec-1"]
        stream.ack(
            organization,
            subj,
            replayed_page["cursor"],
            replayed_page["pageId"],
        )
        consumer = AgentccSettledEntriesConsumer.objects.get(consumer_id="consumer-rec")
        assert consumer.epoch == 2
        assert consumer.checkpoint_sequence == 1


class TestSettledEntriesHTTPViews:
    def test_unauthenticated_and_unavailable_fail_closed(self, organization):
        client = APIClient()
        subj = _subject(organization, "ee-org-http")

        # When provisioning service is unavailable/uninstalled, return unavailable (503).
        with patch("agentcc.views.settled_entries.provisioning", None):
            resp = client.post(
                LIST_URL, {"subject": subj, "cursor": None}, format="json"
            )
        assert resp.status_code == 503
        body = resp.json()
        assert body["kind"] == "refused"
        assert body["refusal"]["code"] == "settled_entries_unavailable"

        # When provisioning is enabled but headers are missing, return subject_mismatch.
        fake_prov = SimpleNamespace(authenticate=lambda k, s: None)
        with (
            patch(
                "agentcc.views.settled_entries.provisioning_enabled", return_value=True
            ),
            patch("agentcc.views.settled_entries.provisioning", fake_prov),
        ):
            resp = client.post(
                LIST_URL, {"subject": subj, "cursor": None}, format="json"
            )
        assert resp.status_code == 403
        assert resp.json()["refusal"]["code"] == "subject_mismatch"

    def test_http_list_ack_recover_and_strict_body_validation(self, organization):
        stream.provision_consumer(
            organization,
            subject_org_id="ee-org-http",
            consumer_id="consumer-http",
        )
        _create_spend(
            organization,
            request_id="req-http-1",
            idempotency_key="settle-http-1",
            amount_micros=-75_000,
        )

        other_org = Organization.objects.create(name="Other Settled Org")
        fake_cred = SimpleNamespace(organization=organization)
        fake_prov = SimpleNamespace(
            authenticate=lambda k, s: (
                fake_cred if (k == "svc-key" and s == "svc-secret") else None
            )
        )
        subj = _subject(organization, "ee-org-http")
        client = APIClient()

        with (
            patch(
                "agentcc.views.settled_entries.provisioning_enabled", return_value=True
            ),
            patch("agentcc.views.settled_entries.provisioning", fake_prov),
        ):
            # Unknown field is rejected strictly.
            bad_req = client.post(
                LIST_URL,
                {"subject": subj, "cursor": None, "extra": 1},
                format="json",
                HTTP_X_API_KEY="svc-key",
                HTTP_X_SECRET_KEY="svc-secret",
            )
            assert bad_req.status_code == 400
            assert (
                bad_req.json()["refusal"]["code"] == "settled_entries_request_invalid"
            )

            # Subject for a different org returns subject_mismatch.
            wrong_org = client.post(
                LIST_URL,
                {"subject": _subject(other_org, "ee-org-http"), "cursor": None},
                format="json",
                HTTP_X_API_KEY="svc-key",
                HTTP_X_SECRET_KEY="svc-secret",
            )
            assert wrong_org.status_code == 403
            assert wrong_org.json()["refusal"]["code"] == "subject_mismatch"

            # Happy-path list -> ack -> recover over HTTP.
            list_resp = client.post(
                LIST_URL,
                {"subject": subj, "cursor": None},
                format="json",
                HTTP_X_API_KEY="svc-key",
                HTTP_X_SECRET_KEY="svc-secret",
            )
            assert list_resp.status_code == 200
            list_body = list_resp.json()
            assert list_body["kind"] == "ok"
            val = list_body["value"]
            assert len(val["entries"]) == 1
            assert val["entries"][0]["requestId"] == "req-http-1"

            ack_resp = client.post(
                ACK_URL,
                {
                    "subject": subj,
                    "cursor": val["cursor"],
                    "pageId": val["pageId"],
                },
                format="json",
                HTTP_X_API_KEY="svc-key",
                HTTP_X_SECRET_KEY="svc-secret",
            )
            assert ack_resp.status_code == 200
            assert ack_resp.json()["value"]["ackedThroughSequence"] == "1"

            rec_resp = client.post(
                RECOVER_URL,
                {
                    "subject": subj,
                    "recoveryId": "http-rec-1",
                    "reason": {"kind": "checkpoint_lost"},
                },
                format="json",
                HTTP_X_API_KEY="svc-key",
                HTTP_X_SECRET_KEY="svc-secret",
            )
            assert rec_resp.status_code == 200
            assert rec_resp.json()["value"]["recoveryId"] == "http-rec-1"
            assert rec_resp.json()["value"]["coversThroughSequence"] == "1"
            assert (
                AgentccSettledEntriesConsumer.objects.get(
                    consumer_id="consumer-http"
                ).epoch
                == 2
            )
