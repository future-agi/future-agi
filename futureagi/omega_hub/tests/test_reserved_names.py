"""Reserved names are compared part by part, and signs that look alike count as the same."""

from __future__ import annotations

from io import StringIO

import pytest
from django.core.management import call_command

from omega_hub import reserved
from omega_hub.models import AuditEvent, Publisher

pytestmark = pytest.mark.django_db

TAKEN = [
    "future-agi-maps",
    "my-future-agi",
    "f-uture-agi-x",
    "staff-pick-tides",
    "tides-trusted-publisher",
    "futureag1-tides",
    "tides-0fficial",
    "officia1",
    "ver1f1ed-tools",
]
FREE = [
    "future-agile",
    "agile-future",
    "future-maps",
    "staff-room",
    "pick-staff",
    "a1-tools",
]


def _create(world, handle):
    return world.c.post(
        "/omega-hub/v1/publishers",
        {"handle": handle, "kind": "user", "displayName": "X"},
        format="json",
    )


@pytest.mark.parametrize("handle", TAKEN)
def test_a_reserved_word_in_a_handle_is_refused(world, handle):
    world.c_pub.delete()
    answer = _create(world, handle)
    assert answer.status_code == 400, answer.content
    assert answer.json()["error"]["code"] == "OMEGA_HUB_HANDLE_RESERVED"


@pytest.mark.parametrize("handle", FREE)
def test_other_handles_stay_free(handle):
    assert not reserved.is_reserved_handle(handle)


def test_a_rename_cannot_take_one_either(world):
    answer = world.b.post(
        "/omega-hub/v1/review/publishers/c-test/rename",
        {"toHandle": "future-agi-maps", "note": "They asked for it."},
        format="json",
    )
    assert answer.status_code == 400, answer.content
    assert answer.json()["error"]["code"] == "OMEGA_HUB_HANDLE_RESERVED"


@pytest.mark.parametrize(
    "name",
    [
        "Future AGI Maps",
        "Future-AGI",
        "FUTURE AG1",
        "Offici\u0430l tides",
        "OfficiaI",
        "Staff_Pick",
    ],
)
def test_a_display_name_that_looks_like_one_is_refused(name):
    assert reserved.reserved_word_in(name, "c-test")
    assert not reserved.reserved_word_in(name, reserved.OFFICIAL_HANDLE)


def test_other_display_names_stay_free():
    for name in (
        "Future Agile",
        "Pick of the staff",
        "Tides & Co",
        "\u041e\u043a\u0435\u0430\u043d",
    ):
        assert not reserved.reserved_word_in(name, "c-test")


def _settings(world, name, bio):
    fields = {"displayName": name, "bio": bio, "website": "", "githubLogin": ""}
    return world.c.patch("/omega-hub/v1/publishers/c-test", fields, format="json")


def test_an_older_name_stays_and_its_owner_can_save_the_other_fields(world):
    """The settings page sends the name along, also when only the bio was changed."""
    name = "Peer-Reviewed Boat Notes"
    Publisher.objects.filter(pk=world.c_pub.pk).update(display_name=name)
    saved = _settings(world, name, "Tides and winds.")
    assert saved.status_code == 200, saved.content
    row = Publisher.objects.get(pk=world.c_pub.pk)
    assert (row.display_name, row.bio) == (name, "Tides and winds.")
    changed = _settings(world, "Reviewed Boat Notes", "New.")
    assert changed.status_code == 400
    assert changed.json()["error"]["message"] == (
        'The display name uses the reserved word "Reviewed".'
    )


def test_the_command_lists_older_names_and_changes_nothing(world):
    Publisher.objects.filter(pk=world.c_pub.pk).update(
        handle="future-agi-maps", display_name="Staff-Pick Tides"
    )
    before = list(Publisher.objects.order_by("pk").values()), AuditEvent.objects.count()
    out = StringIO()
    call_command("omega_hub_reserved_handles", stdout=out)
    lines = out.getvalue().splitlines()
    assert lines[0].startswith("future-agi-maps  user  community  entries=0  since=")
    assert lines[0].endswith(
        "reserved: handle, display name 'Staff-Pick Tides' (Staff Pick)"
    )
    assert lines[1:] == [
        "1 publisher(s) with a reserved handle, 1 with a reserved display name"
    ]
    assert before == (
        list(Publisher.objects.order_by("pk").values()),
        AuditEvent.objects.count(),
    )
