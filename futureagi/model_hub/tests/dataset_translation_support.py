"""Shared translation fixtures; register this non-test module with pytest_plugins."""

import uuid
from unittest.mock import Mock

import pytest
from django.apps import apps
from django.urls import resolve

from model_hub.models.develop_dataset import Cell, Dataset
from model_hub.tests.test_dataset_stars import _login_client
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _tenant
from tfc.middleware.workspace_context import clear_workspace_context


def url(dataset):
    return f"/model-hub/datasets/{dataset.id}/translate/"


def records():
    return apps.get_model("model_hub", "DatasetTranslation").objects


def body(actor, **overrides):
    return {
        "row_id": str(actor["rows"][0].id),
        "column_ids": [str(actor["column"].id)],
        "target": "en",
        **overrides,
    }


@pytest.fixture
def actors(settings, monkeypatch):
    # Resolve the existing route before importing translation dependencies.
    resolve(f"/model-hub/datasets/{uuid.uuid4()}/translate/")
    from model_hub.services import dataset_collab_translate as service
    from model_hub.views.dataset_collab_translate import TranslationThrottle

    settings.MIDDLEWARE = [
        *settings.MIDDLEWARE,
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
    ]
    a, b = _tenant("translate-a"), _tenant("translate-b")
    for actor in (a, b):
        actor["dataset"].column_config = {str(actor["column"].id): {"role": "input"}}
        actor["dataset"].column_order = [str(actor["column"].id)]
        Dataset.no_workspace_objects.filter(pk=actor["dataset"].pk).update(
            column_config=actor["dataset"].column_config,
            column_order=actor["dataset"].column_order,
        )
        Cell.no_workspace_objects.filter(pk=actor["cells"][0].pk).update(
            value="Hola, mi pedido no está aquí."
        )
        Cell.no_workspace_objects.filter(pk=actor["cells"][1].pk).update(
            value="Hello, where is my order?"
        )
    provider = Mock(
        side_effect=lambda dataset, model, texts, target: (
            dict.fromkeys(texts, "Hello, my order is not here."),
            0.000123,
        )
    )
    monkeypatch.setattr(service, "translation_model", lambda dataset: "test-model")
    monkeypatch.setattr(service, "run_translation", provider)
    monkeypatch.setattr(TranslationThrottle, "allow_request", lambda *args: True)
    yield a, b, _login_client(a), _login_client(b), provider
    clear_workspace_context()
