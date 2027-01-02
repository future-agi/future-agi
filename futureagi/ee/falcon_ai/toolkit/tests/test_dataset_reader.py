"""A v2 chat reads a dataset as names and values. The real API answers below."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pandas as pd
import pytest

from ai_tools.base import ToolContext, ToolResult
from ai_tools.generated import register_generated_tools
from ai_tools.registry import registry
from ee.agent_runtime.tool_effects import effect_of
from ee.falcon_ai.toolkit.datasets import MAX_PAGE_CHARS, DatasetReader, short_page
from ee.falcon_ai.toolkit.results import DEFAULT_VIEW_CHARS, RunResults
from mcp_server.api_executor import RESULT_SHAPE
from model_hub.models.choices import determine_data_type
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

REASON = "No input received for 'output'. Please check your input."


@pytest.fixture
def seed(user, workspace, db):
    register_generated_tools()
    context = ToolContext(
        user=user,
        organization=user.organization,
        workspace=workspace,
        support_session=False,
    )

    class Seed:
        tool = DatasetReader(registry.get("get_dataset"))

        def __init__(self, rows, **columns):
            self.dataset = Dataset.objects.create(
                name="orders", organization=user.organization, workspace=workspace
            )
            self.rows = Row.objects.bulk_create(
                [Row(dataset=self.dataset, order=at) for at in range(rows)]
            )
            self.columns = {}
            for name, (kind, values) in columns.items():
                self.column(name, kind, values)

        def column(self, name, kind, values, source="OTHERS", **cell):
            column = Column.objects.create(
                name=name, dataset=self.dataset, data_type=kind, source=source
            )
            self.columns[name] = str(column.pk)
            Cell.objects.bulk_create(
                [
                    Cell(
                        dataset=self.dataset,
                        row=row,
                        column=column,
                        value=value,
                        **cell,
                    )
                    for row, value in zip(self.rows, values, strict=False)
                ]
            )
            return column

        def read(self, **args):
            result = self.tool.run(
                {"dataset_id": str(self.dataset.pk), **args}, context
            )
            assert not result.is_error, result.content
            return result.data

        def refused(self, **args):
            result = self.tool.run(
                {"dataset_id": str(self.dataset.pk), **args}, context
            )
            assert result.is_error, result.content
            return result.content

        def grid(self, **args):
            """What the same call gives everybody else."""
            return registry.get("get_dataset").run(
                {"dataset_id": str(self.dataset.pk), **args}, context
            )

    Seed.context = context
    return Seed


def _values(page, name):
    return [row["values"][name] for row in page["table"]]


def _orders(seed, count=137):
    scores = [f"{(at * 37 % 100) / 100:.2f}" for at in range(count)]
    if count > 120:
        scores[120] = "-0.03"
    return seed(
        count,
        order_id=("text", [f"O-{at + 1:04}" for at in range(count)]),
        country=("text", [["FR", "JP", "DE"][at % 3] for at in range(count)]),
        score=("float", scores),
    )


def test_a_row_is_its_number_and_its_values_by_name(seed):
    data = seed(2, ticket=("text", ["T-1", "T-2"]), refund=("integer", ["20", ""]))
    page = data.read()
    assert [
        {key: value for key, value in row.items() if key != "row_id"}
        for row in page["table"]
    ] == [
        {"row": 1, "values": {"ticket": "T-1", "refund": "20"}},
        {"row": 2, "values": {"ticket": "T-2", "refund": ""}},
    ]
    # Few rows keep the ID that a change of a cell needs, and so do all columns.
    assert [row["row_id"] for row in page["table"]] == [str(r.pk) for r in data.rows]
    assert {c["name"]: c["id"] for c in page["column_config"]} == data.columns
    assert page["metadata"]["total_rows"] == 2


def test_a_cell_says_beside_its_value_only_what_says_something(seed):
    data = seed(1, ticket=("text", ["T-1"]))
    infos = {
        "reason": "Right city.",
        "data": {"result": "Pass"},
        "failure": False,
        "runtime": 900,
        "metrics": [{"id": "agent_eval_score", "value": "Pass"}],
        "metadata": json.dumps(
            {
                "usage": {"total_tokens": 1020},
                "cost": {"total_cost": 0.000152, "prompt_cost": 0.0001},
                "response_time": 5513,
            }
        ),
    }
    made = {"value_infos": json.dumps(infos)}
    data.column("right", "boolean", ["Passed"], "evaluation", **made)
    data.column("right-reason", "text", ["Right city."], "evaluation_reason", **made)
    data.column(
        "json",
        "boolean",
        ["error"],
        "evaluation",
        status="error",
        value_infos=json.dumps({"reason": REASON}),
    )
    data.column("late", "text", [None], "run_prompt", status="running")
    data.column(
        "label", "text", ["ok"], feedback_info={"annotation": {"user_id": "u-1"}}
    )
    [row] = data.read()["table"]
    assert row["values"] == {
        "ticket": "T-1",
        # The reason stands in its own column and is not repeated.
        "right": {
            "value": "Passed",
            "response_time_ms": 5513,
            "token_count": 1020,
            "cost": 0.000152,
        },
        "right-reason": "Right city.",
        # A failed cell always says so, and why.
        "json": {"value": "error", "status": "error", "reason": REASON},
        "late": {"value": None, "status": "running"},
        "label": {"value": "ok", "feedback_info": {"annotation": {"user_id": "u-1"}}},
    }


def test_ids_of_many_rows_come_when_they_are_asked_for(seed):
    data = _orders(seed, 30)
    assert all("row_id" not in row for row in data.read()["table"])
    row = data.read(details=True, page_size=12)["table"][3]
    assert row["row_id"] == str(data.rows[3].pk) and row["order"] == 3
    # No cell ID: every tool names a cell by its row and column.
    assert set(row["values"]["country"]) == {"value"}
    # The one row that is to change, with its ID.
    [found] = data.read(
        filters=[{"column": "order_id", "op": "equals", "value": "o-0007"}]
    )["table"]
    assert found["row_id"] == str(data.rows[6].pk)


def test_a_question_over_137_rows_takes_two_calls(seed):
    data = _orders(seed)
    store, seen, chars = RunResults(), [], 0
    for page in (0, 1):
        args = {"dataset_id": str(data.dataset.pk), "current_page_index": page}
        result = data.tool.run(args, seed.context)
        stored = store.add(
            tool=data.tool,
            args=args,
            content=result.content,
            data=result.data,
            is_error=False,
            max_chars=DEFAULT_VIEW_CHARS,
        )
        # The whole page is in the first look at it: nothing is left to read on.
        assert "complete, " in stored.view and "Read on" not in stored.view
        assert stored.facts["total"] == 137
        seen += _values(result.data, "order_id")
        chars += len(stored.view)
    assert seen == [f"O-{at + 1:04}" for at in range(137)]
    assert chars < 15_000
    # And none of it has to be read to find the lowest one.
    lowest = data.read(sort=[{"column": "score", "order": "ascending"}], page_size=1)
    assert _values(lowest, "order_id") == ["O-0121"]


def test_the_view_the_facts_and_the_count_hold_for_short_rows(seed):
    data = _orders(seed, 90)
    data.column("customer_id", "text", [f"C-{at}" for at in range(90)])
    result = data.tool.run({"dataset_id": str(data.dataset.pk)}, seed.context)
    store = RunResults()
    stored = store.add(
        tool=data.tool,
        args={"dataset_id": str(data.dataset.pk)},
        content=result.content,
        data=result.data,
        is_error=False,
        max_chars=3_000,
    )
    assert "90 records" in stored.view
    shown = stored.view.count('"row":')
    assert 0 < shown < 90
    rest = store.read_tool.run({"handle": stored.handle, "offset": shown}, seed.context)
    assert f'{{"row":{shown + 1},' in rest.content
    one = store.read_tool.run(
        {"handle": stored.handle, "contains": "O-0077"}, seed.context
    )
    assert "Matching records 1-1 of 1" in one.content
    # A later turn knows the columns by name. What customers call an ID is none of ours.
    named = {entry.get("name"): entry["id"] for entry in stored.facts["ids"]}
    assert named["country"] == data.columns["country"]
    assert not [entry for entry in stored.facts["ids"] if entry["id"].startswith("C-")]


# ── Filters, sort and search in plain words ───────────────────────────────────


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ([{"column": "city", "op": "equals", "value": "paris"}], [1, 4]),
        ([{"column": "City", "op": "not_equals", "value": "Paris"}], [2, 3, 5]),
        ([{"column": "city", "op": "contains", "value": "on"}], [2, 5]),
        ([{"column": "city", "op": "in", "values": ["Rome", "London"]}], [2, 3]),
        ([{"column": "refund", "op": "greater_than", "value": "20"}], [3, 4]),
        ([{"column": "refund", "op": ">=", "value": 20}], [2, 3, 4]),
        ([{"column": "refund", "op": "equals", "value": "20"}], [2]),
        ([{"column": "refund", "op": "between", "values": ["5", "35"]}], [1, 2, 3]),
        ([{"column": "refund", "op": "is_null"}], [5]),
        ([{"column": "day", "op": "less_than", "value": "2026-03-01"}], [1, 2]),
        (
            [
                {"column": "city", "op": "equals", "value": "Paris"},
                {"column": "refund", "op": "less_than", "value": "20"},
            ],
            [1],
        ),
        # As real models have written it.
        ('[{"column_name": "city", "operator": "equals", "value": "Rome"}]', [3]),
        ({"column": "city", "op": "equals", "value": "Rome"}, [3]),
    ],
)
def test_rows_are_found_by_the_name_of_a_column(seed, filters, expected):
    data = seed(
        5,
        city=("text", ["Paris", "London", "Rome", "Paris", "Bonn"]),
        refund=("integer", ["10", "20", "30", "40", ""]),
        day=(
            "datetime",
            [f"2026-0{month}-01 10:00:00" for month in range(1, 6)],
        ),
    )
    page = data.read(filters=filters)
    order = {str(row.pk): at for at, row in enumerate(data.rows, 1)}
    assert [order[row["row_id"]] for row in page["table"]] == expected
    # So a count needs no reading.
    assert page["metadata"]["total_rows"] == len(expected)


@pytest.mark.parametrize(
    "sort",
    [
        [{"column": "score", "order": "descending"}],
        [{"column_name": "score", "order": "desc"}],
        '[{"column_name": "score", "direction": "desc"}]',
        {"column_name": "score", "order": "desc"},
        "score:desc",
        "-score",
    ],
)
def test_a_sort_is_understood_in_the_forms_models_write(seed, sort):
    data = seed(3, score=("float", ["0.5", "0.9", "0.1"]))
    assert _values(data.read(sort=sort), "score") == ["0.9", "0.5", "0.1"]


def test_the_form_of_the_api_still_works(seed):
    data = seed(3, score=("float", ["0.5", "0.9", "0.1"]))
    column = data.columns["score"]
    config = {
        "filter_type": "number",
        "filter_op": "greater_than",
        "filter_value": 0.3,
    }
    page = data.read(
        filters=json.dumps([{"column_id": column, "filter_config": config}]),
        sort=json.dumps([{"column_id": column, "type": "descending"}]),
        search="{}",
    )
    assert _values(page, "score") == ["0.9", "0.5"]
    assert _values(data.read(search="0.9"), "score") == ["0.9"]
    assert _values(data.read(search='{"key": "0.9"}'), "score") == ["0.9"]


def test_what_cannot_be_understood_says_how_to_write_it(seed):
    data = seed(1, city=("text", ["Paris"]), refund=("integer", ["1"]))
    data.column("twin", "text", ["a"])
    other = data.column("twin", "text", ["b"])
    said = data.refused(filters=[{"column": "town", "op": "equals", "value": "x"}])
    assert "no column 'town'" in said and "refund, city" in said
    assert str(other.pk) in data.refused(sort=[{"column": "twin"}])
    assert "greater_than" in data.refused(
        filters=[{"column": "refund", "op": "above", "value": "1"}]
    )
    assert "needs a number" in data.refused(
        filters=[{"column": "refund", "op": "less_than", "value": "many"}]
    )
    assert '"column": "score"' in data.refused(filters="city = Paris")
    # Two columns of one name are told apart in the rows too.
    [row] = data.read()["table"]
    assert sorted(v for k, v in row["values"].items() if k.startswith("twin (")) == [
        "a",
        "b",
    ]


@pytest.mark.parametrize(
    ("op", "value", "expected"),
    [
        ("equals", "2026-02-01", [2, 3, 4, 5]),
        ("not_equals", "2026-02-01", [1, 6]),
        ("in", ["2026-02-01", "2026-02-02"], [2, 3, 4, 5, 6]),
        ("not_in", ["2026-02-01"], [1, 6]),
        ("equals", "2026-02-01 10:00:00", [3]),
        ("equals", "2026-02-01T10:00", [3]),
        ("between", ["2026-02-01", "2026-02-01"], [2, 3, 4, 5]),
        ("between", ["2026-01-31", "2026-02-01"], [1, 2, 3, 4, 5]),
        ("not_between", ["2026-02-01", "2026-02-01"], [1, 6]),
        ("greater_than", "2026-02-01", [6]),
        ("less_than", "2026-02-01", [1]),
        ("less_than_or_equal", "2026-02-01", [1, 2, 3, 4, 5]),
        ("greater_than_or_equal", "2026-02-02", [6]),
    ],
)
def test_a_day_is_every_time_of_it(seed, op, value, expected):
    """Cells 4 and 5 hold forms that an import brings. The API compares letters, and the
    answer is right all the same."""
    days = [
        "2026-01-31 23:00:00",
        "2026-02-01 00:00:00",
        "2026-02-01 10:00:00",
        "2026-02-01",
        "2026-02-01T12:00:00",
        "2026-02-02 08:00:00",
    ]
    data = seed(6, day=("datetime", days))
    given = {"values": value} if isinstance(value, list) else {"value": value}
    page = data.read(filters=[{"column": "day", "op": op, **given}])
    order = {str(row.pk): at for at, row in enumerate(data.rows, 1)}
    assert [order[row["row_id"]] for row in page["table"]] == expected
    assert page["metadata"]["total_rows"] == len(expected)


def test_what_is_no_time_says_how_to_write_one(seed):
    data = seed(1, day=("datetime", ["2026-02-01 00:00:00"]))
    said = data.refused(filters=[{"column": "day", "op": "less_than", "value": "May"}])
    assert "'May' is no time" in said and "2026-12-31 08:00:00" in said


# As an upload keeps them: nobody changes how a date is written.
MOMENTS = [
    datetime(2026, 1, 31, 23, 0),
    datetime(2026, 2, 1),
    datetime(2026, 2, 1, 9, 59, 59),
    datetime(2026, 2, 1, 10, 0),
    datetime(2026, 2, 1, 10, 30, 5),
    datetime(2026, 2, 1, 23, 59, 59),
    datetime(2026, 2, 2),
    datetime(2026, 2, 28, 9, 0),
    datetime(2026, 3, 1, 8, 0),
]
# Around 10:00:00.1, and at the edges of a second and of a day.
PARTS = [
    datetime(2026, 2, 1, 0, 0, 0, 1000),
    datetime(2026, 2, 1, 9, 59, 59, 999999),
    *(
        datetime(2026, 2, 1, 10, 0, 0, part)
        for part in (1, 50000, 99999, 100000, 100500, 101000, 110000, 900000)
    ),
    datetime(2026, 2, 1, 23, 59, 59, 999000),
]
WRITTEN = {
    "day alone": lambda at: f"{at:%Y-%m-%d}",
    "blank": lambda at: f"{at:%Y-%m-%d %H:%M:%S}",
    "T": lambda at: f"{at:%Y-%m-%dT%H:%M:%S}",
    "T and Z": lambda at: f"{at:%Y-%m-%dT%H:%M:%SZ}",
    "minutes": lambda at: f"{at:%Y-%m-%d %H:%M}",
    "3 digits": lambda at: f"{at.isoformat(timespec='milliseconds')}Z",
    "6 digits": lambda at: f"{at.isoformat(' ', 'microseconds')}+00:00",
    "digits where there are some": lambda at: at.isoformat(" "),
    "no zeros at the end": lambda at: f"{at:%Y-%m-%dT%H:%M:%S.%f}".rstrip("0").strip(
        "."
    ),
    "comma": lambda at: f"{at:%Y-%m-%d %H:%M:%S},{at.microsecond // 1000:03}",
}
A_DAY, A_MINUTE, A_SECOND = (
    timedelta(days=1),
    timedelta(minutes=1),
    timedelta(seconds=1),
)


def _span(text):
    """The first moment of a day, a minute, a second or a part of one, and the one
    behind it."""
    text = text.replace("T", " ").replace(",", ".")
    text = text.removesuffix("Z").removesuffix("+00:00")
    _, _, part = text.partition(".")
    for form, long in (
        ("%Y-%m-%d", A_DAY),
        ("%Y-%m-%d %H:%M", A_MINUTE),
        ("%Y-%m-%d %H:%M:%S", A_SECOND),
        ("%Y-%m-%d %H:%M:%S.%f", A_SECOND / 10 ** len(part)),
    ):
        try:
            begin = datetime.strptime(text, form)
        except ValueError:
            continue
        return begin, begin + long
    raise AssertionError(text)


def _is_right(op, at, values):
    spans = [_span(one) for one in values]
    (begin, end), (_, last) = spans[0], spans[-1]
    within = any(a <= at < b for a, b in spans)
    return {
        "equals": within,
        "in": within,
        "not_equals": not within,
        "not_in": not within,
        "greater_than": at >= end,
        "greater_than_or_equal": at >= begin,
        "less_than": at < begin,
        "less_than_or_equal": at < end,
        "between": begin <= at < last,
        "not_between": not begin <= at < last,
    }[op]


@pytest.mark.parametrize("form", [*WRITTEN, "mixed"])
def test_a_count_by_date_is_right_however_an_upload_wrote_it(seed, form):
    # A day alone says no time, so it does not stand among times here.
    forms = (
        [one for one in WRITTEN if one != "day alone"] if form == "mixed" else [form]
    )
    cells = [WRITTEN[one](at) for one in forms for at in [*MOMENTS, *PARTS]]
    cells = list(dict.fromkeys(cells))
    # One page holds 100 rows: some of every form.
    cells = cells[:: len(cells) // 100 + 1]
    # The type that the platform gives such a column.
    kind = determine_data_type(pd.Series(cells))
    assert kind == "datetime"
    # The first cell is empty, so it tells nothing.
    data = seed(len(cells) + 1, day=(kind, ["", *cells]))
    order = {str(row.pk): at for at, row in enumerate(data.rows)}
    moments = [_span(cell)[0] for cell in cells]
    days = ["2026-01-31", "2026-02-01", "2026-02-28"]
    times = [
        "2026-02-01 00:00:00",
        "2026-02-01 10:00",
        "2026-02-01T10:00:00Z",
        "2026-02-01 23:59:59",
        "2026-02-01T00:00:00.000Z",
        "2026-02-01T10:00:00.000Z",
        "2026-02-01T10:00:00.100Z",
        "2026-02-01 10:00:00.1",
        "2026-02-01 10:00:00,100",
        "2026-02-01 10:00:00.100500+00:00",
        "2026-02-01T23:59:59.999Z",
    ]
    ranges = [
        ["2026-02-01", "2026-02-28"],
        ["2026-02-01", "2026-02-01"],
        ["2026-02-01 10:00:00", "2026-02-28"],
        ["2026-02-01", "2026-02-01 10:00:00"],
        ["2026-02-01 09:59:59", "2026-02-01T10:30:04"],
        ["2026-02-01T10:00:00.100Z", "2026-02-01T10:00:00.100Z"],
        ["2026-02-01T10:00:00.050Z", "2026-02-01 10:00:00.100500"],
        ["2026-02-01T10:00:00.9Z", "2026-02-28"],
    ]
    asked = [
        (op, [value])
        for op in (
            "equals",
            "not_equals",
            "greater_than",
            "greater_than_or_equal",
            "less_than",
            "less_than_or_equal",
        )
        for value in days + times
        # A day alone says no time, so it is not that minute and not midnight either.
        if not (
            form == "day alone" and op in ("equals", "not_equals") and value in times
        )
    ]
    asked += [("between", ends) for ends in ranges]
    asked += [("not_between", ends) for ends in ranges[:2]]
    several = [["2026-02-01", "2026-02-28"]]
    if form != "day alone":
        several += [
            ["2026-02-01T10:00:00.100Z", "2026-02-01T10:00:00.900Z"],
            ["2026-02-01T10:00:00.1Z", "2026-02-01 10:00:00.100500", "2026-02-28"],
            ["2026-02-01T10:00:00.100Z", "2026-02-01T10:00:00.110Z"],
            ["2026-02-01T10:00:00.000Z", "2026-02-01 10:30"],
        ]
    asked += [(op, values) for values in several for op in ("in", "not_in")]
    wrong = []
    for op, values in asked:
        given = {"values": values} if len(values) > 1 else {"value": values[0]}
        # With details, as more than ten rows have their IDs only then.
        page = data.read(filters=[{"column": "day", "op": op, **given}], details=True)
        got = sorted(order[row["row_id"]] for row in page["table"])
        right = [n for n, at in enumerate(moments, 1) if _is_right(op, at, values)]
        # Nobody knows of an empty cell whether it is that day.
        got = [n for n in got if n] if op.startswith("not_") else got
        if got != right:
            wrong.append((op, values, got, right))
    assert wrong == []


@pytest.mark.parametrize(
    ("form", "like"), [("%d/%m/%Y", "31/01/2026"), ("%Y/%m/%d", "2026/01/31")]
)
def test_dates_in_another_form_are_no_wrong_count(seed, form, like):
    """The form of the cells may be D/M or M/D: nobody can count by guessing."""
    cells = [f"{at:{form}}" for at in MOMENTS]
    data = seed(len(cells) + 1, day=("datetime", ["", *cells]))
    for op, given in (
        ("between", {"values": ["2026-02-01", "2026-02-28"]}),
        ("less_than", {"value": "2026-02-01"}),
        ("equals", {"value": "2026-02-01"}),
    ):
        said = data.refused(filters=[{"column": "day", "op": op, **given}])
        assert f"written like '{like}'" in said and "Sort by the column" in said
    # Who writes it as the cells do gets what the letters say.
    own = f"{MOMENTS[1]:{form}}"
    page = data.read(filters=[{"column": "day", "op": "equals", "value": own}])
    assert page["metadata"]["total_rows"] == 5
    last = f"{MOMENTS[-1]:{form}}"
    page = data.read(filters=[{"column": "day", "op": "in", "values": [own, last]}])
    assert page["metadata"]["total_rows"] == 6


@pytest.mark.parametrize(
    "zoned",
    [
        "2026-02-01T00:30:00+02:00",
        "2026-02-01 00:30:00.250+0530",
        "2026-02-01 00:30:00+02",
        "2026-02-01T20:30:00-05:00",
        "2026-02-01T20:30:00.5-0330",
        "2026-02-01 20:30:00-05",
        "2026-02-01 20:30 GMT-5",
        "2026-02-01 00:30:00 CET",
        "2026-02-01T00:30:00+02:00[Europe/Berlin]",
    ],
)
def test_times_of_another_zone_are_no_wrong_count(seed, zoned):
    """Half past midnight at +02:00 is the day before in UTC. One such cell is enough,
    wherever it stands."""
    data = seed(3, at=("datetime", ["2026-02-01T10:00:00Z", "2026-02-05", zoned]))
    for op, given in (
        ("equals", {"value": "2026-02-01"}),
        ("not_equals", {"value": "2026-02-01 10:00:00"}),
        ("in", {"values": ["2026-02-01", "2026-02-02"]}),
        ("not_in", {"values": ["2026-02-01"]}),
        ("greater_than", {"value": "2026-02-01T10:00:00.100Z"}),
        ("less_than_or_equal", {"value": zoned}),
        ("between", {"values": ["2026-02-01", "2026-02-28"]}),
        ("not_between", {"values": ["2026-02-01", "2026-02-28"]}),
    ):
        said = data.refused(filters=[{"column": "at", "op": op, **given}])
        assert "other than UTC" in said and zoned in said, op
        assert "starts_with" in said and "'2026-02-01'" in said
    # What the sentence says to do finds the cells as they are written.
    page = data.read(
        filters=[{"column": "at", "op": "starts_with", "value": "2026-02-01"}]
    )
    assert page["metadata"]["total_rows"] == 2
    page = data.read(filters=[{"column": "at", "op": "is_not_null"}])
    assert page["metadata"]["total_rows"] == 3


def test_the_sort_that_the_sentence_names_knows_the_zone(seed):
    cells = ["2026-02-01T00:30:00+02:00", "2026-01-31T23:00:00Z", "2026-02-01 00:00:00"]
    data = seed(3, at=("datetime", cells))
    said = data.refused(
        filters=[{"column": "at", "op": "less_than", "value": cells[2]}]
    )
    assert "Sort by the column" in said
    page = data.read(sort=[{"column": "at", "order": "ascending"}])
    assert _values(page, "at") == cells
    # It does not know a name, so nobody is sent there.
    data = seed(1, at=("datetime", ["2026-02-01 00:30:00 CET"]))
    said = data.refused(filters=[{"column": "at", "op": "equals", "value": cells[2]}])
    assert "Sort by" not in said


def test_times_in_utc_are_counted_in_every_form(seed):
    cells = [
        "2026-02-01T10:00:00Z",
        "2026-02-01T10:00:00+00:00",
        "2026-02-01 10:00:00+0000",
        "2026-02-01 10:00:00+00",
        "2026-02-01 10:00:00 UTC",
        "2026-02-01 10:00:00.000 GMT",
        "2026-02-01 10:00",
        "2026-02-05",
        "2026-02-10",
    ]
    data = seed(len(cells), at=("datetime", cells))
    for op, value, count in (
        ("equals", "2026-02-01 10:00:00", 7),
        ("greater_than", "2026-02-01T10:00:00Z", 2),
        ("less_than", "2026-02-10", 8),
    ):
        page = data.read(filters=[{"column": "at", "op": op, "value": value}])
        assert page["metadata"]["total_rows"] == count, op


def test_a_zone_that_cannot_be_looked_up_gives_no_count(seed, monkeypatch):
    data = seed(1, at=("datetime", ["2026-02-01T10:00:00Z"]))
    run = data.tool._tool.run

    def fails_to_look(arguments, context):
        if "Europe/" in arguments.get("filters", ""):
            return ToolResult.error("This filter took too long on this dataset.")
        return run(arguments, context)

    monkeypatch.setattr(data.tool._tool, "run", fails_to_look)
    said = data.refused(
        filters=[{"column": "at", "op": "equals", "value": "2026-02-01"}]
    )
    assert "nothing was counted" in said


@pytest.mark.parametrize("op", ["equals", "not_equals", "in", "greater_than"])
@pytest.mark.parametrize(
    "value",
    [
        "2026/02/01",
        "2026-2-1",
        "02/01/2026",
        "1 February 2026",
        "2026-02",
        "2026",
        "2026-02-30",
        "2026-02-01T12:00:00+02:00",
    ],
)
def test_a_date_that_nobody_finds_is_no_silent_zero(seed, op, value):
    data = seed(1, day=("datetime", ["2026-02-01 00:00:00"]))
    given = {"values": [value]} if op == "in" else {"value": value}
    said = data.refused(filters=[{"column": "day", "op": op, **given}])
    assert "is no time. Write 2026-12-31" in said or "There is no day" in said


@pytest.mark.parametrize(
    ("op", "expected"),
    [
        ("equals", [1]),
        ("not_equals", [2, 3]),
        ("greater_than", [2]),
        ("greater_than_or_equal", [1, 2]),
        ("less_than", [3]),
        ("less_than_or_equal", [1, 3]),
    ],
)
def test_a_part_of_a_second_counts(seed, op, expected):
    """Once the part was thrown away: equals found all of the second, and greater_than
    none of it."""
    cells = ["2026-02-01T10:00:00.100Z", "2026-02-01T10:00:00.900Z"]
    data = seed(3, at=("datetime", [*cells, "2026-02-01T10:00:00Z"]))
    page = data.read(filters=[{"column": "at", "op": op, "value": cells[0]}])
    order = {str(row.pk): at for at, row in enumerate(data.rows, 1)}
    assert [order[row["row_id"]] for row in page["table"]] == expected
    assert page["metadata"]["total_rows"] == len(expected)


def test_a_time_that_is_too_exact_is_refused(seed):
    data = seed(1, day=("datetime", ["2026-02-01 10:00:00"]))
    said = data.refused(
        filters=[
            {"column": "day", "op": "equals", "value": "2026-02-01 10:00:00.1234567891"}
        ]
    )
    assert "too exact" in said and "at most 9 digits" in said


def test_a_time_is_found_as_it_stands_in_the_cell(seed):
    cells = ["2026-02-01T10:00:00Z", "2026-02-02 08:00:00", "2026-02-03"]
    data = seed(3, day=("datetime", cells))
    for op, values, expected in (
        ("equals", ["2026-02-01T10:00:00Z"], 1),
        ("in", ["2026-02-01T10:00:00Z"], 1),
        ("in", ["2026-02-01", "2026-02-02 08:00:00"], 2),
        ("not_in", ["2026-02-01", "2026-02-02 08:00:00"], 1),
    ):
        given = {"values": values} if op != "equals" else {"value": values[0]}
        page = data.read(filters=[{"column": "day", "op": op, **given}])
        assert page["metadata"]["total_rows"] == expected, (op, values)


# ── A zero and a "no" are results ─────────────────────────────────────────────


def test_an_average_of_zero_stays(seed, user, workspace):
    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric

    data = seed(3, ticket=("text", ["a", "b", "c"]))
    mine = {"organization": user.organization, "workspace": workspace}
    for name, verdicts in (
        ("tone", ["Passed", "Passed", "Failed"]),
        ("refund_rule", ["Failed"] * 3),
    ):
        template = EvalTemplate.no_workspace_objects.create(
            name=name,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail"},
            **mine,
        )
        metric = UserEvalMetric.no_workspace_objects.create(
            name=name, dataset=data.dataset, template=template, config={}, **mine
        )
        column = data.column(name, "boolean", verdicts, "evaluation", status="pass")
        Column.objects.filter(pk=column.pk).update(source_id=str(metric.pk))
    columns = data.read(column_config_only=True)["column_config"]
    average = {c["name"]: c.get("average_score") for c in columns}
    assert average["refund_rule"] == 0 and average["tone"] > 60
    # One that has no average still has none.
    assert average["ticket"] is None


def test_a_failed_composite_says_so(seed):
    data = seed(2, ticket=("text", ["a", "b"]))
    column = data.column("quality", "float", ["0.9", "0.0"], "evaluation")
    for row, score, passed in zip(data.rows, (0.9, 0.0), (True, False), strict=True):
        infos = {"aggregate_score": score, "aggregate_pass": passed}
        Cell.objects.filter(row=row, column=column).update(
            value_infos=json.dumps(infos)
        )
    good, bad = _values(data.read(), "quality")
    assert good == {"value": "0.9", "aggregate_score": 0.9, "aggregate_pass": True}
    assert bad == {"value": "0.0", "aggregate_score": 0.0, "aggregate_pass": False}


# ── What does not change ──────────────────────────────────────────────────────


def test_a_page_that_is_too_long_is_read_in_parts_and_loses_no_row(seed):
    long = [f"{at:02}" + "x" * (MAX_PAGE_CHARS // 12) for at in range(30)]
    data = seed(30, output=("text", long))
    found, page = [], {"has_more": True, "next_arguments": {}}
    while page["has_more"]:
        # The call that the answer before has ready, and the first time none.
        answer = data.read(**page["next_arguments"])
        page = answer["metadata"]
        found += [value[:2] for value in _values(answer, "output")]
        # No value is cut, also in a column that is called like a field of ours.
        assert {len(v) for v in _values(answer, "output")} == {len(long[0])}
    assert found == [f"{at:02}" for at in range(30)]


def test_everybody_else_gets_the_grid_as_before(seed):
    data = seed(1, city=("text", ["Paris"]))
    before = data.grid().data
    data.read()
    after = data.grid().data
    assert RESULT_SHAPE.get() is None
    cell = after["table"][0][data.columns["city"]]
    assert {"cell_value", "status"} <= set(cell)
    assert before["table"][0].keys() == after["table"][0].keys()


def test_it_is_the_same_tool_for_every_rule(seed, catalogue, make_toolkit):
    toolkit = make_toolkit()
    mine = toolkit.find("get_dataset")
    assert isinstance(mine, DatasetReader)
    assert (mine.name, mine.category) == ("get_dataset", "datasets")
    assert mine.is_read_only and effect_of(mine) == "read"
    sent = next(t for t in toolkit.offered if t.name == "get_dataset")
    assert "filters" in sent.input_schema["properties"]
    # An answer of another form is passed on.
    assert short_page(["x"]) == ["x"]
    assert short_page({"column_config": [], "is_processing_data": True}) == {
        "column_config": [],
        "is_processing_data": True,
    }


def test_a_dataset_of_somebody_else_stays_closed(seed, organization):
    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace

    data = seed(1, city=("text", ["Paris"]))
    elsewhere = Organization.objects.create(name="Elsewhere")
    room = Workspace.objects.create(
        name="Room", organization=elsewhere, is_default=True
    )
    Dataset.no_workspace_objects.filter(pk=data.dataset.pk).update(
        organization=elsewhere, workspace=room
    )
    assert "does not exist" in data.refused()
    assert "does not exist" in data.refused(sort=[{"column": "city"}])
