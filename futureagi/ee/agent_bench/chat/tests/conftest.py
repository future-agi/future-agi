"""One set of worlds for the tests of this folder: making one takes some seconds.

The tests work on committed rows, as the benchmark does. The rows go before the worker
runs a test of another folder, which would count them.
"""

import datetime

import pytest

ANCHOR = datetime.date(2026, 12, 31)


@pytest.fixture(scope="package")
def worlds(django_db_setup, django_db_blocker):
    from django.conf import settings

    from ee.agent_bench.chat import changes, database
    from ee.agent_bench.chat.run import no_outside_world

    layers = settings.CHANNEL_LAYERS
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}
    }
    with django_db_blocker.unblock(), database.licensed(), no_outside_world():
        database.prepare()
        store = database.Worlds()
        try:
            yield store
        finally:
            store.clear()
            changes.uninstall()
            database.release()
            settings.CHANNEL_LAYERS = layers


@pytest.fixture
def world(worlds):
    return worlds.get(1, ANCHOR)
