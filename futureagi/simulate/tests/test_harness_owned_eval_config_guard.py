"""Regression tests keeping harness result columns protected even when given a mapping."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.services.alk_simulate_ingestion import _HARNESS_EVAL_NAMESPACE
from simulate.services.eval_config_edit import is_harness_owned_eval_config
from simulate.views.harness_environment import HarnessEnvironmentViewSet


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
    fake_mgr = MagicMock()
    fake_mgr.filter.return_value = fake_qs
    with patch(
        "simulate.models.CallExecution",
        SimpleNamespace(no_workspace_objects=fake_mgr),
    ):
        assert is_harness_owned_eval_config(cfg) is True
    fake_mgr.filter.assert_called_once_with(
        test_execution__run_test_id="rt-1",
        eval_outputs__contains={str(cfg.id): {"source": "harness"}},
    )


def test_ordinary_platform_eval_config_with_mapping_is_not_harness_owned():
    cfg = _eval_config(mapping={"output": "transcript"})
    fake_qs = MagicMock()
    fake_qs.exists.return_value = False
    fake_mgr = MagicMock()
    fake_mgr.filter.return_value = fake_qs
    with patch(
        "simulate.models.CallExecution",
        SimpleNamespace(no_workspace_objects=fake_mgr),
    ):
        assert is_harness_owned_eval_config(cfg) is False


def test_harness_environment_edit_view_refuses_harness_owned_config_even_with_mapping():
    expected_id = uuid.uuid5(_HARNESS_EVAL_NAMESPACE, "rt-1:tpl-1:Goal check")
    cfg = _eval_config(
        config_id=expected_id,
        mapping={"output": "transcript"},
    )
    fake_qs = MagicMock()
    fake_qs.filter.return_value.first.return_value = cfg
    fake_cfg_mgr = MagicMock()
    fake_cfg_mgr.select_related.return_value = fake_qs

    view = HarnessEnvironmentViewSet()
    fake_request = SimpleNamespace(
        method="PATCH",
        data={"name": "Renamed"},
        query_params={},
        validated_data={"name": "Renamed"},
    )
    with (
        patch.object(
            HarnessEnvironmentViewSet,
            "_run_test_job",
            return_value=(SimpleNamespace(run_test_id="rt-1"), None),
        ),
        patch(
            "simulate.models.eval_config.SimulateEvalConfig",
            SimpleNamespace(objects=fake_cfg_mgr),
        ),
        patch(
            "simulate.services.harness_evals.is_harness_run_test",
            return_value=True,
        ),
    ):
        response = view.edit_evaluation(
            fake_request, pk="env-1", eval_config_id=str(expected_id)
        )

    assert response.status_code == 400
    assert "Goal check is set by the harness and can't be edited here." in str(
        response.data
    )
