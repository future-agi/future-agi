"""A CSV keeps its characters on every way into a dataset, or is refused."""

import codecs
import io
import random

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from model_hub.models.develop_dataset import Cell, Column, Dataset
from model_hub.services.file_import_transforms import read_csv_import
from model_hub.utils.csv_text import CsvTextError, csv_text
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
    "one right and one half character": (b"name,note\nM\xc3\xbcller,\xc3\n", 2),
    "utf-8 mark on windows-1252": (codecs.BOM_UTF8 + TEXT.encode("cp1252"), 2),
    "utf-16 cut in a character": (
        codecs.BOM_UTF16_LE + TEXT.strip().encode("utf-16-le")[:-1],
        3,
    ),
    "windows-1252 after utf-8": (TEXT.encode() + TEXT.encode("cp1252"), 5),
    "a byte without a meaning after a single CR": (
        b"id,note\r\n1,ok\r2,\x81\n",
        3,
    ),
    "utf-16 without a mark": (TEXT.encode("utf-16-le"), 1),
    "japanese": ("city;note\r\n1;a\r\n2;東京、大阪\r\n".encode("shift_jis"), 3),
    # As many whole characters of UTF-8 as broken ones, in a file from Excel.
    "windows-1252 that looks like damaged utf-8": (
        "Titel\nMüller\nMaß\u00a01\n".encode("cp1252"),
        2,
    ),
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


@pytest.mark.parametrize("text", ["id;ipa\n1;/ə/\n", "Ã¼ ß“\n", "ߠ\n", "a\n\ufffd\n"])
def test_what_is_valid_utf_8_is_utf_8(text):
    """Also where it is unusual, and where Windows-1252 has letters for it."""
    assert csv_text(text.encode()) == text


@pytest.mark.parametrize(
    "text",
    [
        "Gruß\r\n„Viele Grüße“\r\nmit „Gruß“\r\n",
        "Texte\n«\u00a0café\u00a0» et «\u00a0CAFÉ\u00a0»\n",
        "Texto\nNÃO, só AMANHÃ” e MAÇÃ…\nÂngela e ÂNGELA\n",
        "Mix\nÄÖÜäöüß€\nmean±sd 10µm 5½ 2×3 m² 20° §5 ©\n",
    ],
)
def test_more_broken_than_whole_characters_are_windows_1252(text):
    """Each of them has two signs of Windows-1252 that are one character of UTF-8."""
    assert csv_text(text.encode("cp1252")) == text


def test_every_byte_order_mark_in_front_is_left_out():
    assert csv_text(codecs.BOM_UTF8 * 2 + b"a,b\n1,2\n") == "a,b\n1,2\n"


_WESTERN = (
    "Müller Größe ÄRGER MENÜ Maß Öl été garçon Noël CAFÉ À HÔTEL cœur niño ¿Qué? MAÑANA "
    "PASÓ NÃO AMANHÃ PÃES ÂNGELA VOCÊ perché CITTÀ blåbær FORSTÅ TIEDÄ Þór één order 4711"
).split()
_OTHER = (
    "Łódź książka kůň țară Iași Привет заказ κόσμε שלום مرحبا 東京 注文 안녕하세요 नमस्ते Việt "
    "İstanbul 🙂 → ˈkæfeɪ cafe\u0301"
).split()
_BEFORE = ["", "", "", "„", "“", "«\u00a0", "(", "‚"]
_AFTER = ["", "", "", "”", "\u00a0»", "…", " –", "!", ".", ",", " €", "’", "\u00a0"]


def _random_text(rnd, words):
    return "\n".join(
        f"{number};"
        + " ".join(
            rnd.choice(_BEFORE) + rnd.choice(words) + rnd.choice(_AFTER)
            for _ in range(rnd.randrange(4, 12))
        )
        for number in range(rnd.randrange(3, 9))
    )


def test_random_files_are_right_or_refused():
    """Whole files are kept. Damaged ones are never read wrongly."""
    rnd = random.Random(2027)
    refused = 0
    for _ in range(1_000):
        western = _random_text(rnd, _WESTERN)
        anything = _random_text(rnd, _WESTERN + _OTHER)
        assert csv_text(anything.encode()) == anything
        try:
            assert csv_text(western.encode("cp1252")) == western
        except CsvTextError:
            refused += 1

        damaged = bytearray(anything.encode())
        del damaged[rnd.choice([i for i, byte in enumerate(damaged) if byte > 0xBF])]
        with pytest.raises(CsvTextError):
            csv_text(bytes(damaged))
    assert refused < 10


@pytest.mark.parametrize(
    "content", [b"a,b\r1,2\r3,4", b"a,b\r\n1,2\r3,4\r\n", b"a,b\n\n1,2\n3,4\n\n"]
)
def test_every_line_end_counts_and_blank_lines_do_not(content):
    data, error = FileProcessor.process_file(_file(content))

    assert error is None
    assert data.to_dict("list") == {"a": ["1", "3"], "b": ["2", "4"]}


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
