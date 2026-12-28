"""A run prompt's cost summaries price each cell at the time it was last run.

Both the run-prompt stats (get_prompt_stats) and the column's average_cost in
the dataset table sum the tokens of past cells. A cell's tokens are priced at
the rates in force at its updated_at, which a run stamps, so a December column
opened in January keeps its December price.
"""

from datetime import UTC, datetime, timedelta

import pytest

from agentic_eval.core_evals.fi_utils.token_count_helper import calculate_total_cost
from agentic_eval.core_evals.run_prompt import model_pricing
from model_hub.models.choices import DataTypeChoices, SourceChoices, StatusType
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.run_prompt import RunPrompter
from tfc.utils.functions import get_prompt_stats

pytestmark = pytest.mark.django_db

SCHEDULED = "gemini/gemini-3.6-flash"
UNSCHEDULED = "gpt-5-mini"
DECEMBER = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
FIRST_2027 = datetime(2027, 1, 1, tzinfo=UTC)
JANUARY = datetime(2027, 1, 20, 12, 0, tzinfo=UTC)
# After the Gemini token prices start, on 1 Feb 2027.
FEBRUARY = datetime(2027, 2, 20, 12, 0, tzinfo=UTC)
TOKENS = {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000}


def _cost(model, at):
    return calculate_total_cost(model, dict(TOKENS), at=at)["total_cost"]


@pytest.fixture(autouse=True)
def _january_clock(monkeypatch):
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: JANUARY)


@pytest.fixture
def run_prompt_column(organization, workspace, user):
    def make(model):
        dataset = Dataset.objects.create(
            name="cost-ds", organization=organization, workspace=workspace, user=user
        )
        prompter = RunPrompter.objects.create(
            name="Prompt",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            model=model,
            status=StatusType.COMPLETED.value,
        )
        column = Column.objects.create(
            name="Prompt",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
            source_id=str(prompter.id),
        )
        return dataset, prompter, column

    return make


def _cell(dataset, column, order, *, updated_at, created_at=None):
    row = Row.objects.create(dataset=dataset, order=order)
    cell = Cell.objects.create(
        dataset=dataset, row=row, column=column, value="ok", **TOKENS
    )
    # save() stamps updated_at, so the times are set with a queryset update.
    Cell.objects.filter(pk=cell.pk).update(
        updated_at=updated_at, created_at=created_at or updated_at
    )


def _stats_cost(dataset, prompter, cell_count):
    return get_prompt_stats([prompter], dataset.id)["avg_cost"] * cell_count


def _table_cost(auth_client, dataset, column, cell_count):
    response = auth_client.get(
        f"/model-hub/develops/{dataset.id}/get-dataset-table/",
        {"column_config_only": "true"},
    )
    assert response.status_code == 200, response.content
    config = next(
        c for c in response.data["result"]["column_config"] if c["id"] == str(column.id)
    )
    return config["metadata"]["average_cost"] * cell_count


READERS = ["stats", "table"]


def _read(reader, auth_client, dataset, prompter, column, cell_count):
    if reader == "stats":
        return _stats_cost(dataset, prompter, cell_count)
    return _table_cost(auth_client, dataset, column, cell_count)


@pytest.mark.parametrize("reader", READERS)
def test_a_december_cell_read_in_january_keeps_the_2026_rate(
    reader, auth_client, run_prompt_column
):
    dataset, prompter, column = run_prompt_column(SCHEDULED)
    _cell(dataset, column, 1, updated_at=DECEMBER)

    cost = _read(reader, auth_client, dataset, prompter, column, 1)

    assert cost == pytest.approx(_cost(SCHEDULED, DECEMBER))
    assert _cost(SCHEDULED, DECEMBER) != _cost(SCHEDULED, JANUARY)


@pytest.mark.parametrize("reader", READERS)
def test_cells_on_both_sides_of_the_change_are_priced_apart(
    reader, auth_client, run_prompt_column
):
    dataset, prompter, column = run_prompt_column(SCHEDULED)
    _cell(dataset, column, 1, updated_at=DECEMBER)
    _cell(dataset, column, 2, updated_at=JANUARY)

    cost = _read(reader, auth_client, dataset, prompter, column, 2)

    assert cost == pytest.approx(_cost(SCHEDULED, DECEMBER) + _cost(SCHEDULED, JANUARY))


@pytest.mark.parametrize("reader", READERS)
def test_a_cell_stamped_at_the_change_takes_the_new_rate(
    reader, auth_client, run_prompt_column
):
    dataset, prompter, column = run_prompt_column(SCHEDULED)
    _cell(dataset, column, 1, updated_at=FIRST_2027)
    _cell(dataset, column, 2, updated_at=FIRST_2027 - timedelta(microseconds=1))

    cost = _read(reader, auth_client, dataset, prompter, column, 2)

    assert cost == pytest.approx(
        _cost(SCHEDULED, FIRST_2027) + _cost(SCHEDULED, DECEMBER)
    )


@pytest.mark.parametrize("reader", READERS)
def test_a_december_cell_re_run_in_january_takes_the_2027_rate(
    reader, auth_client, run_prompt_column
):
    # A re-run saves its tokens onto the same cell: created_at stays in
    # December and updated_at moves to the re-run.
    dataset, prompter, column = run_prompt_column(SCHEDULED)
    _cell(dataset, column, 1, updated_at=JANUARY, created_at=DECEMBER)

    cost = _read(reader, auth_client, dataset, prompter, column, 1)

    assert cost == pytest.approx(_cost(SCHEDULED, JANUARY))


@pytest.mark.parametrize("reader", READERS)
def test_a_model_without_a_schedule_is_priced_as_before(
    reader, auth_client, run_prompt_column
):
    dataset, prompter, column = run_prompt_column(UNSCHEDULED)
    _cell(dataset, column, 1, updated_at=DECEMBER)
    _cell(dataset, column, 2, updated_at=JANUARY)

    cost = _read(reader, auth_client, dataset, prompter, column, 2)

    assert cost == pytest.approx(
        calculate_total_cost(
            UNSCHEDULED,
            {"prompt_tokens": 2_000_000, "completion_tokens": 2_000_000},
        )["total_cost"]
    )


def test_a_model_without_a_schedule_is_priced_from_the_callers_sums(
    django_assert_num_queries,
):
    from model_hub.services.run_prompt_cost import run_prompt_cells_cost

    with django_assert_num_queries(0):
        cost = run_prompt_cells_cost(
            Cell.objects.none(), UNSCHEDULED, totals=dict(TOKENS)
        )

    assert cost == pytest.approx(_cost(UNSCHEDULED, None))


def test_stats_without_cells_price_nothing(run_prompt_column, monkeypatch):
    from tfc.utils import functions

    def unexpected(*args, **kwargs):
        raise AssertionError("priced a column with no cells")

    monkeypatch.setattr(functions, "run_prompt_cells_cost", unexpected)
    dataset, prompter, _ = run_prompt_column(SCHEDULED)

    assert get_prompt_stats([prompter], dataset.id)["avg_cost"] == 0


@pytest.mark.parametrize("reader", READERS)
def test_a_gemini_cell_saved_before_the_token_prices_stays_free(
    reader, auth_client, run_prompt_column
):
    model = "gemini/gemini-2.5-flash"
    dataset, prompter, column = run_prompt_column(model)
    _cell(dataset, column, 1, updated_at=DECEMBER)
    _cell(dataset, column, 2, updated_at=FEBRUARY)

    cost = _read(reader, auth_client, dataset, prompter, column, 2)

    assert _cost(model, FEBRUARY) == pytest.approx(2.8)
    assert cost == pytest.approx(2.8)
