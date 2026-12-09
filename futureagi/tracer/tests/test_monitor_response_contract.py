"""Sol 6.2 lens #3482 P2: monitor responses and their published contract carry
configured flags, never delivery credentials; duplicate documents ``definition``."""

import json
from pathlib import Path

import pytest
from django.urls import include, path
from drf_yasg import openapi
from drf_yasg.generators import OpenAPISchemaGenerator

from tracer.tests.test_monitor import get_result
from tracer.tests.test_monitor_secret_masking import FLAGS, SECRETS, secret_monitor  # noqa: F401

CREDENTIALS = set(SECRETS)
CHECKED_IN = Path(__file__).resolve().parents[3] / "api_contracts/openapi/swagger.json"
MONITOR_ROUTES = ("/user-alerts/", "/alerts/")


def _generated():
    generator = OpenAPISchemaGenerator(
        openapi.Info(title="tracer", default_version="v1"),
        patterns=[path("tracer/", include("tracer.urls"))],
    )
    schema = json.loads(json.dumps(generator.get_schema(request=None, public=True)))
    # The checked-in contract is rooted at "/"; normalize to /tracer/... keys.
    prefix = (schema.get("basePath") or "").rstrip("/")
    schema["paths"] = {prefix + key: value for key, value in schema["paths"].items()}
    return schema


def _properties(schema, definitions, seen=None):
    """Every property name reachable from a schema, with each property's type."""
    seen = seen if seen is not None else set()
    found = {}
    if not isinstance(schema, dict):
        return found
    ref = schema.get("$ref")
    if ref:
        name = ref.rsplit("/", 1)[-1]
        if name in seen:
            return found
        seen.add(name)
        return _properties(definitions.get(name, {}), definitions, seen)
    for key, value in (schema.get("properties") or {}).items():
        found.setdefault(key, set()).add((value.get("type"), "$ref" in value))
        for nested, kinds in _properties(value, definitions, seen).items():
            found.setdefault(nested, set()).update(kinds)
    for key in ("items", "additionalProperties"):
        for nested, kinds in _properties(schema.get(key), definitions, seen).items():
            found.setdefault(nested, set()).update(kinds)
    return found


def _monitor_responses(schema):
    for route, item in schema["paths"].items():
        if not route.startswith(tuple("/tracer" + r for r in MONITOR_ROUTES)):
            continue
        for method, operation in item.items():
            if method == "parameters":
                continue
            for code, response in (operation.get("responses") or {}).items():
                if str(code).startswith("2") and isinstance(response, dict) and response.get("schema"):
                    yield f"{method.upper()} {route} {code}", response["schema"]


@pytest.fixture(scope="module", params=["generated", "checked-in"])
def contract(request, django_db_blocker):
    if request.param == "checked-in":
        return json.loads(CHECKED_IN.read_text())
    with django_db_blocker.unblock():
        return _generated()


def test_monitor_response_schemas_omit_credentials(contract):
    leaks = {}
    for label, schema in _monitor_responses(contract):
        found = CREDENTIALS & set(_properties(schema, contract["definitions"]))
        if found:
            leaks[label] = sorted(found)
    assert leaks == {}


def test_monitor_reads_document_boolean_configured_flags(contract):
    definitions = contract["definitions"]
    for label in ("GET /tracer/user-alerts/{id}/details/ 200", "GET /tracer/user-alerts/list_monitors/ 200",
                  "GET /tracer/alerts/{kind}/{alert_id}/ 200"):
        schema = dict(_monitor_responses(contract))[label]
        properties = _properties(schema, definitions)
        for flag in FLAGS.values():
            assert properties.get(flag) == {("boolean", False)}, (label, flag, properties.get(flag))


def test_duplicate_request_documents_definition(contract):
    operation = contract["paths"]["/tracer/user-alerts/duplicate/"]["post"]
    body = next(p["schema"] for p in operation["parameters"] if p["in"] == "body")
    assert "definition" in _properties(body, contract["definitions"])


@pytest.mark.django_db
def test_list_monitors_rows_carry_flags_without_credentials(auth_client, secret_monitor):
    response = auth_client.get("/tracer/user-alerts/list_monitors/")
    assert response.status_code == 200, response.content
    rows = get_result(response)["table"]
    row = next(r for r in rows if r["id"] == str(secret_monitor.id))
    for field, flag in FLAGS.items():
        assert field not in row
        assert row[flag] is True
    assert all(value not in response.content.decode() for value in SECRETS.values())


def test_duplicate_definition_values_are_not_documented_as_strings(contract):
    """A form definition carries numbers, lists, booleans and objects; the
    contract must not restrict its values to strings (runtime validation)."""
    definition = contract["definitions"]["UserAlertMonitorDuplicate"]["properties"]["definition"]
    assert definition.get("type") == "object"
    assert definition.get("additionalProperties", {}).get("type") != "string"


@pytest.mark.django_db
@pytest.mark.parametrize("definition", [["not", "an", "object"], "text", 5])
def test_duplicate_definition_must_be_an_object(auth_client, secret_monitor, definition):
    from tracer.models.monitor import UserAlertMonitor

    before = UserAlertMonitor.objects.count()
    response = auth_client.post(
        "/tracer/user-alerts/duplicate/",
        {"id": str(secret_monitor.id), "name": "Copy", "definition": definition},
        format="json",
    )
    assert response.status_code == 400, response.content
    assert UserAlertMonitor.objects.count() == before
