"""Imports can match traces to existing rows, copy into a new dataset and read a
knowledge base again, inside the caller's tenant only."""

import importlib.util
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError
from rest_framework.exceptions import ValidationError

from model_hub.models.ai_model import AIModel
from model_hub.models.choices import SourceChoices
from model_hub.models.dataset_imports import DatasetImportJob
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    Dataset,
    KnowledgeBaseFile,
    Row,
)
from model_hub.services import dataset_imports
from model_hub.tests import test_dataset_imports as base_tests
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = pytest.mark.django_db
URL = base_tests.URL
# The fixture that builds two tenants, each with a dataset and a text column.
actors = base_tests.actors


def project_of(actor):
    from tracer.models.project import Project

    clear_workspace_context()
    return Project.no_workspace_objects.create(
        name=f"Matching {uuid.uuid4()}",
        organization=actor["org"],
        workspace=actor["workspace"],
        model_type=AIModel.ModelTypes.GENERATIVE_LLM.value,
        trace_type="observe",
    )


def text_column(dataset, name):
    return Column.no_workspace_objects.create(
        dataset=dataset, name=name, data_type="text", source=SourceChoices.OTHERS.value
    )


def add_row(dataset, order, **values):
    columns = {c.name: c for c in Column.no_workspace_objects.filter(dataset=dataset)}
    row = Row.no_workspace_objects.create(dataset=dataset, order=order)
    for name, value in values.items():
        Cell.no_workspace_objects.create(
            dataset=dataset, row=row, column=columns[name], value=value
        )
    return row


def cell(row, column):
    found = Cell.no_workspace_objects.filter(row=row, column=column, deleted=False)
    return found.first().value if found.exists() else None


def item(trace, **extra):
    return {
        "trace_id": trace,
        "span_id": f"span-{trace}",
        "input": extra.pop("input", None),
        "output": extra.pop("output", None),
        "metadata": extra.pop("metadata", {}),
        "session_id": extra.pop("session_id", None),
        "start_time": extra.pop("start_time", "2026-11-19T10:00:00+00:00"),
    }


def match_body(actor, project, **extra):
    body = {
        "op": "preview",
        "source": {"kind": "traces", "project_id": str(project.id)},
        "shape": "match_rows",
        "target": {"dataset_id": str(actor["dataset"].id)},
        "match": {"by": "metadata", "key": "row_id"},
        "max_trials": 1,
    }
    body.update(extra)
    return body


def commit_of(body, result):
    return {
        **body,
        "op": "commit",
        "preview_id": result["preview_id"],
        "idempotency_key": str(uuid.uuid4()),
    }


@pytest.fixture
def trace_items(monkeypatch):
    reader = Mock(return_value=[])
    monkeypatch.setattr(dataset_imports, "trace_match_items", reader)
    return reader


def test_a_metadata_match_attaches_each_trace_to_its_row(actors, trace_items):
    a, _, client, _, _ = actors
    project = project_of(a)
    first = add_row(a["dataset"], 0, question="one")
    second = add_row(a["dataset"], 1, question="two")
    add_row(a["dataset"], 2, question="three")
    trace_items.return_value = [
        item("t1", metadata={"row_id": str(first.id)}),
        item("t2", metadata={"row_id": str(second.id)}),
        item("t9", metadata={"row_id": str(uuid.uuid4())}),
        item("t8"),
    ]
    response = client.post(URL, match_body(a, project), format="json")
    assert response.status_code == 200, response.content
    summary = response.json()["result"]["summary"]
    assert summary["matched"] == 2
    assert summary["unmatched_items"] == {"count": 2, "listed": ["t8", "t9"]}
    third = Row.no_workspace_objects.get(dataset=a["dataset"], order=2)
    assert summary["unmatched_row_ids"] == [str(third.id)]
    assert summary["rows_with_more_than_trials"] == 0
    assert Cell.no_workspace_objects.filter(dataset=a["dataset"]).count() == 3


def test_a_row_matched_twice_keeps_the_last_trace_and_says_so(actors, trace_items):
    a, _, client, _, _ = actors
    project = project_of(a)
    row = add_row(a["dataset"], 0, question="one")
    trace_items.return_value = [
        item(
            "early",
            metadata={"row_id": str(row.id)},
            start_time="2026-11-19T09:00:00+00:00",
        ),
        item(
            "late",
            metadata={"row_id": str(row.id)},
            start_time="2026-11-19T11:00:00+00:00",
        ),
    ]
    result = client.post(URL, match_body(a, project), format="json").json()["result"]
    assert result["summary"]["matched"] == 1
    assert result["summary"]["rows_with_more_than_trials"] == 1
    assert [t["trace_id"] for t in result["items"][0]["traces"]] == ["late"]


def test_max_trials_keeps_that_many_traces_per_row(actors, trace_items):
    a, _, client, _, _ = actors
    project = project_of(a)
    row = add_row(a["dataset"], 0, question="one")
    trace_items.return_value = [
        item(
            f"t{i}",
            metadata={"row_id": str(row.id)},
            start_time=f"2026-11-19T0{i}:00:00+00:00",
        )
        for i in range(1, 5)
    ]
    result = client.post(
        URL, match_body(a, project, max_trials=3), format="json"
    ).json()["result"]
    assert [t["trace_id"] for t in result["items"][0]["traces"]] == ["t2", "t3", "t4"]
    assert result["summary"]["rows_with_more_than_trials"] == 1


def test_a_column_match_compares_the_trace_input_with_a_column(actors, trace_items):
    a, _, client, _, _ = actors
    project = project_of(a)
    row = add_row(a["dataset"], 0, question="Where is my order?")
    add_row(a["dataset"], 1, question="Cancel my plan")
    trace_items.return_value = [item("t1", input="Where is my order?")]
    body = match_body(a, project, match={"by": "input", "column": "question"})
    result = client.post(URL, body, format="json").json()["result"]
    assert result["summary"]["matched"] == 1
    assert result["items"][0]["row_id"] == str(row.id)


def test_a_session_match_compares_the_session_id_with_a_column(actors, trace_items):
    a, _, client, _, _ = actors
    project = project_of(a)
    text_column(a["dataset"], "session")
    row = add_row(a["dataset"], 0, question="q", session="chat-7")
    trace_items.return_value = [item("t1", session_id="chat-7")]
    body = match_body(a, project, match={"by": "session", "column": "session"})
    result = client.post(URL, body, format="json").json()["result"]
    assert result["items"][0]["row_id"] == str(row.id)


def test_a_column_match_needs_a_column_of_the_target(actors, trace_items):
    a, _, client, _, _ = actors
    project = project_of(a)
    body = match_body(a, project, match={"by": "input", "column": "missing"})
    assert client.post(URL, body, format="json").status_code == 400
    trace_items.assert_not_called()


def test_matching_checks_both_tenants_before_reading_traces(actors, trace_items):
    a, b, client, _, _ = actors
    foreign_project = project_of(b)
    assert (
        client.post(URL, match_body(a, foreign_project), format="json").status_code
        == 404
    )
    own_project = project_of(a)
    body = match_body(a, own_project, target={"dataset_id": str(b["dataset"].id)})
    assert client.post(URL, body, format="json").status_code == 404
    trace_items.assert_not_called()


def test_committing_a_match_writes_the_link_and_mapped_columns(actors, trace_items):
    a, _, client, _, _ = actors
    project = project_of(a)
    text_column(a["dataset"], "answer")
    row = add_row(a["dataset"], 0, question="one", answer="old")
    untouched = add_row(a["dataset"], 1, question="two", answer="keep")
    trace_items.return_value = [
        item("t1", output="from the trace", metadata={"row_id": str(row.id)})
    ]
    body = match_body(
        a, project, mapping=[{"target": "answer", "from": {"field": "output"}}]
    )
    result = client.post(URL, body, format="json").json()["result"]
    response = client.post(URL, commit_of(body, result), format="json")
    assert response.status_code == 202, response.content
    stored = Dataset.no_workspace_objects.filter(pk=a["dataset"].pk)
    long_ago = datetime(2026, 1, 1, tzinfo=UTC)
    stored.update(updated_at=long_ago)
    done = dataset_imports.execute_import_job(response.json()["result"]["job_id"])
    assert done["rows_updated"] == 1
    # The dataset list shows when the rows were changed.
    assert stored.get().updated_at > long_ago
    answer = Column.no_workspace_objects.get(dataset=a["dataset"], name="answer")
    assert cell(row, answer) == "from the trace"
    assert cell(untouched, answer) == "keep"
    row.refresh_from_db()
    links = row.metadata["metadata"]["traces"]
    assert [link["trace_id"] for link in links] == ["t1"]
    assert (
        Row.no_workspace_objects.filter(dataset=a["dataset"], deleted=False).count()
        == 2
    )


def test_a_match_without_a_mapping_leaves_every_cell_alone(actors, trace_items):
    a, _, client, _, _ = actors
    project = project_of(a)
    row = add_row(a["dataset"], 0, question="one")
    trace_items.return_value = [
        item("t1", input="replaced?", metadata={"row_id": str(row.id)})
    ]
    body = match_body(a, project)
    result = client.post(URL, body, format="json").json()["result"]
    response = client.post(URL, commit_of(body, result), format="json")
    dataset_imports.execute_import_job(response.json()["result"]["job_id"])
    question = Column.no_workspace_objects.get(dataset=a["dataset"], name="question")
    assert cell(row, question) == "one"


@pytest.mark.parametrize(
    ("extra", "sides"),
    [
        ({}, ()),
        ({"match": {"by": "input", "column": "question"}}, ("input",)),
        (
            {"mapping": [{"target": "question", "from": {"field": "output"}}]},
            ("output",),
        ),
    ],
    ids=["metadata", "input-match", "output-mapping"],
)
def test_a_match_reads_only_the_content_it_uses(actors, trace_items, extra, sides):
    a, _, client, _, _ = actors
    body = match_body(a, project_of(a), **extra)
    assert client.post(URL, body, format="json").status_code == 200
    assert trace_items.call_args.kwargs == {"sides": sides}


# ---- which traces a match reads ---------------------------------------------


@pytest.fixture
def ch_spans():
    """Seeds the ClickHouse spans table, and removes those projects' rows after."""
    from tracer.tests._ch_seed import delete_ch_spans_for_project, seed_ch_spans

    seeded = set()

    def seed(*spans):
        seeded.update(span["project_id"] for span in spans)
        seed_ch_spans(spans, version_from_created_at=True)

    yield seed
    for project_id in seeded:
        delete_ch_spans_for_project(project_id)


def root_span(project, name, *, age=timedelta(hours=1), **extra):
    start = datetime.now(UTC) - age
    return {
        "id": f"{name}-{uuid.uuid4().hex[:12]}",
        "trace_id": str(uuid.uuid4()),
        "project_id": str(project.id),
        "org_id": str(project.organization_id),
        "parent_span_id": "",
        "name": name,
        "observation_type": "chain",
        "start_time": start,
        "end_time": start + timedelta(seconds=1),
        "created_at": start,
        "updated_at": start,
        "input": f"{name} input",
        "output": f"{name} output",
        "metadata": {"row_id": name},
        **extra,
    }


def later(span, **changes):
    """A newer version of ``span``."""
    return {**span, "created_at": span["created_at"] + timedelta(minutes=5), **changes}


def test_matching_reads_the_newest_live_roots_of_the_window(actors, ch_spans):
    a = actors[0]
    project, other_project = project_of(a), project_of(a)
    kept = root_span(project, "kept")
    edited = root_span(project, "edited", age=timedelta(hours=2))
    deleted = root_span(project, "deleted")
    # A root whose own parent arrived later is a child from then on.
    adopted = root_span(project, "adopted", trace_id=kept["trace_id"])
    child = {**kept, "id": f"child-{uuid.uuid4().hex}", "parent_span_id": kept["id"]}
    ch_spans(
        kept,
        child,
        edited,
        deleted,
        adopted,
        root_span(project, "old", age=timedelta(days=8)),
        root_span(other_project, "elsewhere"),
    )
    ch_spans(
        later(edited, output="new output", metadata={"row_id": "new"}),
        later(deleted, deleted=True),
        later(adopted, parent_span_id=kept["id"]),
    )

    items = dataset_imports.trace_match_items(None, project, {"kind": "traces"})

    assert [
        (i["trace_id"], i["span_id"], i["input"], i["output"], i["metadata"])
        for i in items
    ] == [
        (
            edited["trace_id"],
            edited["id"],
            "edited input",
            "new output",
            {"row_id": "new"},
        ),
        (
            kept["trace_id"],
            kept["id"],
            "kept input",
            "kept output",
            {"row_id": "kept"},
        ),
    ]


def test_matching_named_traces_reads_them_at_any_age(actors, ch_spans):
    project = project_of(actors[0])
    version = str(uuid.uuid4())
    old = root_span(project, "old", age=timedelta(days=40), project_version_id=version)
    recent = root_span(project, "recent")
    ch_spans(old, recent, root_span(project, "unnamed"))
    source = {"kind": "traces", "trace_ids": [recent["trace_id"], old["trace_id"]]}

    items = dataset_imports.trace_match_items(None, project, source, sides=())
    of_version = dataset_imports.trace_match_items(
        None, project, {**source, "project_version": version}, sides=()
    )

    assert [i["span_id"] for i in items] == [old["id"], recent["id"]]
    assert [i["metadata"] for i in items] == [{"row_id": "old"}, {"row_id": "recent"}]
    assert {(i["input"], i["output"]) for i in items} == {(None, None)}
    assert [i["span_id"] for i in of_version] == [old["id"]]


class _MatchReader:
    """Stands in for the span reader: lists ``roots``, then serves their content.

    ``caps`` holds the server time limit in force each time it is opened."""

    def __init__(self, roots=(), error=None):
        self._client = self
        self.roots = list(roots)
        self.error = error
        self.content_reads: list[tuple[list[str], dict]] = []
        self.caps: list[int | None] = []

    def __enter__(self):
        from tracer.services.clickhouse.application_read_policy import (
            _application_read_execution_cap_ms,
        )

        self.caps.append(_application_read_execution_cap_ms.get())
        return self

    def __exit__(self, *exc):
        return False

    def query(self, sql, parameters=None, settings=None):
        if self.error is not None:
            raise self.error
        return SimpleNamespace(result_rows=self.roots[: parameters["limit"]])

    def list_by_ids(self, span_ids, **kwargs):
        self.content_reads.append((span_ids, kwargs))
        content = {"parent_span_id": "", "metadata": "{}"}
        return [
            {"id": span_id, "trace_id": trace_id, **content}
            for span_id, trace_id in zip(span_ids, kwargs["trace_ids"], strict=True)
        ]


@pytest.fixture
def match_reader(monkeypatch):
    def install(**kwargs):
        reader = _MatchReader(**kwargs)
        monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", lambda: reader)
        return reader

    return install


def listed_roots(count):
    # ClickHouse hands back UTC datetimes without a timezone.
    start = datetime(2026, 11, 19, 10)
    return [
        (f"span-{i}", f"trace-{i}", None, start + timedelta(minutes=i))
        for i in range(count)
    ]


MATCH_PROJECT = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4())


def test_matching_reads_content_in_bounded_batches(match_reader, monkeypatch):
    monkeypatch.setattr(dataset_imports, "MATCH_READ_BATCH", 2)
    reader = match_reader(roots=listed_roots(3))

    items = dataset_imports.trace_match_items(
        None, MATCH_PROJECT, {"kind": "traces"}, sides=("input",)
    )

    assert [i["span_id"] for i in items] == ["span-0", "span-1", "span-2"]
    assert [ids for ids, _ in reader.content_reads] == [
        ["span-0", "span-1"],
        ["span-2"],
    ]
    first = reader.content_reads[0][1]
    assert first["project_id"] == str(MATCH_PROJECT.id)
    assert first["org_id"] == str(MATCH_PROJECT.organization_id)
    assert first["columns"] == [
        "id",
        "trace_id",
        "parent_span_id",
        "metadata",
        "input",
    ]
    assert first["start_window"] == (
        datetime(2026, 11, 19, 10, tzinfo=UTC),
        datetime(2026, 11, 19, 10, 1, tzinfo=UTC),
    )
    # The listing and each batch run under what is left of one wall.
    assert len(reader.caps) == 3
    assert all(0 < cap <= 60_000 for cap in reader.caps)
    assert reader.caps == sorted(reader.caps, reverse=True)


def test_too_many_matching_traces_are_refused_before_their_content_is_read(
    match_reader, monkeypatch
):
    monkeypatch.setattr(dataset_imports, "MATCH_MAX_ITEMS", 2)
    reader = match_reader(roots=listed_roots(5))

    with pytest.raises(ValidationError, match="More than 2 traces match"):
        dataset_imports.trace_match_items(None, MATCH_PROJECT, {"kind": "traces"})

    assert reader.content_reads == []


def test_a_match_read_past_its_time_limit_asks_for_a_narrower_window(match_reader):
    match_reader(
        error=DatabaseError(
            "Received ClickHouse exception, code: 159, server response: private"
        )
    )

    with pytest.raises(ValidationError, match="Narrow the window") as refused:
        dataset_imports.trace_match_items(None, MATCH_PROJECT, {"kind": "traces"})

    assert "private" not in str(refused.value)


def versioned(actor):
    from model_hub.services.dataset_version_save import save_version

    request = SimpleNamespace(
        user=actor["user"], organization=actor["org"], workspace=actor["workspace"]
    )
    version, _ = save_version(
        request,
        actor["dataset"].id,
        {
            "base_version_id": None,
            "description": "first",
            "operations": [
                {
                    "op": "update_cell",
                    "row_id": str(
                        next(
                            iter(
                                Row.no_workspace_objects.filter(
                                    dataset=actor["dataset"]
                                )
                            )
                        ).id
                    ),
                    "column_id": str(actor["column"].id),
                    "value": "seeded",
                }
            ],
        },
    )
    return version


# Only a dataset with a saved version takes this path, and versions are saved
# by the dataset versions service, which lands in its own change. The skip is
# declared at collection so the test runs as soon as that module is present.
@pytest.mark.skipif(
    importlib.util.find_spec("model_hub.services.dataset_version_save") is None,
    reason="model_hub.services.dataset_version_save is not on this branch yet",
)
def test_a_versioned_grid_records_the_match_as_a_saved_version(actors, trace_items):
    a, _, client, _, _ = actors
    project = project_of(a)
    answer = text_column(a["dataset"], "answer")
    row = add_row(a["dataset"], 0, question="one", answer="old")
    first = versioned(a)
    trace_items.return_value = [
        item("t1", output="from the trace", metadata={"row_id": str(row.id)})
    ]
    body = match_body(
        a, project, mapping=[{"target": "answer", "from": {"field": "output"}}]
    )
    result = client.post(URL, body, format="json").json()["result"]
    response = client.post(URL, commit_of(body, result), format="json")
    done = dataset_imports.execute_import_job(response.json()["result"]["job_id"])
    assert done["rows_updated"] == 1
    assert cell(row, answer) == "from the trace"
    versions = DatasetVersion.objects.filter(dataset=a["dataset"]).order_by(
        "created_at"
    )
    assert versions.count() == 2
    assert versions.first().id == first.id
    assert "match" in versions.last().description.lower()


def test_a_match_into_a_versioned_grid_is_refused_while_versions_cannot_be_saved(
    actors, trace_items, monkeypatch
):
    a, _, client, _, _ = actors
    monkeypatch.setattr(dataset_imports, "version_save_available", lambda: False)
    project = project_of(a)
    row = add_row(a["dataset"], 0, question="one")
    DatasetVersion.no_workspace_objects.create(
        dataset=a["dataset"], organization=a["org"], workspace=a["workspace"]
    )
    trace_items.return_value = [item("t1", metadata={"row_id": str(row.id)})]
    body = match_body(a, project)
    result = client.post(URL, body, format="json").json()["result"]
    response = client.post(URL, commit_of(body, result), format="json")
    assert response.status_code == 409, response.content
    job = DatasetImportJob.objects.get(pk=result["preview_id"])
    assert job.state == "preview"
    # The worker refuses the same way, so a match queued earlier fails with a
    # clear message and writes nothing.
    request = SimpleNamespace(
        user=a["user"], organization=a["org"], workspace=a["workspace"]
    )
    set_workspace_context(
        workspace=a["workspace"], organization=a["org"], user=a["user"]
    )
    try:
        with pytest.raises(dataset_imports.VersionedMatchUnavailable):
            dataset_imports.write_matches(request, a["dataset"], [], [])
    finally:
        clear_workspace_context()


def test_a_match_whose_rows_changed_after_the_preview_is_refused(actors, trace_items):
    a, _, client, _, _ = actors
    project = project_of(a)
    row = add_row(a["dataset"], 0, question="one")
    trace_items.return_value = [item("t1", metadata={"row_id": str(row.id)})]
    body = match_body(a, project)
    result = client.post(URL, body, format="json").json()["result"]
    response = client.post(URL, commit_of(body, result), format="json")
    row.deleted = True
    row.save()
    with pytest.raises(dataset_imports.ImportConflict):
        dataset_imports.execute_import_job(response.json()["result"]["job_id"])
    assert (
        DatasetImportJob.objects.get(pk=response.json()["result"]["job_id"]).state
        == "failed"
    )


def copy_body(actor, source_dataset, **extra):
    body = {
        "op": "preview",
        "source": {"kind": "dataset", "dataset_id": str(source_dataset.id)},
        "target": {"new": {"name": f"Copy {uuid.uuid4()}"}},
    }
    body.update(extra)
    return body


def seeded_source(actor):
    add_row(actor["dataset"], 0, question="alpha")
    add_row(actor["dataset"], 1, question="beta")
    return actor["dataset"]


def test_a_new_target_previews_the_columns_and_rows_it_will_create(actors):
    a, _, client, _, _ = actors
    source = seeded_source(a)
    body = copy_body(a, source)
    response = client.post(URL, body, format="json")
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["total"] == 2
    assert [c["name"] for c in result["columns"]] == ["question"]
    v1 = result["v1"]
    assert (v1["name"], v1["rows"], v1["columns"]) == (
        body["target"]["new"]["name"],
        2,
        1,
    )
    assert isinstance(v1["note"], str) and v1["note"]
    assert not Dataset.no_workspace_objects.filter(
        name=body["target"]["new"]["name"]
    ).exists()


def test_copy_estimate_counts_visible_rows_without_staging_a_batch(actors):
    a, _, client, _, _ = actors
    source = a["dataset"]
    Row.no_workspace_objects.bulk_create(
        [Row(dataset=source, order=i) for i in range(101)]
    )
    Row.no_workspace_objects.create(dataset=source, order=101, deleted=True)
    Row.no_workspace_objects.create(
        dataset=source, order=102, metadata={"status": "archived"}
    )
    body = copy_body(a, source, estimate_only=True)
    body["source"].update(version="latest", column_map={"question": "prompt"})

    batch_error = b"Select at most 100 rows per import batch."
    response = client.post(URL, body, format="json")
    assert response.status_code == 200, response.content
    assert batch_error not in response.content
    result = response.json()["result"]
    assert result["v1"]["rows"] == 101
    assert result["columns"] == [{"name": "prompt", "data_type": "text"}]
    assert "preview_id" not in result and "items" not in result

    # A real batch for the same source must still be refused, never truncated.
    body["estimate_only"] = False
    response = client.post(URL, body, format="json")
    assert response.status_code == 400, response.content
    assert batch_error in response.content
    assert not DatasetImportJob.objects.filter(user=a["user"]).exists()


def test_copy_estimate_counts_only_selected_rows(actors):
    a, _, client, _, _ = actors
    source = seeded_source(a)
    row = Row.no_workspace_objects.get(dataset=source, order=0)
    body = copy_body(a, source, estimate_only=True)
    body["source"]["row_ids"] = [str(row.id)]
    response = client.post(URL, body, format="json")
    assert response.status_code == 200, response.content
    assert response.json()["result"]["v1"]["rows"] == 1


def test_dataset_copy_commit_enforces_the_batch_limit(actors):
    a, _, client, _, _ = actors
    source = a["dataset"]
    Row.no_workspace_objects.bulk_create(
        [Row(dataset=source, order=i) for i in range(100)]
    )
    body = copy_body(a, source)
    preview = client.post(URL, body, format="json")
    assert preview.status_code == 200, preview.content
    result = preview.json()["result"]
    ids = [item["temp_id"] for item in result["items"]]
    assert len(ids) == 100
    commit = commit_of(body, result)
    commit["temp_ids"] = [*ids, "100"]
    refused = client.post(URL, commit, format="json")
    assert refused.status_code == 400, refused.content
    errors = refused.json()["details"]["temp_ids"]
    assert any("no more than 100" in message for message in errors)
    assert DatasetImportJob.objects.get(pk=result["preview_id"]).state == "preview"
    assert not Dataset.no_workspace_objects.filter(
        name=body["target"]["new"]["name"]
    ).exists()

    commit["temp_ids"] = ids
    accepted = client.post(URL, commit, format="json")
    assert accepted.status_code == 202, accepted.content
    assert accepted.json()["result"]["result"]["rows_created"] == 100


def test_committing_a_new_target_creates_the_dataset_with_its_rows(actors):
    a, _, client, _, _ = actors
    source = seeded_source(a)
    body = copy_body(a, source)
    result = client.post(URL, body, format="json").json()["result"]
    response = client.post(URL, commit_of(body, result), format="json")
    assert response.status_code == 202, response.content
    job = response.json()["result"]
    assert job["state"] == "done"
    created = Dataset.no_workspace_objects.get(name=body["target"]["new"]["name"])
    assert str(created.id) == job["result"]["dataset_id"] != str(source.id)
    assert created.workspace_id == a["workspace"].id
    assert created.organization_id == a["org"].id
    values = sorted(
        Cell.no_workspace_objects.filter(dataset=created).values_list(
            "value", flat=True
        )
    )
    assert values == ["alpha", "beta"]
    assert Row.no_workspace_objects.filter(dataset=source).count() == 2


def test_a_failed_write_leaves_no_new_dataset_behind(actors, monkeypatch):
    a, _, client, _, _ = actors
    source = seeded_source(a)
    body = copy_body(a, source)
    result = client.post(URL, body, format="json").json()["result"]
    monkeypatch.setattr(
        dataset_imports, "write_rows", Mock(side_effect=RuntimeError("boom"))
    )
    with pytest.raises(RuntimeError):
        client.post(URL, commit_of(body, result), format="json")
    assert not Dataset.no_workspace_objects.filter(
        name=body["target"]["new"]["name"]
    ).exists()


def test_a_new_target_name_already_in_use_is_refused(actors):
    a, _, client, _, _ = actors
    source = seeded_source(a)
    body = copy_body(a, source, target={"new": {"name": source.name}})
    assert client.post(URL, body, format="json").status_code == 400


def test_a_new_target_cannot_copy_from_another_workspace(actors):
    a, b, client, _, _ = actors
    add_row(b["dataset"], 0, question="secret")
    body = copy_body(a, b["dataset"])
    assert client.post(URL, body, format="json").status_code == 404


def test_a_target_names_exactly_one_of_a_dataset_and_a_new_one(actors):
    a, _, client, _, _ = actors
    source = seeded_source(a)
    both = copy_body(
        a, source, target={"dataset_id": str(source.id), "new": {"name": "x"}}
    )
    neither = copy_body(a, source, target={})
    assert client.post(URL, both, format="json").status_code == 400
    assert client.post(URL, neither, format="json").status_code == 400


def kb_of(actor):
    clear_workspace_context()
    return KnowledgeBaseFile.no_workspace_objects.create(
        name="Refund policy", organization=actor["org"], workspace=actor["workspace"]
    )


def passage(kb, chunk, text):
    return {"text": text, "citation": f"kb:{kb.id}/file:f1/chunk:{chunk}"}


@pytest.fixture
def kb_passages(monkeypatch):
    reader = Mock(return_value={"passages": []})
    monkeypatch.setattr(dataset_imports, "generation_sources", reader)
    return reader


def refresh_body(actor, **source):
    return {
        "op": "preview",
        "source": {"kind": "generate", "mode": "kb_refresh", **source},
        "target": {"dataset_id": str(actor["dataset"].id)},
    }


def kb_dataset(actor, kb):
    text_column(actor["dataset"], "context")
    text_column(actor["dataset"], "citation")
    return add_row(
        actor["dataset"],
        0,
        question="Old?",
        context="Refunds take 5 days.",
        citation=passage(kb, "c1", "")["citation"],
    )


def test_a_refresh_proposes_only_passages_the_dataset_does_not_cite(
    actors, kb_passages
):
    a, _, client, _, _ = actors
    kb = kb_of(a)
    kb_dataset(a, kb)
    kb_passages.return_value = {
        "passages": [
            passage(kb, "c1", "Refunds take 5 days."),
            passage(kb, "c2", "Shipping is free over $50."),
        ]
    }
    response = client.post(URL, refresh_body(a), format="json")
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["total"] == 1
    assert result["items"][0]["cells"]["context"] == "Shipping is free over $50."
    assert result["items"][0]["cells"]["citation"].endswith("/chunk:c2")
    assert result["summary"]["add"] == 1


def test_a_refresh_commit_adds_rows_and_never_removes_any(actors, kb_passages):
    a, _, client, _, _ = actors
    kb = kb_of(a)
    kept = kb_dataset(a, kb)
    kb_passages.return_value = {"passages": [passage(kb, "c2", "Shipping is free.")]}
    body = refresh_body(a)
    result = client.post(URL, body, format="json").json()["result"]
    response = client.post(URL, commit_of(body, result), format="json")
    dataset_imports.execute_import_job(response.json()["result"]["job_id"])
    rows = Row.no_workspace_objects.filter(dataset=a["dataset"], deleted=False)
    assert rows.count() == 2
    assert rows.filter(id=kept.id).exists()
    contexts = Cell.no_workspace_objects.filter(
        dataset=a["dataset"], column__name="context"
    ).values_list("value", flat=True)
    assert sorted(contexts) == ["Refunds take 5 days.", "Shipping is free."]


def test_a_refresh_with_nothing_new_adds_nothing(actors, kb_passages):
    a, _, client, _, _ = actors
    kb = kb_of(a)
    kb_dataset(a, kb)
    kb_passages.return_value = {"passages": [passage(kb, "c1", "Refunds take 5 days.")]}
    result = client.post(URL, refresh_body(a), format="json").json()["result"]
    assert result["total"] == 0
    assert result["items"] == []


def test_a_refresh_needs_a_knowledge_base_the_dataset_cites(actors, kb_passages):
    a, _, client, _, _ = actors
    text_column(a["dataset"], "context")
    text_column(a["dataset"], "citation")
    add_row(a["dataset"], 0, question="q", context="c", citation="")
    assert client.post(URL, refresh_body(a), format="json").status_code == 400
    kb_passages.assert_not_called()


def test_a_refresh_cannot_read_another_workspaces_knowledge_base(actors, kb_passages):
    a, b, client, _, _ = actors
    foreign = kb_of(b)
    body = refresh_body(a, kb_id=str(foreign.id))
    assert client.post(URL, body, format="json").status_code == 404
    kb_passages.assert_not_called()


def test_a_refresh_can_name_its_knowledge_base(actors, kb_passages):
    a, _, client, _, _ = actors
    kb = kb_of(a)
    text_column(a["dataset"], "context")
    text_column(a["dataset"], "citation")
    kb_passages.return_value = {"passages": [passage(kb, "c9", "New passage.")]}
    result = client.post(URL, refresh_body(a, kb_id=str(kb.id)), format="json").json()[
        "result"
    ]
    assert result["total"] == 1


def declared_valid(serializer, result):
    checked = serializer(data={"status": True, "result": result})
    return checked.is_valid(), checked.errors


def test_the_declared_responses_describe_a_match_preview_and_its_job(
    actors, trace_items
):
    from model_hub.serializers.dataset_imports import (
        DatasetImportJobResponseSerializer,
        DatasetImportPreviewResponseSerializer,
    )

    a, _, client, _, _ = actors
    project = project_of(a)
    answer = text_column(a["dataset"], "answer")
    row = add_row(a["dataset"], 0, question="one", answer="old")
    add_row(a["dataset"], 1, question="two", answer="old")
    trace_items.return_value = [
        item("t1", output="x", metadata={"row_id": str(row.id)}),
        item("t2"),
    ]
    body = match_body(
        a, project, mapping=[{"target": "answer", "from": {"field": "output"}}]
    )
    result = client.post(URL, body, format="json").json()["result"]
    assert declared_valid(DatasetImportPreviewResponseSerializer, result) == (True, {})
    response = client.post(URL, commit_of(body, result), format="json")
    dataset_imports.execute_import_job(response.json()["result"]["job_id"])
    job = client.get(f"{URL}jobs/{response.json()['result']['job_id']}/").json()[
        "result"
    ]
    assert job["result"]["rows_updated"] == 1
    assert declared_valid(DatasetImportJobResponseSerializer, job) == (True, {})
    assert answer.name == "answer"


def test_the_declared_responses_describe_a_new_dataset_preview_and_job(actors):
    from model_hub.serializers.dataset_imports import (
        DatasetImportJobResponseSerializer,
        DatasetImportPreviewResponseSerializer,
    )

    a, _, client, _, _ = actors
    source = seeded_source(a)
    body = copy_body(a, source)
    result = client.post(URL, body, format="json").json()["result"]
    assert declared_valid(DatasetImportPreviewResponseSerializer, result) == (True, {})
    job = client.post(URL, commit_of(body, result), format="json").json()["result"]
    assert declared_valid(DatasetImportJobResponseSerializer, job) == (True, {})


def test_the_declared_responses_describe_a_refresh_preview(actors, kb_passages):
    from model_hub.serializers.dataset_imports import (
        DatasetImportPreviewResponseSerializer,
    )

    a, _, client, _, _ = actors
    kb = kb_of(a)
    kb_dataset(a, kb)
    kb_passages.return_value = {"passages": [passage(kb, "c2", "Shipping is free.")]}
    result = client.post(URL, refresh_body(a), format="json").json()["result"]
    assert declared_valid(DatasetImportPreviewResponseSerializer, result) == (True, {})
