"""Tests for scenario tag limit error reporting in harness_scenario_tags."""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.services import harness_scenario_tags as hst


def test_change_tags_names_offending_scenario_when_exceeding_max_tags() -> None:
    env = SimpleNamespace(id="env-1")
    twenty_tags = [f"t{i}" for i in range(hst.MAX_TAGS_PER_SCENARIO)]
    held = {"scen-ok": ["t0"], "scen-full": twenty_tags}

    with (
        patch.object(hst, "require_known_scenarios", MagicMock()),
        patch.object(hst, "hold_environment", MagicMock()),
        patch.object(hst, "tags_by_key", return_value=held),
        patch.object(hst, "_store") as store_mock,
        patch.object(hst.transaction, "atomic", return_value=nullcontext()),
    ):
        with pytest.raises(hst.HostedHarnessError) as exc_info:
            hst.change_tags(env, ["scen-ok", "scen-full"], add=["extra"])

    assert exc_info.value.code == "scenario_tags_invalid"
    assert exc_info.value.status_code == 400
    assert "at most 20 tags" in str(exc_info.value)
    assert "scen-full" in str(exc_info.value)
    assert "scen-ok" not in str(exc_info.value)
    store_mock.assert_not_called()


def test_change_tags_truncates_long_list_of_offending_scenarios() -> None:
    env = SimpleNamespace(id="env-1")
    twenty_tags = [f"t{i}" for i in range(hst.MAX_TAGS_PER_SCENARIO)]
    keys = [f"scen-{i}" for i in range(7)]
    held = {k: list(twenty_tags) for k in keys}

    with (
        patch.object(hst, "require_known_scenarios", MagicMock()),
        patch.object(hst, "hold_environment", MagicMock()),
        patch.object(hst, "tags_by_key", return_value=held),
        patch.object(hst, "_store") as store_mock,
        patch.object(hst.transaction, "atomic", return_value=nullcontext()),
    ):
        with pytest.raises(hst.HostedHarnessError) as exc_info:
            hst.change_tags(env, keys, add=["extra"])

    msg = str(exc_info.value)
    assert "scen-0" in msg
    assert "scen-4" in msg
    assert "scen-5" not in msg
    assert "and 2 more" in msg
    store_mock.assert_not_called()
