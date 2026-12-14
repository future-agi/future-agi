"""Read-time derivation of ``revocation_not_supported`` from cleanup receipts."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentcc.serializers.mcp_connect import MCPRevocationField
from agentcc.services import mcp_connection_cleanup as cleanup
from agentcc.services import mcp_connections


def _credential(outcome, *, status="revoked", gateway_purge_pending=False):
    return SimpleNamespace(
        pk="cred-1",
        server_id="outlook",
        status=status,
        oauth_revoke_outcome=outcome,
        oauth_revoke_pending=outcome == "pending",
        gateway_purge_pending=gateway_purge_pending,
        token_expires_at=None,
        has_refresh=False,
        origin="https://graph.example",
        oauth_issuer="https://login.example",
        oauth_client_id="client-1",
        created_at=None,
        rotated_at=None,
    )


def _mock_receipt_reason(reason):
    qs = MagicMock()
    qs.order_by.return_value = qs
    qs.values_list.return_value = qs
    qs.first.return_value = reason
    return qs


def _mock_credential_lookup(row):
    qs = MagicMock()
    qs.order_by.return_value = qs
    qs.first.return_value = row
    return qs


class TestUpstreamOutcomeDerivation:
    def test_unconfirmed_with_unsupported_receipt_returns_revocation_not_supported(
        self,
    ):
        row = _credential("unconfirmed")
        cred_qs = _mock_credential_lookup(row)
        receipt_qs = _mock_receipt_reason("unsupported")

        with (
            patch.object(cleanup.Credential.objects, "filter", return_value=cred_qs),
            patch.object(
                cleanup.Receipt.objects, "filter", return_value=receipt_qs
            ) as receipt_filter,
        ):
            outcome = cleanup.upstream_outcome(
                "org-1", "user-1", "outlook", mode="user"
            )

        assert outcome == "revocation_not_supported"
        receipt_filter.assert_called_once()
        kwargs = receipt_filter.call_args.kwargs
        assert kwargs["credential"] is row
        assert kwargs["step"] == "vendor_revocation"

    @pytest.mark.parametrize("reason", ["http_400", "http_401", "http_403", "", None])
    def test_unconfirmed_with_other_or_missing_reason_stays_unconfirmed(self, reason):
        row = _credential("unconfirmed")
        cred_qs = _mock_credential_lookup(row)
        receipt_qs = _mock_receipt_reason(reason)

        with (
            patch.object(cleanup.Credential.objects, "filter", return_value=cred_qs),
            patch.object(cleanup.Receipt.objects, "filter", return_value=receipt_qs),
        ):
            outcome = cleanup.upstream_outcome(
                "org-1", "user-1", "outlook", mode="user"
            )

        assert outcome == "unconfirmed"

    @pytest.mark.parametrize(
        "stored,expected",
        [
            ("confirmed", "confirmed"),
            ("pending", "pending"),
            ("", None),
            (None, None),
        ],
    )
    def test_non_unconfirmed_outcomes_stay_unchanged_without_receipt_lookup(
        self, stored, expected
    ):
        row = _credential(stored)
        cred_qs = _mock_credential_lookup(row)

        with (
            patch.object(cleanup.Credential.objects, "filter", return_value=cred_qs),
            patch.object(cleanup.Receipt.objects, "filter") as receipt_filter,
        ):
            outcome = cleanup.upstream_outcome(
                "org-1", "user-1", "outlook", mode="user"
            )

        assert outcome == expected
        receipt_filter.assert_not_called()

    def test_missing_credential_returns_none(self):
        cred_qs = _mock_credential_lookup(None)

        with (
            patch.object(cleanup.Credential.objects, "filter", return_value=cred_qs),
            patch.object(cleanup.Receipt.objects, "filter") as receipt_filter,
        ):
            assert cleanup.upstream_outcome("org-1", "user-1", "outlook") is None

        receipt_filter.assert_not_called()


class TestOwnConnectionsRowDerivation:
    def _call_row(self, row):
        server = mcp_connections._Server(
            entry={"enabled": True, "url": "https://graph.example/mcp"},
            per_user=True,
            url="https://graph.example/mcp",
            from_catalogue=False,
        )
        with (
            patch.object(
                mcp_connections,
                "_start",
                return_value=(
                    mcp_connections.READY,
                    mcp_connections.ORG_OAUTH_APP,
                    None,
                ),
            ),
            patch.object(mcp_connections.connector_k2, "held_back", return_value=False),
        ):
            return mcp_connections._row(
                "org-1",
                "outlook",
                server,
                [row],
                mcp_on=True,
                channel_on=True,
            )

    def test_row_derives_revocation_not_supported_for_unsupported_receipt(self):
        row = _credential("unconfirmed", gateway_purge_pending=True)
        receipt_qs = _mock_receipt_reason("unsupported")

        with patch.object(cleanup.Receipt.objects, "filter", return_value=receipt_qs):
            result = self._call_row(row)

        assert result["upstream_revocation"] == "revocation_not_supported"

    def test_row_keeps_unconfirmed_for_http_refusal_receipt(self):
        row = _credential("unconfirmed", gateway_purge_pending=True)
        receipt_qs = _mock_receipt_reason("http_400")

        with patch.object(cleanup.Receipt.objects, "filter", return_value=receipt_qs):
            result = self._call_row(row)

        assert result["upstream_revocation"] == "unconfirmed"

    @pytest.mark.parametrize("stored", ["confirmed", "pending"])
    def test_row_keeps_confirmed_and_pending_unchanged(self, stored):
        row = _credential(stored)

        with patch.object(cleanup.Receipt.objects, "filter") as receipt_filter:
            result = self._call_row(row)

        assert result["upstream_revocation"] == stored
        receipt_filter.assert_not_called()


class TestMCPRevocationField:
    @pytest.mark.parametrize(
        "value",
        ["pending", "confirmed", "unconfirmed", "revocation_not_supported", None],
    )
    def test_accepts_revocation_outcomes(self, value):
        field = MCPRevocationField()
        assert field.run_validation(value) == value
