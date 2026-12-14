"""An actor write refuses text the database cannot store, U+0000 included, and saves nothing."""

import json

import pytest

from simulate.tests.test_harness_actors import (
    BASE,
    MANAGER,
    _add,
    _built,
)
from simulate.tests.test_harness_versioning_backfill import (  # noqa: F401 - fixture
    storage as storage,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


NUL = "\x00"

BAD_ACTORS = {
    "private_entry": {**MANAGER, "constraints": {"private": [f"budget{NUL}"]}},
    "nested_key": {**MANAGER, "constraints": {f"pri{NUL}vate": ["budget"]}},
    "top_level_text": {**MANAGER, "goal": f"Approve{NUL} only"},
    "extra_field": {**MANAGER, "notes": {"deep": [{"x": NUL}]}},
}

BAD_CHANGES = {
    "where_value": {
        "trigger": {"kind": "conditional", "collection": "deals", "where": {"a": NUL}}
    },
    "where_key": {
        "trigger": {
            "kind": "conditional",
            "collection": "deals",
            "where": {f"a{NUL}": "b"},
        }
    },
    "fallback_arguments": {"fallback_arguments": {"note": {"deep": [NUL]}}},
}


def _send(auth_client, method, url, body):
    return auth_client.generic(
        method, url, json.dumps(body), content_type="application/json"
    )


def _listed(auth_client, environment):
    body = auth_client.get(f"{BASE}/{environment.id}/actors/").json()
    return body["revision"], body["actors"]


def _target(auth_client, environment, method):
    url = f"{BASE}/{environment.id}/actors/"
    if method == "PUT":
        assert _add(auth_client, environment, MANAGER).status_code == 200
        url += "manager/"
    return url


@pytest.mark.parametrize("method", ["POST", "PUT"])
@pytest.mark.parametrize("name", sorted(BAD_ACTORS))
def test_whole_actor_with_nul_is_refused_and_not_saved(
    method, name, user, workspace, storage, auth_client
):
    environment = _built(user, workspace, f"nul-actor-{method}-{name}")
    url = _target(auth_client, environment, method)
    before = _listed(auth_client, environment)

    response = _send(auth_client, method, url, {"actor": BAD_ACTORS[name]})

    assert response.status_code == 400, response.content
    assert "U+0000" in json.dumps(response.json())
    assert _listed(auth_client, environment) == before


@pytest.mark.parametrize("method", ["POST", "PUT"])
@pytest.mark.parametrize("name", sorted(BAD_CHANGES))
def test_changes_with_nul_are_refused_and_not_saved(
    method, name, user, workspace, storage, auth_client
):
    environment = _built(user, workspace, f"nul-changes-{method}-{name}")
    url = _target(auth_client, environment, method)
    before = _listed(auth_client, environment)

    response = _send(auth_client, method, url, {"changes": BAD_CHANGES[name]})

    assert response.status_code == 400, response.content
    assert "U+0000" in json.dumps(response.json())
    assert _listed(auth_client, environment) == before


def test_ordinary_text_is_still_written(user, workspace, storage, auth_client):
    environment = _built(user, workspace, "nul-actor-control")

    response = _add(auth_client, environment, MANAGER)

    assert response.status_code == 200, response.content
    assert [one["id"] for one in _listed(auth_client, environment)[1]] == ["manager"]
