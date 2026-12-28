"""The gateway gets the mark of the Redis that holds the usage pauses, and nothing else."""

import re
from unittest.mock import patch

import pytest
import redis
from rest_framework.test import APIClient

from agentcc.services import usage_state

ADMIN_TOKEN = "0123456789abcdef0123456789abcdef"
BULK_URL = "/agentcc/org-configs/bulk/"


class _Redis:
    """One database, shared by every worker."""

    def __init__(self):
        self.keys = {}

    def set(self, key, value, nx=False):
        if not (nx and key in self.keys):
            self.keys[key] = value

    def get(self, key):
        return self.keys.get(key)


class _Away(_Redis):
    def set(self, key, value, nx=False):
        raise redis.ConnectionError("redis.internal:6379 refused")


@pytest.fixture
def store(settings):
    settings.USAGE_EVENTS_ENABLED = True
    store = _Redis()
    with patch.object(usage_state, "_redis", lambda: store):
        yield store


def test_every_worker_sends_the_mark_that_is_stored(store):
    first = usage_state.usage_state_mark()

    assert re.fullmatch(r"[0-9a-f]{32}", first)
    assert store.keys == {usage_state.MARK_KEY: first}
    assert usage_state.usage_state_mark() == first

    store.keys.clear()  # the Redis was emptied
    assert usage_state.usage_state_mark() not in (None, first)


def test_no_mark_where_no_usage_is_counted_or_redis_is_away(store, settings):
    with patch.object(usage_state, "_redis", _Away):
        assert usage_state.usage_state_mark() is None
    settings.USAGE_EVENTS_ENABLED = False
    assert usage_state.usage_state_mark() is None
    assert store.keys == {}


@pytest.mark.django_db
@pytest.mark.parametrize("params", [{}, {"limit": 5}])
def test_both_forms_of_the_bulk_answer_carry_it_in_a_header_only(store, params):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {ADMIN_TOKEN}")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN):
        response = client.get(BULK_URL, params)
        anonymous = APIClient().get(BULK_URL, params)
        with patch.object(usage_state, "_redis", _Away):
            without_redis = client.get(BULK_URL, params)

    assert response.status_code == 200
    assert response[usage_state.HEADER] == store.keys[usage_state.MARK_KEY]
    assert set(response.json()) == {"status", "result", "unbuilt_org_ids"}
    assert usage_state.HEADER not in anonymous
    # The gateway gets its org configs also while that Redis is away.
    assert without_redis.status_code == 200
    assert without_redis.json() == response.json()
    assert usage_state.HEADER not in without_redis
