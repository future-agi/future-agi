"""Bulk API-key sync endpoint: expires_at wire format, expired-key filtering,
paging, each key's sync_version and the versioned flag, reads on the writer,
and the per-key size limit."""

import uuid
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import structlog
from django.db import router
from django.utils import timezone
from rest_framework import status
from rest_framework.renderers import JSONRenderer
from rest_framework.test import APIClient

from agentcc.models import AgentccAPIKey
from agentcc.serializers.api_key import (
    GATEWAY_KEY_TOO_LARGE_MESSAGE,
    AgentccAPIKeyCreateSerializer,
    AgentccAPIKeyUpdateSerializer,
)
from agentcc.serializers.contracts import (
    APIKeyBulkItemSerializer,
    APIKeyBulkResponseSerializer,
)
from agentcc.services import auth_bridge
from agentcc.views.api_key_bulk import BAD_PAGE_MESSAGE
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401

ADMIN_TOKEN = "agentcc-admin-secret"


@pytest.fixture(autouse=True)
def set_agentcc_admin_token():
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN):
        yield


@pytest.fixture
def admin_client():
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    return client


def _make_key(organization, workspace, gateway_key_id, key_hash, expires_at):
    return AgentccAPIKey.objects.create(
        gateway_key_id=gateway_key_id,
        name=gateway_key_id,
        organization=organization,
        workspace=workspace,
        key_hash=key_hash,
        status=AgentccAPIKey.ACTIVE,
        expires_at=expires_at,
    )


class TestAPIKeyBulkExpiresAt:
    def test_future_and_null_expiry_are_serialized_on_the_wire(
        self, admin_client, organization, workspace
    ):
        future = timezone.now() + timedelta(days=7)
        _make_key(organization, workspace, "gw-expiring", "a" * 64, future)
        _make_key(organization, workspace, "gw-perpetual", "b" * 64, None)

        response = admin_client.get("/agentcc/api-keys/bulk/")
        assert response.status_code == status.HTTP_200_OK

        # Assert on the rendered JSON the gateway actually receives, not the
        # pre-render Python datetime.
        by_id = {item["id"]: item for item in response.json()["result"]}

        # Future-expiry key: expires_at is an ISO 8601 string the gateway can
        # parse as RFC3339 (DRF renders aware datetimes with a 'Z'/offset).
        expiring = by_id["gw-expiring"]["expires_at"]
        assert isinstance(expiring, str)
        parsed = datetime.fromisoformat(expiring.replace("Z", "+00:00"))
        assert parsed.tzinfo is not None  # must be timezone-aware

        # Null expiry stays null (never-expiring keys).
        assert by_id["gw-perpetual"]["expires_at"] is None

    def test_expired_keys_are_not_shipped(self, admin_client, organization, workspace):
        past = timezone.now() - timedelta(days=1)
        _make_key(organization, workspace, "gw-expired", "c" * 64, past)
        _make_key(organization, workspace, "gw-live", "d" * 64, None)

        ids = {
            item["id"]
            for item in admin_client.get("/agentcc/api-keys/bulk/").json()["result"]
        }

        assert "gw-expired" not in ids  # filtered at the query level
        assert "gw-live" in ids


class TestAPIKeyBulkPayload:
    def test_restored_keys_keep_their_id_prefix_and_org(
        self, admin_client, organization, workspace
    ):
        key = _make_key(organization, workspace, "key_2", "e" * 64, None)
        key.key_prefix = "sk-agentcc-e..."
        key.save(update_fields=["key_prefix"])

        (item,) = [
            item
            for item in admin_client.get("/agentcc/api-keys/bulk/").json()["result"]
            if item["id"] == "key_2"
        ]

        assert item["key_hash"] == "e" * 64
        assert item["key_prefix"] == "sk-agentcc-e..."
        assert item["metadata"]["org_id"] == str(organization.id)

    def test_every_field_served_is_declared(
        self, admin_client, organization, workspace
    ):
        _make_key(organization, workspace, "key_3", "f" * 64, None)

        body = admin_client.get("/agentcc/api-keys/bulk/").json()

        for item in body["result"]:
            assert set(item) == set(APIKeyBulkItemSerializer().fields)
        response = APIKeyBulkResponseSerializer(data=body)
        assert response.is_valid(), response.errors

    def test_each_key_carries_its_sync_version(
        self, admin_client, organization, workspace
    ):
        key = _make_key(organization, workspace, "key_v", "9" * 64, None)
        AgentccAPIKey.no_workspace_objects.filter(pk=key.pk).update(sync_version=7)

        paged = admin_client.get(BULK_URL, {"page_size": 10}).json()
        unpaged = admin_client.get(BULK_URL).json()

        for body in (paged, unpaged):
            (item,) = [item for item in body["result"] if item["id"] == "key_v"]
            assert item["sync_version"] == 7

    def test_bulk_responses_carry_versioned_flag(
        self, admin_client, organization, workspace
    ):
        _make_key(organization, workspace, "key_flag", "8" * 64, None)

        unpaged = admin_client.get(BULK_URL).json()
        first = admin_client.get(BULK_URL, {"page_size": 1}).json()
        last = first
        while last["next_cursor"] is not None:
            params = {"page_size": 1, "cursor": last["next_cursor"]}
            last = admin_client.get(BULK_URL, params).json()

        for body in (unpaged, first, last):
            assert body["versioned"] is True
            response = APIKeyBulkResponseSerializer(data=body)
            assert response.is_valid(), response.errors

    def test_an_empty_walk_still_carries_the_flag(self, db, admin_client):
        unpaged = admin_client.get(BULK_URL).json()
        paged = admin_client.get(BULK_URL, {"page_size": 5}).json()

        for body in (unpaged, paged):
            assert _numbered(_ids(body)) == []
            assert body["versioned"] is True


BULK_URL = "/agentcc/api-keys/bulk/"

# Metadata that alone takes a key over the per-key size limit.
OVERSIZED_METADATA = {"note": "x" * auth_bridge.GATEWAY_KEY_MAX_BYTES}


def _numbered_key(organization, workspace, n, **fields):
    """Key ``n``, whose primary key sorts where ``n`` does. ``fields`` set
    other fields, or replace the hash and status it is given."""
    fields.setdefault("key_hash", f"{n:064x}")
    fields.setdefault("status", AgentccAPIKey.ACTIVE)
    return AgentccAPIKey.objects.create(
        id=uuid.UUID(int=n),
        gateway_key_id=f"gw-page-{n}",
        name=f"gw-page-{n}",
        organization=organization,
        workspace=workspace,
        **fields,
    )


def _numbered(ids):
    """The ids of keys made by ``_numbered_key``, in the order given."""
    return [key_id for key_id in ids if key_id.startswith("gw-page-")]


def _ids(body):
    """The key ids of a response body, in order."""
    return [item["id"] for item in body["result"]]


def _walk(client, page_size):
    """Every page from the first, following next_cursor; the bodies in order."""
    bodies = []
    params = {"page_size": page_size}
    for _ in range(50):
        response = client.get(BULK_URL, params)
        assert response.status_code == status.HTTP_200_OK, response.json()
        body = response.json()
        bodies.append(body)
        if body["next_cursor"] is None:
            return bodies
        params = {"page_size": page_size, "cursor": body["next_cursor"]}
    pytest.fail("next_cursor never reached the last page")


class TestAPIKeyBulkPaging:
    def test_without_paging_parameters_every_key_comes_in_one_response(
        self, admin_client, organization, workspace
    ):
        for n in range(1, 4):
            _numbered_key(organization, workspace, n)

        body = admin_client.get(BULK_URL).json()

        assert sorted(_numbered(_ids(body))) == ["gw-page-1", "gw-page-2", "gw-page-3"]
        # Gateways that predate paging read this response as it was; they
        # ignore the versioned flag.
        assert set(body) == {"status", "result", "versioned"}

    def test_pages_carry_every_key_exactly_once(
        self, admin_client, organization, workspace
    ):
        for n in range(1, 6):
            _numbered_key(organization, workspace, n)

        bodies = _walk(admin_client, page_size=2)

        ids = [key_id for body in bodies for key_id in _ids(body)]
        assert _numbered(ids) == [f"gw-page-{n}" for n in range(1, 6)]
        assert all(len(body["result"]) <= 2 for body in bodies)
        assert len(bodies) >= 3
        for body in bodies:
            response = APIKeyBulkResponseSerializer(data=body)
            assert response.is_valid(), response.errors

    def test_a_walk_serves_the_keys_the_unpaged_read_serves(
        self, admin_client, organization, workspace
    ):
        for n in range(1, 4):
            _numbered_key(organization, workspace, n)
        _numbered_key(
            organization,
            workspace,
            4,
            expires_at=timezone.now() - timedelta(days=1),
        )
        _numbered_key(organization, workspace, 5, key_hash="")
        _numbered_key(organization, workspace, 6, status=AgentccAPIKey.REVOKED)

        paged = {
            item["id"]: item
            for body in _walk(admin_client, page_size=2)
            for item in body["result"]
        }
        unpaged = {
            item["id"]: item for item in admin_client.get(BULK_URL).json()["result"]
        }

        assert sorted(_numbered(paged)) == ["gw-page-1", "gw-page-2", "gw-page-3"]
        assert paged == unpaged

    def test_an_oversized_key_is_left_out_and_the_walk_moves_past_it(
        self, admin_client, organization, workspace
    ):
        _numbered_key(organization, workspace, 1)
        # Alone on the second page.
        _numbered_key(organization, workspace, 2, metadata=OVERSIZED_METADATA)
        _numbered_key(organization, workspace, 3)

        with structlog.testing.capture_logs() as logs:
            bodies = _walk(admin_client, page_size=1)
            unpaged = admin_client.get(BULK_URL).json()

        assert len(bodies) >= 3
        first, second, third = bodies[:3]
        assert _ids(first) == ["gw-page-1"]
        # The page read only the oversized key: it sends nothing, and its
        # cursor still names the page after it.
        assert second["result"] == []
        assert second["next_cursor"] is not None
        assert _ids(third) == ["gw-page-3"]
        paged_ids = [key_id for body in bodies for key_id in _ids(body)]
        assert _numbered(paged_ids) == ["gw-page-1", "gw-page-3"]
        assert sorted(_numbered(_ids(unpaged))) == ["gw-page-1", "gw-page-3"]
        left_out = [
            log for log in logs if log["event"] == "gateway_key_over_size_limit"
        ]
        assert {log["gateway_key_id"] for log in left_out} == {"gw-page-2"}
        # Logged by ID and size only, never a value from the key.
        assert all("xxxxxxxx" not in str(log) for log in left_out)

    def test_page_size_over_the_limit_reads_as_the_limit(
        self, admin_client, organization, workspace
    ):
        for n in range(1, 4):
            _numbered_key(organization, workspace, n)

        with patch("agentcc.views.api_key_bulk.GATEWAY_KEY_PAGE_MAX", 2):
            body = admin_client.get(BULK_URL, {"page_size": 1000}).json()

        assert len(body["result"]) == 2
        assert body["next_cursor"] is not None

    @pytest.mark.parametrize(
        "params",
        [
            {"page_size": 0},
            {"page_size": "lots-of-keys"},
            {"cursor": "not-a-cursor"},
            {"page_size": 2, "cursor": "12"},
        ],
    )
    def test_bad_paging_parameters_get_a_fixed_400(self, db, admin_client, params):
        response = admin_client.get(BULK_URL, params)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        text = response.content.decode()
        assert BAD_PAGE_MESSAGE in text
        assert "lots-of-keys" not in text
        assert "not-a-cursor" not in text

    @pytest.mark.parametrize(
        "authorization", [None, "Bearer wrong-token", f"Token {ADMIN_TOKEN}"]
    )
    def test_a_page_is_refused_without_the_admin_token(
        self, authorization, organization, workspace
    ):
        _numbered_key(organization, workspace, 1)
        client = APIClient()
        if authorization:
            client.credentials(HTTP_AUTHORIZATION=authorization)

        response = client.get(BULK_URL, {"page_size": 1})

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert f"{1:064x}" not in response.content.decode()


@pytest.mark.django_db(transaction=True)
def test_the_walk_reads_the_writer_with_keys_opted_in_to_the_replica(
    lagging_replica,  # noqa: F811
    settings,
    admin_client,
    organization,
    workspace,
):
    settings.READ_REPLICA_OPT_IN = ["AgentccAPIKey"]
    assert router.db_for_read(AgentccAPIKey) == "replica"
    lagging_replica.freeze()
    # Written after the replica froze: only the writer has the key, and its
    # version.
    key = _numbered_key(organization, workspace, 1, sync_version=4)

    with lagging_replica.capture() as replica_queries:
        page = admin_client.get(BULK_URL, {"page_size": 10}).json()
        unpaged = admin_client.get(BULK_URL).json()

    assert replica_queries.captured_queries == []
    for body in (page, unpaged):
        (item,) = [
            item for item in body["result"] if item["id"] == key.gateway_key_id
        ]
        assert item["sync_version"] == 4
    # A read routed to the replica, frozen before the key was written, does
    # not find it.
    with lagging_replica.capture() as replica_queries:
        found = AgentccAPIKey.no_workspace_objects.filter(pk=key.pk).exists()
    assert len(replica_queries.captured_queries) == 1
    assert not found


class TestSyncPushKeySize:
    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_sync_does_not_push_a_key_the_pull_leaves_out(
        self, mock_get_client, organization, workspace
    ):
        _numbered_key(organization, workspace, 1)
        _numbered_key(organization, workspace, 2, metadata=OVERSIZED_METADATA)
        client = MagicMock()
        client.list_keys.return_value = {"data": []}
        client.import_keys.return_value = {"received": 1, "loaded": 1}
        mock_get_client.return_value = client

        auth_bridge.sync_keys(org=organization)

        (pushed,), _ = client.import_keys.call_args
        assert [key["id"] for key in pushed] == ["gw-page-1"]


def _stored_key(**fields):
    """A stored key, unsaved: the serializers only measure it."""
    return AgentccAPIKey(
        id=uuid.uuid4(),
        gateway_key_id="key_stored",
        key_hash="a" * 64,
        organization_id=uuid.uuid4(),
        name="stored",
        **fields,
    )


# Models that alone take a key over the per-key size limit, and fewer of them
# that still do.
MANY_MODELS = ["m" * 1000] * 40
FEWER_MODELS = ["m" * 1000] * 35


class TestAPIKeyWriteSize:
    def test_create_refuses_a_key_over_the_size_limit(self):
        serializer = AgentccAPIKeyCreateSerializer(
            data={"name": "big-key", "metadata": OVERSIZED_METADATA}
        )

        assert not serializer.is_valid()
        assert serializer.errors["non_field_errors"] == [GATEWAY_KEY_TOO_LARGE_MESSAGE]

    def test_create_takes_a_key_within_the_size_limit(self):
        serializer = AgentccAPIKeyCreateSerializer(
            data={
                "name": "small-key",
                "allowed_models": ["gpt-4o"],
                "metadata": {"purpose": "search"},
            }
        )

        assert serializer.is_valid(), serializer.errors

    def test_update_refuses_a_change_that_takes_a_key_over_the_limit(self):
        serializer = AgentccAPIKeyUpdateSerializer(
            data={"allowed_models": MANY_MODELS},
            context={"api_key": _stored_key(allowed_models=["gpt-4o"])},
        )

        assert not serializer.is_valid()
        assert serializer.errors["non_field_errors"] == [GATEWAY_KEY_TOO_LARGE_MESSAGE]

    def test_a_key_already_over_the_limit_may_shrink_but_not_grow(self):
        stored = _stored_key(allowed_models=FEWER_MODELS)
        smaller = AgentccAPIKeyUpdateSerializer(
            data={"allowed_models": FEWER_MODELS[:-1]},
            context={"api_key": stored},
        )
        larger = AgentccAPIKeyUpdateSerializer(
            data={"allowed_models": MANY_MODELS},
            context={"api_key": stored},
        )

        assert smaller.is_valid(), smaller.errors
        assert not larger.is_valid()

    def test_a_key_is_measured_at_its_widest_version(self):
        # A version that counts up never takes a key that fit over the limit.
        key = _stored_key(allowed_models=["gpt-4o"])
        widest = {
            **auth_bridge.gateway_key_payload(key),
            "sync_version": auth_bridge.SYNC_VERSION_WIDEST,
        }

        size = auth_bridge.gateway_key_payload_size(key)

        assert size == len(JSONRenderer().render(widest))
        assert size > len(JSONRenderer().render(auth_bridge.gateway_key_payload(key)))


class TestAPIKeyUpdateViewSize:
    """PATCH /agentcc/api-keys/<id>/"""

    @patch("agentcc.services.auth_bridge.get_gateway_client")
    def test_patch_refuses_a_change_that_takes_a_key_over_the_limit(
        self, mock_get_client, auth_client, organization, workspace
    ):
        key = AgentccAPIKey.objects.create(
            gateway_key_id="gw-size-update",
            key_prefix="pk-size-upd",
            key_hash="b" * 64,
            name="size-update-key",
            organization=organization,
            workspace=workspace,
            allowed_models=["gpt-4o"],
        )
        client = MagicMock()
        mock_get_client.return_value = client

        response = auth_client.patch(
            f"/agentcc/api-keys/{key.id}/",
            {"allowed_models": MANY_MODELS},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert GATEWAY_KEY_TOO_LARGE_MESSAGE in response.json()["result"]
        client.update_key.assert_not_called()
        key.refresh_from_db()
        assert key.allowed_models == ["gpt-4o"]
