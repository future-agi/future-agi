"""A deleted build still holds its organization's unique key."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from simulate.services import hosted_harness as harness


def test_deleted_build_reservation_is_a_conflict_before_creation(monkeypatch):
    workspace = SimpleNamespace(id="workspace")
    organization = SimpleNamespace(id="org")
    payload = {"input": "synthetic"}
    tombstone = SimpleNamespace(
        workspace_id=workspace.id,
        deleted=True,
        request_digest=harness.canonical_digest(payload),
    )
    visible = Mock()
    visible.filter.return_value.first.return_value = None
    reserved = Mock()
    reserved.filter.return_value.first.return_value = tombstone
    monkeypatch.setattr(harness.HostedHarnessJob, "no_workspace_objects", visible)
    monkeypatch.setattr(
        harness.HostedHarnessJob._base_manager, "filter", reserved.filter
    )

    with pytest.raises(harness.HostedHarnessError) as caught:
        harness.find_replayed_job(
            organization, payload, idempotency_key="synthetic-key", workspace=workspace
        )

    assert (caught.value.status_code, caught.value.code) == (
        409,
        "idempotency_conflict",
    )
    reserved.filter.assert_called_once_with(
        organization=organization, idempotency_key="synthetic-key"
    )
