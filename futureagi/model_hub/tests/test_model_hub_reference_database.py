import json
import runpy
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import pytest
from django.db import connection, transaction

from model_hub.models.annotation_queues import AnnotationQueue, QueueItem
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.score import Score


def _load_programs():
    scripts = Path(__file__).resolve().parents[3] / "scripts"
    return runpy.run_path(str(scripts / "update_rehearsal_model_hub_reference.py"))


def _exec_program(programs, name, args):
    with redirect_stdout(StringIO()) as result:
        exec(programs[name], {"a": args})
    return json.loads(result.getvalue())


@pytest.mark.django_db(transaction=True)
def test_model_hub_row_queueitem_score_reference_programs(workspace):
    programs = _load_programs()
    args = {
        "namespace": "model-hub-reference-test",
        "workspace_id": str(workspace.pk),
        "organization_id": str(workspace.organization_id),
        "rows": 23,
        "start": 0,
        "stop": 23,
    }

    # QueueItem and Score PREPARE must fail closed before Row parents exist.
    with pytest.raises(AssertionError, match="parent rows missing"):
        _exec_program(programs, "MODEL_HUB_QUEUEITEM_REFERENCE_PREPARE", args)
    with pytest.raises(AssertionError, match="parent rows missing"):
        _exec_program(programs, "MODEL_HUB_SCORE_REFERENCE_PREPARE", args)
    with pytest.raises(AssertionError, match="parent rows missing"):
        _exec_program(programs, "MODEL_HUB_CELL_REFERENCE_PREPARE", args)

    # Row index loss must also fail closed inside an atomic rollback check.
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("DROP INDEX model_hub_r_dataset_90e4bf_idx")
        with pytest.raises(AssertionError, match="missing row index"):
            _exec_program(programs, "MODEL_HUB_ROW_REFERENCE_PREPARE", args)
        transaction.set_rollback(True)

    # 1. Row prepare -> chunk -> idempotent replay -> read-only verify.
    assert _exec_program(programs, "MODEL_HUB_ROW_REFERENCE_PREPARE", args) == {
        "ready": True
    }
    assert _exec_program(programs, "MODEL_HUB_ROW_REFERENCE_CHUNK", args) == {
        "skipped": False
    }
    assert _exec_program(programs, "MODEL_HUB_ROW_REFERENCE_CHUNK", args) == {
        "skipped": True
    }
    assert _exec_program(programs, "MODEL_HUB_ROW_REFERENCE_VERIFY", args) == {
        "cohorts": programs["model_hub_row_reference_plan"](23)
    }

    # 2. QueueItem prepare -> chunk -> idempotent replay -> read-only verify.
    assert _exec_program(programs, "MODEL_HUB_QUEUEITEM_REFERENCE_PREPARE", args) == {
        "ready": True
    }
    assert _exec_program(programs, "MODEL_HUB_QUEUEITEM_REFERENCE_CHUNK", args) == {
        "skipped": False
    }
    assert _exec_program(programs, "MODEL_HUB_QUEUEITEM_REFERENCE_CHUNK", args) == {
        "skipped": True
    }
    assert _exec_program(programs, "MODEL_HUB_QUEUEITEM_REFERENCE_VERIFY", args) == {
        "cohorts": programs["model_hub_queueitem_reference_plan"](23)
    }

    # 3. Score prepare -> chunk -> idempotent replay -> read-only verify.
    assert _exec_program(programs, "MODEL_HUB_SCORE_REFERENCE_PREPARE", args) == {
        "ready": True
    }
    assert _exec_program(programs, "MODEL_HUB_SCORE_REFERENCE_CHUNK", args) == {
        "skipped": False
    }
    assert _exec_program(programs, "MODEL_HUB_SCORE_REFERENCE_CHUNK", args) == {
        "skipped": True
    }
    assert _exec_program(programs, "MODEL_HUB_SCORE_REFERENCE_VERIFY", args) == {
        "cohorts": programs["model_hub_score_reference_plan"](23)
    }

    # 4. Cell prepare -> chunk -> idempotent replay -> read-only verify.
    assert _exec_program(programs, "MODEL_HUB_CELL_REFERENCE_PREPARE", args) == {
        "ready": True
    }
    assert _exec_program(programs, "MODEL_HUB_CELL_REFERENCE_CHUNK", args) == {
        "skipped": False
    }
    assert _exec_program(programs, "MODEL_HUB_CELL_REFERENCE_CHUNK", args) == {
        "skipped": True
    }
    assert _exec_program(programs, "MODEL_HUB_CELL_REFERENCE_VERIFY", args) == {
        "cohorts": programs["model_hub_cell_reference_plan"](23)
    }

    # Verify drift detection across Row, QueueItem, Score, and Cell.
    ns_env = {"a": args}
    exec(programs["MODEL_HUB_REFERENCE_ROWS"], ns_env)
    dataset = Dataset.all_objects.get(pk=ns_env["dataset_id"])
    queue = AnnotationQueue.all_objects.get(pk=ns_env["queue_id"])
    label = AnnotationsLabels.all_objects.get(pk=ns_env["label_id"])

    (extra_row,) = Row.all_objects.bulk_create([Row(dataset=dataset, order=999)])
    with pytest.raises(AssertionError, match="row count drift"):
        _exec_program(programs, "MODEL_HUB_ROW_REFERENCE_VERIFY", args)
    Row.all_objects.filter(pk=extra_row.pk).delete()

    Row.all_objects.filter(pk=ns_env["identity"]("row", 0)).update(order=9999)
    with pytest.raises(AssertionError, match="incompatible existing Row"):
        _exec_program(programs, "MODEL_HUB_ROW_REFERENCE_VERIFY", args)
    Row.all_objects.filter(pk=ns_env["identity"]("row", 0)).update(order=0)

    (extra_qi,) = QueueItem.all_objects.bulk_create(
        [
            QueueItem(
                queue=queue,
                source_type="dataset_row",
                organization_id=workspace.organization_id,
                workspace=workspace,
                order=999,
            )
        ]
    )
    with pytest.raises(AssertionError, match="queueitem count drift"):
        _exec_program(programs, "MODEL_HUB_QUEUEITEM_REFERENCE_VERIFY", args)
    QueueItem.all_objects.filter(pk=extra_qi.pk).delete()

    QueueItem.all_objects.filter(pk=ns_env["identity"]("queueitem", 0)).update(
        order=9999
    )
    with pytest.raises(AssertionError, match="incompatible existing QueueItem"):
        _exec_program(programs, "MODEL_HUB_QUEUEITEM_REFERENCE_VERIFY", args)
    QueueItem.all_objects.filter(pk=ns_env["identity"]("queueitem", 0)).update(order=0)

    (extra_score,) = Score.all_objects.bulk_create(
        [
            Score(
                source_type="dataset_row",
                label=label,
                value={"choice": "pass"},
                score_source="api",
                organization_id=workspace.organization_id,
                workspace=workspace,
            )
        ]
    )
    with pytest.raises(AssertionError, match="score count drift"):
        _exec_program(programs, "MODEL_HUB_SCORE_REFERENCE_VERIFY", args)
    Score.all_objects.filter(pk=extra_score.pk).delete()

    Score.all_objects.filter(pk=ns_env["identity"]("score", 0)).update(
        score_source="auto"
    )
    with pytest.raises(AssertionError, match="incompatible existing Score"):
        _exec_program(programs, "MODEL_HUB_SCORE_REFERENCE_VERIFY", args)
    Score.all_objects.filter(pk=ns_env["identity"]("score", 0)).update(
        score_source="human"
    )

    first_col = Column.all_objects.get(pk=ns_env["cell_column_ids"][0])
    first_row = Row.all_objects.get(pk=ns_env["identity"]("row", 0))
    (extra_cell,) = Cell.all_objects.bulk_create(
        [
            Cell(
                dataset=dataset,
                column=first_col,
                row=first_row,
                value="extra",
                status="pass",
            )
        ]
    )
    with pytest.raises(AssertionError, match="cell count drift"):
        _exec_program(programs, "MODEL_HUB_CELL_REFERENCE_VERIFY", args)
    Cell.all_objects.filter(pk=extra_cell.pk).delete()

    Cell.all_objects.filter(pk=ns_env["identity"]("cell", 1)).update(status="error")
    with pytest.raises(AssertionError, match="incompatible existing Cell"):
        _exec_program(programs, "MODEL_HUB_CELL_REFERENCE_VERIFY", args)
    Cell.all_objects.filter(pk=ns_env["identity"]("cell", 1)).update(status="pass")
