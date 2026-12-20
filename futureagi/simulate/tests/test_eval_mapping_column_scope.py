from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db.models import Q

from simulate.models.scenarios import run_test_column_scope


def _eval_q(q: Q, row: dict) -> bool:
    """Evaluate a Django Q tree against a flat dotted-key row dict."""
    results: list[bool] = []
    for child in q.children:
        if isinstance(child, Q):
            results.append(_eval_q(child, row))
        else:
            key, expected = child
            if key.endswith("__isnull"):
                field = key[: -len("__isnull")]
                val = row.get(field)
                results.append((val is None) is bool(expected))
            else:
                results.append(row.get(key) == expected)
    matched = all(results) if q.connector == Q.AND else any(results)
    return (not matched) if q.negated else matched


def _column_row(col) -> dict:
    ds = col.dataset
    ws = getattr(ds, "workspace", None)
    return {
        "dataset__organization_id": ds.organization_id,
        "dataset__workspace": ws,
        "dataset__workspace__is_default": getattr(ws, "is_default", False),
        "dataset__workspace__organization_id": getattr(ws, "organization_id", None),
    }


def test_run_test_column_scope_filters_org_only_when_no_workspace():
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    run_test = SimpleNamespace(organization_id=org_a, workspace_id=None, workspace=None)
    scope = run_test_column_scope(run_test)

    col_own = SimpleNamespace(
        dataset=SimpleNamespace(organization_id=org_a, workspace=None)
    )
    col_other = SimpleNamespace(
        dataset=SimpleNamespace(organization_id=org_b, workspace=None)
    )
    assert _eval_q(scope, _column_row(col_own)) is True
    assert _eval_q(scope, _column_row(col_other)) is False


def test_run_test_column_scope_filters_non_default_workspace():
    org_a = uuid.uuid4()
    ws_1 = SimpleNamespace(id=uuid.uuid4(), organization_id=org_a, is_default=False)
    ws_2 = SimpleNamespace(id=uuid.uuid4(), organization_id=org_a, is_default=False)
    run_test = SimpleNamespace(
        organization_id=org_a, workspace_id=ws_1.id, workspace=ws_1
    )
    scope = run_test_column_scope(run_test)

    col_same_ws = SimpleNamespace(
        dataset=SimpleNamespace(organization_id=org_a, workspace=ws_1)
    )
    col_other_ws = SimpleNamespace(
        dataset=SimpleNamespace(organization_id=org_a, workspace=ws_2)
    )
    col_null_ws = SimpleNamespace(
        dataset=SimpleNamespace(organization_id=org_a, workspace=None)
    )
    assert _eval_q(scope, _column_row(col_same_ws)) is True
    assert _eval_q(scope, _column_row(col_other_ws)) is False
    assert _eval_q(scope, _column_row(col_null_ws)) is False


def test_run_test_column_scope_default_workspace_allows_default_and_legacy_null():
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    ws_default = SimpleNamespace(
        id=uuid.uuid4(), organization_id=org_a, is_default=True
    )
    ws_other_non_default = SimpleNamespace(
        id=uuid.uuid4(), organization_id=org_a, is_default=False
    )
    ws_other_org = SimpleNamespace(
        id=uuid.uuid4(), organization_id=org_b, is_default=True
    )
    run_test = SimpleNamespace(
        organization_id=org_a, workspace_id=ws_default.id, workspace=ws_default
    )
    scope = run_test_column_scope(run_test)

    assert (
        _eval_q(
            scope,
            _column_row(
                SimpleNamespace(
                    dataset=SimpleNamespace(organization_id=org_a, workspace=ws_default)
                )
            ),
        )
        is True
    )
    assert (
        _eval_q(
            scope,
            _column_row(
                SimpleNamespace(
                    dataset=SimpleNamespace(organization_id=org_a, workspace=None)
                )
            ),
        )
        is True
    )
    assert (
        _eval_q(
            scope,
            _column_row(
                SimpleNamespace(
                    dataset=SimpleNamespace(
                        organization_id=org_a, workspace=ws_other_non_default
                    )
                )
            ),
        )
        is False
    )
    assert (
        _eval_q(
            scope,
            _column_row(
                SimpleNamespace(
                    dataset=SimpleNamespace(
                        organization_id=org_b, workspace=ws_other_org
                    )
                )
            ),
        )
        is False
    )


def _build_scoped_column_manager(columns_by_id: dict[str, SimpleNamespace]):
    class _DoesNotExist(Exception):
        pass

    class _QuerySet:
        def get(self, *args, **kwargs):
            col_id = str(kwargs.get("id", ""))
            col = columns_by_id.get(col_id)
            if col is None:
                raise _DoesNotExist()
            for q in args:
                if isinstance(q, Q) and not _eval_q(q, _column_row(col)):
                    raise _DoesNotExist()
            return col

        def filter(self, *args, **kwargs):
            ids = {str(i) for i in kwargs.get("id__in", ())}
            matched = []
            for cid in ids:
                col = columns_by_id.get(cid)
                if col is None:
                    continue
                if all(_eval_q(q, _column_row(col)) for q in args if isinstance(q, Q)):
                    matched.append(col)
            return matched

    class _ColumnModel:
        DoesNotExist = _DoesNotExist
        objects = SimpleNamespace(select_related=lambda *_a, **_kw: _QuerySet())

    return _ColumnModel


def _make_call_execution(org_id, workspace):
    run_test = SimpleNamespace(
        id=uuid.uuid4(),
        name="Run A",
        source_type="dataset",
        organization_id=org_id,
        organization=SimpleNamespace(id=org_id),
        workspace_id=workspace.id,
        workspace=workspace,
        agent_definition=None,
        simulator_agent=None,
        prompt_template=None,
    )
    test_execution = SimpleNamespace(
        id=uuid.uuid4(),
        run_test=run_test,
        scenario_ids=[],
        agent_definition=None,
    )
    return SimpleNamespace(
        id=uuid.uuid4(),
        pk=uuid.uuid4(),
        test_execution=test_execution,
        agent_version=None,
        call_metadata={},
        row_id=None,
        eval_outputs={},
        save=MagicMock(),
    )


def test_test_executor_column_mismatch_excludes_other_org_and_names_same_org():
    from simulate.services import test_executor

    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    ws_a = SimpleNamespace(id=uuid.uuid4(), organization_id=org_a, is_default=True)
    ws_b = SimpleNamespace(id=uuid.uuid4(), organization_id=org_b, is_default=True)

    other_col_id = str(uuid.uuid4())
    own_col_id = str(uuid.uuid4())
    other_col = SimpleNamespace(
        id=other_col_id,
        name="secret_other_org_col",
        dataset_id=uuid.uuid4(),
        dataset=SimpleNamespace(
            id=uuid.uuid4(),
            name="secret_other_org_dataset",
            organization_id=org_b,
            workspace=ws_b,
        ),
    )
    own_col = SimpleNamespace(
        id=own_col_id,
        name="own_org_col",
        dataset_id=uuid.uuid4(),
        dataset=SimpleNamespace(
            id=uuid.uuid4(),
            name="own_org_dataset",
            organization_id=org_a,
            workspace=ws_a,
        ),
    )

    fake_column = _build_scoped_column_manager(
        {other_col_id: other_col, own_col_id: own_col}
    )
    fake_scenarios = SimpleNamespace(
        objects=SimpleNamespace(
            get=MagicMock(side_effect=Exception("not found")),
            filter=MagicMock(
                return_value=SimpleNamespace(values_list=lambda *_a, **_kw: [])
            ),
        )
    )

    call_exec = _make_call_execution(org_a, ws_a)
    executor = object.__new__(test_executor.TestExecutor)
    transcript_data = {
        "transcript": "hello",
        "user_chat_transcript": "hi",
        "assistant_chat_transcript": "hello",
    }

    with (
        patch.object(test_executor, "close_old_connections"),
        patch.object(test_executor, "Column", fake_column),
        patch.object(test_executor, "Scenarios", fake_scenarios),
        patch.object(
            test_executor,
            "effective_simulation_mapping",
            side_effect=lambda _tpl, mapping: mapping,
        ),
        patch.object(
            test_executor, "build_simulation_context_map", return_value=({}, {})
        ),
        patch.object(
            test_executor,
            "failed_evaluation_reason",
            side_effect=lambda err: str(err),
        ),
    ):
        eval_other = SimpleNamespace(
            id=uuid.uuid4(),
            name="Eval Other",
            eval_template=SimpleNamespace(name="tpl"),
            mapping={"input": other_col_id},
            config={},
            status=None,
            save=MagicMock(),
        )
        with pytest.raises(test_executor.EvalConfigError) as exc_other:
            executor._run_single_simulate_evaluation(
                eval_other, call_exec, transcript_data
            )
        msg_other = str(exc_other.value)
        assert "secret_other_org_col" not in msg_other
        assert "secret_other_org_dataset" not in msg_other
        assert other_col_id in msg_other

        eval_own = SimpleNamespace(
            id=uuid.uuid4(),
            name="Eval Own",
            eval_template=SimpleNamespace(name="tpl"),
            mapping={"input": own_col_id},
            config={},
            status=None,
            save=MagicMock(),
        )
        with pytest.raises(test_executor.EvalConfigError) as exc_own:
            executor._run_single_simulate_evaluation(
                eval_own, call_exec, transcript_data
            )
        msg_own = str(exc_own.value)
        assert "own_org_col" in msg_own
        assert "own_org_dataset" in msg_own


def test_xl_column_mismatch_excludes_other_org_and_names_same_org():
    import sys
    import types

    from simulate.temporal.activities import xl

    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    ws_a = SimpleNamespace(id=uuid.uuid4(), organization_id=org_a, is_default=True)
    ws_b = SimpleNamespace(id=uuid.uuid4(), organization_id=org_b, is_default=True)

    other_col_id = str(uuid.uuid4())
    own_col_id = str(uuid.uuid4())
    other_ds_id = uuid.uuid4()
    own_ds_id = uuid.uuid4()

    other_col = SimpleNamespace(
        id=other_col_id,
        name="secret_other_org_col",
        dataset_id=other_ds_id,
        dataset=SimpleNamespace(
            id=other_ds_id,
            name="secret_other_org_dataset",
            organization_id=org_b,
            workspace=ws_b,
        ),
    )
    own_col = SimpleNamespace(
        id=own_col_id,
        name="own_org_col",
        dataset_id=own_ds_id,
        dataset=SimpleNamespace(
            id=own_ds_id,
            name="own_org_dataset",
            organization_id=org_a,
            workspace=ws_a,
        ),
    )

    recorded_column_q_args: list[tuple[Q, ...]] = []
    base_column = _build_scoped_column_manager(
        {other_col_id: other_col, own_col_id: own_col}
    )
    orig_select_related = base_column.objects.select_related

    def _recording_select_related(*sr_args, **sr_kwargs):
        qs = orig_select_related(*sr_args, **sr_kwargs)
        orig_filter = qs.filter

        def _recording_filter(*f_args, **f_kwargs):
            recorded_column_q_args.append(tuple(a for a in f_args if isinstance(a, Q)))
            return orig_filter(*f_args, **f_kwargs)

        qs.filter = _recording_filter
        return qs

    fake_column = SimpleNamespace(
        objects=SimpleNamespace(select_related=_recording_select_related),
        DoesNotExist=base_column.DoesNotExist,
    )
    other_scenario = SimpleNamespace(
        dataset_id=other_ds_id, name="Secret Other Scenario"
    )
    own_scenario = SimpleNamespace(dataset_id=own_ds_id, name="Own Scenario")
    scenarios_by_dataset = {
        other_ds_id: other_scenario,
        own_ds_id: own_scenario,
    }

    def _scenarios_filter(*_args, **kwargs):
        if "dataset_id__in" in kwargs:
            return [
                scenarios_by_dataset[dsid]
                for dsid in kwargs["dataset_id__in"]
                if dsid in scenarios_by_dataset
            ]
        return SimpleNamespace(
            select_related=lambda *_a, **_kw: SimpleNamespace(
                values_list=lambda *_a2, **_kw2: []
            ),
            values_list=lambda *_a, **_kw: [],
        )

    fake_scenarios = SimpleNamespace(objects=SimpleNamespace(filter=_scenarios_filter))
    fake_cell = SimpleNamespace(objects=SimpleNamespace(filter=lambda **_kw: []))
    fake_status = SimpleNamespace(FAILED=SimpleNamespace(value="FAILED"))

    call_exec = _make_call_execution(org_a, ws_a)
    transcript_data = {
        "transcript": "hello",
        "user_chat_transcript": "hi",
        "assistant_chat_transcript": "hello",
    }

    mh_choices = types.ModuleType("model_hub.models.choices")
    mh_choices.StatusType = fake_status
    mh_dev = types.ModuleType("model_hub.models.develop_dataset")
    mh_dev.Cell = fake_cell
    mh_dev.Column = fake_column
    mh_tasks = types.ModuleType("model_hub.tasks.user_evaluation")
    mh_tasks.trigger_error_localization_for_simulate = MagicMock()
    mh_evals = types.ModuleType("model_hub.views.utils.evals")
    mh_evals.failed_evaluation_reason = MagicMock(side_effect=lambda err: str(err))
    mh_evals.run_eval_func = MagicMock()
    sim_models = types.ModuleType("simulate.models")
    sim_models.Scenarios = fake_scenarios

    with (
        patch.dict(
            sys.modules,
            {
                "model_hub.models.choices": mh_choices,
                "model_hub.models.develop_dataset": mh_dev,
                "model_hub.tasks.user_evaluation": mh_tasks,
                "model_hub.views.utils.evals": mh_evals,
                "simulate.models": sim_models,
            },
        ),
        patch.object(xl, "close_old_connections"),
        patch.object(
            xl,
            "effective_simulation_mapping",
            side_effect=lambda _tpl, mapping: mapping,
        ),
        patch.object(xl, "build_simulation_context_map", return_value=({}, {})),
        patch.object(xl, "derive_kpi_output_type", return_value="boolean"),
        patch.object(xl, "_is_persisted_call_execution", return_value=False),
    ):
        eval_other = SimpleNamespace(
            id=uuid.uuid4(),
            name="Eval Other",
            eval_template=SimpleNamespace(name="tpl"),
            mapping={"input": other_col_id},
            config={},
            status=None,
            save=MagicMock(),
        )
        with pytest.raises(xl.EvalConfigError):
            xl._run_single_evaluation(eval_other, call_exec, transcript_data)
        reason_other = call_exec.eval_outputs[str(eval_other.id)]["reason"]
        assert "secret_other_org_col" not in reason_other
        assert "secret_other_org_dataset" not in reason_other
        assert "Secret Other Scenario" not in reason_other
        assert other_col_id in reason_other
        assert recorded_column_q_args and recorded_column_q_args[-1]
        assert not all(
            _eval_q(q, _column_row(other_col)) for q in recorded_column_q_args[-1]
        )

        eval_own = SimpleNamespace(
            id=uuid.uuid4(),
            name="Eval Own",
            eval_template=SimpleNamespace(name="tpl"),
            mapping={"input": own_col_id},
            config={},
            status=None,
            save=MagicMock(),
        )
        with pytest.raises(xl.EvalConfigError):
            xl._run_single_evaluation(eval_own, call_exec, transcript_data)
        reason_own = call_exec.eval_outputs[str(eval_own.id)]["reason"]
        assert "own_org_col" in reason_own
        assert "Own Scenario" in reason_own
