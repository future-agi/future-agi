"""Maintainers find one publisher among many, and read the list in parts."""

from __future__ import annotations

import unicodedata

import pytest

from omega_hub.models import Publisher

pytestmark = pytest.mark.django_db

PATH = "/omega-hub/v1/review/publishers"


@pytest.fixture
def many(world):
    def publisher(handle, name):
        return Publisher(
            handle=handle,
            kind="organization",
            owner_org=world.maint_org,
            display_name=name,
        )

    Publisher.objects.bulk_create(
        [publisher(f"maker-{n:03}", f"Maker {n}") for n in range(30)]
        + [
            publisher("zebra-tools", "Striped Horse Works"),
            publisher("acme-robotics", "José  Ñandú Werkstätte"),
            # The same letters, stored with the accents as signs of their own.
            publisher("bakery", unicodedata.normalize("NFD", "Café Renée")),
            publisher("bosporus", "İstanbul Yazılım"),
            publisher("lights", "Işık Teknoloji"),
            publisher("boats", "Łódź Works"),
            publisher("north", "Ærø & Ørsted Straße"),
            publisher("south", "Đorđe Þór"),
        ]
    )
    return world


def _handles(world, **params) -> list[str]:
    answer = world.b.get(PATH, params)
    assert answer.status_code == 200, answer.content
    return [row["handle"] for row in answer.json()]


@pytest.mark.parametrize("words", ["zebra", "@Zebra-tools", " horse w", "STRIPED\x00"])
def test_a_publisher_is_found_by_handle_or_name(many, words):
    assert _handles(many, q=words) == ["zebra-tools"]


@pytest.mark.parametrize(
    ("words", "handle"),
    [
        ("jose nandu", "acme-robotics"),
        ("JOSÉ ÑANDÚ", "acme-robotics"),
        (unicodedata.normalize("NFD", "werkstätte josé"), "acme-robotics"),
        ("renée", "bakery"),
        ("CAFE", "bakery"),
        ("istanbul", "bosporus"),
        ("İSTANBUL", "bosporus"),
        ("YAZILIM", "bosporus"),
        ("yazilim", "bosporus"),
        ("yazılım", "bosporus"),
        ("ışık", "lights"),
        ("IŞIK", "lights"),
        ("isik", "lights"),
        ("lodz", "boats"),
        ("ŁÓDŹ", "boats"),
        ("aero orsted", "north"),
        ("ØRSTED", "north"),
        ("strasse", "north"),
        ("STRAẞE", "north"),
        ("dorde thor", "south"),
        ("ĐORĐE", "south"),
        ("horse striped", "zebra-tools"),
        ("works @zebra", "zebra-tools"),
    ],
)
def test_accents_spaces_and_the_order_of_words_do_not_matter(many, words, handle):
    assert _handles(many, q=words) == [handle]


def test_every_word_has_to_be_there(many):
    assert _handles(many, q="striped cow") == []
    everything = _handles(many)
    assert _handles(many, q=" @ ") == _handles(many, q="\u0301") == everything


def test_a_sign_of_the_pattern_language_is_only_a_sign(many):
    assert _handles(many, q="%") == []


def test_the_list_ends_where_it_is_asked_to(many):
    everything = _handles(many)
    assert len(everything) == Publisher.objects.count() > 34
    assert _handles(many, limit="5") == everything[:5]
    assert _handles(many, q="maker", limit="7") == [f"maker-{n:03}" for n in range(7)]
    assert _handles(many, verification="requested", limit="5") == []


@pytest.mark.parametrize("limit", ["0", "-1", "ten", "1.5", "", "9" * 30])
def test_a_limit_that_is_no_number_is_refused(many, limit):
    answer = many.b.get(PATH, {"limit": limit})
    assert answer.status_code == 400
    assert answer.json()["error"]["code"] == "OMEGA_HUB_INVALID"


def test_only_maintainers_search(many):
    assert many.c.get(PATH, {"q": "zebra"}).status_code == 403
