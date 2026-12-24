"""A new publisher picture has a new address, so nobody keeps seeing the old one."""

from __future__ import annotations

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from omega_hub.tests.helpers import make_person, session_client

pytestmark = pytest.mark.django_db

PNG = b"\x89PNG\r\n\x1a\n"


def _upload(client, data: bytes) -> str:
    answer = client.post(
        "/omega-hub/v1/publishers/picture-maker/avatar",
        {"avatar": SimpleUploadedFile("new.png", data, content_type="image/png")},
        format="multipart",
    )
    assert answer.status_code == 200, answer.content
    return answer.json()["avatarUrl"]


def test_a_new_picture_has_a_new_address():
    client = session_client(make_person("picture"))
    created = client.post(
        "/omega-hub/v1/publishers",
        {"handle": "picture-maker", "kind": "user", "displayName": "Picture maker"},
        format="json",
    )
    assert created.status_code in (200, 201), created.content
    assert created.json()["avatarUrl"] is None

    first = _upload(client, PNG + b"one")
    second = _upload(client, PNG + b"two")
    assert first != second
    # Both addresses are the same route; the newest one is what every shape names.
    assert first.split("?")[0] == second.split("?")[0]
    assert client.get("/omega-hub/v1/me").json()["publishers"][0]["avatarUrl"] == second
    path = second[second.index("/omega-hub/v1/") :]
    assert client.get(path).content == PNG + b"two"
