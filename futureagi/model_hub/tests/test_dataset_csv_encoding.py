"""A CSV keeps its characters on every way into a dataset, or is refused."""

import codecs
import io

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from model_hub.models.develop_dataset import Cell, Column, Dataset
from model_hub.services.file_import_transforms import read_csv_import
from model_hub.utils.file_reader import FileProcessor
from model_hub.views.datasets.create import file_upload

# As Excel saves a table in Germany: semicolons between cells, commas in numbers.
TEXT = (
    "Kunde;Notiz;Preis\r\n"
    "Müller;„Größe passt“ – süß …;5,00 €\r\n"
    'Jäger;"Straße 5; Köln";1.250,50 €\r\n'
)
COLUMNS = ["Kunde", "Notiz", "Preis"]
ROWS = [
    ["Müller", "„Größe passt“ – süß …", "5,00 €"],
    ["Jäger", "Straße 5; Köln", "1.250,50 €"],
]
READABLE = {
    "windows-1252": TEXT.encode("cp1252"),
    "utf-8": TEXT.encode(),
    "utf-8 with mark": codecs.BOM_UTF8 + TEXT.encode(),
    "utf-16 little endian": codecs.BOM_UTF16_LE + TEXT.encode("utf-16-le"),
    "utf-16 big endian": codecs.BOM_UTF16_BE + TEXT.encode("utf-16-be"),
}
# The file, and the line of its first character that has no meaning.
UNREADABLE = {
    "utf-8 with half a character": (
        TEXT.encode().replace("ß".encode(), b"\xc3", 1),
        2,
    ),
    "utf-8 with a replacement character of its own and half a character": (
        "Kunde\nM\ufffdller\n".encode() + b"\xc3\n" + "Köln\n".encode(),
        3,
    ),
    "utf-8 mark on windows-1252": (codecs.BOM_UTF8 + TEXT.encode("cp1252"), 2),
    "utf-16 cut in a character": (
        codecs.BOM_UTF16_LE + TEXT.encode("utf-16-le")[:-1],
        3,
    ),
    "japanese": ("city;note\r\n1;a\r\n2;東京、大阪\r\n".encode("shift_jis"), 3),
}

readable = pytest.mark.parametrize("content", READABLE.values(), ids=READABLE)
unreadable = pytest.mark.parametrize(
    ("content", "line"), UNREADABLE.values(), ids=UNREADABLE
)


def _file(content):
    return SimpleUploadedFile("kunden.csv", content, content_type="text/csv")


def _stored(dataset):
    """The cells of ``dataset`` as {column: [value, ...]} in row order."""
    cells = Cell.objects.filter(dataset=dataset, deleted=False).order_by("row__order")
    return {
        column.name: list(cells.filter(column=column).values_list("value", flat=True))
        for column in Column.objects.filter(dataset=dataset, deleted=False)
    }


def _by_column(rows):
    return {
        name: [row[position] for row in rows] for position, name in enumerate(COLUMNS)
    }


@readable
def test_the_readers_keep_every_character(content):
    data, error = FileProcessor.process_file(_file(content))

    assert error is None
    assert list(data.columns) == COLUMNS
    assert data.values.tolist() == ROWS
    previewed = read_csv_import(io.BytesIO(content), {}).frame
    assert list(previewed.columns) == COLUMNS
    assert previewed.values.tolist() == ROWS


@unreadable
def test_the_readers_refuse_what_they_cannot_read(content, line):
    data, error = FileProcessor.process_file(_file(content))

    assert data is None
    assert error.startswith(f"Line {line} ")
    assert "UTF-8" in error
    with pytest.raises(ValueError, match="UTF-8") as refused:
        read_csv_import(io.BytesIO(content), {})
    assert str(refused.value) == error


def test_a_closing_quote_after_a_sharp_s_is_not_taken_for_utf_8():
    """In Windows-1252 the two bytes of ß“ are also one character of UTF-8."""
    content = "Gruß\r\n„Viele Grüße“\r\nmit „Gruß“\r\n".encode("cp1252")

    data, error = FileProcessor.process_file(_file(content))

    assert error is None
    assert data["Gruß"].tolist() == ["„Viele Grüße“", "mit „Gruß“"]


@pytest.mark.django_db(transaction=True)
@readable
def test_a_new_dataset_keeps_every_character(
    auth_client, workspace, monkeypatch, tmp_path, content
):
    """The route and the worker read the file one after the other."""
    saved = tmp_path / "kunden.csv"
    jobs = []
    monkeypatch.setattr(file_upload, "log_and_deduct_cost_for_resource_request", None)
    monkeypatch.setattr(
        file_upload,
        "upload_file_to_minio",
        lambda file, key, org_id=None: (
            file.seek(0),
            saved.write_bytes(file.read()),
            f"minio://{key}",
        )[-1],
    )
    monkeypatch.setattr(
        file_upload, "download_file_from_minio", lambda *args, **kwargs: str(saved)
    )
    monkeypatch.setattr(
        file_upload.process_dataset_from_file, "delay", lambda *args: jobs.append(args)
    )

    response = auth_client.post(
        "/model-hub/develops/create-dataset-from-local-file/",
        {
            "new_dataset_name": "Kunden",
            "model_type": "GenerativeLLM",
            "file": _file(content),
        },
        format="multipart",
    )

    assert response.status_code == 200, response.data
    file_upload.process_dataset_from_file.run_sync(*jobs[0])
    dataset = Dataset.no_workspace_objects.get(name="Kunden")
    assert dataset.dataset_config["file_processing_status"] == "completed"
    assert _stored(dataset) == _by_column(ROWS)


@pytest.fixture
def dataset(user, workspace, monkeypatch):
    monkeypatch.setattr(
        "model_hub.views.develop_dataset.log_and_deduct_cost_for_resource_request", None
    )
    return Dataset.objects.create(
        name="Kunden",
        user=user,
        workspace=workspace,
        organization=user.organization,
        column_order=[],
        column_config={},
    )


def _add_rows(client, dataset, content):
    return client.post(
        "/model-hub/develops/add_rows_from_file/",
        {"dataset_id": str(dataset.pk), "file": _file(content)},
        format="multipart",
    )


@pytest.mark.django_db
@readable
def test_added_rows_keep_every_character(auth_client, dataset, content):
    response = _add_rows(auth_client, dataset, content)

    assert response.status_code == 200, response.data
    assert _stored(dataset) == _by_column(ROWS)


@pytest.mark.django_db
def test_a_file_that_cannot_be_read_adds_nothing_and_says_why(auth_client, dataset):
    content, line = UNREADABLE["utf-8 with half a character"]

    response = _add_rows(auth_client, dataset, content)

    assert response.status_code == 400, response.data
    assert response.data["message"].startswith(f"Line {line} ")
    assert "UTF-8" in response.data["message"]
    assert _stored(dataset) == {}
