"""The blocklist and the registry export are kept for five minutes. A change that a maintainer saved
shows on both at once, also when somebody read them while it was being saved."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from django.core.cache import cache
from django.db import connection, transaction

from omega_hub.models import Entry, Like
from omega_hub.services import blocklist, cache_keys, export, moderation
from omega_hub.tests.flows import publish
from omega_hub.tests.test_erasure import _erase_account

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


def _refuse(*args, **kwargs):
    raise ConnectionError("the cache takes no command")


def _full(cache_patch) -> None:
    """A full cache: it refuses every write, and still reads and deletes."""
    for write in ("add", "set", "set_many", "touch", "incr"):
        cache_patch.setattr(cache, write, _refuse)


@pytest.mark.django_db(transaction=True)
def test_a_full_cache_neither_stops_a_removal_nor_keeps_the_old_lists(
    world, monkeypatch
):
    publish(world, "first-agent")
    assert (_on(world.a, "export"), _on(world.a, "blocklist")) == (True, False)
    with monkeypatch.context() as cache_patch:
        _full(cache_patch)
        _remove(world)
    assert Entry.objects.get(name="first-agent").status == "removed"
    assert (_on(world.c, "export"), _on(world.c, "blocklist")) == (False, True)


@pytest.mark.django_db(transaction=True)
def test_a_full_cache_does_not_stop_what_follows_an_erased_account(world, monkeypatch):
    entry = publish(world, "first-agent")
    Like.objects.create(user=world.carol.user, entry=entry)
    later = []
    with monkeypatch.context() as cache_patch:
        _full(cache_patch)
        with transaction.atomic():
            _erase_account(world.carol)
            transaction.on_commit(lambda: later.append("done"))
    assert later == ["done"]


@pytest.mark.django_db(transaction=True)
def test_a_cache_that_fails_after_the_save_does_not_fail_the_change(world, monkeypatch):
    publish(world, "first-agent")
    with transaction.atomic():
        _remove(world)
        monkeypatch.setattr(cache, "delete_many", _refuse)
    assert Entry.objects.get(name="first-agent").status == "removed"


@pytest.mark.django_db
def test_a_change_leaves_no_old_copy_in_the_cache(world, monkeypatch):
    publish(world, "first-agent")
    keys, keep = set(), cache.set
    monkeypatch.setattr(
        cache, "set", lambda key, *args, **kw: (keys.add(key), keep(key, *args, **kw))
    )
    for _ in range(3):
        assert _on(world.c, "export")
        cache_keys.invalidate_listing()
    copies = {key for key in keys if key.startswith(f"{cache_keys.EXPORT}:")}
    assert copies
    assert not cache.get_many(copies)


@pytest.mark.django_db
def test_a_new_publisher_name_shows_on_the_export_at_once(world):
    publish(world, "first-agent", token=world.token_c, publisher="c-test")
    assert "New name" not in world.a.get("/omega-hub/v1/export").content.decode()
    answer = world.c.patch(
        "/omega-hub/v1/publishers/c-test", {"displayName": "New name"}, format="json"
    )
    assert answer.status_code == 200, answer.content
    assert "New name" in world.a.get("/omega-hub/v1/export").content.decode()
