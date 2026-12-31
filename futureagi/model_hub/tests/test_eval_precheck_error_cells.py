"""Tests for pre-check failures writing ERROR cells (OSS agent / usage limits)."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tfc.tests import usage_refusal_fixtures

usage_refusals = usage_refusal_fixtures.usage_refusals


@pytest.mark.django_db
class TestMarkCellsUsageLimitErrorCreatesMissingCells:
    """Pre-check failures must leave ERROR cells, not empty columns."""

    def _seed(self, organization, workspace):
        from model_hub.models.choices import (
            CellStatus,
            DatasetSourceChoices,
            DataTypeChoices,
            OwnerChoices,
            SourceChoices,
            StatusType,
        )
        from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
        from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric

        dataset = Dataset.objects.create(
            name="Limit Error Dataset",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        template = EvalTemplate.objects.create(
            name="agent_template",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            eval_type="agent",
            config={"eval_type_id": "AgentEvaluator"},
        )
        uem = UserEvalMetric.objects.create(
            name="agent_eval_col",
            dataset=dataset,
            template=template,
            organization=organization,
            workspace=workspace,
            status=StatusType.FAILED.value,
            config={"mapping": {"input": "in"}},
        )
        eval_col = Column.objects.create(
            name=uem.name,
            dataset=dataset,
            data_type=DataTypeChoices.BOOLEAN.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(uem.id),
        )
        reason_col = Column.objects.create(
            name=f"{uem.name}-reason",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{eval_col.id}-sourceid-{uem.id}",
        )
        for i in range(2):
            Row.objects.create(dataset=dataset, order=i)
        return uem, eval_col, reason_col, Cell, CellStatus

    def test_creates_error_cells_when_none_exist(self, organization, workspace):
        from types import SimpleNamespace

        from model_hub.tasks.user_evaluation import _mark_cells_usage_limit_error

        uem, eval_col, reason_col, Cell, CellStatus = self._seed(
            organization, workspace
        )
        assert Cell.objects.filter(column_id=eval_col.id).count() == 0

        _mark_cells_usage_limit_error(
            uem,
            SimpleNamespace(
                error_code="ENTITLEMENT_DENIED",
                reason=(
                    "Agent evaluations are not available on your plan. "
                    "Use LLM-as-a-Judge or Code evaluations instead."
                ),
                dimension="",
                current_usage=0,
                limit=0,
                upgrade_cta=None,
            ),
        )

        eval_cells = list(Cell.objects.filter(column_id=eval_col.id, deleted=False))
        reason_cells = list(Cell.objects.filter(column_id=reason_col.id, deleted=False))
        assert len(eval_cells) == 2
        assert len(reason_cells) == 2
        for cell in eval_cells + reason_cells:
            assert cell.status == CellStatus.ERROR.value
            assert "Agent evaluations are not available" in (cell.value or "")
            infos = cell.value_infos or {}
            assert infos.get("error_code") == "ENTITLEMENT_DENIED"

    def test_oss_agent_block_writes_error_cells(self, organization, workspace):
        # Agent evals run self-hosted on user keys — deployment mode alone
        # must not deny (see process_single_evaluation). Simulate a
        # capability denial instead to cover the full block-and-mark flow.
        from types import SimpleNamespace

        from model_hub.models.choices import StatusType
        from model_hub.tasks.user_evaluation import process_single_evaluation

        uem, eval_col, _reason_col, Cell, CellStatus = self._seed(
            organization, workspace
        )
        uem.status = StatusType.NOT_STARTED.value
        uem.save(update_fields=["status"])

        with (
            patch("model_hub.tasks.user_evaluation.evaluation_tracker") as tracker,
            patch("model_hub.tasks.user_evaluation.track_mixpanel_event"),
            patch(
                "model_hub.tasks.user_evaluation.get_mixpanel_properties",
                return_value={},
            ),
            patch("tfc.capabilities.service.is_configured", return_value=True),
            patch(
                "tfc.capabilities.service.check",
                return_value=SimpleNamespace(allowed=False),
            ),
        ):
            tracker.is_running.return_value = False
            tracker.instance_id = "test"
            with pytest.raises(
                ValueError, match="Agent evaluations are not available"
            ) as exc_info:
                process_single_evaluation(uem)

        from tfc.utils.evaluation_denials import UsageRefused, is_final_usage_refusal

        assert isinstance(exc_info.value, UsageRefused)
        assert exc_info.value.code == "ENTITLEMENT_DENIED"
        assert is_final_usage_refusal(exc_info.value) is True

        uem.refresh_from_db()
        assert uem.status == StatusType.FAILED.value
        eval_cells = list(Cell.objects.filter(column_id=eval_col.id, deleted=False))
        assert len(eval_cells) == 2
        assert all(c.status == CellStatus.ERROR.value for c in eval_cells)
        assert all(
            (c.value_infos or {}).get("error_code") == "ENTITLEMENT_DENIED"
            for c in eval_cells
        )

    @pytest.mark.parametrize(
        "check_patch",
        [
            pytest.param(
                {"side_effect": RuntimeError("transient db blip")},
                id="exception",
            ),
            pytest.param(
                {
                    "return_value": SimpleNamespace(
                        allowed=False, reason_code="RESOLVER_UNAVAILABLE"
                    )
                },
                id="resolver-unavailable",
            ),
        ],
    )
    def test_agent_capability_check_unavailable_is_retryable(
        self, organization, workspace, check_patch
    ):
        from model_hub.models.choices import StatusType
        from model_hub.models.develop_dataset import Row
        from model_hub.tasks.user_evaluation import process_single_evaluation
        from tfc.utils.evaluation_denials import UsageRefused, is_final_usage_refusal

        uem, eval_col, reason_col, Cell, CellStatus = self._seed(
            organization, workspace
        )
        uem.status = StatusType.RUNNING.value
        uem.save(update_fields=["status"])
        for row in Row.objects.filter(dataset=uem.dataset, deleted=False):
            for col in (eval_col, reason_col):
                Cell.objects.create(
                    row=row,
                    column=col,
                    dataset=uem.dataset,
                    status=CellStatus.RUNNING.value,
                    value="",
                )

        with (
            patch("model_hub.tasks.user_evaluation.evaluation_tracker") as tracker,
            patch("model_hub.tasks.user_evaluation.track_mixpanel_event"),
            patch(
                "model_hub.tasks.user_evaluation.get_mixpanel_properties",
                return_value={},
            ),
            patch("tfc.capabilities.service.is_configured", return_value=True),
            patch("tfc.capabilities.service.check", **check_patch),
        ):
            tracker.is_running.return_value = False
            tracker.instance_id = "test"
            with pytest.raises(UsageRefused) as exc_info:
                process_single_evaluation(uem)

        assert exc_info.value.code == "ENTITLEMENT_CHECK_UNAVAILABLE"
        assert is_final_usage_refusal(exc_info.value) is False

        # Even if every retry fails, the metric and cells must not stay stuck
        # in RUNNING, and the cells must carry the retryable message rather
        # than the permanent plan-denial copy.
        uem.refresh_from_db()
        assert uem.status == StatusType.FAILED.value
        eval_cells = list(Cell.objects.filter(column_id=eval_col.id, deleted=False))
        assert len(eval_cells) == 2
        for cell in eval_cells:
            assert cell.status == CellStatus.ERROR.value
            assert "Please try again" in (cell.value or "")
            assert "not available on your plan" not in (cell.value or "")
            assert (cell.value_infos or {}).get("error_code") == (
                "ENTITLEMENT_CHECK_UNAVAILABLE"
            )

        # A subsequent retry that passes the entitlement check runs normally.
        runner_calls = []

        class _FakeRunner:
            def __init__(self, **_kwargs):
                pass

            def _get_all_column_ids_being_used(self):
                return []

            def run_prompt(self):
                runner_calls.append(True)
                Cell.objects.filter(column_id=eval_col.id, deleted=False).update(
                    status=CellStatus.PASS.value, value="Passed"
                )
                uem.status = StatusType.COMPLETED.value
                uem.save(update_fields=["status"])

        with (
            patch("model_hub.tasks.user_evaluation.evaluation_tracker") as tracker,
            patch("model_hub.tasks.user_evaluation.track_mixpanel_event"),
            patch(
                "model_hub.tasks.user_evaluation.get_mixpanel_properties",
                return_value={},
            ),
            patch("tfc.capabilities.service.is_configured", return_value=True),
            patch(
                "tfc.capabilities.service.check",
                return_value=SimpleNamespace(allowed=True),
            ),
            patch(
                "ee.usage.services.metering.check_usage",
                return_value=SimpleNamespace(allowed=True),
            ),
            patch(
                "model_hub.tasks.user_evaluation.EvaluationRunner",
                _FakeRunner,
            ),
        ):
            tracker.is_running.return_value = False
            tracker.should_cancel.return_value = False
            tracker.instance_id = "test"
            process_single_evaluation(uem)

        assert runner_calls == [True]
        uem.refresh_from_db()
        assert uem.status == StatusType.COMPLETED.value
        assert all(
            c.status == CellStatus.PASS.value
            for c in Cell.objects.filter(column_id=eval_col.id, deleted=False)
        )

    @pytest.mark.parametrize(
        "task", ["process_single_evaluation", "process_experiment_evaluation"]
    )
    def test_a_usage_refusal_writes_error_cells_and_is_reported_once(
        self, organization, workspace, usage_refusals, task
    ):
        from types import SimpleNamespace

        from model_hub.models.choices import StatusType
        from model_hub.tasks import user_evaluation

        uem, eval_col, _reason_col, Cell, CellStatus = self._seed(
            organization, workspace
        )
        uem.template.eval_type = "llm"
        paused = SimpleNamespace(
            allowed=False,
            error_code="BUDGET_PAUSED",
            reason="Usage is paused",
            dimension="ai_credits",
            current_usage=0,
            limit=0,
            upgrade_cta=None,
        )

        with (
            patch("model_hub.tasks.user_evaluation.evaluation_tracker") as tracker,
            patch("model_hub.tasks.user_evaluation.track_mixpanel_event"),
            patch(
                "model_hub.tasks.user_evaluation.get_mixpanel_properties",
                return_value={},
            ),
            patch("ee.usage.services.metering.check_usage", return_value=paused),
        ):
            tracker.is_running.return_value = False
            tracker.instance_id = "test"
            with pytest.raises(ValueError, match="Usage is paused") as exc_info:
                getattr(user_evaluation, task)(uem)

        from tfc.utils.evaluation_denials import UsageRefused

        assert isinstance(exc_info.value, UsageRefused)
        assert exc_info.value.code == "BUDGET_PAUSED"

        uem.refresh_from_db()
        assert uem.status == StatusType.FAILED.value
        eval_cells = list(Cell.objects.filter(column_id=eval_col.id, deleted=False))
        assert [c.status for c in eval_cells] == [CellStatus.ERROR.value] * 2
        assert {c.value_infos["error_code"] for c in eval_cells} == {"BUDGET_PAUSED"}
        usage_refusals.assert_one_warning(organization.id)

    def test_completed_cells_are_not_overwritten(self, organization, workspace):
        from types import SimpleNamespace

        from model_hub.models.develop_dataset import Row
        from model_hub.tasks.user_evaluation import _mark_cells_usage_limit_error

        uem, eval_col, _reason_col, Cell, CellStatus = self._seed(
            organization, workspace
        )
        rows = list(Row.objects.filter(dataset=uem.dataset))
        for row in rows:
            Cell.objects.create(
                row=row,
                column=eval_col,
                dataset=uem.dataset,
                status=CellStatus.PASS.value,
                value="real result",
            )

        _mark_cells_usage_limit_error(
            uem,
            SimpleNamespace(
                error_code="ENTITLEMENT_DENIED",
                reason="Upgrade plan to unlock",
                dimension="",
                current_usage=0,
                limit=0,
                upgrade_cta=None,
            ),
        )

        for cell in Cell.objects.filter(column_id=eval_col.id, deleted=False):
            assert cell.status == CellStatus.PASS.value
            assert cell.value == "real result"


@pytest.mark.django_db(transaction=True)
def test_process_evaluation_single_task_refusal_is_non_retryable(
    organization, workspace
):
    import asyncio
    from types import SimpleNamespace

    from temporalio.exceptions import ApplicationError
    from temporalio.testing import ActivityEnvironment

    from model_hub.models.choices import StatusType
    from model_hub.tasks.user_evaluation import process_evaluation_single_task
    from tfc.temporal.drop_in.decorator import _create_real_activity

    helper = TestMarkCellsUsageLimitErrorCreatesMissingCells()
    uem, _eval_col, _reason_col, _Cell, _CellStatus = helper._seed(
        organization, workspace
    )
    uem.template.eval_type = "llm"
    uem.template.save(update_fields=["eval_type"])
    uem.status = StatusType.NOT_STARTED.value
    uem.save(update_fields=["status"])

    paused = SimpleNamespace(
        allowed=False,
        error_code="BUDGET_PAUSED",
        reason="Usage is paused",
        dimension="ai_credits",
        current_usage=0,
        limit=0,
        upgrade_cta=None,
    )
    wrapper = _create_real_activity(
        "process_evaluation_single_task", process_evaluation_single_task.run_sync
    )
    env = ActivityEnvironment()

    with (
        patch("model_hub.tasks.user_evaluation.evaluation_tracker") as tracker,
        patch("model_hub.tasks.user_evaluation.track_mixpanel_event"),
        patch(
            "model_hub.tasks.user_evaluation.get_mixpanel_properties",
            return_value={},
        ),
        patch("ee.usage.services.metering.check_usage", return_value=paused),
    ):
        tracker.is_running.return_value = False
        tracker.instance_id = "test"
        with pytest.raises(ApplicationError) as exc_info:
            asyncio.run(
                env.run(
                    wrapper,
                    {
                        "args": [{"type": "single", "eval_id": str(uem.id)}],
                        "kwargs": {},
                    },
                )
            )

    assert exc_info.value.non_retryable is True
    uem.refresh_from_db()
    assert uem.status == StatusType.FAILED.value
