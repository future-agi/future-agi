"""A catalog provider can declare its key goes as HTTP Basic auth with a fixed
password (``scheme: basic``, ``basicPassword: "X"``): the gateway sends
``Authorization: Basic base64(<key>:X)``. Django applies the same rule at push
and builds the same header for the probe: the password is the catalog's
literal alone, a key Basic cannot carry is refused, and neither the key nor
its base64 form appears in a refusal."""

import base64
import json

import pytest
from structlog.testing import capture_logs

from agentcc.services import connector_catalog_parts as parts
from agentcc.services import mcp_credential_placement as placement

KEY = "fd-test-key-91ac"
URL = "https://acme.example.com/mcp"
REF = "fresh/api-key@1.0.0"


def _provider(**part):
    declared = {
        "in": "header",
        "name": "Authorization",
        "secret": True,
        "scheme": "basic",
        "basicPassword": "X",
        **part,
    }
    declared = {k: v for k, v in declared.items() if v is not None}
    return {
        "app": "fresh",
        "id": "api-key",
        "version": "1.0.0",
        "auth": {"credentialParts": [declared]},
    }


def _catalog(**part):
    return parts.from_providers([_provider(**part)])


def _secret(value=KEY, **extra):
    return {"type": "api_key", "header": "Authorization", "value": value, **extra}


def _b64(text):
    return base64.b64encode(text.encode()).decode()


def _check(secret, catalog):
    return placement.check_catalog_secret(URL, secret, "", REF, catalog)


def test_the_header_is_exactly_basic_base64_key_x():
    catalog = _catalog()
    assert _check(_secret(), catalog) is None
    prefix = placement.authorization_prefix(_secret(), REF, catalog)
    password = placement.authorization_basic_password(_secret(), REF, catalog)
    assert (prefix, password) == ("Basic ", "X")
    assert (
        placement.prefixed_value(prefix, KEY, password) == f"Basic {_b64(KEY + ':X')}"
    )


@pytest.mark.parametrize(
    "key",
    [
        "ab:cd",
        "abcd:",
        "ab\rcd",
        "ab\ncd",
        "ab\r\nX-Injected: 1",
        "ab\x00cd",
        "ab\tcd",
        "ab\x7fcd",
        "ab\x1bcd",
    ],
)
def test_a_key_basic_cannot_carry_is_refused_at_add(key):
    problem = _check(_secret(key), _catalog())
    assert problem is not None and problem[0] == "value"
    assert key not in " ".join(problem)
    with pytest.raises(ValueError) as raised:
        placement.prefixed_value("Basic ", key, "X")
    assert key not in str(raised.value)
    assert _b64(key + ":X") not in str(raised.value)


@pytest.mark.parametrize(
    "part",
    [
        {"basicPassword": "a:b"},
        {"basicPassword": "p" * 17},
        {"basicPassword": "has space"},
        {"basicPassword": None},
        {"name": "X-Api-Key"},
        {"prefix": "Token "},
        {"in": "query"},
        {"scheme": "digest"},
    ],
)
def test_a_declaration_basic_cannot_carry_is_refused(part):
    catalog = _catalog(**part)
    if part.get("name") == "X-Api-Key":
        secret = {"type": "api_key", "header": "X-Api-Key", "value": KEY}
    elif part.get("in") == "query":
        secret = {
            "type": "api_key",
            "in": "query",
            "name": "Authorization",
            "value": KEY,
        }
    else:
        secret = _secret()
    problem = _check(secret, catalog)
    assert problem is not None
    assert placement.authorization_basic_password(secret, REF, catalog) == ""


@pytest.mark.parametrize("key", ["basicPassword", "basic_password", "scheme", "basic"])
def test_a_push_cannot_set_the_password(key):
    catalog = _catalog()
    for secret in (
        _secret(**{key: "Y"}),
        {
            "type": "api_key",
            "in": "header",
            "name": "X-A",
            "value": KEY,
            "parts": [{"in": "header", "name": "X-B", "value": "v", key: "Y"}],
        },
    ):
        problem = _check(secret, catalog)
        assert problem is not None and key in problem[0]
    # the password the header is built with is the catalog's, whatever a push says
    assert (
        placement.authorization_basic_password(_secret(basicPassword="Y"), REF, catalog)
        == "X"
    )


def test_a_bearer_key_is_never_sent_as_basic():
    problem = _check({"type": "bearer", "value": KEY}, _catalog())
    assert problem is not None


def test_a_second_authorization_part_is_refused():
    secret = _secret(parts=[{"in": "header", "name": "Authorization", "value": "k2"}])
    assert _check(secret, _catalog()) is not None


def test_refusals_and_logs_hold_neither_the_key_nor_its_base64():
    forms = [KEY, _b64(f"{KEY}:X"), f"Basic {_b64(KEY + ':X')}"]
    catalog = _catalog()
    seen = []
    with capture_logs() as logs:
        for secret in (_secret(f"{KEY}:"), _secret(KEY, scheme="basic")):
            seen.append(json.dumps(_check(secret, catalog)))
        try:
            placement.prefixed_value("Basic ", f"{KEY}:", "X")
        except ValueError as exc:
            seen.append(str(exc))
    seen.append(json.dumps(logs, default=str))
    for text in seen:
        for form in forms:
            assert form not in text
