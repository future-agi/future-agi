"""Per-call ONGOING status ping (hosted sims show progress, not PENDING -> terminal)."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.serializers.alk_simulate_ingestion import (
    ALKSimulateStatusUpdateSerializer,
)
from simulate.services.alk_simulate_ingestion import mark_alk_sim_call_ongoing


class TestALKSimStatusSerializer:
    def test_accepts_ongoing_only(self):
        assert ALKSimulateStatusUpdateSerializer(data={"status": "ongoing"}).is_valid()
        # Terminal statuses go through the heavyweight result endpoint, not here.
        assert not ALKSimulateStatusUpdateSerializer(
            data={"status": "completed"}
        ).is_valid()
        assert not ALKSimulateStatusUpdateSerializer(
            data={"status": "pending"}
        ).is_valid()


class TestMarkOngoing:
    @staticmethod
    def _locked_lookup(mock_ce, row):
        mock_ce.CallStatus.PENDING = "pending"
        mock_ce.CallStatus.ONGOING = "ongoing"
        mock_ce.SimulationCallType.VOICE = "voice"
        lookup = mock_ce.objects.select_for_update.return_value.filter
        lookup.return_value.first.return_value = row
        return lookup

    @patch("simulate.services.alk_simulate_ingestion.transaction")
    @patch("simulate.services.alk_simulate_ingestion.CallExecution")
    def test_pending_gated_flip_returns_true(self, mock_ce, _transaction):
        row = MagicMock(simulation_call_type="voice", call_metadata={})
        lookup = self._locked_lookup(mock_ce, row)

        assert mark_alk_sim_call_ongoing(SimpleNamespace(id="cid")) is True
        # PENDING-gated so a late ping cannot clobber a terminal result.
        lookup.assert_called_once_with(id="cid", status="pending")
        assert row.status == "ongoing"
        assert "alk_ongoing_at" in row.call_metadata
        row.save.assert_called_once_with(
            update_fields=["status", "call_metadata", "updated_at"]
        )

    @patch("simulate.services.alk_simulate_ingestion.transaction")
    @patch("simulate.services.alk_simulate_ingestion.CallExecution")
    def test_no_pending_row_returns_false(self, mock_ce, _transaction):
        # Already terminal/ongoing -> nothing flipped.
        self._locked_lookup(mock_ce, None)

        assert mark_alk_sim_call_ongoing(SimpleNamespace(id="x")) is False
