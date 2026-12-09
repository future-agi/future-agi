"""A version selection belongs to one child, never the reusable eval binding."""

from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4

import pytest

from model_hub.models.evals_metric import EvalTemplateVersion
from model_hub.models.native_experiment_runs import NativeRunBinding
from model_hub.services.experiment_submit import state_of
from model_hub.tests import test_selected_stored_evaluations as selected

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]
tenants = selected.tenants
native_fixture_evaluator = selected.native_fixture_evaluator
own_key_route = selected.own_key_route


def version_for(metric):
    old = metric.pinned_version
    return EvalTemplateVersion.objects.create(
        eval_template=metric.template,
        organization=metric.organization,
        workspace=metric.workspace,
        version_number=2,
        **{
            field: deepcopy(getattr(old, field))
            for field in (
                "config_snapshot",
                "criteria",
                "prompt_messages",
                "model",
                "pass_threshold",
                "choice_scores",
                "output_type_normalized",
            )
        },
    )


def test_selected_version_is_executed_and_replay_keeps_original_receipts(tenants):
    actor = tenants["a"]
    world, links, parent, _, metric = selected._world(actor, subset=True)
    target = version_for(metric)
    old = metric.pinned_version_id
    before = list(parent.run.items.order_by("id").values())
    body = selected._body("leaderboard", world, links, parent, metric)
    body["evaluator_version_ids"] = {str(metric.id): str(target.id)}
    response, start = selected._post(actor, world, body)
    assert response.status_code == 200, response.content
    assert start.call_count == 1
    state = state_of(world["experiment"])
    context = state["workflow_args"]["native_runs"][str(parent.run_id)]
    child = NativeRunBinding.objects.get(run_id=context["run_id"])
    assert child.run.evaluator_versions[0]["evaluator_version_id"] == str(target.id)
    assert child.run.evaluator_versions[0]["version_number"] == 2
    assert child.run.evaluator_versions[0]["explicit_pin"] is True
    assert child.run.metadata["native_identity"]["evaluator_version_ids"] == {
        str(metric.id): str(target.id),
    }
    assert state["workflow_args"]["prompt_config_ids"] == []
    assert state["workflow_args"]["agent_config_ids"] == []
    row = str(links[0].snapshot_row_id)
    assert child.run.metadata["native_identity"]["evaluation_sources"][row][
        "run_id"
    ] == str(parent.run_id)
    prepared = selected.native.activities._setup_prompt_v2_sync(
        str(world["experiment"].id),
        str(world["snapshot"].id),
        str(world["config"].id),
        native_context=context,
    )
    with patch(selected.native.PROVIDER) as producer:
        with selected.native.native_eval_transport(score=0.25) as (engine, _):
            selected.native.row(world["experiment"], context, prepared, row)
            selected.native.finish(context, prepared)
        assert producer.call_count == 0
    assert engine.run.call_count == 1
    assert engine.run.call_args.kwargs["output"] == "selected output"
    assert child.run.items.get().score_refs == [
        {
            "metric_id": str(metric.id),
            "evaluator_version_id": str(target.id),
            "status": "assessed",
            "value": 0.25,
        }
    ]
    metric.refresh_from_db()
    assert metric.pinned_version_id == old
    catalog_response = actor["client"].get(
        f"/model-hub/datasets/{world['dataset'].id}/runs/"
    )
    assert catalog_response.status_code == 200, catalog_response.content
    definition = next(
        entry
        for entry in catalog_response.json()["result"]["metric_defs"]
        if entry["key"] == str(metric.id)
    )
    assert definition["versions"][str(child.run_id)] == str(target.id)
    assert definition["version_labels"][str(child.run_id)] == "v2"
    preview = actor["client"].get(
        f"/model-hub/eval-templates/{metric.template_id}/versions/v2/preview/",
        {"run_id": str(child.run_id)},
    )
    assert preview.status_code == 200, preview.content
    assert preview.json()["result"]["run_version"] == "v2"
    assert preview.json()["result"]["would_flip"] == []
    assert list(parent.run.items.order_by("id").values()) == before
    replay, start = selected._post(actor, world, body)
    assert replay.status_code == 200
    assert start.call_count == 0
    assert state_of(world["experiment"])["admission_id"] == state["admission_id"]
    changed = {**body, "evaluator_version_ids": {str(metric.id): str(old)}}
    conflict, start = selected._post(actor, world, changed)
    assert conflict.status_code == 409
    assert start.call_count == 0


@pytest.mark.parametrize(
    "invalid",
    [
        "missing",
        "deleted",
        "tenant",
        "workspace",
        "other-template",
    ],
)
def test_unavailable_version_refuses_before_any_admission(tenants, invalid):
    actor = tenants["a"]
    world, links, parent, _, metric = selected._world(actor)
    target = version_for(metric)
    value = str(target.id)
    if invalid == "missing":
        value = str(uuid4())
    elif invalid == "deleted":
        EvalTemplateVersion._base_manager.filter(pk=target.pk).update(deleted=True)
    elif invalid == "other-template":
        other, version = selected.native.attach_executable_native_eval(world)
        value = str(version.id)
    elif invalid == "tenant":
        EvalTemplateVersion._base_manager.filter(pk=target.pk).update(
            organization=tenants["b"]["org"],
            workspace=tenants["b"]["workspace"],
        )
    else:
        from accounts.models.workspace import Workspace

        other = Workspace.no_workspace_objects.create(
            organization=actor["org"],
            name="Other",
            is_active=True,
            created_by=actor["user"],
        )
        EvalTemplateVersion._base_manager.filter(pk=target.pk).update(workspace=other)
    body = selected._body("leaderboard", world, links, parent, metric)
    body["evaluator_version_ids"] = {str(metric.id): value}
    before = selected._stored_state(world["experiment"])
    with selected._no_scoring():
        response, start = selected._post(actor, world, body)
    assert response.status_code == 400, response.content
    assert start.call_count == 0
    assert selected._stored_state(world["experiment"]) == before


@pytest.mark.parametrize(
    "payload",
    [
        {"source_ids": []},
        {"evaluator_version_ids": {str(uuid4()): str(uuid4())}},
        {"evaluator_version_ids": {"not-an-id": "not-a-version"}},
        {"dry_run": True},
    ],
)
def test_invalid_version_selection_never_starts_work(tenants, payload):
    actor = tenants["a"]
    world, links, parent, _, metric = selected._world(actor)
    target = version_for(metric)
    body = {
        **selected._body("leaderboard", world, links, parent, metric),
        "evaluator_version_ids": {str(metric.id): str(target.id)},
        **payload,
    }
    before = selected._stored_state(world["experiment"])
    response, start = selected._post(actor, world, body)
    assert response.status_code == 400, response.content
    assert start.call_count == 0
    assert selected._stored_state(world["experiment"]) == before


def test_versioned_rerun_requires_workspace_write_permission(tenants, monkeypatch):
    actor = tenants["a"]
    world, links, parent, _, metric = selected._world(actor)
    target = version_for(metric)
    body = {
        **selected._body("leaderboard", world, links, parent, metric),
        "evaluator_version_ids": {str(metric.id): str(target.id)},
    }
    before = selected._stored_state(world["experiment"])
    monkeypatch.setattr(type(actor["user"]), "can_write_to_workspace", lambda *a: False)
    response, start = selected._post(actor, world, body)
    assert response.status_code == 403, response.content
    assert start.call_count == 0
    assert selected._stored_state(world["experiment"]) == before


@pytest.mark.parametrize("branched", [False, True])
def test_graph_catalog_preview_confirmation_scores_only_selected_receipts(
    tenants,
    branched,
):
    from agent_playground.models import GraphExecution
    from model_hub.models.develop_dataset import Cell
    from model_hub.models.experiments import ExperimentRun
    from model_hub.tests import test_native_prompt_transport as transport

    actor = tenants["a"]
    world = selected.native.r8_create_graph(
        actor,
        graph_factory=transport.r11_llm_graph if branched else None,
        prompt_chain=branched,
    )
    _, parent, _ = selected.native.r8_graph_context(world)
    # Caller row metadata is copied at claim, but cannot establish worker evidence.
    for link in parent.snapshot.examples.select_related("version_item"):
        link.version_item.metadata = {
            "stored_graph_outputs": {
                column: {
                    "output": "wrong",
                    "messages": [
                        {"role": "user", "content": "caller prompt"},
                    ],
                }
                for column in parent.run.metadata["native_identity"]["graph_plan"][
                    "terminal_column_ids"
                ]
            },
            "native_graph": {"sealed": True, "node_results": {}},
            selected._RUN_KEY: {"result_receipt": {"graph_evidence": "caller"}},
        }
        link.version_item.save(update_fields=["metadata"])
    with patch(
        "agent_playground.services.engine.runners.llm_prompt.RunPrompt."
        "litellm_response",
        return_value=("selected graph answer", {}),
    ):
        assert transport.r8_drive_graph(world)[0].status == "COMPLETED"
    transport.r8_finish_graph_parent(world)
    metric = world["experiment"].user_eval_template_ids.get()
    old = world["pin"]
    target = EvalTemplateVersion.objects.create(
        eval_template=metric.template,
        organization=actor["org"],
        workspace=actor["workspace"],
        version_number=old.version_number + 1,
        config_snapshot=deepcopy(old.config_snapshot),
        criteria="New graph rubric",
        output_type_normalized=old.output_type_normalized,
        pass_threshold=old.pass_threshold,
        choice_scores=old.choice_scores,
        model=old.model,
        prompt_messages=deepcopy(old.prompt_messages),
    )
    run_id = str(parent.run_id)
    catalog = actor["client"].get(
        f"/model-hub/datasets/{world['experiment'].dataset_id}/runs/"
    )
    assert catalog.status_code == 200, catalog.content
    definition = catalog.json()["result"]["metric_defs"][0]
    assert definition["uem_ids"] == {run_id: str(metric.id)}
    assert definition["outdated_runs"] == [run_id]
    assert definition["latest_version_id"] == str(target.id)
    preview = actor["client"].get(
        f"/model-hub/eval-templates/{metric.template_id}/versions/"
        f"{definition['latest_version']}/preview/",
        {"run_id": run_id, "metric_id": definition["local_metric_ids"][run_id]},
    )
    assert preview.status_code == 200, preview.content
    assert preview.json()["result"]["run_version"] == f"v{old.version_number}"
    assert preview.json()["result"]["preview_complete"] is False
    assert NativeRunBinding.objects.filter(variant=parent.variant).count() == 1
    before_items = list(parent.run.items.order_by("id").values())
    before_run = ExperimentRun.no_workspace_objects.filter(pk=parent.run_id).get()
    before_pins = deepcopy(before_run.evaluator_versions)
    before_metric = (metric.pinned_version_id, deepcopy(metric.config), metric.model)
    output_cells = Cell.no_workspace_objects.filter(
        column_id__in=parent.run.metadata["native_identity"]["graph_plan"][
            "node_column_mapping"
        ].values(),
    ).order_by("id")
    before_outputs = list(output_cells.values())
    graph_count = GraphExecution.no_workspace_objects.count()
    body = {
        "source_ids": [run_id],
        "user_eval_metric_ids": [str(metric.id)],
        "evaluator_version_ids": {str(metric.id): definition["latest_version_id"]},
    }
    # This POST is the explicit confirmation; preview above admitted no child.
    response, start = selected._post(actor, world, body)
    assert response.status_code == 200, response.content
    assert start.call_count == 1
    state = state_of(world["experiment"])
    assert state["workflow_args"]["agent_config_ids"] == []
    assert state["workflow_args"]["prompt_config_ids"] == []
    context = state["workflow_args"]["native_runs"][run_id]
    assert context["execution_mode"] == "eval_only"
    child = NativeRunBinding.objects.get(run_id=context["run_id"])
    assert child.run.evaluator_versions[0]["evaluator_version_id"] == str(target.id)
    assert child.run.metadata["native_identity"]["selected_parent_run_id"] == run_id
    for ref in child.run.metadata["native_identity"]["evaluation_sources"].values():
        parent_item = parent.run.items.get(pk=ref["item_id"])
        assert ref["run_id"] == run_id
        assert (
            ref["receipt_hash"]
            == parent_item.metadata[selected._RUN_KEY]["result_receipt"]["payload_hash"]
        )
        assert len(ref["graph_outputs_hash"]) == 64
    with (
        patch(selected.native.PROVIDER) as prompt,
        patch("model_hub.views.experiment_runner._run_native_graph_row") as graph,
        patch(
            "agent_playground.services.engine.runners.llm_prompt.RunPrompt."
            "litellm_response"
        ) as node,
        selected.native.native_eval_transport(score=0.25) as (engine, _),
    ):
        outcome, calls, children = selected._parent_dispatch(
            world,
            start.call_args.kwargs,
        )
        assert outcome.total_rows_processed == parent.run.items.count()
        assert outcome.failed_rows == 0
        assert [child.native_context for child in children] == [context]
        assert [name for name, _ in calls] == [
            "setup_experiment_activity",
            "mark_experiment_running_activity",
            "analyze_dependencies_activity",
            "check_experiment_status_activity",
        ]
        assert prompt.call_count == graph.call_count == node.call_count == 0
        terminals = 2 if branched else 1
        assert engine.run.call_count == parent.run.items.count() * terminals
        assert {call.kwargs["output"] for call in engine.run.call_args_list} == {
            "selected graph answer" if branched else "native:PINNED GRAPH INPUT",
        }
    if branched:
        from model_hub.services.stored_graph_evaluations import graph_outputs
        from model_hub.views.eval_runner import _format_messages_to_prompt_chain

        expected_prompts = sorted(
            _format_messages_to_prompt_chain(terminal["messages"])
            for item in parent.run.items.all()
            for terminal in graph_outputs(item).values()
        )
        assert sorted(call.kwargs["input"] for call in engine.run.call_args_list) == (
            expected_prompts
        )
    child.run.refresh_from_db()
    assert child.run.status == "completed"
    for item in child.run.items.all():
        parent_item = parent.run.items.get(example_id=item.example_id)
        assert item.output == parent_item.output
        from model_hub.services.experiment_run_writes import RunWriteError
        from model_hub.services.native_run_recording import record_attempt
        from model_hub.services.stored_graph_evaluations import graph_outputs

        evidence = graph_outputs(parent_item)
        assert graph_outputs(item) == evidence
        receipt = item.metadata[selected._RUN_KEY]["result_receipt"]
        assert receipt["graph_evidence"]["outputs"] == evidence
        assert receipt["graph_evidence"]["parent"]["item_id"] == str(parent_item.id)
        before = deepcopy(item.metadata)
        ref = next(
            ref
            for ref in child.run.metadata["native_identity"][
                "evaluation_sources"
            ].items()
            if ref[1]["item_id"] == str(parent_item.id)
        )
        args = {
            "dataset": world["experiment"].dataset,
            "run_id": child.run_id,
            "snapshot_row_id": ref[0],
            "attempt_key": receipt["receipt_key"],
            **{
                name: getattr(item, name)
                for name in (
                    "status",
                    "output",
                    "error",
                    "trace_id",
                    "root_span_id",
                    "latency_ms",
                    "token_usage",
                    "cost",
                    "score_refs",
                )
            },
        }
        assert record_attempt(**args, graph_outputs=evidence).pk == item.pk
        with pytest.raises(RunWriteError, match="selected receipt"):
            record_attempt(**args, graph_outputs={"caller": {"output": "wrong"}})
        item.refresh_from_db()
        assert item.metadata == before
        outcomes = item.score_refs[0].get("terminal_results", item.score_refs)
        assert len(outcomes) == (2 if branched else 1)
        assert {ref["evaluator_version_id"] for ref in outcomes} == {str(target.id)}
        assert {(ref["status"], ref["value"]) for ref in outcomes} == {
            ("assessed", 0.25),
        }
    metric.refresh_from_db()
    parent.run.refresh_from_db()
    assert (metric.pinned_version_id, metric.config, metric.model) == before_metric
    assert parent.run.evaluator_versions == before_pins
    assert list(parent.run.items.order_by("id").values()) == before_items
    assert list(output_cells.values()) == before_outputs
    assert GraphExecution.no_workspace_objects.count() == graph_count
    replay, start = selected._post(actor, world, body)
    assert replay.status_code == 200
    assert start.call_count == 0
    assert NativeRunBinding.objects.filter(variant=parent.variant).count() == 2
    # Selecting a scoring child still evaluates the producer's terminal evidence.
    replay_body = {**body, "source_ids": [str(child.run_id)]}
    response, start = selected._post(actor, world, replay_body, key="child-selection")
    assert response.status_code == 200, response.content
    with (
        patch(selected.native.PROVIDER) as producer,
        selected.native.native_eval_transport(score=0.5) as (again, _),
    ):
        selected._parent_dispatch(world, start.call_args.kwargs)
    assert producer.call_count == 0
    assert [call.kwargs for call in again.run.call_args_list] == [
        call.kwargs for call in engine.run.call_args_list
    ]
    latest = state_of(world["experiment"])["workflow_args"]["native_runs"][
        str(child.run_id)
    ]
    grandchild = NativeRunBinding.objects.get(run_id=latest["run_id"]).run
    for item in grandchild.items.all():
        assert graph_outputs(item) == graph_outputs(
            parent.run.items.get(example_id=item.example_id)
        )


def test_graph_terminal_evidence_change_refuses_before_evaluator_execution(tenants):
    from model_hub.services.experiment_run_writes import RunWriteError
    from model_hub.tests import test_native_prompt_transport as transport

    actor = tenants["a"]
    world = selected.native.r8_create_graph(actor)
    _, parent, _ = selected.native.r8_graph_context(world)
    transport.r8_drive_graph(world)
    transport.r8_finish_graph_parent(world)
    metric = world["experiment"].user_eval_template_ids.get()
    body = {
        "source_ids": [str(parent.run_id)],
        "user_eval_metric_ids": [str(metric.id)],
        "evaluator_version_ids": {str(metric.id): str(world["pin"].id)},
    }
    response, _ = selected._post(actor, world, body)
    assert response.status_code == 200, response.content
    context = state_of(world["experiment"])["workflow_args"]["native_runs"][
        str(parent.run_id)
    ]
    prepared = selected.native.activities._setup_prompt_v2_sync(
        str(world["experiment"].id),
        str(world["experiment"].snapshot_dataset_id),
        str(world["config"].id),
        native_context=context,
    )
    item = parent.run.items.get()
    item.metadata["native_graph"]["node_results"][str(world["node"].id)]["outputs"] = {
        "response": "Changed after admission"
    }
    item.save(update_fields=["metadata"])
    with (
        patch(selected.native.PROVIDER) as producer,
        selected.native.native_eval_transport() as (engine, _),
        pytest.raises(RunWriteError, match="receipt changed after admission"),
    ):
        selected.native.row(
            world["experiment"],
            context,
            prepared,
            prepared["row_ids"][0],
        )
    assert producer.call_count == engine.run.call_count == 0
    assert not NativeRunBinding.objects.get(run_id=context["run_id"]).run.items.exists()
