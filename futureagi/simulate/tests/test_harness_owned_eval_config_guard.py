"""Regression tests keeping harness result columns protected even when given a mapping."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.services.alk_simulate_ingestion import _HARNESS_EVAL_NAMESPACE
from simulate.services.eval_config_edit import is_harness_owned_eval_config


def _eval_config(
    *,
    config_id=None,
    run_test_id="rt-1",
    template_id="tpl-1",
    name="Goal check",
    mapping=None,
):
    return SimpleNamespace(
        id=config_id or uuid.uuid4(),
        run_test_id=run_test_id,
        eval_template_id=template_id,
        name=name,
        mapping=mapping if mapping is not None else {},
    )


def test_harness_eval_config_with_deterministic_id_stays_harness_owned_even_with_mapping():
    expected_id = uuid.uuid5(_HARNESS_EVAL_NAMESPACE, "rt-1:tpl-1:Goal check")
    cfg = _eval_config(
        config_id=expected_id,
        mapping={"output": "transcript"},
    )
    assert is_harness_owned_eval_config(cfg) is True


def test_harness_eval_config_with_harness_verdict_stays_harness_owned_even_with_mapping():
    cfg = _eval_config(mapping={"output": "transcript"})
    fake_qs = MagicMock()
    fake_qs.exists.return_value = True
    with patch("simulate.models.CallExecution.no_workspace_objects") as mock_mgr:
        mock_mgr.filter.return_value = fake_qs
        assert is_harness_owned_eval_config(cfg) is True
    mock_mgr.filter.assert_called_once_with(
        test_execution__run_test_id="rt-1",
        eval_outputs__contains={str(cfg.id): {"source": "harness"}},
    )


def test_ordinary_platform_eval_config_with_mapping_is_not_harness_owned():
    cfg = _eval_config(mapping={"output": "transcript"})
    fake_qs = MagicMock()
    fake_qs.exists.return_value = False
    with patch("simulate.models.CallExecution.no_workspace_objects") as mock_mgr:
        mock_mgr.filter.return_value = fake_qs
        assert is_harness_owned_eval_config(cfg) is False


def test_harness_environment_edit_view_uses_is_harness_owned_eval_config():
    from pathlib import Path

    view_path = Path(__file__).resolve().parents[1] / "views" / "harness_environment.py"
    text = view_path.read_text(encoding="utf-8")
    assert "is_harness_owned_eval_config(config)" in text
