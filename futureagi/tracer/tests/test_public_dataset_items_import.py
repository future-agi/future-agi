"""Traces and spans added to a dataset through the public API.

Every requested id gets one answer, a retry adds nothing twice, and a span the
store no longer holds is never written as an empty row.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from accounts.models import Organization
from model_hub.models.ai_model import AIModel
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from tracer.models.dataset_import import DatasetImportReceipt
from tracer.models.project import Project
from tracer.services import dataset_bulk
from tracer.services.public_dataset_items import DatasetUnavailable, add_dataset_items
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import TrajectDbConnectionError
from tracer.services.trajectdb.writers.deletes import delete_spans
from tracer.tasks.dataset import SpansUnavailableForExport, write_spans_to_dataset
from tracer.tests._tdb_seed import seed_spans

pytestmark = pytest.mark.django_db

START = datetime(2026, 12, 1, 9, tzinfo=UTC)


class _World:
    """A project with traces of one root each, and a dataset to add them to."""

    def __init__(self):
        name = uuid.uuid4().hex[:8]
        self.org = Organization.objects.create(name=f"Org-{name}")
        self.project = self._project(name)
        self.dataset = Dataset.no_workspace_objects.create(
            name=f"DS-{name}", organization=self.org
        )
        self.column = Column.no_workspace_objects.create(
            dataset=self.dataset, name="input", data_type="text", source="OTHERS"
        )

    def _project(self, name):
        return Project.no_workspace_objects.create(
            name=f"Proj-{name}",
            organization=self.org,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )

    def trace(self, text, project=None):
        trace = str(uuid.uuid4())
        seed_spans(
            [
                {
                    "project_id": str((project or self.project).id),
                    "org_id": str(self.org.id),
                    "trace_id": trace,
                    "id": f"span-{trace}",
                    "name": "root",
                    "observation_type": "llm",
                    "status": "OK",
                    "start_time": START,
                    "end_time": START,
                    "input": text,
                }
            ]
        )
        return trace

    def add(self, *ids, kind="trace"):
        return add_dataset_items(
            project=self.project,
            dataset=self.dataset,
            workspace=None,
            kind=kind,
            ids=list(ids),
        )

    def texts(self):
        cells = Cell.no_workspace_objects.filter(dataset=self.dataset, deleted=False)
        return sorted(cells.values_list("value", flat=True))

    def receipts(self):
        found = DatasetImportReceipt.objects.filter(
            dataset=self.dataset, project_id=self.project.id
        )
        return set(found.values_list("span_id", flat=True))


@pytest.fixture
def world():
    return _World()


def _outcome(**given):
    return {"added": [], "unchanged": [], "not_found": [], **given}


def test_every_requested_id_has_one_answer_and_a_retry_adds_nothing(world):
    first, second = world.trace("first input"), world.trace("second input")
    foreign = world.trace("not yours", project=world._project("other"))
    unknown = str(uuid.uuid4())

    asked = (first, unknown, second, foreign, "not-an-id")
    assert world.add(*asked) == _outcome(
        added=[first, second], not_found=[unknown, foreign, "not-an-id"]
    )
    assert world.texts() == ["first input", "second input"]
    assert world.receipts() == {f"span-{first}", f"span-{second}"}

    assert world.add(first, second) == _outcome(unchanged=[first, second])
    assert world.add(f"span-{first}", kind="span") == _outcome(
        unchanged=[f"span-{first}"]
    )
    assert world.texts() == ["first input", "second input"]


def test_a_span_deleted_during_the_import_is_not_found_and_the_rest_is_added(
    world, monkeypatch
):
    kept, gone = world.trace("kept input"), world.trace("gone input")
    get_reader = dataset_bulk.get_reader

    def deleted_first(*args, **kwargs):
        delete_spans([(str(world.project.id), gone, f"span-{gone}")])
        return get_reader(*args, **kwargs)

    monkeypatch.setattr(dataset_bulk, "get_reader", deleted_first)

    assert world.add(kept, gone) == _outcome(added=[kept], not_found=[gone])
    assert world.texts() == ["kept input"]
    assert world.receipts() == {f"span-{kept}"}


def test_a_store_that_is_down_adds_nothing_and_asks_for_a_retry(world, monkeypatch):
    trace = world.trace("input")
    get_reader = dataset_bulk.get_reader

    def down(*args, **kwargs):
        monkeypatch.setattr(TrajectDbClient, "query", refuse)
        return get_reader(*args, **kwargs)

    def refuse(self, *args, **kwargs):
        raise TrajectDbConnectionError("down")

    with monkeypatch.context() as patched:
        patched.setattr(dataset_bulk, "get_reader", down)
        with pytest.raises(DatasetUnavailable):
            world.add(trace)
    assert world.texts() == []
    assert world.receipts() == set()


def test_a_missing_span_writes_no_row_of_its_batch(world):
    kept = world.trace("kept input")
    mapping = [
        {
            "column_id": str(world.column.id),
            "column_name": "input",
            "span_field": "input",
        }
    ]
    with pytest.raises(SpansUnavailableForExport):
        write_spans_to_dataset(
            [f"span-{kept}", "span-that-is-gone"],
            str(world.dataset.id),
            mapping,
            project_id=str(world.project.id),
            org_id=str(world.org.id),
        )
    rows = Row.no_workspace_objects.filter(dataset=world.dataset, deleted=False)
    assert rows.count() == 0
