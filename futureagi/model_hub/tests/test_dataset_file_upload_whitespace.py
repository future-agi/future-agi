"""PG16 regression tests for preserving cell whitespace during local file dataset upload."""

import json

import pandas as pd
import pytest

from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.views.datasets.create import file_upload


def _run_file_upload(
    *,
    organization,
    workspace,
    user,
    monkeypatch,
    file_path,
    dataset_name,
):
    dataset = Dataset.objects.create(
        name=dataset_name,
        organization=organization,
        workspace=workspace,
        user=user,
        model_type="GenerativeLLM",
        dataset_config={
            "dataset_source_local": True,
            "file_processing_status": "queued",
            "original_filename": file_path.name,
            "file_url": f"minio://{file_path.name}",
        },
    )
    media_calls = []

    def _download(file_url, original_filename=None, *, organization_id):
        assert organization_id == organization.id
        return str(file_path)

    monkeypatch.setattr(file_upload, "download_file_from_minio", _download)
    monkeypatch.setattr(
        file_upload.process_media_uploads,
        "delay",
        lambda *args, **kwargs: media_calls.append((args, kwargs)),
    )

    file_upload.process_dataset_from_file.run_sync(
        str(dataset.id),
        f"minio://{file_path.name}",
        file_path.name,
    )

    dataset.refresh_from_db()
    dataset_config = dataset.dataset_config
    assert dataset_config is not None
    assert dataset_config["file_processing_status"] == "completed"
    assert dataset_config["error_columns"] == 0
    assert media_calls == []
    return dataset


def _column_values_by_row_order(dataset, column_name):
    column = Column.objects.get(dataset=dataset, name=column_name, deleted=False)
    return list(
        Cell.objects.filter(dataset=dataset, column=column, deleted=False)
        .order_by("row__order")
        .values_list("value", flat=True)
    )


def test_normalize_cell_value_preserves_non_empty_whitespace():
    assert file_upload.normalize_cell_value("  hello  ") == "  hello  "
    assert (
        file_upload.normalize_cell_value("  indented\n  code  ")
        == "  indented\n  code  "
    )
    assert file_upload.normalize_cell_value("\tindented") == "\tindented"
    assert file_upload.normalize_cell_value("\rcontinued") == "\rcontinued"
    assert file_upload.normalize_cell_value("") is None
    assert file_upload.normalize_cell_value("   \t\n  ") is None
    assert file_upload.normalize_cell_value(None) is None
    assert file_upload.normalize_cell_value(float("nan")) is None


@pytest.mark.django_db(transaction=True)
def test_process_dataset_from_csv_preserves_cell_whitespace_and_strips_headers(
    organization, workspace, user, monkeypatch, tmp_path
):
    csv_path = tmp_path / "whitespace.csv"
    csv_path.write_bytes(
        b" example , value \r\n"
        b'1,"  hello  "\r\n'
        b'2,"  indented\n  code  "\r\n'
        b'3,"\tindented"\r\n'
        b'4,"\rcontinued"\r\n'
        b'5,"  text  "\r\n'
        b'6,"unchanged"\r\n'
        b'7,""\r\n'
        b'8,"   \t  "\r\n'
        b" ,   \r\n"
    )

    dataset = _run_file_upload(
        organization=organization,
        workspace=workspace,
        user=user,
        monkeypatch=monkeypatch,
        file_path=csv_path,
        dataset_name="CSV Whitespace Dataset",
    )

    assert sorted(
        Column.objects.filter(dataset=dataset, deleted=False).values_list(
            "name", flat=True
        )
    ) == ["example", "value"]
    assert Row.objects.filter(dataset=dataset, deleted=False).count() == 9
    assert _column_values_by_row_order(dataset, "value") == [
        "  hello  ",
        "  indented\n  code  ",
        "\tindented",
        "\rcontinued",
        "  text  ",
        "unchanged",
        None,
        None,
        None,
    ]
    assert _column_values_by_row_order(dataset, "example") == [
        "1",
        "2",
        "3",
        "4",
        "5",
        "6",
        "7",
        "8",
        None,
    ]


@pytest.mark.django_db(transaction=True)
def test_process_dataset_from_jsonl_preserves_cell_whitespace_and_skips_blank_lines(
    organization, workspace, user, monkeypatch, tmp_path
):
    jsonl_path = tmp_path / "whitespace.jsonl"
    lines = [
        json.dumps({" id ": "1", " content ": "  hello  "}),
        "",
        "   ",
        json.dumps({" id ": "2", " content ": "  indented\n  code  "}),
        json.dumps({" id ": "3", " content ": "\tindented"}),
        json.dumps({" id ": "4", " content ": "\rcontinued"}),
        json.dumps({" id ": "5", " content ": ""}),
        json.dumps({" id ": "6", " content ": "   "}),
    ]
    jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    dataset = _run_file_upload(
        organization=organization,
        workspace=workspace,
        user=user,
        monkeypatch=monkeypatch,
        file_path=jsonl_path,
        dataset_name="JSONL Whitespace Dataset",
    )

    assert sorted(
        Column.objects.filter(dataset=dataset, deleted=False).values_list(
            "name", flat=True
        )
    ) == ["content", "id"]
    assert Row.objects.filter(dataset=dataset, deleted=False).count() == 6
    assert _column_values_by_row_order(dataset, "content") == [
        "  hello  ",
        "  indented\n  code  ",
        "\tindented",
        "\rcontinued",
        None,
        None,
    ]


@pytest.mark.django_db(transaction=True)
def test_process_dataset_from_excel_preserves_cell_whitespace(
    organization, workspace, user, monkeypatch, tmp_path
):
    xlsx_path = tmp_path / "whitespace.xlsx"
    pd.DataFrame(
        {
            " example ": ["1", "2", "3", "4", "5"],
            " value ": [
                "  hello  ",
                "  indented\n  code  ",
                "\tindented",
                "",
                "   ",
            ],
        }
    ).to_excel(xlsx_path, index=False, engine="openpyxl")

    dataset = _run_file_upload(
        organization=organization,
        workspace=workspace,
        user=user,
        monkeypatch=monkeypatch,
        file_path=xlsx_path,
        dataset_name="Excel Whitespace Dataset",
    )

    assert sorted(
        Column.objects.filter(dataset=dataset, deleted=False).values_list(
            "name", flat=True
        )
    ) == ["example", "value"]
    assert Row.objects.filter(dataset=dataset, deleted=False).count() == 5
    assert _column_values_by_row_order(dataset, "value") == [
        "  hello  ",
        "  indented\n  code  ",
        "\tindented",
        None,
        None,
    ]
