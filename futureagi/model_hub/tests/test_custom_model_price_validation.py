"""Offline price contracts and edit handler: real DRF fields/decorators, no services.

Run with --noconftest -c /dev/null to avoid the application's service fixtures.
Only the price-related definitions are compiled from contracts.py: importing its
unrelated dataset/model serializers would require the full Django application.
The production request decorator and error envelope are imported unchanged.
"""
import ast
import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest
from django.conf import settings

if not settings.configured:
    settings.configure(USE_I18N=False, REST_FRAMEWORK={}, DEBUG=False)

from rest_framework import serializers
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

ROOT = Path(__file__).resolve().parents[1]
MODEL_ID = "d0ae91fc-33a9-4f0d-af45-7d3f6d9ed772"
PRICE_FIELDS = ("input_token_cost", "output_token_cost")
CONTRACT_NAMES = (
    "CustomAIModelCreateRequestSerializer",
    "CustomAIModelEditRequestSerializer",
    "CustomAIModelUpdateRequestSerializer",
)


def load_contracts():
    path = ROOT / "serializers/contracts.py"
    tree = ast.parse(path.read_text())
    definitions = {node.name: node for node in tree.body
                   if isinstance(node, (ast.ClassDef, ast.FunctionDef))}
    selected = set(CONTRACT_NAMES)
    pending = list(selected)
    while pending:
        for node in ast.walk(definitions[pending.pop()]):
            if isinstance(node, ast.Name) and node.id in definitions and node.id not in selected:
                selected.add(node.id)
                pending.append(node.id)
    body = [node for node in tree.body
            if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in selected]
    namespace = {"serializers": serializers, "math": math}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


CONTRACTS = load_contracts()


def payload_for(name, **prices):
    if "Create" in name:
        return {"model_provider": "openai", "model_name": "my-model", **prices}
    if "Edit" in name:
        return {"id": MODEL_ID, **prices}
    return prices


@pytest.mark.parametrize("name", CONTRACT_NAMES)
@pytest.mark.parametrize("field", PRICE_FIELDS)
@pytest.mark.parametrize("value", [-1, -0.001, float("nan"), float("inf"), -float("inf"), "NaN", "Infinity", "-Infinity", "1e309"])
def test_prices_reject_negative_and_nonfinite_values(name, field, value):
    serializer = CONTRACTS[name](data=payload_for(name, **{field: value}))
    assert not serializer.is_valid(), (name, field, value)
    message = str(serializer.errors[field][0])
    assert "finite" in message.lower()
    assert "non-negative" in message.lower()


@pytest.mark.parametrize("name", CONTRACT_NAMES)
@pytest.mark.parametrize("field", PRICE_FIELDS)
@pytest.mark.parametrize("value", [0, 0.125, 1000, "2.75"])
def test_prices_accept_zero_and_positive_prices_without_rescaling(name, field, value):
    serializer = CONTRACTS[name](data=payload_for(name, **{field: value}))
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data[field] == float(value)


@pytest.mark.parametrize("name", CONTRACT_NAMES)
def test_optional_prices_keep_existing_omission_and_null_contract(name):
    serializer = CONTRACTS[name](data=payload_for(name))
    assert serializer.is_valid(), serializer.errors
    assert all(field not in serializer.validated_data for field in PRICE_FIELDS)
    serializer = CONTRACTS[name](data=payload_for(name, **dict.fromkeys(PRICE_FIELDS)))
    assert serializer.is_valid(), serializer.errors
    assert all(serializer.validated_data[field] is None for field in PRICE_FIELDS)


def load_handler(class_name, method_name, **dependencies):
    """Compile the unchanged method AND its actual validated_request decorator."""
    path = ROOT / "views/custom_model.py"
    tree = ast.parse(path.read_text())
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name)
    method = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == method_name)
    namespace = {
        **CONTRACTS,
        "validated_request": validated_request,
        "CustomAIModelCreateResponseSerializer": serializers.Serializer,
        "ModelHubStringResultResponseSerializer": serializers.Serializer,
        "MODEL_HUB_ERROR_RESPONSES": {},
        "_invalidate_custom_model_pricing": Mock(),
        **dependencies,
    }
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[method_name]


@pytest.mark.parametrize("class_name,method_name,contract", [
    ("CustomAIModelCreateView", "post", CONTRACT_NAMES[0]),
    ("EditCustomModel", "patch", CONTRACT_NAMES[1]),
])
@pytest.mark.parametrize("field", PRICE_FIELDS)
@pytest.mark.parametrize("value", [-1, "NaN", "Infinity", "-Infinity"])
def test_create_and_edit_return_plain_400_before_database_or_provider_work(class_name, method_name, contract, field, value):
    database = Mock(side_effect=AssertionError("Validation must happen before database access"))
    handler = load_handler(
        class_name, method_name, get_request_organization=database,
        _custom_ai_model_queryset=database,
        submitted_config_not_valid=lambda *_args, **_kwargs: False,
        CustomAIModel=SimpleNamespace(DoesNotExist=LookupError),
        logger=Mock(), get_error_message=lambda _code: "Unable to create model",
    )
    request = SimpleNamespace(method=method_name.upper(), data=payload_for(contract, **{field: value}))
    response = handler(SimpleNamespace(_gm=GeneralMethods(), request=request), request)
    assert response.status_code == 400
    assert isinstance(response.data["message"], str)
    assert "finite" in response.data["message"].lower()
    assert "non-negative" in response.data["message"].lower()
    database.assert_not_called()


def test_cost_only_edit_uses_uuid_id_and_does_not_validate_or_replace_credentials():
    model = SimpleNamespace(organization_id="org", user_model_id="my-model", provider="openai", input_token_cost=9,
                            output_token_cost=8, key_config={"key": "test-placeholder"}, save=Mock())
    queryset = Mock()
    queryset.return_value.get.return_value = model
    provider_validation = Mock(side_effect=AssertionError("Price edits must not call a provider"))
    handler = load_handler("EditCustomModel", "patch", _custom_ai_model_queryset=queryset,
                           submitted_config_not_valid=lambda *_args, **_kwargs: False,
                           validate_model_working=provider_validation)
    request = SimpleNamespace(method="PATCH", data={"id": MODEL_ID, "input_token_cost": 0, "output_token_cost": 4.125})
    response = handler(SimpleNamespace(_gm=GeneralMethods()), request)
    assert response.status_code == 200
    queryset.return_value.get.assert_called_once_with(id=UUID(MODEL_ID))
    assert model.input_token_cost == 0
    assert model.output_token_cost == 4.125
    assert model.user_model_id == "my-model"
    assert model.key_config == {"key": "test-placeholder"}
    provider_validation.assert_not_called()
    model.save.assert_called_once_with()


def test_edit_identifier_contract_rejects_user_model_id_instead_of_uuid_id():
    database = Mock()
    handler = load_handler("EditCustomModel", "patch", _custom_ai_model_queryset=database)
    request = SimpleNamespace(method="PATCH", data={"user_model_id": "my-model", "input_token_cost": 0, "output_token_cost": 1})
    response = handler(SimpleNamespace(_gm=GeneralMethods()), request)
    assert response.status_code == 400
    assert "Unknown field" in str(response.data)
    database.assert_not_called()
