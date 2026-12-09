"""Transform reader compatibility, admission refusals and persisted defaults."""

import json
from io import BytesIO

import pytest

from model_hub.models.develop_dataset import Dataset
from model_hub.services import file_import_admission as admission
from model_hub.tests.test_upload_previewed_json_admission import (
    _post,
)
from model_hub.tests.test_upload_previewed_json_admission import (
    switch as switch,
)
from model_hub.tests.test_upload_previewed_json_admission import (
    upload_route as upload_route,
)


@pytest.mark.parametrize("delimiter", [",", "\t", ";", "|"])
def test_transformed_csv_keeps_text_and_multiline_values(delimiter):
    from model_hub.services.file_import_transforms import read_csv_import

    content = (
        f"id{delimiter}payload{delimiter}note\n\n"
        f'007{delimiter}"{{""ok"":true}}"{delimiter}"first\nsecond"\n'
    )
    imported = read_csv_import(
        BytesIO(content.encode()), {"flatten": True, "parse_json": True}
    )
    assert imported.frame.columns.tolist() == ["id", "payload.ok", "note"]
    assert imported.frame.values.tolist() == [["007", "true", "first\nsecond"]]


def test_csv_header_order_survives_container_decoding():
    from model_hub.services.file_import_transforms import read_csv_import

    imported = read_csv_import(
        BytesIO(b'10,2,payload\nten,two,"[1]"\n'), {"parse_json": True}
    )
    assert imported.frame.columns.tolist() == ["10", "2", "payload"]
    assert imported.frame.values.tolist() == [["ten", "two", [1]]]


def test_csv_headers_that_repeat_after_trimming_are_refused():
    from model_hub.services.file_import_transforms import read_csv_import

    with pytest.raises(ValueError, match="Column"):
        read_csv_import(BytesIO(b"a, a\nfirst,last\n"), {"flatten": True})


@pytest.mark.django_db
@pytest.mark.parametrize("options", [None, {}, {"flatten": False}])
def test_default_options_are_persisted(auth_client, switch, upload_route, options):
    switch(True)
    extra = {} if options is None else {"import_options": json.dumps(options)}
    response = _post(
        auth_client, "Default transforms", "records.json", '[{"id":"007"}]', extra
    )
    assert response.status_code == 200, response.content
    dataset = Dataset.no_workspace_objects.get(
        id=response.json()["result"]["dataset_id"]
    )
    assert dataset.dataset_config["file_import_options"] == {
        "flatten": False,
        "parse_json": False,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "filename,source,enabled",
    [
        ("records.xlsx", "build", True),
        ("records.xls", "build", True),
        ("records.json", "sdk", True),
        ("records.csv", "build", False),
        ("records.json", "build", False),
    ],
)
def test_enabled_options_require_supported_admission(
    auth_client, switch, upload_route, filename, source, enabled
):
    switch(enabled)
    before = Dataset.no_workspace_objects.count()
    response = _post(
        auth_client,
        "Unsupported transforms",
        filename,
        '[{"id":"007"}]',
        {"source": source, "import_options": json.dumps({"flatten": True})},
    )
    assert response.status_code == 400
    assert Dataset.no_workspace_objects.count() == before
    assert upload_route == []


def test_worker_refuses_options_without_a_matching_admission(switch):
    switch(True)
    reader, error = admission.worker_reader(
        {"file_import_options": {"flatten": True, "parse_json": False}}
    )
    assert reader is None
    assert error
