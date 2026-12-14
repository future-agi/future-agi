"""Regression tests for dataset paths that reported success but did nothing:
platform models built with an argument LLM does not take, imports that wrote
no rows, a voice deadline that never cancelled its queued call, the run-prompt
column guard used by dataset copies, and Hugging Face image uploads."""

import base64
import inspect
import io
import uuid
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from model_hub.models.choices import (
    DatasetSourceChoices,
    DataTypeChoices,
    ModelTypes,
    SourceChoices,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row


def _dataset(organization, workspace, user, name="Support tickets"):
    return Dataset.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        user=user,
        source=DatasetSourceChoices.BUILD.value,
        model_type=ModelTypes.GENERATIVE_LLM.value,
        column_order=[],
        column_config={},
    )


def _column(dataset, name, data_type=DataTypeChoices.TEXT.value):
    return Column.objects.create(
        name=name,
        data_type=data_type,
        source=SourceChoices.OTHERS.value,
        dataset=dataset,
    )


# ---- platform_llm ----------------------------------------------------------


def test_platform_llm_fallback_builds_with_arguments_llm_accepts():
    from agentic_eval.core.llm.llm import LLM
    from model_hub.services.model_route import platform_llm

    try:
        from agentic_eval.core.llm.platform_model import PlatformFeature
    except ImportError:
        from model_hub._compat.platform_model import PlatformFeature

    signature = inspect.signature(LLM.__init__)
    built = []

    class Recorder:
        def __init__(self, *args, **kwargs):
            # Raises TypeError exactly where LLM(...) would.
            signature.bind(self, *args, **kwargs)
            built.append(kwargs)

    org_id = str(uuid.uuid4())
    llm = platform_llm(
        PlatformFeature.AI_EVAL_WRITER,
        organization=org_id,
        workspace=None,
        llm_class=Recorder,
    )
    assert isinstance(llm, Recorder)
    assert built[0]["org_id"] == org_id
    assert "workspace_id" not in built[0]


# ---- dataset import writer -------------------------------------------------


@pytest.mark.django_db
def test_write_rows_appends_rows_and_cells(organization, workspace, user):
    from model_hub.services.dataset_imports import write_rows

    dataset = _dataset(organization, workspace, user)
    question = _column(dataset, "question")
    score = _column(dataset, "score", DataTypeChoices.FLOAT.value)
    Row.objects.create(dataset=dataset, order=4)

    created = write_rows(
        dataset,
        [
            {"temp_id": "0", "status": "new", "cells": {"question": "Hi", "score": 1}},
            {"temp_id": "1", "status": "new", "cells": {"question": None}},
        ],
        [question, score],
    )

    assert [row.order for row in created] == [5, 6]
    rows = Row.objects.filter(dataset=dataset, deleted=False).order_by("order")
    assert rows.count() == 3
    first, second = rows[1], rows[2]
    values = {
        (c.row_id, c.column_id): c.value
        for c in Cell.objects.filter(dataset=dataset, deleted=False)
    }
    assert values[(first.id, question.id)] == "Hi"
    assert values[(first.id, score.id)] == "1.0"
    assert values[(second.id, question.id)] is None
    assert values[(second.id, score.id)] is None
    assert len(values) == 4


def test_session_rows_refuse_when_the_session_export_is_missing():
    from rest_framework.exceptions import ValidationError

    from model_hub.services import dataset_imports

    with patch.dict("sys.modules", {"tracer.views.dataset": None}):
        with pytest.raises(ValidationError):
            dataset_imports.session_rows(
                MagicMock(), MagicMock(), {"session_ids": ["s1"]}
            )


# ---- voice deadline cancel --------------------------------------------------


@pytest.mark.django_db
def test_cancel_call_cancels_queued_placement_and_record(organization, workspace):
    from model_hub.services.voice_experiment_source import cancel_call
    from simulate.models import CallExecution, RunTest, Scenarios, TestExecution
    from simulate.models.run_test import CreateCallExecution

    run_test = RunTest.objects.create(
        name="Voice row", organization=organization, workspace=workspace
    )
    scenario = Scenarios.objects.create(
        name="Voice", source="test", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(run_test=run_test, status="running")
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.PENDING,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
    )
    queued = CreateCallExecution.objects.create(
        phone_number_id="p",
        to_number="+15550100",
        system_prompt="",
        metadata={},
        voice_settings={},
        call_execution=call,
        status=CreateCallExecution.CallStatus.PENDING,
    )

    cancel_call(call.id)

    queued.refresh_from_db()
    call.refresh_from_db()
    assert queued.status == CreateCallExecution.CallStatus.CANCELLED
    assert call.status == CallExecution.CallStatus.CANCELLED
    assert call.ended_reason


# ---- run-prompt column guard -----------------------------------------------


@pytest.mark.django_db
def test_run_prompt_column_guard(organization, workspace, user):
    from model_hub.views.run_prompt import _run_prompt_columns_belong_to_dataset

    dataset = _dataset(organization, workspace, user)
    other = _dataset(organization, workspace, user, name="Other")
    mine = _column(dataset, "question")
    theirs = _column(other, "question")

    def messages(*columns):
        text = " ".join("{{" + str(c.id) + "}}" for c in columns)
        return [{"role": "user", "content": [{"type": "text", "text": text}]}]

    assert _run_prompt_columns_belong_to_dataset([], dataset)
    assert _run_prompt_columns_belong_to_dataset(messages(mine), dataset)
    assert not _run_prompt_columns_belong_to_dataset(messages(mine, theirs), dataset)
    mine.deleted = True
    mine.save(update_fields=["deleted"])
    assert not _run_prompt_columns_belong_to_dataset(messages(mine), dataset)


# ---- Hugging Face image upload fallbacks ------------------------------------


def _png_bytes():
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(buffer, format="PNG")
    return buffer.getvalue()


def test_prepare_image_upload_returns_bytes_and_type_for_base64():
    from model_hub._compat.ext_symbols import prepare_image_upload

    raw = _png_bytes()
    img_bytes, content_type = prepare_image_upload(
        "data:image/png;base64," + base64.b64encode(raw).decode()
    )
    assert img_bytes == raw
    assert content_type == "image/png"


def test_prepare_image_upload_keeps_our_own_object():
    from model_hub._compat import ext_symbols

    url = "https://storage.example/bucket/images/a.png"
    with patch("tfc.utils.storage.is_own_storage_url", return_value=True):
        assert ext_symbols.prepare_image_upload(url) == (None, url)


@pytest.mark.parametrize("value", ["", "not base64 !!", b"not an image"])
def test_prepare_image_upload_rejects_bad_input_with_value_error(value):
    from model_hub._compat.ext_symbols import prepare_image_upload

    with pytest.raises(ValueError):
        prepare_image_upload(value)


def test_put_image_bytes_stores_under_the_slot_key():
    from model_hub._compat.ext_symbols import put_image_bytes

    client = MagicMock()
    with (
        patch("tfc.utils.storage.get_storage_client", return_value=client),
        patch("tfc.utils.storage.ensure_bucket"),
        patch(
            "tfc.utils.storage.get_object_url",
            side_effect=lambda bucket, key: f"https://store/{bucket}/{key}",
        ),
    ):
        url = put_image_bytes(b"abc", "image/png", "images/d/s/token")
    kwargs = client.put_object.call_args.kwargs
    assert kwargs["object_name"] == "images/d/s/token"
    assert kwargs["length"] == 3
    assert kwargs["content_type"] == "image/png"
    assert url.endswith("/images/d/s/token")


def test_put_image_bytes_reports_storage_failure_as_value_error():
    from model_hub._compat.ext_symbols import put_image_bytes

    with patch(
        "tfc.utils.storage.get_storage_client", side_effect=RuntimeError("down")
    ):
        with pytest.raises(ValueError):
            put_image_bytes(b"abc", "image/png", "k")
