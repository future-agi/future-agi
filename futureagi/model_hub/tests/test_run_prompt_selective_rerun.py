"""Run Prompt edits re-run (and bill) only the rows their scope selects.

These tests drive the real edit endpoint, the editing task and the row runner.
Only the provider call and the usage charge are replaced, so every count below
is the number of provider calls and charges a user would pay for.
"""

import json
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.generated_input_snapshot import GeneratedInputSnapshot
from model_hub.models.openai_tools import Tools
from model_hub.models.run_prompt import RunPrompter
from model_hub.services import selective_rerun
from model_hub.services.selective_rerun import (
    input_fingerprints,
    save_fingerprints,
    selected_rows,
    unfinished_rows,
)
from model_hub.tasks import run_prompt as tasks
from model_hub.views import run_prompt as views
from tfc.constants.api_calls import APICallStatusChoices
from tfc.utils.distributed_state import DistributedEvaluationTracker

pytestmark = pytest.mark.django_db

ADD_URL = "/model-hub/develops/add_run_prompt_column/"
EDIT_URL = "/model-hub/develops/edit_run_prompt_column/"


class _InlineExecutor:
    """Run rows one by one on the test's connection, like the pool would."""

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def submit(self, fn, *args, **kwargs):
        future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as error:  # noqa: BLE001 - surface through result()
            future.set_exception(error)
        return future


@pytest.fixture
def data(organization, workspace):
    dataset = Dataset.objects.create(
        name="Selective rerun",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    question = Column.objects.create(
        name="Question",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    notes = Column.objects.create(
        name="Notes",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    prompt = RunPrompter.objects.create(
        name="Answer",
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        status=StatusType.COMPLETED.value,
        model="gpt-4",
        messages=[
            {"role": "user", "content": [{"type": "text", "text": "{{Question}}"}]}
        ],
        run_prompt_config={},
    )
    output = Column.objects.create(
        name="Answer",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
        source_id=str(prompt.id),
    )
    dataset.column_order = [str(question.id), str(notes.id), str(output.id)]
    dataset.save()
    rows = [Row.objects.create(dataset=dataset, order=i) for i in range(3)]
    inputs = [
        Cell.objects.create(
            dataset=dataset, column=question, row=row, value=f"question {i}"
        )
        for i, row in enumerate(rows)
    ]
    for i, row in enumerate(rows):
        Cell.objects.create(dataset=dataset, column=notes, row=row, value=f"note {i}")
    return SimpleNamespace(
        dataset=dataset,
        question=question,
        notes=notes,
        prompt=prompt,
        output=output,
        rows=rows,
        inputs=inputs,
    )


@pytest.fixture
def tracker(monkeypatch):
    tracker = DistributedEvaluationTracker(default_ttl=300)
    tracker.key_prefix = f"test_selective_rerun:{uuid4()}:"
    assert tracker.is_reachable(), "These tests require the isolated test Redis"
    monkeypatch.setattr(tasks, "run_prompt_tracker", tracker)
    yield tracker
    keys = list(tracker._redis_client.scan_iter(f"{tracker.key_prefix}*"))
    if keys:
        tracker._redis_client.delete(*keys)


@pytest.fixture
def billing(monkeypatch, tracker):
    """Count provider calls and usage charges; run the dispatched task inline."""
    monkeypatch.setattr(tasks, "close_old_connections", lambda: None)
    monkeypatch.setattr(views, "close_old_connections", lambda: None)
    monkeypatch.setattr(views, "ThreadPoolExecutor", _InlineExecutor)

    provider_calls = []

    def provider(run_prompt):
        text = run_prompt.messages[0]["content"][0]["text"]
        provider_calls.append(text)
        return f"answer to {text}", {"data": {"response": "ok"}, "metadata": {}}

    charges = []

    def charge(*args, **kwargs):
        row = MagicMock(status=APICallStatusChoices.PROCESSING.value)
        charges.append(row)
        return row

    monkeypatch.setattr(views.RunPrompt, "litellm_response", provider)
    monkeypatch.setattr(views, "log_and_deduct_cost_for_api_request", charge)

    dispatched = []

    def dispatch(args=(), **kwargs):
        dispatched.append(args[0])
        tasks.process_prompts_single._original_func(*args)
        return SimpleNamespace(id="inline")

    monkeypatch.setattr(tasks.process_prompts_single, "apply_async", dispatch)
    return SimpleNamespace(
        provider_calls=provider_calls, charges=charges, dispatched=dispatched
    )


def edit_payload(data, scope=None, **changes):
    config = {
        "model": "gpt-4",
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "{{Question}}"}]}
        ],
        "output_format": "string",
        "concurrency": 1,
        **changes.pop("config", {}),
    }
    payload = {
        "dataset_id": str(data.dataset.id),
        "column_id": str(data.output.id),
        "name": changes.pop("name", "Answer"),
        "config": config,
    }
    if scope is not None:
        payload["scope"] = scope
    return payload


def edit(client, data, scope=None, **changes):
    return client.post(EDIT_URL, edit_payload(data, scope, **changes), format="json")


def fingerprints(data):
    return input_fingerprints(data.output, [str(row.id) for row in data.rows])


def outputs(data):
    return list(
        Cell.objects.filter(column=data.output, deleted=False)
        .order_by("row__order")
        .values("id", "row_id", "value", "value_infos", "status", "updated_at")
    )


def run_all(client, data, billing):
    response = edit(client, data, "all")
    assert response.status_code == 200, response.content
    assert len(billing.provider_calls) == 3
    assert len(billing.charges) == 3
    billing.provider_calls.clear()
    billing.charges.clear()
    billing.dispatched.clear()
    return outputs(data)


class TestScopedEditBilling:
    def test_full_run_records_a_fingerprint_for_every_written_row(
        self, auth_client, data, billing
    ):
        before = run_all(auth_client, data, billing)
        assert [cell["status"] for cell in before] == [CellStatus.PASS.value] * 3
        assert GeneratedInputSnapshot.objects.filter(column=data.output).count() == 3
        data.prompt.refresh_from_db()
        assert data.prompt.status == StatusType.COMPLETED.value
        assert data.prompt.queued_row_ids is None

    def test_changed_scope_reruns_and_bills_only_the_edited_row(
        self, auth_client, data, billing
    ):
        before = run_all(auth_client, data, billing)
        Cell.objects.filter(id=data.inputs[0].id).update(value="question 0 edited")

        response = edit(auth_client, data, "changed")

        assert response.status_code == 200, response.content
        assert billing.provider_calls == ["question 0 edited"]
        assert len(billing.charges) == 1
        assert billing.dispatched[0]["scope"] == "changed"
        after = outputs(data)
        assert after[0]["value"] == "answer to question 0 edited"
        assert after[0]["status"] == CellStatus.PASS.value
        # Unchanged rows keep the exact cell: same value, status and write time.
        assert after[1:] == before[1:]
        data.prompt.refresh_from_db()
        assert data.prompt.status == StatusType.COMPLETED.value

    def test_changed_scope_with_nothing_changed_calls_and_bills_nothing(
        self, auth_client, data, billing
    ):
        before = run_all(auth_client, data, billing)

        response = edit(auth_client, data, "changed")

        assert response.status_code == 200, response.content
        assert response.json()["result"] == "No rows need rerunning"
        assert billing.dispatched == []
        assert billing.provider_calls == []
        assert billing.charges == []
        assert outputs(data) == before
        data.prompt.refresh_from_db()
        assert data.prompt.status == StatusType.COMPLETED.value
        assert data.prompt.queued_row_ids is None

    def test_rename_and_concurrency_do_not_count_as_changed_inputs(
        self, auth_client, data, billing
    ):
        before = run_all(auth_client, data, billing)

        response = edit(
            auth_client,
            data,
            "changed",
            name="Renamed answer",
            config={"concurrency": 4},
        )

        assert response.status_code == 200, response.content
        assert billing.provider_calls == []
        assert billing.charges == []
        assert [cell["value"] for cell in outputs(data)] == [
            cell["value"] for cell in before
        ]

    def test_an_unreferenced_column_edit_is_not_a_changed_input(
        self, auth_client, data, billing
    ):
        run_all(auth_client, data, billing)
        Cell.objects.filter(column=data.notes, row=data.rows[1]).update(value="new")

        response = edit(auth_client, data, "changed")

        assert response.status_code == 200, response.content
        assert billing.provider_calls == []
        assert billing.charges == []

    def test_a_settings_change_marks_every_row_changed(
        self, auth_client, data, billing
    ):
        run_all(auth_client, data, billing)

        response = edit(
            auth_client,
            data,
            "changed",
            config={
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": "Briefly: {{Question}}"}],
                    }
                ]
            },
        )

        assert response.status_code == 200, response.content
        assert len(billing.provider_calls) == 3
        assert len(billing.charges) == 3

    def test_saving_a_new_column_unedited_bills_nothing(
        self, auth_client, data, billing
    ):
        """The create form saves the picked model row; the edit form rebuilds it."""
        listed = auth_client.get("/model-hub/api/models_list/", {"name": "gpt-4"})
        assert listed.status_code == 200, listed.content
        row = listed.json()["results"][0]
        messages = [
            {"role": "user", "content": [{"type": "text", "text": "{{Question}}"}]}
        ]
        config = {
            "model": "gpt-4",
            "messages": messages,
            "output_format": "string",
            "response_format": "text",
            "concurrency": 1,
        }
        picked = {
            **row,
            "modelName": row["model_name"],
            "isAvailable": row["is_available"],
            "logoUrl": row["logo_url"],
            "voice_id": "",
            "model_type": "llm",
            "temperature": 1,
            "max_tokens": 200,
        }
        created = auth_client.post(
            ADD_URL,
            {
                "dataset_id": str(data.dataset.id),
                "name": "Second answer",
                "config": {**config, "run_prompt_config": picked},
            },
            format="json",
        )
        assert created.status_code == 200, created.content
        assert len(billing.provider_calls) == 3
        assert len(billing.charges) == 3
        column = Column.objects.get(name="Second answer", dataset=data.dataset)
        saved = auth_client.get(
            "/model-hub/develops/retrieve_run_prompt_column_config/",
            {"column_id": str(column.id)},
        )
        assert saved.status_code == 200, saved.content
        stored = saved.json()["result"]["config"]["run_prompt_config"]

        response = auth_client.post(
            EDIT_URL,
            {
                "dataset_id": str(data.dataset.id),
                "column_id": str(column.id),
                "name": "Second answer",
                "scope": "changed",
                "config": {
                    **config,
                    "run_prompt_config": {
                        "modelName": "gpt-4",
                        "providers": stored["providers"],
                        "isAvailable": stored["isAvailable"],
                        "logoUrl": stored["logoUrl"],
                        "voice_id": "",
                        "model_type": stored["model_type"],
                        "temperature": stored["temperature"],
                        "max_tokens": stored["max_tokens"],
                    },
                },
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        assert response.json()["result"] == "No rows need rerunning"
        assert len(billing.provider_calls) == 3
        assert len(billing.charges) == 3

    def test_a_new_row_without_output_is_changed(self, auth_client, data, billing):
        before = run_all(auth_client, data, billing)
        row = Row.objects.create(dataset=data.dataset, order=3)
        Cell.objects.create(
            dataset=data.dataset, column=data.question, row=row, value="question 3"
        )

        response = edit(auth_client, data, "changed")

        assert response.status_code == 200, response.content
        assert billing.provider_calls == ["question 3"]
        assert len(billing.charges) == 1
        assert outputs(data)[:3] == before

    def test_failed_scope_reruns_and_bills_only_failed_cells(
        self, auth_client, data, billing
    ):
        before = run_all(auth_client, data, billing)
        Cell.objects.filter(column=data.output, row=data.rows[1]).update(
            status=CellStatus.ERROR.value,
            value_infos=json.dumps({"reason": "provider error"}),
        )

        response = edit(auth_client, data, "failed")

        assert response.status_code == 200, response.content
        assert billing.provider_calls == ["question 1"]
        assert len(billing.charges) == 1
        after = outputs(data)
        assert after[1]["status"] == CellStatus.PASS.value
        assert after[0] == before[0]
        assert after[2] == before[2]

    def test_omitted_scope_still_reruns_and_bills_every_row(
        self, auth_client, data, billing
    ):
        run_all(auth_client, data, billing)

        response = edit(auth_client, data)

        assert response.status_code == 200, response.content
        assert len(billing.provider_calls) == 3
        assert len(billing.charges) == 3
        assert "scope" not in billing.dispatched[0]

    def test_a_retried_dispatch_does_not_charge_again(self, auth_client, data, billing):
        run_all(auth_client, data, billing)
        Cell.objects.filter(id=data.inputs[2].id).update(value="question 2 edited")
        assert edit(auth_client, data, "changed").status_code == 200
        assert len(billing.charges) == 1

        tasks.process_prompts_single._original_func(billing.dispatched[0])

        assert len(billing.charges) == 1
        assert billing.provider_calls == ["question 2 edited"]

    def test_unknown_scope_is_refused_without_writes_or_dispatch(
        self, auth_client, data, billing
    ):
        before = run_all(auth_client, data, billing)
        prompt_before = RunPrompter.objects.filter(id=data.prompt.id).values().get()

        response = edit(auth_client, data, "picked")

        assert response.status_code == 400, response.content
        assert billing.dispatched == []
        assert billing.charges == []
        assert outputs(data) == before
        assert RunPrompter.objects.filter(id=data.prompt.id).values().get() == (
            prompt_before
        )


class TestScopedEditSelection:
    def test_partial_edit_persists_rows_without_moving_the_revision(
        self, auth_client, data
    ):
        for i, row in enumerate(data.rows):
            Cell.objects.create(
                dataset=data.dataset,
                column=data.output,
                row=row,
                value=f"old {i}",
                status=CellStatus.PASS.value,
            )
        Cell.objects.filter(column=data.output, row=data.rows[2]).update(
            status=CellStatus.ERROR.value
        )
        with patch("model_hub.tasks.run_prompt.process_prompts_single.apply_async") as (
            dispatch
        ):
            response = edit(auth_client, data, "failed")
        assert response.status_code == 200, response.content
        data.prompt.refresh_from_db()
        payload = dispatch.call_args.kwargs["args"][0]
        assert payload["revision"] == data.prompt.updated_at.isoformat()
        assert payload["scope"] == "failed"
        assert data.prompt.queued_row_ids == [str(data.rows[2].id)]
        assert data.prompt.status == StatusType.RUNNING.value
        statuses = dict(
            Cell.objects.filter(column=data.output).values_list("row_id", "status")
        )
        assert statuses[data.rows[2].id] == CellStatus.RUNNING.value
        assert statuses[data.rows[0].id] == CellStatus.PASS.value
        assert statuses[data.rows[1].id] == CellStatus.PASS.value

    def test_edit_while_running_takes_over_unfinished_cells(self, auth_client, data):
        RunPrompter.objects.filter(id=data.prompt.id).update(
            status=StatusType.RUNNING.value
        )
        Cell.objects.create(
            dataset=data.dataset,
            column=data.output,
            row=data.rows[0],
            value="done",
            status=CellStatus.PASS.value,
        )
        Cell.objects.create(
            dataset=data.dataset,
            column=data.output,
            row=data.rows[1],
            value="",
            status=CellStatus.RUNNING.value,
        )
        Cell.objects.create(
            dataset=data.dataset,
            column=data.output,
            row=data.rows[2],
            value="boom",
            status=CellStatus.ERROR.value,
        )
        data.prompt.refresh_from_db()
        assert unfinished_rows(data.output, data.prompt) == [str(data.rows[1].id)]
        with patch("model_hub.tasks.run_prompt.process_prompts_single.apply_async"):
            response = edit(auth_client, data, "failed")
        assert response.status_code == 200, response.content
        data.prompt.refresh_from_db()
        assert set(data.prompt.queued_row_ids) == {
            str(data.rows[1].id),
            str(data.rows[2].id),
        }

    def test_edit_during_a_first_run_keeps_the_rows_it_had_not_reached(
        self, auth_client, data
    ):
        # A first run creates each output cell only when its row finishes.
        RunPrompter.objects.filter(id=data.prompt.id).update(
            status=StatusType.RUNNING.value
        )
        Cell.objects.create(
            dataset=data.dataset,
            column=data.output,
            row=data.rows[0],
            value="boom",
            status=CellStatus.ERROR.value,
        )
        with patch("model_hub.tasks.run_prompt.process_prompts_single.apply_async"):
            response = edit(auth_client, data, "failed")
        assert response.status_code == 200, response.content
        data.prompt.refresh_from_db()
        assert data.prompt.queued_row_ids == [str(row.id) for row in data.rows]

    def test_edit_during_a_partial_run_ignores_rows_it_never_queued(
        self, auth_client, data
    ):
        RunPrompter.objects.filter(id=data.prompt.id).update(
            status=StatusType.RUNNING.value, queued_row_ids=[str(data.rows[1].id)]
        )
        with patch("model_hub.tasks.run_prompt.process_prompts_single.apply_async"):
            response = edit(auth_client, data, "failed")
        assert response.status_code == 200, response.content
        data.prompt.refresh_from_db()
        assert data.prompt.queued_row_ids == [str(data.rows[1].id)]

    def test_changed_rows_are_compared_in_batches(self, data, monkeypatch):
        monkeypatch.setattr(selective_rerun, "FINGERPRINT_BATCH_SIZE", 2)
        for row in data.rows:
            Cell.objects.create(
                dataset=data.dataset,
                column=data.output,
                row=row,
                value="done",
                status=CellStatus.PASS.value,
            )
        save_fingerprints(data.output, fingerprints(data))
        assert selected_rows(data.output, "changed") == []
        Cell.objects.filter(id=data.inputs[0].id).update(value="first")
        Cell.objects.filter(id=data.inputs[2].id).update(value="last")
        assert selected_rows(data.output, "changed") == [
            str(data.rows[0].id),
            str(data.rows[2].id),
        ]

    def test_partial_task_never_widens_to_every_row(self, data, monkeypatch):
        # The task closes stale connections; keep the test's transaction open.
        monkeypatch.setattr(tasks, "close_old_connections", lambda: None)
        RunPrompter.objects.filter(id=data.prompt.id).update(
            status=StatusType.RUNNING.value, queued_row_ids=[str(data.rows[0].id)]
        )
        data.prompt.refresh_from_db()
        payload = {
            "type": "editing",
            "prompt_id": str(data.prompt.id),
            "revision": data.prompt.updated_at.isoformat(),
            "scope": "changed",
        }
        with (
            patch.object(tasks, "process_editing_prompt") as process,
            patch.object(tasks, "_held_by_other_live_instance", return_value=False),
        ):
            tasks.process_prompts_single._original_func(payload)
        assert process.call_args.kwargs["row_ids"] == [str(data.rows[0].id)]

        payload.pop("scope")
        with patch.object(tasks, "process_editing_prompt") as process:
            tasks.process_prompts_single._original_func(payload)
        assert "row_ids" not in process.call_args.kwargs


class TestFingerprints:
    def test_fingerprints_follow_referenced_inputs_only(self, data):
        first = fingerprints(data)
        Cell.objects.filter(column=data.notes, row=data.rows[0]).update(value="x")
        assert fingerprints(data) == first
        Cell.objects.filter(id=data.inputs[0].id).update(value="other")
        second = fingerprints(data)
        assert second[str(data.rows[0].id)] != first[str(data.rows[0].id)]
        assert second[str(data.rows[1].id)] == first[str(data.rows[1].id)]

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("Frage über", "{{Frage über}}"),
            ('The "real" question', '{{The "real" question}}'),
            ("Question", "{% if {'a': 1}['a'] and Question %}yes{% endif %}"),
            ("Question", "{{#Question}}yes{{/Question}}"),
            ("Question.text", "{Question}"),
        ],
    )
    def test_template_references_are_tracked(self, data, name, text):
        Column.objects.filter(id=data.question.id).update(name=name)
        RunPrompter.objects.filter(id=data.prompt.id).update(
            messages=[{"role": "user", "content": [{"type": "text", "text": text}]}]
        )
        first = fingerprints(data)
        Cell.objects.filter(id=data.inputs[1].id).update(value="neu")
        second = fingerprints(data)
        assert second[str(data.rows[1].id)] != first[str(data.rows[1].id)]

    def test_editing_a_tool_changes_fingerprints(self, data, organization, workspace):
        tool = Tools.objects.create(
            name="lookup",
            description="Look up an order",
            config={"type": "object", "properties": {}},
            organization=organization,
            workspace=workspace,
        )
        data.prompt.tools.add(tool)
        first = fingerprints(data)
        Tools.objects.filter(id=tool.id).update(description="Look up a customer")
        assert fingerprints(data) != first

    def test_display_only_settings_do_not_change_fingerprints(self, data):
        first = fingerprints(data)
        RunPrompter.objects.filter(id=data.prompt.id).update(
            concurrency=7,
            name="Other",
            run_prompt_config={"logoUrl": "x", "isAvailable": True, "voice_id": ""},
        )
        assert fingerprints(data) == first
        RunPrompter.objects.filter(id=data.prompt.id).update(temperature=0.1)
        assert fingerprints(data) != first

    def test_running_cells_are_never_acknowledged(self, data):
        Cell.objects.create(
            dataset=data.dataset,
            column=data.output,
            row=data.rows[0],
            value="",
            status=CellStatus.RUNNING.value,
        )
        Cell.objects.create(
            dataset=data.dataset,
            column=data.output,
            row=data.rows[1],
            value="done",
            status=CellStatus.PASS.value,
        )
        save_fingerprints(data.output, fingerprints(data))
        assert set(
            GeneratedInputSnapshot.objects.filter(column=data.output).values_list(
                "row_id", flat=True
            )
        ) == {data.rows[1].id}
        changed = selected_rows(data.output, "changed")
        assert changed == [str(data.rows[0].id), str(data.rows[2].id)]
