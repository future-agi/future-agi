"""Regression tests for disabling hard-delete actions on core Django admin models."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from django.contrib import admin
from django.test import RequestFactory

import accounts.admin  # noqa: F401
import ee.usage.admin  # noqa: F401
import model_hub.admin  # noqa: F401
from accounts.models import Organization, User, Workspace
from ee.usage.models.usage import APICallLog, APICallType
from model_hub.models.develop import DevelopAI
from model_hub.models.develop_annotations import Annotations, AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, KnowledgeBaseFile
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.kb import KnowledgeBase
from model_hub.models.prompt_label import PromptLabel

PROTECTED_MODELS = [
    Organization,
    User,
    Workspace,
    Dataset,
    KnowledgeBase,
    KnowledgeBaseFile,
    DevelopAI,
    Annotations,
    AnnotationsLabels,
    EvalTemplate,
    PromptLabel,
    APICallType,
    APICallLog,
]


def _superuser_request():
    request = RequestFactory().get("/admin/")
    request.user = SimpleNamespace(
        is_active=True,
        is_staff=True,
        is_superuser=True,
        has_perm=lambda *args, **kwargs: True,
    )
    return request


@pytest.mark.parametrize("model", PROTECTED_MODELS, ids=lambda m: m.__name__)
def test_admin_disables_single_and_bulk_delete(model):
    model_admin = admin.site._registry[model]
    request = _superuser_request()

    assert model_admin.has_delete_permission(request) is False
    assert model_admin.has_delete_permission(request, obj=MagicMock()) is False
    assert "delete_selected" not in model_admin.get_actions(request)
