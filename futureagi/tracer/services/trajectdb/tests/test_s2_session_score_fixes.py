"""The annotation filters of the session and user pages: whose a score is, which
operands are refused, and how a large number is written.

The live part runs on a TrajectDB of its own. Three projects, two of them of one
organization, hold the same trace, span and session ids, as senders may choose
them. Each label below is one score, so a page that lists a project's owner for
a label has counted that score in that project.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from rest_framework.exceptions import ValidationError

from tracer.serializers.filters import FilterItemField
from tracer.services.trajectdb.query_builders import session_user_view_helpers as h
from tracer.services.trajectdb.query_builders import trace_view_helpers as traces_h
from tracer.services.trajectdb.query_builders.tests.live_server import (
    BINARY,
    trajectdb,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.writers.adapter import epoch_ns, span_row
from tracer.services.trajectdb.writers.dimensions import CuratedEndUser, end_user_row
from tracer.utils.score_filter import parse_score_filter_value

pytestmark = pytest.mark.django_db(databases=())


def _uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"s2-session-score.{name}"))


ORG, OTHER_ORG = _uid("org"), _uid("other-org")
HOME, SIBLING, FOREIGN = _uid("home"), _uid("sibling"), _uid("foreign")
ORG_OF = {HOME: ORG, SIBLING: ORG, FOREIGN: OTHER_ORG}
USER_OF = {project: _uid(f"user-{project}") for project in ORG_OF}
# Held by all three projects.
TRACE, SPAN, SESSION = _uid("trace"), "shared-span", _uid("session")
# Held by HOME only. The session was merged: SINGLE is its surviving id.
SINGLE_TRACE, SINGLE_SPAN = _uid("single-trace"), "single-span"
SINGLE, SINGLE_NEW = _uid("single-session"), _uid("single-session-new")
ANN = _uid("annotator")
T0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)
WINDOW = {
    "column_id": "created_at",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": [T0 - DAY, T0 + DAY],
    },
}


def _leaf(label: str, kind: str, op: str, value: Any = None) -> dict[str, Any]:
    return {
        "column_id": label,
        "filter_config": {
            "col_type": "ANNOTATION",
            "filter_type": kind,
            "filter_op": op,
            "filter_value": value,
        },
    }


def _answer(kind: str, op: Any, value: Any = None) -> dict[str, Any]:
    return {"answer": [{"filter_type": kind, "filter_op": op, "filter_value": value}]}


def _sessions(item: dict, project_ids: Any = (HOME,), **more: Any) -> h.SessionPage:
    return h.SessionPage(project_ids=project_ids, filters=[WINDOW, item], **more)


def _users(item: dict, project_ids: Any = (HOME,), **more: Any) -> h.UserPage:
    return h.UserPage(
        organization_id=ORG_OF[project_ids[0]],
        project_ids=project_ids,
        filters=[WINDOW, item],
        **more,
    )


# The three statements that read the scores.
SURFACES = {
    "session page": lambda item: _sessions(item).page(),
    "session series": lambda item: _sessions(item).series("session_count", "hour"),
    "user page": lambda item: _users(item).page(limit=50),
}
on_every_surface = pytest.mark.parametrize("surface", SURFACES)


def _traces(item: dict) -> tuple[str, dict[str, Any]]:
    return traces_h.ObserveTraceViewListBuilder(HOME, filters=[WINDOW, item]).build()


# Those and the trace list, which has a compiler of its own.
LISTS = {**SURFACES, "trace list": _traces}
on_every_list = pytest.mark.parametrize("surface", LISTS)


# -- P1.1: whose a score is ------------------------------------------------------------


@on_every_surface
@pytest.mark.parametrize(
    "item",
    [
        _leaf("label", "number", "is_not_null"),
        _leaf("label", "number", "not_equals", 4),
        _leaf("label", "score", "equals", _answer("number", "equals", 4)),
        _leaf("annotator", "annotator", "not_in", [ANN]),
    ],
)
def test_no_statement_takes_a_score_without_a_project(surface, item):
    sql = SURFACES[surface](item).sql
    assert "mark.home = ''" not in sql
    assert "ifNull(tracer_project_id, '') = ''" not in sql
    reads = sql.count("FROM pg_model_hub_score")
    named = sql.count("ifNull(tracer_project_id, '') IN {projects:Array(String)}")
    assert reads == named >= 1
    assert sql.count("tr.pid = mark.home") == reads
    assert sql.count("sp.pid = mark.home") == reads
    assert sql.count("se.pid = mark.home") == reads


# -- P1.2: operands ---------------------------------------------------------------------

BAD_TEXT = [
    ("not_in", [None]),
    ("in", [None]),
    ("not_in", ["a", None]),
    ("not_in", []),
    ("not_contains", ""),
    ("contains", ""),
    ("starts_with", ""),
    ("ends_with", ""),
    ("not_contains", None),
    ("not_equals", None),
    ("equals", 42),
    ("not_equals", 42),
    ("not_contains", 4.2),
    ("not_equals", True),
    ("not_in", ["a", 42]),
    ("not_in", [False]),
    ("not_in", "a"),
    ("not_equals", ["a"]),
    ("not_equals", {"a": 1}),
]


@on_every_surface
@pytest.mark.parametrize(("op", "value"), BAD_TEXT)
def test_a_bad_text_operand_is_refused(surface, op, value):
    with pytest.raises(h.UnsupportedFilterShapeError):
        SURFACES[surface](_leaf("label", "score", "equals", _answer("text", op, value)))
    # The older filter on the answer alone.
    with pytest.raises(h.UnsupportedFilterShapeError):
        SURFACES[surface](_leaf("label", "text", op, value))


@pytest.mark.parametrize(("op", "value"), BAD_TEXT)
def test_the_trace_list_refuses_the_same_text_operands(op, value):
    with pytest.raises(traces_h.UnsupportedFilterShapeError):
        traces_h._score_value_sql("text", op, value, traces_h._Bind({}))
    with pytest.raises(h.UnsupportedFilterShapeError):
        h._score_value_sql(h._Bound(), "text", op, value)


@pytest.mark.parametrize(
    ("op", "value"),
    [
        ("not_in", [None]),
        ("not_in", [4, None]),
        ("not_in", []),
        ("not_equals", ""),
        ("not_equals", True),
        ("not_equals", None),
        ("not_between", [1]),
        ("not_between", [1, None]),
        ("not_equals", float("nan")),
        ("equals", 10**400),
    ],
)
def test_a_bad_number_operand_is_refused(op, value):
    with pytest.raises(traces_h.UnsupportedFilterShapeError):
        traces_h._score_value_sql("number", op, value, traces_h._Bind({}))
    with pytest.raises(h.UnsupportedFilterShapeError):
        h._score_value_sql(h._Bound(), "number", op, value)
    with pytest.raises(h.UnsupportedFilterShapeError):
        _sessions(_leaf("label", "number", op, value)).page()


BAD_CHOICES = [
    None,
    "",
    "  ",
    7,
    True,
    {"a": 1},
    [],
    [None],
    [""],
    ["  "],
    [7],
    [False],
    [{"a": 1}],
    [["ok"]],
    # One bad member is not dropped from a list with a good one.
    ["ok", None],
    ["ok", ""],
    ["ok", "  "],
    ["ok", 7],
    ["ok", {"a": 1}],
]


@on_every_list
@pytest.mark.parametrize("value", BAD_CHOICES, ids=repr)
@pytest.mark.parametrize("op", ["equals", "not_equals", "in", "not_in"])
@pytest.mark.parametrize(
    ("column", "kind"),
    [("annotator", "annotator"), ("label", "annotator"), ("label", "categorical")],
)
def test_a_bad_choice_is_refused(surface, column, kind, op, value):
    with pytest.raises(h.UnsupportedFilterShapeError, match="hoice|needs a value|annotator_id"):
        LISTS[surface](_leaf(column, kind, op, value))


@pytest.mark.parametrize("value", BAD_CHOICES, ids=repr)
@pytest.mark.parametrize(
    "op", ["equals", "not_equals", "contains", "not_contains", "in", "not_in"]
)
def test_a_bad_choice_in_a_score_is_refused(op, value):
    part = _answer("categorical", op, value)
    with pytest.raises(ValueError):
        parse_score_filter_value(part)
    item = _leaf("label", "score", "equals", part)
    with pytest.raises(ValidationError):
        FilterItemField().run_validation(item)
    for read in LISTS.values():
        with pytest.raises(h.UnsupportedFilterShapeError, match="invalid score filter"):
            read(item)


@on_every_list
@pytest.mark.parametrize(
    "item",
    [
        _leaf("label", "categorical", "not_in", ["ok", " padded "]),
        _leaf("label", "categorical", "contains", "ok"),
        _leaf("label", "score", "equals", _answer("categorical", "not_in", ["ok"])),
        _leaf("annotator", "annotator", "equals", ANN),
        _leaf("label", "annotator", "not_in", [ANN]),
        _leaf("label", "score", "equals", {"annotator_id": None}),
        _leaf("label", "score", "equals", _answer("text", "equals", "")),
        _leaf("label", "score", "equals", _answer("text", "not_equals", "")),
    ],
)
def test_a_good_choice_is_taken(surface, item):
    FilterItemField().run_validation(item)
    sql, params = LISTS[surface](item)
    assert "pg_model_hub_score" in sql
    config = item["filter_config"]
    if config["filter_type"] == "categorical" and isinstance(config["filter_value"], list):
        # As it was sent, with its spaces.
        assert config["filter_value"] in params.values()


def test_a_score_by_nobody_and_a_blank_text_are_parsed():
    assert parse_score_filter_value({"annotator_id": None}) == {"annotator_id": None}
    for op, value in (("equals", ""), ("not_equals", ""), ("not_in", ["", "a"])):
        part = _answer("text", op, value)
        assert parse_score_filter_value(part) == part


BAD_PARTS = [
    _answer("text", ["equals"], "a"),
    _answer("text", {"equals": 1}, "a"),
    _answer("text", 7, "a"),
    _answer("text", None, "a"),
    _answer(["text"], "equals", "a"),
    {"score_source": ["human"]},
    {"score_source": {"human": 1}},
    {"score_source": 1},
    {"source_type": ["trace"]},
    {"source_type": {"trace": 1}},
    {"source_type": None},
    # Before the first and after the last day a datetime can hold, in UTC.
    {"scored_from": "0001-01-01T00:00:00+14:00"},
    {"scored_to": "9999-12-31T23:59:59-14:00"},
    {"scored_from": "2026-06-01T00:00:00"},
    {"scored_from": 5},
    {"annotator_id": ["x"]},
    {"annotator_id": "not-a-uuid"},
    {"annotator_id": 12345678901234567890123456789012},
    {"annotator_id": ""},
]


BAD_ANNOTATORS = [
    "not-a-uuid",
    [ANN, "not-a-uuid"],
    12345678901234567890123456789012,
    [12345678901234567890123456789012],
    "",
    "   ",
    None,
    [None],
    [],
]


@on_every_list
@pytest.mark.parametrize("value", BAD_ANNOTATORS, ids=repr)
@pytest.mark.parametrize("op", ["equals", "not_equals", "in", "not_in"])
@pytest.mark.parametrize("column", ["annotator", "label"])
def test_a_bad_annotator_is_refused(surface, column, op, value):
    item = _leaf(column, "annotator", op, value)
    with pytest.raises(h.UnsupportedFilterShapeError, match="annotator"):
        LISTS[surface](item)


@pytest.mark.parametrize("value", BAD_ANNOTATORS, ids=repr)
@pytest.mark.parametrize("op", ["equals", "not_equals", "in", "not_in"])
@pytest.mark.parametrize("column", ["annotator", "label"])
def test_a_bad_annotator_is_a_bad_request(column, op, value):
    with pytest.raises(ValidationError):
        FilterItemField().run_validation(_leaf(column, "annotator", op, value))


def test_padded_annotator_uuid_is_canonicalized_and_special_cases_kept():
    padded = f"  {ANN.upper()}  "
    assert parse_score_filter_value({"annotator_id": padded}) == {"annotator_id": ANN}
    for column in ("annotator", "label"):
        single = FilterItemField().run_validation(_leaf(column, "annotator", "equals", padded))
        assert single["filter_config"]["filter_value"] == ANN
        listed = FilterItemField().run_validation(_leaf(column, "annotator", "not_in", [padded]))
        assert listed["filter_config"]["filter_value"] == [ANN]
        for read in LISTS.values():
            sql, params = read(_leaf(column, "annotator", "not_in", [padded]))
            assert "pg_model_hub_score" in sql
            assert any(v == [ANN] for v in params.values())
    # Special cases remain allowed.
    for op in ("is_null", "is_not_null"):
        FilterItemField().run_validation(_leaf("annotator", "annotator", op, None))
    FilterItemField().run_validation(_leaf("label", "categorical", "in", ["needs-review"]))
    FilterItemField().run_validation(
        {
            "column_id": "annotator",
            "property_id": "custom_attribute:annotator",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "x",
            },
        }
    )


@on_every_list
@pytest.mark.parametrize("value", BAD_PARTS)
def test_a_bad_part_of_a_score_is_refused(surface, value):
    with pytest.raises(h.UnsupportedFilterShapeError):
        LISTS[surface](_leaf("label", "score", "equals", value))


@pytest.mark.parametrize("value", BAD_PARTS)
def test_a_bad_part_of_a_score_is_a_bad_request(value):
    # The serializer turns a ValueError, and nothing else, into an answer.
    with pytest.raises(ValueError):
        parse_score_filter_value(value)
    with pytest.raises(ValidationError):
        FilterItemField().run_validation(_leaf("label", "score", "equals", value))


@pytest.mark.parametrize("op", [["equals"], {"equals": 1}, None, 7])
def test_an_operator_that_is_no_text_is_refused(op):
    for kind in ("text", "number", "thumbs", "categorical", "score"):
        with pytest.raises(h.UnsupportedFilterShapeError):
            h._score_value_sql(h._Bound(), kind, op, "a")
    with pytest.raises(h.UnsupportedFilterShapeError):
        h._score_parts_sql(h._Bound(), op, {"source_type": "trace"})


@on_every_surface
@pytest.mark.parametrize(
    ("op", "value"),
    [("equals", ""), ("not_equals", ""), ("in", [""]), ("not_in", ["", "a"])],
)
def test_a_blank_is_a_value_of_a_text_equality(surface, op, value):
    for item in (
        _leaf("label", "score", "equals", _answer("text", op, value)),
        _leaf("label", "text", op, value),
    ):
        statement = SURFACES[surface](item)
        assert "" in statement.params.values()
        assert "0 = 1" not in statement.sql
    assert traces_h._score_value_sql("text", op, value, traces_h._Bind({}))


# -- P2.4: large numbers ----------------------------------------------------------------


def _filled(sql: str, params: dict[str, Any]) -> str:
    """The SQL with each value in the place of its name."""
    return re.sub(r"\{(\w+):([^}]+)\}", lambda m: f"<{params[m[1]]!r}:{m[2]}>", sql)


@pytest.mark.parametrize(
    ("op", "value"),
    [
        ("greater_than", 1e30),
        ("greater_than_or_equal", 2**63),
        ("equals", 2**63 - 1),  # 2**63 as a float
        ("less_than", -(2**63)),
        ("less_than_or_equal", -1e300),
        ("between", [1e30, 1e32]),
        ("between", [-1e30, 5]),
        ("between", [5, 1e30]),
        ("in", [4, 1e30]),
        # Small ones stay one parameter.
        ("greater_than", 4),
        ("between", [1, 5]),
        ("in", [4, 5]),
    ],
)
def test_numbers_are_written_as_the_trace_list_writes_them(op, value):
    bound, params = h._Bound(), {}
    ours = h._number_match(bound, "answer", op, value)
    theirs = traces_h._compare("answer", op, value, "number", traces_h._Bind(params))
    if op == "between":
        theirs = theirs.removeprefix("(").removesuffix(")")
    assert _filled(ours, bound.params) == _filled(theirs, params)
    large = any(abs(float(one)) >= 2**63 for one in (value if isinstance(value, list) else [value]))
    assert (" * " in ours) is large
    assert all(
        abs(one) < 2**63
        for given in bound.params.values()
        for one in (given if isinstance(given, list) else [given])
    )


# -- on a real server -------------------------------------------------------------------

# label -> (what the score names and holds, the projects that count it)
SCORES: dict[str, tuple[dict[str, Any], set[str]]] = {
    "stamped trace": ({"trace_id": TRACE, "tracer_project_id": HOME}, {HOME}),
    "stamped span": ({"observation_span_id": SPAN, "tracer_project_id": HOME}, {HOME}),
    "stamped session": ({"trace_session_id": SESSION, "tracer_project_id": HOME}, {HOME}),
    "stamped sibling": ({"trace_id": TRACE, "tracer_project_id": SIBLING}, {SIBLING}),
    "stamped foreign": (
        {"trace_session_id": SESSION, "tracer_project_id": FOREIGN, "organization_id": OTHER_ORG},
        {FOREIGN},
    ),
    # Several projects hold the id, and nothing says whose the score is.
    "unstamped trace": ({"trace_id": TRACE}, set()),
    "unstamped span": ({"observation_span_id": SPAN}, set()),
    "unstamped session": ({"trace_session_id": SESSION}, set()),
    "blank stamp": ({"trace_id": TRACE, "tracer_project_id": ""}, set()),
    "no organization": ({"trace_id": TRACE, "organization_id": None}, set()),
    # One project holds the id. These pages are not told which projects the
    # organization has, so they cannot know that, and leave the score out.
    "unstamped single trace": ({"trace_id": SINGLE_TRACE}, set()),
    "unstamped single span": ({"observation_span_id": SINGLE_SPAN}, set()),
    "unstamped single session": ({"trace_session_id": SINGLE}, set()),
    "deleted stamped": (
        {"trace_id": TRACE, "tracer_project_id": HOME, "deleted": True},
        set(),
    ),
    "deleted unstamped": ({"trace_id": TRACE, "deleted": True}, set()),
}
WORDS, HUGE, MERGED = _uid("words"), _uid("huge"), _uid("merged")


def _score(**fields: Any) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "deleted": False,
        "_peerdb_version": 1,
        "organization_id": ORG,
        "source_type": "trace",
        "score_source": "human",
        "annotator_id": ANN,
        "value": '{"rating": 4}',
        "created_at": T0.isoformat(),
        **fields,
    }


@pytest.fixture(scope="module")
def service():
    if not BINARY:
        pytest.skip("TRAJECTDB_BINARY not set")
    with trajectdb("s2-session-score") as client:
        held = [(project, TRACE, SPAN, SESSION) for project in ORG_OF]
        held.append((HOME, SINGLE_TRACE, SINGLE_SPAN, SINGLE))
        client.insert_rows(
            "spans",
            [
                span_row(
                    {
                        "project_id": project,
                        "org_id": ORG_OF[project],
                        "trace_id": trace,
                        "id": span_id,
                        "name": span_id,
                        "observation_type": "chain",
                        "start_time": T0,
                        "end_time": T0 + timedelta(milliseconds=50),
                        "latency_ms": 50,
                        "status": "OK",
                        "created_at": T0,
                        "updated_at": T0,
                        "trace_session_id": session,
                        "end_user_id": USER_OF[project],
                    },
                    ingested_at_ns=epoch_ns(T0 + DAY),
                )
                for project, trace, span_id, session in held
            ],
        )
        client.insert_rows(
            "curated_end_users",
            [
                end_user_row(
                    CuratedEndUser(project, USER_OF[project], org, "Ann", "email", "h"),
                    version_ns=5,
                    first_seen=T0 - DAY,
                )
                for project, org in ORG_OF.items()
            ],
        )
        client.insert_rows(
            "trace_session_id_remap",
            [{"old_id": SINGLE, "new_id": SINGLE_NEW, "project_id": HOME, "version": 1}],
        )
        home = {"tracer_project_id": HOME}
        client.insert_rows(
            "pg_model_hub_score",
            [
                *(_score(label_id=_uid(name), **fields) for name, (fields, _) in SCORES.items()),
                _score(label_id=MERGED, trace_session_id=SINGLE_NEW, **home),
                _score(label_id=WORDS, trace_id=TRACE, value='{"text": "Hello"}', **home),
                _score(label_id=HUGE, trace_id=TRACE, value='{"rating": 1e31}', **home),
            ],
        )
        yield TrajectDbQueryService(client)


def _found(service, item: dict, project: str = HOME, **more: Any) -> tuple[list, int, list]:
    """``(session ids, sessions of the chart, user ids)``."""
    page = _sessions(item, [project], **more)
    rows = h.read_rows(service, page.page())
    series = h.read_rows(service, page.series("session_count", "hour"))
    users = h.read_rows(service, _users(item, [project], **more).page(limit=50))
    return (
        sorted(row["session_id"] for row in rows),
        sum(row["traffic"] for row in series),
        [row["end_user_id"] for row in users],
    )


def _listed(project: str, *session_ids: str) -> tuple[list, int, list]:
    users = [USER_OF[project]] if session_ids else []
    return sorted(session_ids), len(session_ids), users


@pytest.mark.parametrize("name", SCORES)
def test_a_score_counts_in_the_project_it_names_only(service, name):
    _, owners = SCORES[name]
    label = _uid(name)
    for project in ORG_OF:
        expected = _listed(project, SESSION) if project in owners else _listed(project)
        for item in (
            _leaf(label, "number", "is_not_null"),
            _leaf(label, "number", "equals", 4),
            _leaf(label, "number", "not_equals", 5),
            _leaf(label, "score", "equals", _answer("number", "equals", 4)),
            _leaf(label, "score", "equals", _answer("number", "not_equals", 5)),
            _leaf(label, "score", "equals", {"annotator_id": ANN}),
        ):
            assert _found(service, item, project) == expected, (project, item)
    # A page over every project: each user is of one project, and the page is of
    # one organization.
    everywhere = _users(_leaf(label, "number", "is_not_null"), list(ORG_OF))
    rows = h.read_rows(service, everywhere.page(limit=50))
    assert {row["end_user_id"] for row in rows} == {
        USER_OF[one] for one in owners if ORG_OF[one] == ORG
    }


def test_a_score_of_a_merged_session_is_found(service):
    item = _leaf(MERGED, "number", "equals", 4)
    assert _found(service, item) == _listed(HOME, SINGLE)
    assert _found(service, item, SIBLING) == _listed(SIBLING)


@pytest.mark.parametrize(
    ("part", "matches"),
    [
        ({"scored_to": "9999-12-31T23:59:59+00:00"}, True),
        ({"scored_from": "0001-01-01T00:00:00+00:00"}, True),
        ({"scored_from": "9999-12-31T23:59:59+00:00"}, False),
    ],
)
def test_a_far_time_is_still_a_bound(service, part, matches):
    expected = _listed(HOME, SESSION) if matches else _listed(HOME)
    assert _found(service, _leaf(WORDS, "score", "equals", part)) == expected


def test_an_unstamped_score_leaves_its_owner_unannotated(service):
    flag = {
        "column_id": "has_annotation",
        "filter_config": {
            "filter_type": "boolean",
            "filter_op": "equals",
            "filter_value": False,
        },
    }
    label = _uid("unstamped trace")
    for project in (SIBLING, FOREIGN):
        whole = _listed(project, SESSION)
        assert _found(service, flag, project, annotation_labels=[label]) == whole
        assert _found(service, _leaf(label, "number", "is_null"), project) == whole


@pytest.mark.parametrize(
    ("op", "value", "matches"),
    [
        ("equals", "hello", True),
        ("equals", "", False),
        ("in", ["", "hello"], True),
        ("not_equals", "", True),
        ("not_in", [""], True),
        ("not_in", ["", "hello"], False),
        ("not_contains", "ell", False),
        ("not_contains", "%", True),
    ],
)
def test_text_answers(service, op, value, matches):
    expected = _listed(HOME, SESSION) if matches else _listed(HOME)
    for item in (
        _leaf(WORDS, "score", "equals", _answer("text", op, value)),
        _leaf(WORDS, "text", op, value),
    ):
        assert _found(service, item) == expected


@pytest.mark.parametrize(
    ("op", "value", "matches"),
    [
        ("greater_than", 1e30, True),
        ("greater_than", 2**63, True),
        ("greater_than", 1e32, False),
        ("less_than", 1e30, False),
        ("equals", 1e31, True),
        ("not_equals", 1e31, False),
        ("between", [1e30, 1e32], True),
        ("between", [0, 1e30], False),
        ("not_between", [1e30, 1e32], False),
        ("between", [-1e300, 1e300], True),
    ],
)
def test_large_numbers(service, op, value, matches):
    expected = _listed(HOME, SESSION) if matches else _listed(HOME)
    for item in (
        _leaf(HUGE, "score", "equals", _answer("number", op, value)),
        _leaf(HUGE, "number", op, value),
    ):
        assert _found(service, item) == expected


# -- picked attribute values of several types -------------------------------------------

# One user and one session hold each of these.
PICKED = {
    "text": "7",
    "number": 7,
    "padded": "007",
    "no": False,
    "word": "alpha",
    "blank": "",
    "none": None,
}


def _picked(
    op: str,
    *values: Any,
    kind: str = "text",
    types: list[str | None] | None = None,
    column: str = "mixed",
) -> dict[str, Any]:
    names = {str: "string", int: "number", bool: "boolean"}
    return {
        "column_id": column,
        "property_id": f"custom_attribute:{column}",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": kind,
            "filter_op": op,
            "filter_value": list(values),
            "attribute_value_types": types or [names[type(value)] for value in values],
        },
    }


@on_every_surface
def test_a_picked_word_is_read_without_its_stored_type(surface):
    # No number reads like it, and the type test leaves the fast path.
    assert "toTypeName" not in SURFACES[surface](_picked("in", "alpha", "omega")).sql
    for item in (_picked("in", "7"), _picked("in", 7), _picked("not_in", "alpha")):
        assert "toTypeName(held)" in SURFACES[surface](item).sql


def test_a_picked_value_of_an_unknown_type_is_refused():
    item = _picked("in", "7")
    item["filter_config"]["attribute_value_types"] = ["colour"]
    with pytest.raises(h.UnsupportedFilterShapeError):
        _users(item).page(limit=50)


@pytest.fixture(scope="module")
def picked_service():
    if not BINARY:
        pytest.skip("TRAJECTDB_BINARY not set")
    with trajectdb("s2-picked-values") as client:
        client.insert_rows(
            "spans",
            [
                span_row(
                    {
                        "project_id": HOME,
                        "org_id": ORG,
                        "trace_id": _uid(f"picked-trace-{name}"),
                        "id": f"picked-{name}",
                        "name": name,
                        "observation_type": "chain",
                        "start_time": T0,
                        "end_time": T0 + timedelta(milliseconds=50),
                        "latency_ms": 50,
                        "status": "OK",
                        "created_at": T0,
                        "updated_at": T0,
                        "trace_session_id": _uid(f"picked-session-{name}"),
                        "end_user_id": _uid(f"picked-user-{name}"),
                        "span_attributes": (
                            {}
                            if value is None
                            else {"mixed": value, "raw_log.sample": value}
                        ),
                    },
                    ingested_at_ns=epoch_ns(T0 + DAY),
                )
                for name, value in PICKED.items()
            ],
        )
        client.insert_rows(
            "curated_end_users",
            [
                end_user_row(
                    CuratedEndUser(HOME, _uid(f"picked-user-{name}"), ORG, name, "email", "h"),
                    version_ns=5,
                    first_seen=T0 - DAY,
                )
                for name in PICKED
            ],
        )
        yield TrajectDbQueryService(client)


@pytest.mark.parametrize("column", ["mixed", "raw_log.sample"])
@pytest.mark.parametrize(
    ("op", "values", "holders"),
    [
        ("in", ["7"], {"text"}),
        ("in", [7], {"number"}),
        ("in", ["7", 7], {"text", "number"}),
        ("in", ["007"], {"padded"}),
        ("in", [False], {"no"}),
        ("in", ["false"], set()),
        ("in", ["ALPHA"], {"word"}),
        # A value of a type that was not picked is no value, as in the trace list.
        ("not_in", ["7"], {"padded", "word", "blank"}),
        ("not_in", ["alpha"], {"text", "padded", "blank"}),
        ("not_in", [7], set()),
        ("not_in", [8], {"number"}),
        ("not_in", ["7", 7], {"padded", "word", "blank"}),
        # An empty text is a value, and it is not the same as none.
        ("in", [""], {"blank"}),
        ("in", ["", 7], {"blank", "number"}),
        ("not_in", [""], {"text", "padded", "word"}),
        ("not_in", ["", 7], {"text", "padded", "word"}),
    ],
)
def test_a_picked_value_matches_its_own_type_only(picked_service, column, op, values, holders):
    _assert_held_by(picked_service, _picked(op, *values, column=column), holders)


@pytest.mark.parametrize("column", ["mixed", "raw_log.sample"])
@pytest.mark.parametrize(
    ("op", "values", "kind", "types", "holders"),
    [
        ("in", ["alpha"], "text", [None], {"word"}),
        ("in", ["7"], "text", [None], {"text"}),
        ("in", [""], "text", [None], {"blank"}),
        ("not_in", ["alpha"], "text", [None], {"text", "padded", "blank"}),
        ("not_in", [""], "text", [None], {"text", "padded", "word"}),
        ("in", [7], "number", [None], {"number"}),
        ("not_in", [8], "number", [None], {"number"}),
        ("in", ["", 7], "text", [None, "number"], {"blank", "number"}),
        ("not_in", ["", 7], "text", [None, "number"], {"text", "padded", "word"}),
    ],
)
def test_a_value_without_a_type_has_the_type_of_the_filter(
    picked_service, column, op, values, kind, types, holders
):
    _assert_held_by(
        picked_service, _picked(op, *values, kind=kind, types=types, column=column), holders
    )


@pytest.mark.parametrize(
    ("op", "holders"),
    [
        ("is_null", {"none"}),
        ("is_not_null", {"text", "number", "padded", "no", "word", "blank"}),
    ],
)
def test_overflow_presence_treats_blank_as_present_and_missing_as_null(
    picked_service, op, holders
):
    item = {
        "column_id": "raw_log.sample",
        "property_id": "custom_attribute:raw_log.sample",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": op,
            "filter_value": None,
        },
    }
    _assert_held_by(picked_service, item, holders)


def test_single_pass_negated_annotations_on_user_page():
    if not BINARY:
        pytest.skip("TRAJECTDB_BINARY not set")
    home, sibling = _uid("neg-home"), _uid("neg-sibling")
    org = _uid("neg-org")
    shared_trace = _uid("neg-shared-trace")
    label = _uid("neg-label")
    ann_a, ann_b = _uid("neg-ann-a"), _uid("neg-ann-b")
    u_home = _uid("neg-user-home")
    u_sib = _uid("neg-user-sib")
    u_merged_old, u_merged_new = _uid("neg-merged-old"), _uid("neg-merged-new")
    u_unowned = _uid("neg-user-unowned")
    with trajectdb("s2-neg-annot") as client:
        spans = [
            (home, shared_trace, "s-h", u_home),
            (sibling, shared_trace, "s-s", u_sib),
            (home, _uid("neg-t-old"), "s-o", u_merged_old),
            (home, _uid("neg-t-new"), "s-n", u_merged_new),
            (home, _uid("neg-t-u"), "s-u", u_unowned),
        ]
        client.insert_rows(
            "spans",
            [
                span_row(
                    {
                        "project_id": proj,
                        "org_id": org,
                        "trace_id": tid,
                        "id": sid,
                        "name": sid,
                        "observation_type": "chain",
                        "start_time": T0,
                        "end_time": T0 + timedelta(milliseconds=50),
                        "latency_ms": 50,
                        "status": "OK",
                        "created_at": T0,
                        "updated_at": T0,
                        "end_user_id": uid,
                    },
                    ingested_at_ns=epoch_ns(T0 + DAY),
                )
                for proj, tid, sid, uid in spans
            ],
        )
        client.insert_rows(
            "curated_end_users",
            [
                end_user_row(
                    CuratedEndUser(proj, uid, org, name, "email", "h"),
                    version_ns=5,
                    first_seen=T0 - DAY,
                )
                for proj, uid, name in (
                    (home, u_home, "home"),
                    (sibling, u_sib, "sib"),
                    (home, u_merged_old, "merged"),
                    (home, u_merged_new, "merged"),
                    (home, u_unowned, "unowned"),
                )
            ],
        )
        client.insert_rows(
            "end_user_id_remap",
            [
                {
                    "project_id": home,
                    "old_id": u_merged_old,
                    "new_id": u_merged_new,
                    "version": 1,
                }
            ],
        )
        client.insert_rows(
            "pg_model_hub_score",
            [
                # Same trace ID in home (5, ann_a) and sibling (3, ann_b).
                _score(label_id=label, trace_id=shared_trace, tracer_project_id=home, organization_id=org, value='{"rating": 5}', annotator_id=ann_a),
                _score(label_id=label, trace_id=shared_trace, tracer_project_id=sibling, organization_id=org, value='{"rating": 3}', annotator_id=ann_b),
                # Merged user: old trace has 5/ann_a, new trace has 3/ann_b -> excluded when excluding 5 or ann_a.
                _score(label_id=label, trace_id=_uid("neg-t-old"), tracer_project_id=home, organization_id=org, value='{"rating": 5}', annotator_id=ann_a),
                _score(label_id=label, trace_id=_uid("neg-t-new"), tracer_project_id=home, organization_id=org, value='{"rating": 3}', annotator_id=ann_b),
                # Unowned score (annotator_id None): counts for per-label annotator exclusion, not global annotator.
                _score(label_id=label, trace_id=_uid("neg-t-u"), tracer_project_id=home, organization_id=org, value='{"rating": 3}', annotator_id=None),
            ],
        )
        svc = TrajectDbQueryService(client)

        def owners(projects: list[str], item: dict[str, Any]) -> set[str]:
            page = h.UserPage(
                organization_id=org,
                project_ids=projects,
                filters=[WINDOW, item],
                window=h.RequestWindow.of([WINDOW]),
            )
            return {row["end_user_id"] for row in h.read_rows(svc, page.page(limit=50))}

        assert owners([home], _leaf(label, "number", "not_equals", 5)) == {u_unowned}
        assert owners([sibling], _leaf(label, "number", "not_equals", 5)) == {u_sib}
        assert owners([home, sibling], _leaf(label, "number", "not_equals", 5)) == {u_sib, u_unowned}
        assert owners([home], _leaf(label, "number", "not_in", [5])) == {u_unowned}
        # Padded uppercase UUID excludes ann_a properly under not_in.
        assert owners([home], _leaf(label, "annotator", "not_in", [f"  {ann_a.upper()}  "])) == {u_unowned}
        assert owners([home], _leaf("annotator", "annotator", "not_in", [f"  {ann_a.upper()}  "])) == set()


def _assert_held_by(picked_service, item: dict[str, Any], holders: set[str]) -> None:
    sessions = h.read_rows(picked_service, _sessions(item).page())
    assert {row["session_id"] for row in sessions} == {
        _uid(f"picked-session-{name}") for name in holders
    }
    page = _users(item)
    for statement in (
        page.page(limit=50),
        *(page.page(limit=50, activity_leaf=one) for one in page.activity_leaves()),
    ):
        rows = h.read_rows(picked_service, statement)
        assert {row["user_id"] for row in rows} == holders


def test_exact_microsecond_timestamps_avoid_intdiv_rounding():
    if not BINARY:
        pytest.skip("TRAJECTDB_BINARY not set")
    t_start = datetime(2026, 12, 31, 12, 0, 6, 0, tzinfo=UTC)
    t_end = datetime(2026, 12, 31, 12, 0, 6, 50_000, tzinfo=UTC)
    assert epoch_ns(t_end) == 1798718406050000000
    project = _uid("exact-us-project")
    org = _uid("exact-us-org")
    trace = _uid("exact-us-trace")
    session = _uid("exact-us-session")
    user = _uid("exact-us-user")
    window_filter = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [t_start - DAY, t_end + DAY],
        },
    }
    attr_leaf = {
        "column_id": "k",
        "property_id": "custom_attribute:k",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "v",
        },
    }
    window = h.RequestWindow.of([window_filter])
    with trajectdb("s2-exact-us") as client:
        client.insert_rows(
            "spans",
            [
                span_row(
                    {
                        "project_id": project,
                        "org_id": org,
                        "trace_id": trace,
                        "id": "exact-us-span",
                        "name": "exact-us-span",
                        "observation_type": "chain",
                        "start_time": t_start,
                        "end_time": t_end,
                        "latency_ms": 50,
                        "status": "OK",
                        "created_at": t_start,
                        "updated_at": t_end,
                        "trace_session_id": session,
                        "end_user_id": user,
                        "span_attributes": {"k": "v"},
                    },
                    ingested_at_ns=epoch_ns(t_end),
                )
            ],
        )
        client.insert_rows(
            "curated_end_users",
            [
                end_user_row(
                    CuratedEndUser(project, user, org, "exact-user", "email", "h"),
                    version_ns=5,
                    first_seen=t_start - DAY,
                )
            ],
        )
        svc = TrajectDbQueryService(client)
        users_page = h.UserPage(
            organization_id=org,
            project_ids=[project],
            filters=[window_filter, attr_leaf],
            window=window,
        )
        user_stmt = users_page.page(limit=10)
        assert "intDiv(" not in user_stmt.sql
        user_rows = h.read_rows(svc, user_stmt)
        assert len(user_rows) == 1
        assert user_rows[0]["last_active"] == t_end
        assert user_rows[0]["ordered_at"] == t_end

        leaves = users_page.activity_leaves()
        assert len(leaves) == 1
        leaf_stmt = users_page.page(limit=10, activity_leaf=leaves[0])
        assert "intDiv(" not in leaf_stmt.sql
        leaf_rows = h.read_rows(svc, leaf_stmt)
        assert len(leaf_rows) == 1
        assert leaf_rows[0]["ordered_at"] == t_start

        sessions_page = h.SessionPage(
            project_ids=[project],
            filters=[window_filter],
            window=window,
        )
        session_stmt = sessions_page.page(limit=10)
        assert "intDiv(" not in session_stmt.sql
        session_rows = h.read_rows(svc, session_stmt)
        assert len(session_rows) == 1
        assert session_rows[0]["session_start"] == t_start
        assert session_rows[0]["session_end"] == t_end

        totals_stmt = h.session_totals(project, [session])
        assert "intDiv(" not in totals_stmt.sql
        totals_rows = h.read_rows(svc, totals_stmt)
        assert len(totals_rows) == 1
        assert totals_rows[0]["session_start"] == t_start
        assert totals_rows[0]["session_end"] == t_end

        traces_stmt = h.session_traces(project, [session], limit=10, offset=0)
        assert "intDiv(" not in traces_stmt.sql
        trace_rows = h.read_rows(svc, traces_stmt)
        assert len(trace_rows) == 1
        assert trace_rows[0]["trace_min_start_time"] == t_start
