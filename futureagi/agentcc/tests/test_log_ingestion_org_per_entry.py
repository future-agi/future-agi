"""
One gateway log batch carries the requests of every org the gateway served.
Each entry must be stored, alerted on and metered under its own org.
"""

from unittest.mock import patch

import pytest
from structlog.testing import capture_logs

from accounts.models import Organization
from agentcc.models import AgentccAPIKey, AgentccRequestLog
from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.services.log_ingestion import (
    _gateway_log_storage_mode,
    _ingest_org_logs,
    ingest_request_logs,
)
from ee.usage.schemas.event_types import BillingEventType


def _entry(request_id, key_id=None, *, org=None, **fields):
    entry = {
        "request_id": request_id,
        "model": "gpt-4o-mini",
        "provider": "openai",
        "status_code": 200,
        **fields,
    }
    if key_id:
        entry["auth_key_id"] = key_id
    if org is not None:
        entry["metadata"] = {**(entry.get("metadata") or {}), "org_id": str(org.id)}
    return entry


def _stored_orgs():
    return dict(
        AgentccRequestLog.no_workspace_objects.values_list(
            "request_id", "organization_id"
        )
    )


@pytest.fixture
def other_org(db):
    return Organization.objects.create(name="Other Organization")


@pytest.fixture
def org_keys(organization, other_org):
    AgentccAPIKey.objects.create(
        gateway_key_id="key-owner", name="owner", organization=organization
    )
    AgentccAPIKey.objects.create(
        gateway_key_id="key-other", name="other", organization=other_org
    )


@pytest.mark.integration
@pytest.mark.usefixtures("org_keys")
class TestMixedOrgBatch:
    def test_each_entry_is_stored_under_its_own_org(self, organization, other_org):
        count = ingest_request_logs(
            [
                _entry("owner-1", "key-owner", org=organization),
                _entry("other-1", "key-other", org=other_org),
                _entry("owner-2", "key-owner", org=organization),
            ]
        )

        assert count == 3
        assert _stored_orgs() == {
            "owner-1": organization.id,
            "other-1": other_org.id,
            "owner-2": organization.id,
        }

    @patch("agentcc.services.webhook_delivery.deliver_webhook_events")
    def test_webhook_events_go_only_to_the_entrys_org(
        self, mock_deliver_webhook_events, organization, other_org
    ):
        webhooks = {
            org.id: AgentccWebhook.objects.create(
                organization=org,
                name="req-complete",
                url="https://example.com/webhook",
                events=["request.completed"],
                is_active=True,
            )
            for org in (organization, other_org)
        }

        ingest_request_logs(
            [
                _entry("owner-1", "key-owner", org=organization),
                _entry("other-1", "key-other", org=other_org),
            ]
        )

        for org, request_id in ((organization, "owner-1"), (other_org, "other-1")):
            events = AgentccWebhookEvent.no_workspace_objects.filter(
                webhook=webhooks[org.id]
            )
            assert [e.payload["request_id"] for e in events] == [request_id]
            assert {e.organization_id for e in events} == {org.id}

    @patch("ee.usage.services.emitter.emit")
    @patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False)
    def test_usage_is_metered_per_org(
        self, _mock_is_oss, mock_emit, organization, other_org
    ):
        ingest_request_logs(
            [
                _entry("owner-1", "key-owner", org=organization),
                _entry("owner-2", "key-owner", org=organization),
                _entry("other-1", "key-other", org=other_org),
            ]
        )

        events = [call.args[0] for call in mock_emit.call_args_list]
        metered = {
            event.org_id: event.amount
            for event in events
            if event.event_type == BillingEventType.GATEWAY_REQUEST
        }
        assert metered == {str(organization.id): 2, str(other_org.id): 1}
        # The stored rows' log bytes are metered under each row's own org too.
        assert {
            event.org_id
            for event in events
            if event.event_type == BillingEventType.GATEWAY_LOG_BYTES
        } == {str(organization.id), str(other_org.id)}

    def test_an_entry_with_no_known_org_is_skipped(self, organization):
        count = ingest_request_logs(
            [
                _entry("unknown-1", "key-unknown"),
                _entry("owner-1", "key-owner", org=organization),
            ]
        )

        assert count == 1
        assert _stored_orgs() == {"owner-1": organization.id}

    def test_metadata_org_is_used_per_entry_when_the_key_is_unknown(
        self, organization, other_org
    ):
        count = ingest_request_logs(
            [
                _entry("other-1", metadata={"org_id": str(other_org.id)}),
                _entry("owner-1", "key-owner", org=organization),
            ]
        )

        assert count == 2
        assert _stored_orgs() == {
            "other-1": other_org.id,
            "owner-1": organization.id,
        }

    def test_a_malformed_metadata_org_does_not_drop_the_batch(self, organization):
        count = ingest_request_logs(
            [
                _entry("bad-1", metadata={"org_id": "not-an-org"}),
                _entry("owner-1", "key-owner", org=organization),
            ]
        )

        assert count == 1
        assert _stored_orgs() == {"owner-1": organization.id}

    def test_a_single_org_batch_is_unchanged(self, organization):
        count = ingest_request_logs(
            [
                _entry("owner-1", "key-owner", org=organization),
                _entry("owner-2", "key-owner", org=organization),
            ]
        )

        assert count == 2
        assert _stored_orgs() == {
            "owner-1": organization.id,
            "owner-2": organization.id,
        }

    @pytest.mark.parametrize(
        "refused_fields",
        [
            {"model": "m" * 300},
            {"response_body": {"text": "before\u0000after"}},
        ],
        ids=["value-longer-than-its-column", "nul-in-json"],
    )
    def test_a_row_the_database_refuses_drops_alone(self, organization, refused_fields):
        with capture_logs() as logs:
            count = ingest_request_logs(
                [
                    _entry("owner-1", "key-owner", org=organization),
                    _entry(
                        "refused-1", "key-owner", org=organization, **refused_fields
                    ),
                    _entry("owner-2", "key-owner", org=organization),
                ]
            )

        assert count == 2
        assert _stored_orgs() == {
            "owner-1": organization.id,
            "owner-2": organization.id,
        }
        refused = [log for log in logs if log["event"] == "request_log_row_refused"]
        assert len(refused) == 1
        # The log names the database error (class 22, data exception) by its
        # code, never the refused value.
        assert refused[0]["sqlstate"].startswith("22")
        assert "m" * 300 not in str(logs)
        assert "before" not in str(logs)


_DISPATCH_WEBHOOKS = "agentcc.services.log_ingestion._dispatch_webhook_events"


def _last_used(gateway_key_id):
    return AgentccAPIKey.no_workspace_objects.get(
        gateway_key_id=gateway_key_id
    ).last_used_at


@pytest.mark.integration
@pytest.mark.usefixtures("org_keys")
class TestKeyUseStaysWithItsOrg:
    def test_only_the_key_that_placed_the_entry_is_marked_used(self, organization):
        count = ingest_request_logs(
            [
                {
                    **_entry("both-keys", org=organization),
                    "auth_key_id": "key-owner",
                    "api_key_id": "key-other",
                }
            ]
        )

        assert count == 1
        assert _stored_orgs() == {"both-keys": organization.id}
        stored = AgentccRequestLog.no_workspace_objects.get(request_id="both-keys")
        assert stored.api_key_id == "key-owner"
        assert _last_used("key-owner") is not None
        assert _last_used("key-other") is None

    @pytest.mark.parametrize("field", ["auth_key_id", "api_key_id"])
    def test_either_key_field_marks_its_key_used(self, organization, field):
        count = ingest_request_logs(
            [{**_entry("one-key", org=organization), field: "key-owner"}]
        )

        assert count == 1
        assert _last_used("key-owner") is not None

    def test_a_key_now_in_another_org_is_not_marked_used(self, organization, other_org):
        def move_key(org, logs, keys=None):
            # The key changes organization after its entry was placed.
            key = AgentccAPIKey.no_workspace_objects.filter(gateway_key_id="key-owner")
            key.update(organization=other_org)

        with patch(_DISPATCH_WEBHOOKS, move_key):
            count = ingest_request_logs(
                [_entry("moved-key", "key-owner", org=organization)]
            )

        assert count == 1
        assert _stored_orgs() == {"moved-key": organization.id}
        assert _last_used("key-owner") is None


@pytest.mark.integration
@pytest.mark.usefixtures("org_keys")
class TestKeyIdsThatAreNotText:
    @pytest.mark.parametrize("second", [["key-other"], {"key": "key-other"}])
    def test_a_second_key_field_that_is_not_text_keeps_the_batch(
        self, organization, other_org, second
    ):
        count = ingest_request_logs(
            [
                {
                    **_entry("owner-1", "key-owner", org=organization),
                    "api_key_id": second,
                },
                _entry("other-1", "key-other", org=other_org),
            ]
        )

        assert count == 2
        assert _stored_orgs() == {
            "owner-1": organization.id,
            "other-1": other_org.id,
        }
        assert _last_used("key-owner") is not None
        assert _last_used("key-other") is not None

    @pytest.mark.parametrize(
        "key_id",
        [["key-owner"], {"key": "key-owner"}, [], {}, 0, False],
        ids=["list", "dict", "empty-list", "empty-dict", "zero", "false"],
    )
    def test_an_entry_whose_key_id_is_not_text_is_left_out_alone(
        self, organization, other_org, key_id
    ):
        count = ingest_request_logs(
            [
                {
                    **_entry("not-text"),
                    "api_key_id": key_id,
                    "metadata": {"org_id": str(organization.id)},
                },
                _entry("other-1", "key-other", org=other_org),
            ]
        )

        assert count == 1
        assert _stored_orgs() == {"other-1": other_org.id}

    @pytest.mark.parametrize(
        "served",
        [0, False, [], {}, ["key-owner"]],
        ids=["zero", "false", "empty-list", "empty-dict", "list"],
    )
    @pytest.mark.parametrize(
        "second", [None, "key-other"], ids=["alone", "with-second"]
    )
    def test_a_served_key_id_that_is_not_text_is_not_replaced(
        self, organization, other_org, served, second
    ):
        entry = {
            **_entry("not-text"),
            "auth_key_id": served,
            "metadata": {"org_id": str(organization.id)},
        }
        if second is not None:
            entry["api_key_id"] = second

        count = ingest_request_logs(
            [entry, _entry("owner-1", "key-owner", org=organization)]
        )

        assert count == 1
        assert _stored_orgs() == {"owner-1": organization.id}
        assert _last_used("key-other") is None

    def test_an_empty_served_key_id_passes_over_to_the_other_field(self, organization):
        count = ingest_request_logs(
            [
                {
                    **_entry("empty-first", org=organization),
                    "auth_key_id": "",
                    "api_key_id": "key-owner",
                }
            ]
        )

        assert count == 1
        assert _stored_orgs() == {"empty-first": organization.id}
        assert _last_used("key-owner") is not None

    def test_a_left_out_entry_is_logged_as_a_malformed_key_id(self, organization):
        malformed = {**_entry("not-text"), "auth_key_id": 0}

        with capture_logs() as logs:
            count = ingest_request_logs(
                [malformed, _entry("owner-1", "key-owner", org=organization)]
            )

        assert count == 1
        events = [log["event"] for log in logs]
        assert "log_ingestion_skipped_malformed_key_id" in events
        assert "log_ingestion_skipped_no_org" not in events


@pytest.fixture
def owner_storage_off(organization):
    """The owner organization's gateway log storage is switched off."""
    from ee.usage.models.usage import PlanChoices, PlanEntitlement

    PlanEntitlement.objects.create(
        organization=organization,
        plan=PlanChoices.FREE,
        feature="gateway_log_storage_mode",
        value_bool=False,
        value_int=0,
    )


@pytest.mark.integration
@pytest.mark.usefixtures("org_keys", "owner_storage_off")
class TestKeyUseWhenStorageIsOff:
    def test_an_unstored_entry_marks_only_its_own_orgs_key_used(self, organization):
        """An organization that stores no logs still marks the key each entry
        was served with as used, but only when that key is its own."""
        assert _gateway_log_storage_mode(organization) == "off"

        # The second entry sits in the owner's group but was served with the
        # other organization's key.
        count = _ingest_org_logs(
            organization,
            [_entry("owner-off", "key-owner"), _entry("misplaced", "key-other")],
        )

        assert count == 0
        assert _stored_orgs() == {}
        assert _last_used("key-owner") is not None
        assert _last_used("key-other") is None
