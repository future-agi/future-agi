"""Regression tests for harness-managed eval config detection and edit refusal."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from simulate.services.alk_simulate_ingestion import _HARNESS_EVAL_NAMESPACE
from simulate.services.eval_config_edit import (
    HARNESS_RESULT_COLUMN,
    is_harness_managed,
)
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


def test_harness_eval_config_with_deterministic_id_without_mapping_is_harness_managed():
    expected_id = uuid.uuid5(_HARNESS_EVAL_NAMESPACE, "rt-1:tpl-1:Goal check")
    cfg = _eval_config(config_id=expected_id, mapping={})
    assert is_harness_managed(cfg) is True


def test_harness_eval_config_with_own_mapping_stays_locked():
    expected_id = uuid.uuid5(_HARNESS_EVAL_NAMESPACE, "rt-1:tpl-1:Goal check")
    cfg = _eval_config(
        config_id=expected_id,
        mapping={"output": "transcript"},
    )
    assert is_harness_managed(cfg) is True


def test_user_mapped_eval_config_with_ordinary_id_stays_editable():
    cfg = _eval_config(mapping={"output": "transcript"})
    assert is_harness_managed(cfg) is False


def test_harness_environment_edit_view_refuses_harness_managed_config():
    expected_id = uuid.uuid5(_HARNESS_EVAL_NAMESPACE, "rt-1:tpl-1:Goal check")
    cfg = _eval_config(config_id=expected_id, mapping={})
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
    ):
        response = view.edit_evaluation(
            fake_request, pk="env-1", eval_config_id=str(expected_id)
        )

    assert response.status_code == 409
    assert response.data["code"] == HARNESS_RESULT_COLUMN
    assert "Goal check is set by the harness and can't be edited here." in str(
        response.data
    )
