"""The blocklist and the registry export are kept for five minutes. A change that a maintainer saved
shows on both at once, also when somebody read them while it was being saved."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connection, transaction

from omega_hub.models import Entry
from omega_hub.services import blocklist, export, moderation
from omega_hub.tests.flows import publish

# The list, the service that makes it and its function, and whether a removed entry is on it.
LISTS = [
    ("export", export, "build", False),
    ("blocklist", blocklist, "build_document", True),
]


def _on(client, name) -> bool:
    entries = client.get(f"/omega-hub/v1/{name}").json()["entries"]
    return "future-agi/first-agent" in [entry["ref"] for entry in entries]


def _remove(world):
    entry = Entry.objects.get(name="first-agent")
    moderation.remove_entry(world.maint_b.user, entry, "breaks Hub rules", "Spam.")


@pytest.mark.django_db(transaction=True)
def test_a_reader_during_the_removal_does_not_keep_the_old_lists(world):
    publish(world, "first-agent")

    def read():
        try:
            return _on(world.a, "export"), _on(world.a, "blocklist")
        finally:
            connection.close()

    with transaction.atomic(), ThreadPoolExecutor(1) as another_request:
        _remove(world)
        # Not saved yet, so the other request rightly gets the old lists.
        assert another_request.submit(read).result(timeout=60) == (True, False)
    assert (_on(world.c, "export"), _on(world.c, "blocklist")) == (False, True)


@pytest.mark.django_db
@pytest.mark.parametrize(("name", "service", "function", "removed_is_on"), LISTS)
def test_a_list_begun_before_the_removal_is_not_kept(
    world, monkeypatch, name, service, function, removed_is_on
):
    publish(world, "first-agent")
    build = getattr(service, function)

    def slow_build():
        old = build()
        monkeypatch.setattr(service, function, build)
        _remove(world)
        return old

    monkeypatch.setattr(service, function, slow_build)
    assert _on(world.c, name) is not removed_is_on
    assert _on(world.c, name) is removed_is_on


@pytest.mark.django_db
@pytest.mark.parametrize(("name", "service", "function", "removed_is_on"), LISTS)
def test_an_unchanged_list_is_built_once(
    world, monkeypatch, name, service, function, removed_is_on
):
    publish(world, "first-agent")
    assert _on(world.c, name) is not removed_is_on
    monkeypatch.setattr(service, function, lambda: pytest.fail("built again"))
    assert _on(world.c, name) is not removed_is_on
