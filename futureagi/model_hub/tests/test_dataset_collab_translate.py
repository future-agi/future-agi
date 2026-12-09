"""Translation reads are free of inference; explicit writes cache, not edit."""

import json
import uuid
from unittest.mock import Mock

import pytest
from rest_framework.test import APIClient

from accounts.models.workspace import Workspace
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.tests.dataset_translation_support import body, records, url
from model_hub.tests.test_dataset_stars import _login_client, _workspace_actor
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytest_plugins = ["model_hub.tests.dataset_translation_support"]
pytestmark = pytest.mark.django_db
LANGUAGES = [
    ("en", "English"),
    ("es", "Spanish"),
    ("fr", "French"),
    ("de", "German"),
    ("ja", "Japanese"),
    ("zh", "Chinese"),
    ("pt", "Portuguese"),
    ("it", "Italian"),
    ("nl", "Dutch"),
    ("ko", "Korean"),
    ("hi", "Hindi"),
    ("hi-Latn", "Hinglish"),
    ("ar", "Arabic"),
]


def test_metadata_has_exact_fields_without_inference(actors):
    a, _, client, _, provider = actors
    response = client.get(url(a["dataset"]), {"row_id": a["rows"][0].id})
    assert response.status_code == 200, response.content
    assert response.json() == {
        "status": True,
        "result": {
            "statistics_included": True,
            "limits": {"max_fields": 16, "max_characters": 12000},
            "dataset_language": "en",
            "dataset_language_name": "English",
            "other_language_rows": {"count": 1, "row_ids": [str(a["rows"][0].id)]},
            "languages": [{"code": code, "name": name} for code, name in LANGUAGES],
            "model": "test-model",
            "row_id": str(a["rows"][0].id),
            "fields": [
                {
                    "column_id": str(a["column"].id),
                    "name": "question",
                    "role": "input",
                    "language": "es",
                    "language_name": "Spanish",
                    "character_count": len("Hola, mi pedido no está aquí."),
                    "available": [code for code, _ in LANGUAGES if code != "es"],
                }
            ],
        },
    }
    dataset_read = client.get(url(a["dataset"]))
    assert dataset_read.status_code == 200
    assert dataset_read.json()["result"] == {
        key: value
        for key, value in response.json()["result"].items()
        if key != "row_id"
    } | {"fields": []}
    provider.assert_not_called()
    assert records().count() == 0


def test_translation_persists_and_source_is_unchanged(actors):
    a, _, client, _, provider = actors
    first = client.post(url(a["dataset"]), body(a), format="json")
    assert first.status_code == 200, first.content
    expected = {
        "target": "en",
        "target_name": "English",
        "model": "test-model",
        "translations": [
            {
                "column_id": str(a["column"].id),
                "name": "question",
                "source_language": "es",
                "text": "Hello, my order is not here.",
                "cached": False,
            }
        ],
        "cost_usd": 0.000123,
    }
    assert first.json() == {"status": True, "result": expected}
    saved = records().get(dataset=a["dataset"])
    assert (saved.text, saved.target, saved.source_language, saved.model) == (
        "Hello, my order is not here.",
        "en",
        "es",
        "test-model",
    )
    expected["translations"][0]["cached"] = True
    expected["cost_usd"] = 0
    second = _login_client(a).post(url(a["dataset"]), body(a), format="json")
    assert second.status_code == 200, second.content
    assert second.json() == {"status": True, "result": expected}
    assert provider.call_count == 1
    assert provider.call_args.args == (
        a["dataset"],
        "test-model",
        {str(a["column"].id): "Hola, mi pedido no está aquí."},
        "en",
    )
    a["cells"][0].refresh_from_db()
    assert a["cells"][0].value == "Hola, mi pedido no está aquí."


def test_source_and_model_changes_invalidate_cache(actors, monkeypatch):
    a, _, client, _, provider = actors
    assert client.post(url(a["dataset"]), body(a), format="json").status_code == 200
    Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(
        value="Hola, mi pedido no está listo."
    )
    response = client.post(url(a["dataset"]), body(a), format="json")
    assert response.status_code == 200
    assert response.json()["result"]["translations"][0]["cached"] is False
    monkeypatch.setattr(
        "model_hub.services.dataset_collab_translate.translation_model",
        lambda dataset: "new-model",
    )
    response = client.post(url(a["dataset"]), body(a), format="json")
    assert response.status_code == 200
    assert response.json()["result"]["model"] == "new-model"
    assert provider.call_count == 3
    assert records().count() == 3


@pytest.mark.parametrize("method", ["get", "post"])
def test_other_tenant_dataset_is_not_found(actors, method):
    a, b, client, other, provider = actors
    own = client.get(url(a["dataset"]))
    assert own.status_code == 200
    assert other.get(url(b["dataset"])).status_code == 200
    response = getattr(other, method)(
        url(a["dataset"]), body(a) if method == "post" else {}, format="json"
    )
    assert response.status_code == 404
    assert response.json() == {"status": False, "result": "Dataset not found"}
    provider.assert_not_called()
    assert records().count() == 0


def test_sibling_workspace_and_deleted_records_are_refused(actors):
    a, b, client, _, provider = actors
    clear_workspace_context()
    workspace = Workspace.objects.create(
        name="Translation sibling", organization=a["org"], created_by=a["user"]
    )
    sibling = Dataset.no_workspace_objects.create(
        name="Sibling", organization=a["org"], workspace=workspace
    )
    for dataset in (sibling, b["dataset"]):
        assert client.get(url(dataset)).status_code == 404
        assert client.post(url(dataset), body(a), format="json").status_code == 404
    foreign_row = client.post(
        url(a["dataset"]), body(a, row_id=str(b["rows"][0].id)), format="json"
    )
    assert foreign_row.status_code == 404
    assert foreign_row.json() == {"status": False, "result": "Row not found"}
    Row.no_workspace_objects.filter(pk=a["rows"][0].pk).update(deleted=True)
    assert client.get(url(a["dataset"]), {"row_id": a["rows"][0].id}).status_code == 404
    assert client.post(url(a["dataset"]), body(a), format="json").status_code == 404
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(deleted=True)
    assert client.get(url(a["dataset"])).status_code == 404
    provider.assert_not_called()


def test_viewer_can_read_but_cannot_translate(actors):
    a, _, _, _, provider = actors
    viewer = _workspace_actor(a, OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER)
    client = _login_client(viewer)
    assert client.get(url(a["dataset"])).status_code == 200
    response = client.post(url(a["dataset"]), body(a), format="json")
    assert response.status_code == 403
    assert "Write access denied to this workspace" in response.content.decode()
    provider.assert_not_called()
    assert records().count() == 0


@pytest.mark.parametrize("method", ["get", "post"])
def test_anonymous_is_refused(actors, method):
    a, _, _, _, provider = actors
    response = getattr(APIClient(), method)(url(a["dataset"]), body(a), format="json")
    assert response.status_code == 401
    provider.assert_not_called()


@pytest.mark.parametrize(
    "patch, status, message",
    [
        ({"target": "zz"}, 422, "Unknown language: zz"),
        ({"target": "es"}, 422, "question can't be translated to Spanish."),
        ({"column_ids": []}, 400, "Pick at least one text field"),
    ],
)
def test_prototype_validation_messages(actors, patch, status, message):
    a, _, client, _, provider = actors
    response = client.post(url(a["dataset"]), body(a, **patch), format="json")
    assert response.status_code == status
    assert response.json() == {"status": False, "result": message}
    provider.assert_not_called()
    assert records().count() == 0


@pytest.mark.parametrize(
    "patch",
    [
        {"unexpected": True},
        {"model": "other"},
        {"row_id": "invalid"},
        {"column_ids": "not-a-list"},
        {"column_ids": [str(uuid.uuid4())] * 17},
    ],
)
def test_invalid_requests_do_not_invoke_provider(actors, patch):
    a, _, client, _, provider = actors
    response = client.post(url(a["dataset"]), body(a, **patch), format="json")
    assert response.status_code == 400
    provider.assert_not_called()
    assert records().count() == 0


def test_blank_and_foreign_columns_are_not_translated(actors):
    a, b, client, _, provider = actors
    response = client.post(
        url(a["dataset"]), body(a, column_ids=[str(b["column"].id)]), format="json"
    )
    assert response.status_code == 400
    assert response.json()["result"] == "Pick at least one text field"
    Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(value=" ")
    response = client.post(url(a["dataset"]), body(a), format="json")
    assert response.status_code == 422
    assert response.json()["result"] == "question can't be translated to English."
    provider.assert_not_called()


def test_all_fields_are_validated_before_inference(actors):
    a, _, client, _, provider = actors
    column = Column.no_workspace_objects.create(
        dataset=a["dataset"], name="empty", source="OTHERS", data_type="text"
    )
    response = client.post(
        url(a["dataset"]),
        body(a, column_ids=[str(a["column"].id), str(column.id)]),
        format="json",
    )
    assert response.status_code == 422
    assert response.json()["result"] == "empty can't be translated to English."
    provider.assert_not_called()
    assert records().count() == 0


def test_input_limit_refuses_before_inference(actors):
    a, _, client, _, provider = actors
    Cell.no_workspace_objects.filter(pk=a["cells"][0].pk).update(value="hola " * 3000)
    response = client.post(url(a["dataset"]), body(a), format="json")
    assert response.status_code == 413
    assert response.json()["result"] == "Translation text exceeds 12000 characters."
    provider.assert_not_called()


def test_missing_model_has_no_side_effects(actors, monkeypatch):
    a, _, client, _, provider = actors
    monkeypatch.setattr(
        "model_hub.services.dataset_collab_translate.translation_model",
        lambda dataset: None,
    )
    response = client.post(url(a["dataset"]), body(a), format="json")
    assert response.status_code == 503
    assert response.json()["result"] == "No translation model is available."
    provider.assert_not_called()
    assert records().count() == 0


def test_upstream_failure_is_sanitized_and_not_cached(actors):
    a, _, client, _, provider = actors
    provider.side_effect = RuntimeError("private upstream details")
    response = client.post(url(a["dataset"]), body(a), format="json")
    assert response.status_code == 502
    assert response.json()["result"] == "Translation failed. Please try again."
    assert records().count() == 0


def test_provider_adapter_uses_scoped_runner_and_bounded_output(actors, monkeypatch):
    a, _, _, _, _ = actors
    from model_hub.services.dataset_collab_translate import _run_translation

    runner = Mock()
    runner.return_value.litellm_response.return_value = (
        json.dumps({"field": "Hello"}),
        {"metadata": {"cost": {"total_cost": 0.000123}}},
    )
    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.litellm_response.RunPrompt", runner
    )
    assert _run_translation(a["dataset"], "test-model", {"field": "Hola"}, "en") == (
        {"field": "Hello"},
        0.000123,
    )
    options = runner.call_args.kwargs
    assert options["organization_id"] == str(a["org"].id)
    assert options["workspace_id"] == str(a["workspace"].id)
    assert options["model"] == "test-model"
    assert options["max_tokens"] == 8192
    assert options["temperature"] == 0
    assert options["tools"] is None
    assert json.loads(options["messages"][1]["content"]) == {
        "target": "English",
        "fields": {"field": "Hola"},
    }
    runner.return_value.litellm_response.assert_called_once_with(streaming=False)


@pytest.mark.parametrize("output", ["no json", "[]", "{}", '{"field": ""}'])
def test_provider_adapter_rejects_malformed_answers(actors, monkeypatch, output):
    a, _, _, _, _ = actors
    from model_hub.services.dataset_collab_translate import _run_translation

    runner = Mock()
    runner.return_value.litellm_response.return_value = (output, {})
    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.litellm_response.RunPrompt", runner
    )
    with pytest.raises(ValueError):
        _run_translation(a["dataset"], "test-model", {"field": "Hola"}, "en")


@pytest.mark.parametrize("query", [{"unknown": "value"}, {"row_id": "invalid"}])
def test_metadata_rejects_invalid_query(actors, query):
    a, _, client, _, provider = actors
    response = client.get(url(a["dataset"]), query)
    assert response.status_code == 400
    provider.assert_not_called()


@pytest.mark.parametrize("selector", ["uuid", "ordinal"])
def test_historical_row_read_has_no_translation_fields(actors, selector):
    a, _, client, _, provider = actors
    from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem

    version = DatasetVersion.no_workspace_objects.create(dataset=a["dataset"])
    DatasetVersionItem.no_workspace_objects.create(
        dataset_version=version, legacy_row=a["rows"][0], input={"question": "Hola"}
    )
    Row.no_workspace_objects.filter(pk=a["rows"][0].pk).update(deleted=True)
    response = client.get(
        url(a["dataset"]),
        {
            "row_id": str(a["rows"][0].id),
            "version": str(version.id) if selector == "uuid" else "1",
        },
    )
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["fields"] == []
    assert result["row_id"] == str(a["rows"][0].id)
    assert result["read_only"] == (
        "Row 1 is not in the latest version, so it has no translation."
    )
    assert result["other_language_rows"] == {"count": 0, "row_ids": []}
    assert client.post(url(a["dataset"]), body(a), format="json").status_code == 404
    provider.assert_not_called()


def test_throttle_refuses_post_without_blocking_metadata(actors, monkeypatch):
    a, _, client, _, provider = actors
    from model_hub.views.dataset_collab_translate import TranslationThrottle

    monkeypatch.setattr(TranslationThrottle, "allow_request", lambda *args: False)
    monkeypatch.setattr(TranslationThrottle, "wait", lambda self: 7)
    assert client.get(url(a["dataset"])).status_code == 200
    response = client.post(url(a["dataset"]), body(a), format="json")
    assert response.status_code == 429
    assert response["Retry-After"] == "7"
    provider.assert_not_called()
    assert records().count() == 0


def test_metadata_empty_dataset_is_explicit(actors):
    a, _, client, _, provider = actors
    Row.no_workspace_objects.filter(dataset=a["dataset"]).update(deleted=True)
    response = client.get(url(a["dataset"]))
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["dataset_language"] is None
    assert result["dataset_language_name"] is None
    assert result["fields"] == []
    assert result["other_language_rows"] == {"count": 0, "row_ids": []}
    provider.assert_not_called()


def test_metadata_uses_canonical_roles_and_display_order(actors):
    a, _, client, _, provider = actors
    extra = [
        Column.no_workspace_objects.create(
            dataset=a["dataset"],
            name=name,
            source="OTHERS",
            data_type="text",
            metadata={"role": "input"},
        )
        for name in ("expected", "metadata")
    ]
    Cell.no_workspace_objects.bulk_create(
        [
            Cell(dataset=a["dataset"], row=row, column=column, value="注文")
            for row in a["rows"]
            for column in extra
        ]
    )
    config = {str(column.id): {"role": column.name} for column in extra}
    config[str(a["column"].id)] = {"role": "input"}
    order = [str(column.id) for column in [*extra, a["column"]]]
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(
        column_config=config,
        column_order=order,
    )
    Column.no_workspace_objects.filter(pk=a["column"].pk).update(
        metadata={"role": "expected"}
    )
    response = client.get(url(a["dataset"]), {"row_id": a["rows"][0].id})
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert [field["column_id"] for field in result["fields"]] == order
    assert [field["role"] for field in result["fields"]] == [
        "expected",
        "metadata",
        "input",
    ]
    assert result["dataset_language"] == "en"
    assert result["other_language_rows"] == {
        "count": 1,
        "row_ids": [str(a["rows"][0].id)],
    }
    provider.assert_not_called()


def test_first_detectable_input_follows_dataset_column_order(actors):
    a, _, client, _, provider = actors
    second = Column.no_workspace_objects.create(
        dataset=a["dataset"], name="alternate", source="OTHERS", data_type="text"
    )
    Cell.no_workspace_objects.bulk_create(
        [
            Cell(dataset=a["dataset"], row=row, column=second, value="注文です")
            for row in a["rows"]
        ]
    )
    config = {str(column.id): {"role": "input"} for column in [a["column"], second]}
    for order, language, ids in [
        ([second, a["column"]], "ja", []),
        ([a["column"], second], "en", [str(a["rows"][0].id)]),
    ]:
        Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(
            column_config=config,
            column_order=[str(column.id) for column in order],
        )
        response = client.get(url(a["dataset"]))
        assert response.status_code == 200, response.content
        assert response.json()["result"]["dataset_language"] == language
        assert response.json()["result"]["other_language_rows"] == {
            "count": len(ids),
            "row_ids": ids,
        }
    provider.assert_not_called()


@pytest.mark.parametrize("config", [{}, {"role": None}, {"role": "none"}, None])
def test_cleared_role_is_not_an_implicit_input(actors, config):
    a, _, client, _, provider = actors
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(
        column_config={str(a["column"].id): config},
    )
    Column.no_workspace_objects.filter(pk=a["column"].pk).update(
        metadata={"role": "input"},
    )
    response = client.get(url(a["dataset"]), {"row_id": a["rows"][0].id})
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["fields"][0]["role"] is None
    assert result["fields"][0]["available"] == [
        code for code, _ in LANGUAGES if code != "es"
    ]
    assert result["dataset_language"] is None
    assert result["other_language_rows"] == {"count": 0, "row_ids": []}
    provider.assert_not_called()


@pytest.mark.parametrize(
    "row_count, column_count, repeats",
    [
        (10000, 1, 1),
        (1000, 101, 1),
        (201, 1, 1667),
        (2, 129, 1),
    ],
    ids=["many-rows", "many-cells", "long-dataset", "many-fields"],
)
def test_selected_row_survives_large_surrounding_dataset(
    actors,
    monkeypatch,
    row_count,
    column_count,
    repeats,
):
    a, _, client, _, provider = actors
    from model_hub.services import dataset_collab_translate as service

    rows = Row.no_workspace_objects.bulk_create(
        [Row(dataset=a["dataset"], order=index + 2) for index in range(row_count)],
        batch_size=500,
    )
    columns = [
        a["column"],
        *Column.no_workspace_objects.bulk_create(
            [
                Column(
                    dataset=a["dataset"],
                    name=f"extra-{index}",
                    source="OTHERS",
                    data_type="text",
                )
                for index in range(column_count - 1)
            ]
        ),
    ]
    for start in range(0, len(rows), 100):
        Cell.no_workspace_objects.bulk_create(
            [
                Cell(
                    dataset=a["dataset"],
                    row=row,
                    column=column,
                    value=("注文 " if row.id == rows[-1].id else "")
                    + "hello " * repeats,
                )
                for row in rows[start : start + 100]
                for column in columns
            ],
            batch_size=500,
        )
    # A selected-row metadata read must not even start the aggregate scan.
    with monkeypatch.context() as scoped:
        aggregate = Mock(side_effect=AssertionError("Unexpected aggregate scan"))
        scoped.setattr(service, "language_statistics", aggregate)
        response = client.get(
            url(a["dataset"]),
            {
                "row_id": a["rows"][0].id,
                "include_statistics": "false",
            },
        )
        assert response.status_code == 200, response.content
        assert response.json()["result"]["statistics_included"] is False
        assert response.json()["result"]["fields"][0]["available"] == [
            code for code, _ in LANGUAGES if code != "es"
        ]
        aggregate.assert_not_called()
    # The complete read also succeeds and accounts for the last row, not a sample.
    response = client.get(url(a["dataset"]), {"row_id": a["rows"][0].id})
    assert response.status_code == 200, response.content
    assert response.json()["result"]["statistics_included"] is True
    assert response.json()["result"]["dataset_language"] == "en"
    assert response.json()["result"]["other_language_rows"] == {
        "count": 2,
        "row_ids": [str(a["rows"][0].id), str(rows[-1].id)],
    }
    provider.assert_not_called()
    translated = client.post(url(a["dataset"]), body(a), format="json")
    assert translated.status_code == 200, translated.content
    assert translated.json()["result"]["translations"][0]["text"] == (
        "Hello, my order is not here."
    )
    assert provider.call_count == 1


def test_aggregate_detection_reads_beyond_selected_text_limit(actors):
    a, _, client, _, provider = actors
    Cell.no_workspace_objects.filter(pk=a["cells"][1].pk).update(
        value=" " * 12001 + "注文"
    )
    response = client.get(url(a["dataset"]))
    assert response.status_code == 200, response.content
    assert response.json()["result"]["dataset_language"] == "es"
    assert response.json()["result"]["other_language_rows"] == {
        "count": 1,
        "row_ids": [str(a["rows"][1].id)],
    }
    provider.assert_not_called()


def test_duplicate_source_uses_one_canonical_persisted_translation(actors):
    a, _, client, _, provider = actors
    second = Column.no_workspace_objects.create(
        dataset=a["dataset"], name="same source", source="OTHERS", data_type="text"
    )
    Cell.no_workspace_objects.create(
        dataset=a["dataset"],
        row=a["rows"][0],
        column=second,
        value="Hola, mi pedido no está aquí.",
    )
    # Distinct field IDs would yield distinct valid translations if not deduplicated.
    provider.side_effect = lambda dataset, model, texts, target: (
        {key: f"English translation for {key}" for key in texts},
        0.000123,
    )
    ids = [str(a["column"].id), str(second.id)]
    first = client.post(url(a["dataset"]), body(a, column_ids=ids), format="json")
    assert first.status_code == 200, first.content
    canonical = f"English translation for {ids[0]}"
    expected = [
        {
            "column_id": key,
            "name": name,
            "source_language": "es",
            "text": canonical,
            "cached": False,
        }
        for key, name in zip(ids, ["question", "same source"], strict=True)
    ]
    assert first.json()["result"]["translations"] == expected
    assert records().filter(dataset=a["dataset"]).count() == 1
    assert records().get(dataset=a["dataset"]).text == canonical
    assert provider.call_args.args[2] == {ids[0]: "Hola, mi pedido no está aquí."}
    second_read = client.post(url(a["dataset"]), body(a, column_ids=ids), format="json")
    assert second_read.status_code == 200, second_read.content
    assert second_read.json()["result"]["translations"] == [
        {**item, "cached": True} for item in expected
    ]
    assert second_read.json()["result"]["cost_usd"] == 0
    assert provider.call_count == 1


def test_response_uses_record_returned_by_persistence(actors, monkeypatch):
    a, _, client, _, provider = actors
    manager = records()
    persist = manager.get_or_create

    def canonical_record(**kwargs):
        kwargs["defaults"]["text"] = "Canonical stored translation"
        return persist(**kwargs)

    monkeypatch.setattr(manager, "get_or_create", canonical_record)
    first = client.post(url(a["dataset"]), body(a), format="json")
    assert first.status_code == 200, first.content
    assert first.json()["result"]["translations"][0]["text"] == (
        "Canonical stored translation"
    )
    second = client.post(url(a["dataset"]), body(a), format="json")
    assert second.status_code == 200, second.content
    assert second.json()["result"]["translations"][0]["text"] == (
        "Canonical stored translation"
    )
    assert provider.call_count == 1
