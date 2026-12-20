"""
A gateway log entry is stored only under an org that provably owns it: its
key's org, confirmed by the org the gateway stamped on the entry. An entry
whose key id is live in more than one org, whose live key carries no org stamp,
whose key belongs to another org than its stamp, or which has no live key and
two stamps naming different orgs is quarantined: nothing of it is stored. Only the keys of the org an entry is stored under have
last_used_at bumped.
"""

from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from accounts.models import Organization
from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.services.log_ingestion import _ingest_org_logs, ingest_request_logs

SYNTHETIC_BODY = {"messages": [{"role": "user", "content": "synthetic-body-123"}]}


def _entry(request_id, key_id, org=None):
    entry = {
        "request_id": request_id,
        "model": "gpt-4o-mini",
        "provider": "openai",
        "status_code": 200,
        "auth_key_id": key_id,
        "request_body": SYNTHETIC_BODY,
        "response_body": {"choices": [{"message": {"content": "synthetic-reply"}}]},
    }
    if org is not None:
        entry["metadata"] = {"org_id": str(org.id)}
    return entry


def _stored():
    return dict(
        AgentccRequestLog.no_workspace_objects.values_list(
            "request_id", "organization_id"
        )
    )


def _conflicts(records):
    return [r for r in records if r["event"] == "log_ingestion_owner_conflict"]


@pytest.fixture
def other_org(db):
    return Organization.objects.create(name="Synthetic Other Org")


@pytest.mark.integration
class TestLogIngestionOwnerConflict:
    def test_key_id_live_in_two_orgs_is_quarantined(self, organization, other_org):
        # The live-row unique constraint keeps this out of the database, so
        # the lookup is made to return two live keys, one per org.
        keys = [
            AgentccAPIKey(gateway_key_id="key-shared", name="a", organization=org)
            for org in (organization, other_org)
        ]
        with patch("agentcc.services.log_ingestion.AgentccAPIKey") as api_key_model:
            lookup = api_key_model.no_workspace_objects.filter.return_value
            lookup.select_related.return_value = keys
            with capture_logs() as records:
                count = ingest_request_logs(
                    [
                        _entry("shared-1", "key-shared"),
                        _entry("shared-2", "key-shared", org=other_org),
                        _entry("shared-3", "key-shared", org=organization),
                    ]
                )

        assert count == 0
        assert AgentccRequestLog.all_objects.count() == 0
        assert not AgentccRequestLog.all_objects.filter(organization=other_org).exists()
        conflicts = _conflicts(records)
        assert [r["reason"] for r in conflicts] == ["ambiguous_key"] * 3
        assert [r["request_id"] for r in conflicts] == [
            "shared-1",
            "shared-2",
            "shared-3",
        ]
        assert "synthetic-body-123" not in repr(records)

    def test_key_org_differs_from_entry_org_is_quarantined(
        self, organization, other_org
    ):
        AgentccAPIKey.objects.create(
            gateway_key_id="key-reissued", name="a", organization=organization
        )

        with capture_logs() as records:
            count = ingest_request_logs(
                [_entry("mismatch-1", "key-reissued", org=other_org)]
            )

        assert count == 0
        assert AgentccRequestLog.all_objects.count() == 0
        (conflict,) = _conflicts(records)
        assert conflict["reason"] == "key_org_mismatch"
        assert conflict["gateway_key_id"] == "key-reissued"
        assert conflict["request_id"] == "mismatch-1"
        assert set(conflict) <= {
            "event",
            "log_level",
            "request_id",
            "gateway_key_id",
            "reason",
        }
        assert "synthetic-body-123" not in repr(records)

    def test_key_org_id_alone_naming_another_org_is_quarantined(
        self, organization, other_org
    ):
        # A gateway with no tenant store stamps key_org_id but not org_id.
        AgentccAPIKey.objects.create(
            gateway_key_id="key-reissued", name="a", organization=organization
        )
        entry = _entry("key-org-only-1", "key-reissued")
        entry["metadata"] = {"key_org_id": str(other_org.id)}

        with capture_logs() as records:
            count = ingest_request_logs([entry])

        assert count == 0
        assert AgentccRequestLog.all_objects.count() == 0
        (conflict,) = _conflicts(records)
        assert conflict["reason"] == "key_org_mismatch"

    @pytest.mark.parametrize(
        "owner_stamp, other_stamp",
        [("org_id", "key_org_id"), ("key_org_id", "org_id")],
    )
    def test_stamps_that_disagree_are_quarantined_in_either_order(
        self, organization, other_org, owner_stamp, other_stamp
    ):
        # One stamp names the key's own org, the other another org: every
        # stamp must match, not only the first one present.
        AgentccAPIKey.objects.create(
            gateway_key_id="key-split", name="a", organization=organization
        )
        entry = _entry("split-1", "key-split")
        entry["metadata"] = {
            owner_stamp: str(organization.id),
            other_stamp: str(other_org.id),
        }

        with capture_logs() as records:
            count = ingest_request_logs([entry])

        assert count == 0
        assert AgentccRequestLog.all_objects.count() == 0
        (conflict,) = _conflicts(records)
        assert conflict["reason"] == "key_org_mismatch"
        assert conflict["request_id"] == "split-1"
        assert conflict["gateway_key_id"] == "key-split"
        assert set(conflict) <= {
            "event",
            "log_level",
            "request_id",
            "gateway_key_id",
            "reason",
        }
        assert "synthetic-body-123" not in repr(records)

    @pytest.mark.parametrize(
        "key_id", ["key-gone", None], ids=["unknown-key-id", "no-key-id"]
    )
    @pytest.mark.parametrize(
        "first_stamp, second_stamp",
        [("org_id", "key_org_id"), ("key_org_id", "org_id")],
    )
    def test_stamps_naming_two_orgs_without_a_live_key_are_quarantined(
        self, organization, other_org, key_id, first_stamp, second_stamp
    ):
        # No live key to settle it and two real orgs claimed: either could be
        # the owner, so nothing is stored under the org_id stamp alone.
        entry = _entry("claims-1", key_id)
        entry["metadata"] = {
            first_stamp: str(organization.id),
            second_stamp: str(other_org.id),
        }

        with capture_logs() as records:
            count = ingest_request_logs([entry])

        assert count == 0
        assert AgentccRequestLog.all_objects.count() == 0
        (conflict,) = _conflicts(records)
        assert conflict["reason"] == "conflicting_org_claims"
        assert conflict["request_id"] == "claims-1"
        assert conflict["gateway_key_id"] == (key_id or "")
        assert set(conflict) <= {
            "event",
            "log_level",
            "request_id",
            "gateway_key_id",
            "reason",
        }
        (batch,) = [r for r in records if r["event"] == "log_ingestion_quarantined"]
        assert batch["log_count"] == 1
        assert "synthetic-body-123" not in repr(records)

    def test_matching_entries_are_stored_while_unstamped_and_mismatched_are_quarantined(
        self, organization, other_org
    ):
        AgentccAPIKey.objects.create(
            gateway_key_id="key-owner", name="a", organization=organization
        )
        AgentccAPIKey.objects.create(
            gateway_key_id="key-other", name="b", organization=other_org
        )

        with capture_logs() as records:
            count = ingest_request_logs(
                [
                    _entry("owner-1", "key-owner", org=organization),
                    _entry("owner-unstamped", "key-owner"),
                    _entry("other-1", "key-other", org=other_org),
                    _entry("mismatch-1", "key-owner", org=other_org),
                ]
            )

        assert count == 2
        assert _stored() == {
            "owner-1": organization.id,
            "other-1": other_org.id,
        }
        row = AgentccRequestLog.no_workspace_objects.get(request_id="owner-1")
        assert row.request_body == SYNTHETIC_BODY
        assert [(r["request_id"], r["reason"]) for r in _conflicts(records)] == [
            ("owner-unstamped", "missing_org_claim"),
            ("mismatch-1", "key_org_mismatch"),
        ]

    def test_only_the_live_key_of_a_reused_id_is_used(self, organization, other_org):
        AgentccAPIKey.objects.create(
            gateway_key_id="key-reused",
            name="old",
            organization=other_org,
            deleted=True,
        )
        AgentccAPIKey.objects.create(
            gateway_key_id="key-reused", name="new", organization=organization
        )

        with capture_logs() as records:
            count = ingest_request_logs(
                [
                    _entry("live-1", "key-reused", org=organization),
                    _entry("live-unstamped", "key-reused"),
                    _entry("deleted-org-1", "key-reused", org=other_org),
                ]
            )

        assert count == 1
        assert _stored() == {"live-1": organization.id}
        assert not AgentccRequestLog.all_objects.filter(organization=other_org).exists()
        assert [(r["request_id"], r["reason"]) for r in _conflicts(records)] == [
            ("live-unstamped", "missing_org_claim"),
            ("deleted-org-1", "key_org_mismatch"),
        ]

    @pytest.mark.parametrize(
        "metadata",
        [
            None,
            {},
            {"org_id": ""},
            {"org_id": "   ", "key_org_id": "\t"},
            {"unrelated": "value"},
        ],
        ids=["no-metadata", "empty-dict", "empty-org", "whitespace-org", "other-meta"],
    )
    def test_unstamped_entry_on_live_key_is_refused(self, organization, metadata):
        AgentccAPIKey.objects.create(
            gateway_key_id="key-owner", name="a", organization=organization
        )
        unstamped = _entry("unstamped-1", "key-owner")
        if metadata is not None:
            unstamped["metadata"] = metadata

        with capture_logs() as records:
            count = ingest_request_logs(
                [
                    unstamped,
                    _entry("stamped-1", "key-owner", org=organization),
                ]
            )

        assert count == 1
        assert _stored() == {"stamped-1": organization.id}
        (conflict,) = _conflicts(records)
        assert conflict["reason"] == "missing_org_claim"
        assert conflict["request_id"] == "unstamped-1"
        assert conflict["gateway_key_id"] == "key-owner"
        assert set(conflict) <= {
            "event",
            "log_level",
            "request_id",
            "gateway_key_id",
            "reason",
        }
        (batch,) = [r for r in records if r["event"] == "log_ingestion_quarantined"]
        assert batch["log_count"] == 1
        assert "synthetic-body-123" not in repr(records)

    @pytest.mark.parametrize(
        "key_id",
        [
            "key_7",
            "cfg_3",
            "key_123456789012",
            "key_1234567890123",
            "key_012345678901234567890123",
            "key_0123456789abcdef01234567",
        ],
    )
    def test_unstamped_entry_is_quarantined_for_every_key_id_shape(
        self, organization, key_id
    ):
        AgentccAPIKey.objects.create(
            gateway_key_id=key_id, name="a", organization=organization
        )

        with capture_logs() as records:
            count = ingest_request_logs([_entry("unstamped-key-1", key_id)])

        assert count == 0
        assert AgentccRequestLog.all_objects.count() == 0
        (conflict,) = _conflicts(records)
        assert conflict["reason"] == "missing_org_claim"
        assert conflict["gateway_key_id"] == key_id
        assert set(conflict) <= {
            "event",
            "log_level",
            "request_id",
            "gateway_key_id",
            "reason",
        }
        assert "synthetic-body-123" not in repr(records)

    def test_stamped_entry_on_a_counter_key_id_is_stored(self, organization):
        AgentccAPIKey.objects.create(
            gateway_key_id="key_7", name="a", organization=organization
        )

        with capture_logs() as records:
            count = ingest_request_logs(
                [_entry("counter-stamped-1", "key_7", org=organization)]
            )

        assert count == 1
        assert _stored() == {"counter-stamped-1": organization.id}
        assert not _conflicts(records)

    def test_key_org_id_alone_matching_owner_is_stored(self, organization):
        AgentccAPIKey.objects.create(
            gateway_key_id="key-owner", name="a", organization=organization
        )
        entry = _entry("key-org-match-1", "key-owner")
        entry["metadata"] = {"key_org_id": str(organization.id)}

        with capture_logs() as records:
            count = ingest_request_logs([entry])

        assert count == 1
        assert _stored() == {"key-org-match-1": organization.id}
        assert not _conflicts(records)

    def test_batch_counts_cover_every_entry(self, organization, other_org):
        AgentccAPIKey.objects.create(
            gateway_key_id="key-owner", name="a", organization=organization
        )
        AgentccAPIKey.objects.create(
            gateway_key_id="key_9", name="b", organization=organization
        )

        with capture_logs() as records:
            count = ingest_request_logs(
                [
                    _entry("key-only-1", "key-owner"),
                    _entry("key-only-2", "key-owner"),
                    _entry("stamped-1", "key-owner", org=organization),
                    _entry("mismatch-1", "key-owner", org=other_org),
                    _entry("counter-1", "key_9"),
                ]
            )

        assert count == 1
        assert _stored() == {"stamped-1": organization.id}
        (quarantined_batch,) = [
            r for r in records if r["event"] == "log_ingestion_quarantined"
        ]
        assert quarantined_batch["log_count"] == 4
        assert sorted(r["reason"] for r in _conflicts(records)) == [
            "key_org_mismatch",
            "missing_org_claim",
            "missing_org_claim",
            "missing_org_claim",
        ]

    def test_both_stamps_naming_the_owner_are_stored(self, organization):
        # What the gateway sends for a key with an org: both stamps, equal.
        AgentccAPIKey.objects.create(
            gateway_key_id="key-owner", name="a", organization=organization
        )
        entry = _entry("both-stamps-1", "key-owner")
        entry["metadata"] = {
            "org_id": str(organization.id),
            "key_org_id": str(organization.id),
        }

        with capture_logs() as records:
            count = ingest_request_logs([entry])

        assert count == 1
        assert _stored() == {"both-stamps-1": organization.id}
        assert not _conflicts(records)


def _last_used(key_id):
    return AgentccAPIKey.no_workspace_objects.get(gateway_key_id=key_id).last_used_at


@pytest.mark.integration
class TestLastUsedAtOrgScope:
    @pytest.fixture(autouse=True)
    def _keys(self, organization, other_org):
        AgentccAPIKey.objects.create(
            gateway_key_id="key-a", name="a", organization=organization
        )
        AgentccAPIKey.objects.create(
            gateway_key_id="key-b", name="b", organization=other_org
        )

    def test_a_batch_for_one_org_never_bumps_another_orgs_key(self, organization):
        # An entry stored under org A that carries the id of org B's key.
        _ingest_org_logs(organization, [_entry("a-1", "key-b")])

        assert _last_used("key-b") is None

    def test_last_used_follows_the_attribution_key_id(self, organization):
        entry = {
            **_entry("both-1", "key-a", org=organization),
            "api_key_id": "key-b",
        }

        assert ingest_request_logs([entry]) == 1

        assert _stored() == {"both-1": organization.id}
        assert _last_used("key-a") is not None
        assert _last_used("key-b") is None

    def test_a_quarantined_entry_bumps_no_key(self, organization):
        assert ingest_request_logs([_entry("q-1", "key-b", org=organization)]) == 0
        assert ingest_request_logs([_entry("q-2", "key-a")]) == 0

        assert _last_used("key-a") is None
        assert _last_used("key-b") is None
