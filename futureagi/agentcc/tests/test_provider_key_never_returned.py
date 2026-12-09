# ruff: noqa: F811
"""No API answer returns the full saved provider key, or its first 8+ chars
beyond the public prefix the hint shows."""

import json

import pytest

from agentcc.tests.test_provider_key_hint import (  # noqa: F401
    CREDENTIALS,
    GATEWAY,
    create,
    gateway,
    member_client,
    row,
)

pytestmark = pytest.mark.django_db

# 40+ characters, synthetic.
FULL = "sk-proj-" + "Hq7wE2tY9uI4oP6aS1dF3gJ5kL8zX0cV" + "b7n6"
NEW_FULL = "sk-proj-" + "Mm3nB5vC7xZ9aS2dF4gH6jK8lQ1wE0rT" + "y5u4"
# Past the public prefix "sk-proj-": the secret body's first 8 characters.
BODY_HEAD = FULL[8:16]
NEW_BODY_HEAD = NEW_FULL[8:16]


def assert_absent(response, *keys):
    text = json.dumps(response.json())
    for key in keys:
        assert key not in text
        assert key[8:16] not in text
        assert key[:16] not in text


def test_create_answer_has_no_full_key(auth_client, gateway):
    response = create(auth_client, key=FULL)
    assert len(FULL) >= 40
    assert_absent(response, FULL)


def test_list_and_retrieve_have_no_full_key(auth_client, gateway):
    create(auth_client, key=FULL)
    listing = auth_client.get(CREDENTIALS)
    assert listing.status_code == 200
    assert_absent(listing, FULL)
    detail = auth_client.get(f"{CREDENTIALS}{row().pk}/")
    assert detail.status_code == 200
    assert_absent(detail, FULL)


def test_partial_update_has_no_full_key(auth_client, gateway):
    create(auth_client, key=FULL)
    response = auth_client.patch(
        f"{CREDENTIALS}{row().pk}/", {"display_name": "Renamed"}, format="json"
    )
    assert response.status_code == 200, response.json()
    assert_absent(response, FULL)


def test_rotate_answer_has_neither_old_nor_new_key(auth_client, gateway):
    create(auth_client, key=FULL)
    response = auth_client.post(
        f"{CREDENTIALS}{row().pk}/rotate/",
        {"credentials": {"api_key": NEW_FULL}},
        format="json",
    )
    assert response.status_code == 200, response.json()
    assert_absent(response, FULL, NEW_FULL)


def test_config_read_has_no_full_key_for_admin_or_member(
    auth_client, member_client, gateway
):
    create(auth_client, key=FULL)
    for client in (auth_client, member_client):
        response = client.get(f"{GATEWAY}/config/")
        assert response.status_code == 200, response.json()
        assert_absent(response, FULL)
    hint = auth_client.get(f"{GATEWAY}/config/").json()["result"]["providers"][
        "openai"
    ]["key_hint"]
    assert hint["fragment"] == "sk-proj-…b7n6"
